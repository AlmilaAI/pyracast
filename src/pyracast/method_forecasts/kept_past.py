"""Disposable forecast arithmetic. All evidence for the issue still comes from this call."""

import logging
import struct
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from time import monotonic
from typing import Any, cast
from zoneinfo import ZoneInfo

import numpy as np
from django.db import connection, transaction
from django.db.models import Case, QuerySet, When
from django.utils import timezone

from pyracast.accounts.fairness import advance_discovery_cursor, read_discovery_cursor
from pyracast.accounts.models import ServiceCursor
from pyracast.forecast_method.contract import DayForecast
from pyracast.forecast_method.levels import METER_LAG_DAYS, MIN_METER_DAYS
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import Plant
from pyracast.plants.morning_work import issuable_plant
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V7,
    DayAtIssue,
    DayMembers,
    DayPast,
    WithheldError,
    apply_day,
)
from pyracast.shared_correction.old_readings import at_age, last_reading
from pyracast.update_clock import is_morning

from . import issue, past_codec
from .assemble import history_digest, meter_digest
from .calculation import Calculation
from .gate import horizons
from .inputs import DayCalculations, Prepared, WeatherSite
from .models import KeptPast
from .past_build import BUILD
from .past_inputs import Fingerprint, PastInputs

logger = logging.getLogger(__name__)
_JUDGED = "past:" + BUILD.hex()[:48]
PAST_DIFFERENCE = "past_difference"
PAST_JUDGING = "past_judging"
ZONE = ZoneInfo("Europe/Istanbul")
FULL_LOOKS = (5, 8)
_SAMPLES = tuple(f"past_sample_{i}" for i in range(5))


def _reason(error: Exception) -> str:
    state = str(getattr(error.__cause__, "sqlstate", ""))
    return {"55P03": "locked", "42501": "denied", "42P01": "missing_table", "57014": "timeout"}.get(
        state, type(error).__name__
    )


def _morning(slot: datetime) -> date:
    return slot.astimezone(ZONE).date()


def enabled() -> bool:
    return bool(BUILD)


@contextmanager
def storage() -> Iterator[None]:
    nested = connection.in_atomic_block
    with transaction.atomic(), connection.cursor() as cursor:
        if nested:
            cursor.execute(
                "SELECT current_setting('lock_timeout'), current_setting('statement_timeout')"
            )
            previous = cursor.fetchone()
        limits = "SELECT set_config('lock_timeout',%s,true),set_config('statement_timeout',%s,true)"
        cursor.execute(limits, ("20ms", "2s"))
        yield
        if nested:
            cursor.execute(limits, previous)


def members_key(members: DayMembers) -> bytes:
    return sha256(repr(members).encode()).digest()


def _key(row: KeptPast, tenant: int) -> bytes:
    identity = tenant, row.plant_id, row.target_date, row.last_read
    return sha256(
        repr(identity).encode() + row.members + row.build + row.inputs + row.selection
    ).digest()


def _selection(prepared: Prepared, day: date) -> bytes:
    # A replay can be pinned to a subset of the rows now visible. Compare the actual
    # selection as well, including the hours read but excluded from learning.
    data = prepared.inputs
    plant, inverter_ac = prepared.plant_for(day)
    panel_dc = prepared.panel_dc_for(day)
    last = day - timedelta(days=METER_LAG_DAYS)
    _, end = local_day_bounds(last, data.plant.timezone)
    history = data.history
    weather = prepared.manifest["history_sha256"]
    if history and history[-1].day > last:
        weather = history_digest(tuple(run for run in history if run.day <= last))
    meter = prepared.manifest["meter_sha256"]
    if data.meter and data.meter[-1].start >= end:
        meter = meter_digest(tuple(hour for hour in data.meter if hour.start < end))
    evidence = (
        plant.site,
        plant.timezone,
        tuple(f for f in plant.facts_by_date if f.first_day <= last),
        tuple(f for f in plant.layouts_by_date if f.first_day <= last),
        tuple(ac for ac in inverter_ac if ac.starts_at < end),
        tuple(dc for dc in panel_dc if dc.starts_at < end),
        sorted(hour for hour in prepared.unlearnt_hours if hour < end),
        meter,
        weather,
        prepared.history_centres(day, last, OPEN_BLEND_V7),
    )
    return sha256(repr(evidence).encode()).digest()


