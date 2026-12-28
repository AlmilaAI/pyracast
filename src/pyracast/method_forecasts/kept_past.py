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
from django.conf import settings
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
from pyracast.shared_correction.centre_light import CentreWeather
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
    return bool(BUILD) and settings.PYRACAST_KEPT_PAST != "off"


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


def approved() -> bool:
    states = ServiceCursor.objects.filter(
        scope__in=(_JUDGED, PAST_DIFFERENCE), workspace_id=0, last_item_id__gt=0
    ).values_list("scope", flat=True)
    return list(states) == [_JUDGED]


def compare(plant: int, full: DayForecast, applied: DayForecast) -> str:
    difference = first_difference(full, applied)
    if difference:
        logger.critical("past_difference plant=%s day=%s field=%s", plant, full.day, difference)
        advance_discovery_cursor(PAST_DIFFERENCE, plant, timezone.now())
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
        advance_discovery_cursor(_JUDGED, plant, now)
        advance_discovery_cursor("past_rotation", plant, now)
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

    def applied(
        self, prepared: Prepared, expected: DayMembers | None = None
    ) -> tuple[Calculation, DayForecast] | None:
        with storage():
            choices = self.rows().filter(prepared_at__isnull=False)
            if expected:
                choices = choices.filter(members=members_key(expected))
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
            others = self.rows().filter(prepared_at__isnull=False)
            return "different_weather_models" if others.exists() else "missing"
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
        centre = prepared.centre(day, first.version)
        dates = set(past.starts.astype("datetime64[D]").astype(object))

        def target[T](held: Mapping[date, T]) -> dict[date, T]:
            return {d: held[d] for d in dates if d in held}

        weather = DayAtIssue(
            data.slot_at,
            tuple(r for r in data.runs if r.day == day),
            CentreWeather(
                target(centre.ensemble),
                target(centre.met_office),
                target(centre.clouds),
                target(centre.weathernext),
            ),
            old,
            day != after,
        )
        if not weather.runs:
            raise WithheldError("no_target_weather")
        result = apply_day(past, weather, *prepared.plant_for(day))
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
            if self.used is None or not approved():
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

    def _call(self, slot: datetime) -> str:
        if self.full_only:
            return "full"
        return "morning" if is_morning(slot) else "refresh"

    def _miss(self, site: WeatherSite, day: date, reason: str) -> None:
        logger.info(
            "past_issue morning=%s plant=%s day=%s call=%s state=%s comparison=miss",
            _morning(site.slot),
            site.facts.plant_id,
            day,
            self._call(site.slot),
            reason,
        )

    def begin(self, site: WeatherSite, prepared: Prepared, cutoff: datetime) -> Prepared:
        if not enabled() or issue.SERVED[0].version != OPEN_BLEND_V7:
            return prepared
        work = DayCalculations()
        group = {}
        try:
            known = datetime.fromisoformat(cast(str, prepared.manifest["as_of"]))
            use = settings.PYRACAST_KEPT_PAST == "on" and not self.full_only
            if use:
                with storage():
                    use = approved()
            for day in prepared.inputs.target_days:
                source = PastInputs(site, day, known, cutoff)
                candidate = Candidate.of(source, prepared)
                group[day] = candidate
                if use and (answer := candidate.applied(prepared)):
                    work.applied[day] = answer
            self.candidates.update(group)
        except Exception as error:
            for day in prepared.inputs.target_days:
                self._miss(site, day, _reason(error))
            return prepared
        return replace(prepared, days=work)

    def finish(self, prepared: Prepared, seconds: float) -> None:
        work = prepared.days
        if not work:
            return
        for day in prepared.inputs.target_days:
            if day not in work.made and day not in work.applied:
                self._miss(self.candidates[day].source.site, day, "no_day_past")
        for day, past in work.made.items():
            candidate = self.candidates[day]
            try:
                self._keep(candidate, prepared, past, work.full[day], seconds)
            except Exception as error:
                self._miss(candidate.source.site, day, _reason(error))

    def _keep(
        self,
        candidate: Candidate,
        prepared: Prepared,
        past: DayPast,
        full: DayForecast,
        seconds: float,
    ) -> None:
        start = monotonic()
        outcome = "miss"
        if (
            not self.full_only
            and settings.PYRACAST_KEPT_PAST == "shadow"
            and (answer := candidate.applied(prepared, past.members))
        ):
            outcome = compare(candidate.plant, full, answer[1]) or "equal"

        apply_seconds = monotonic() - start
        if not candidate.ready:
            last = last_reading(prepared.record_for(past.day), past.day, prepared.unlearnt_hours)
            candidate.keep(past, last)
        logger.info(
            "past_issue morning=%s plant=%s day=%s call=%s state=%s ready_at=%s "
            "comparison=%s apply_s=%.4f full_group_s=%.4f",
            _morning(prepared.inputs.slot_at),
            candidate.plant,
            past.day,
            self._call(prepared.inputs.slot_at),
            candidate.reason,
            candidate.ready.isoformat() if candidate.ready else None,
            outcome,
            apply_seconds,
            seconds,
        )

    def verify(self) -> None:
        if settings.PYRACAST_KEPT_PAST != "on":
            # Nothing kept is published, and the caller holds the job's lock.
            self.candidates.clear()
            return
        valid = True
        for candidate in self.candidates.values():
            if candidate.used is None:
                continue
            try:
                if candidate.current():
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
        self.candidates.clear()
        if not valid:
            self.full_only = True
            raise PastChangedError