def first_difference(left: Any, right: Any, path: str = "day") -> str:
    if type(left) is not type(right):
        return path
    if is_dataclass(left):
        names = (f.name for f in fields(left))
        pairs = ((name, getattr(left, name), getattr(right, name)) for name in names)
    elif isinstance(left, Mapping):
        if tuple(left) != tuple(right):
            return path
        pairs = ((str(key), value, right[key]) for key, value in left.items())
    elif isinstance(left, tuple | list):
        if len(left) != len(right):
            return path
        pairs = ((str(i), value, right[i]) for i, value in enumerate(left))
    elif isinstance(left, np.ndarray):
        same = left.dtype == right.dtype and left.shape == right.shape
        return "" if same and left.tobytes() == right.tobytes() else path
    elif isinstance(left, float):
        return "" if struct.pack("!d", left) == struct.pack("!d", right) else path
    else:
        return "" if left == right else path
    for part, a, b in pairs:
        if found := first_difference(a, b, f"{path}.{part}"):
            return found
    return ""


def _lock_judged() -> None:
    list(ServiceCursor.objects.select_for_update().filter(scope=_JUDGED, workspace_id=0))


def _approval_state(*, lock: bool = False) -> str:
    if lock:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT last_item_id FROM accounts_servicecursor"
                " WHERE scope = %s AND workspace_id = 0 FOR SHARE",
                [_JUDGED],
            )
            judged = cursor.fetchone()
        if judged is None or judged[0] <= 0:
            return "not_approved"
    rows = dict(
        ServiceCursor.objects.filter(
            scope__in=(_JUDGED, PAST_DIFFERENCE, PAST_JUDGING), workspace_id=0
        ).values_list("scope", "last_item_id")
    )
    if PAST_DIFFERENCE in rows:
        return PAST_DIFFERENCE
    if PAST_JUDGING in rows:
        return PAST_JUDGING
    return "ready" if rows.get(_JUDGED, 0) > 0 else "not_approved"


def approved() -> bool:
    return _approval_state() == "ready"


def begin_judge(plant: int) -> None:
    now = timezone.now()
    with transaction.atomic():
        _lock_judged()
        ServiceCursor.objects.bulk_create(
            [
                ServiceCursor(
                    scope=PAST_JUDGING,
                    workspace_id=0,
                    last_item_id=plant,
                    updated_at=now,
                )
            ],
            ignore_conflicts=True,
        )


def compare(
    plant: int,
    full: DayForecast,
    applied: DayForecast,
    *,
    morning: date | None = None,
) -> str:
    difference = first_difference(full, applied)
    if difference:
        logger.critical(
            "past_difference morning=%s plant=%s day=%s field=%s",
            morning or full.day,
            plant,
            full.day,
            difference,
        )
        with transaction.atomic():
            _lock_judged()
            advance_discovery_cursor(PAST_DIFFERENCE, plant, timezone.now())
            ServiceCursor.objects.filter(
                scope=PAST_JUDGING, workspace_id=0, last_item_id=plant
            ).delete()
    return difference


def _samples(now: datetime) -> dict[str, int]:
    start, _ = local_day_bounds(now.astimezone(ZONE).date(), ZONE.key)
    return dict(
        ServiceCursor.objects.filter(
            scope__in=_SAMPLES, workspace_id=0, updated_at__gte=start
        ).values_list("scope", "last_item_id")
    )


def judge_due(plant: int, now: datetime) -> bool:
    last = read_discovery_cursor(_JUDGED)
    if not last:
        return True
    checked = _samples(now)
    if len(checked) >= len(_SAMPLES) or plant in checked.values():
        return False
    # Staggered readings would give the earliest five every morning. At the full
    # look the queue itself rotates and can replace plants without a usable day.
    if now.astimezone(ZONE).hour >= FULL_LOOKS[0]:
        return True
    next_plant = (
        Plant.objects.filter(issuable_plant())
        .exclude(pk__in=checked.values())
        .order_by(Case(When(pk__gt=last, then=0), default=1), "pk")
        .values_list("pk", flat=True)
        .first()
    )
    return next_plant == plant


def last_judged() -> int:
    return read_discovery_cursor("past_rotation")


def approve(plant: int) -> None:
    now = timezone.now()
    with transaction.atomic():
        _lock_judged()
        advance_discovery_cursor(_JUDGED, plant, now)
        advance_discovery_cursor("past_rotation", plant, now)
        ServiceCursor.objects.filter(
            scope=PAST_JUDGING, workspace_id=0, last_item_id=plant
        ).delete()
        checked = _samples(now)
        if plant not in checked.values():
            for scope in _SAMPLES:
                if scope not in checked:
                    advance_discovery_cursor(scope, plant, now)
                    break


def restore(row: KeptPast, tenant: int) -> DayPast:
    return past_codec.decode(bytes(row.body), _key(row, tenant))


@dataclass
class Candidate:
    source: PastInputs
    fingerprint: Fingerprint
    selection: bytes
    tenant: int
    reason: str = "missing"
    ready: datetime | None = None
    used: KeptPast | None = None
    apply_seconds: float = 0.0

    @classmethod
    def of(cls, source: PastInputs, prepared: Prepared) -> Candidate:
        with storage():
            selection = _selection(prepared, source.day)
            tenant = source.site.facts.plant.region.tenant_id
            fingerprint = source.fingerprint()
        return cls(source, fingerprint, selection, tenant)

    @property
    def plant(self) -> int:
        return self.source.site.facts.plant_id

    def rows(self) -> QuerySet[KeptPast]:
        return KeptPast.objects.filter(
            plant_id=self.plant,
            plant__region__tenant_id=self.tenant,
            target_date=self.source.day,
        )

    def keep(self, past: DayPast, last: date | None) -> None:
        row = KeptPast(
            plant_id=self.plant,
            target_date=past.day,
            members=members_key(past.members),
            prepared_at=timezone.now(),
            last_read=last,
            build=BUILD,
            inputs=self.fingerprint.past,
            selection=self.selection,
        )
        row.body = past_codec.encode(past, _key(row, self.tenant))
        with storage():
            KeptPast.objects.bulk_create(
                [row],
                update_conflicts=True,
                unique_fields=["plant", "target_date", "members"],
                update_fields=["prepared_at", "last_read", "build", "inputs", "selection", "body"],
            )

    def applied(self, prepared: Prepared) -> tuple[Calculation, DayForecast] | None:
        with storage():
            choices = self.rows().filter(prepared_at__isnull=False)
            # The preparation begins with the weather models that a day normally has.
            rows = list(
                choices.filter(
                    build=BUILD, inputs=self.fingerprint.past, selection=self.selection
                ).order_by("prepared_at")
            )
            if not rows:
                self.reason = self._why_none(choices)
        for row in rows:
            try:
                return self._apply(row, prepared)
            except (WithheldError, past_codec.DamagedPastError) as error:
                self.reason = str(error)
        return None

    def _why_none(self, choices: QuerySet[KeptPast]) -> str:
        newest = choices.order_by("-prepared_at").values_list("build", "inputs").first()
        if newest is None:
            return "missing"
        build, inputs = newest
        if build != BUILD:
            return "build"
        return "inputs" if inputs != self.fingerprint.past else "selection"

    def _apply(self, row: KeptPast, prepared: Prepared) -> tuple[Calculation, DayForecast]:
        past = restore(row, self.tenant)
        day = self.source.day
        first = issue.SERVED[0]
        if past.day != day or past.fit != first.fit_on(day) or past.record_days < MIN_METER_DAYS:
            raise WithheldError("full_record_required")
        data = prepared.inputs
        after = horizons(data.slot_at, data.plant.timezone)[1]
        old = at_age(row.last_read, issue.last_readable(prepared, day))
        dates = set(past.starts.astype("datetime64[D]").astype(object))
        weather = DayAtIssue(
            data.slot_at,
            tuple(r for r in data.runs if r.day == day),
            prepared.centre_on(day, first.version, dates),
            old,
            day != after,
        )
        if not weather.runs:
            raise WithheldError("no_target_weather")
        result = apply_day(
            past, weather, *prepared.plant_for(day), panel_dc=prepared.panel_dc_for(day)
        )
        if result.status != "issued" or issue.stands_above_level(result):
            raise WithheldError("full_record_required")
        self.reason = "ready"
        self.ready = row.prepared_at
        self.used = row
        return replace(first, old_readings=old), result

    def current(self) -> bool:
        with storage():
            if self.fingerprint != self.source.fingerprint():
                self.reason = "inputs"
                return False
            if self.used is None or _approval_state(lock=True) != "ready":
                self.reason = "not_approved"
                return False
            current = self.rows().filter(pk=self.used.pk, prepared_at=self.ready).first()
            if current is None:
                self.reason = "missing"
                return False
            if current.body != self.used.body or _key(current, self.tenant) != _key(
                self.used, self.tenant
            ):
                self.reason = "replaced"
                return False
            return True


class PastChangedError(Exception):
    pass


@dataclass
class Trial:
    candidates: dict[date, Candidate] = field(default_factory=dict)
    full_only: bool = False
    call: str | None = None
    _fallback: tuple[WeatherSite, str] | None = None
    _full_reason: str = "full"
    _pending: list[tuple[WeatherSite, date, str, float]] = field(default_factory=list)

    def discard(self) -> None:
        self.candidates.clear()
        self._fallback = None
        self._pending.clear()

    def _call(self, slot: datetime) -> str:
        if self.call is not None:
            return self.call
        return "morning" if is_morning(slot) else "refresh"

    def _log_issue(self, site: WeatherSite, day: date, state: str, seconds: float) -> None:
        logger.info(
            "past_issue morning=%s plant=%s day=%s call=%s state=%s seconds=%.4f",
            _morning(site.slot),
            site.facts.plant_id,
            day,
            self._call(site.slot),
            state,
            seconds,
        )

    def _note_issue(self, site: WeatherSite, day: date, state: str, seconds: float) -> None:
        if self.call == "full":
            self._log_issue(site, day, state, seconds)
        else:
            self._pending.append((site, day, state, seconds))

    def begin(self, site: WeatherSite, prepared: Prepared, cutoff: datetime) -> Prepared:
        self.discard()
        if not enabled() or issue.SERVED[0].version != OPEN_BLEND_V7:
            return prepared
        work = DayCalculations()
        group = {}
        try:
            known = datetime.fromisoformat(cast(str, prepared.manifest["as_of"]))
            if self.full_only:
                state = self._full_reason
            else:
                with storage():
                    state = _approval_state()
            use = state == "ready"
            for day in prepared.inputs.target_days:
                started = monotonic()
                source = PastInputs(site, day, known, cutoff)
                candidate = Candidate.of(source, prepared)
                group[day] = candidate
                if use:
                    if answer := candidate.applied(prepared):
                        candidate.apply_seconds = monotonic() - started
                        work.applied[day] = answer
                else:
                    candidate.reason = state
            self.candidates = group
        except Exception as error:
            self._fallback = (site, _reason(error))
            return prepared
        return replace(prepared, days=work)

    def finish(self, prepared: Prepared, seconds: float) -> None:
        if self._fallback is not None:
            site, reason = self._fallback
            self._fallback = None
            per_day = seconds / max(len(prepared.inputs.target_days), 1)
            for day in prepared.inputs.target_days:
                self._note_issue(site, day, reason, per_day)
            return
        work = prepared.days
        if not work:
            return
        for day in prepared.inputs.target_days:
            if day in work.applied:
                continue
            candidate = self.candidates[day]
            if day not in work.made:
                self._note_issue(candidate.source.site, day, "no_day_past", 0.0)
                continue
            day_seconds = work.full_seconds.get(day, seconds)
            try:
                last = last_reading(prepared.record_for(day), day, prepared.unlearnt_hours)
                candidate.keep(work.made[day], last)
                state = candidate.reason
            except Exception as error:
                state = _reason(error)
            self._note_issue(candidate.source.site, day, state, day_seconds)

    def verify(self) -> None:
        valid = True
        verified: list[Candidate] = []
        for candidate in self.candidates.values():
            if candidate.used is None:
                continue
            try:
                if candidate.current():
                    verified.append(candidate)
                    continue
                reason = candidate.reason
            except Exception as error:
                reason = _reason(error)
            valid = False
            slot = candidate.source.site.slot
            logger.warning(
                "past_changed morning=%s plant=%s day=%s call=%s reason=%s",
                _morning(slot),
                candidate.plant,
                candidate.source.day,
                self._call(slot),
                reason,
            )
        entries = [
            *self._pending,
            *((c.source.site, c.source.day, "kept", c.apply_seconds) for c in verified),
        ]
        self.discard()
        if not valid:
            self.full_only = True
            self._full_reason = "changed"
            raise PastChangedError
        if entries:

            def _flush() -> None:
                for entry in entries:
                    self._log_issue(*entry)

            transaction.on_commit(_flush)
