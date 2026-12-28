"""Disposable forecast arithmetic. All evidence for the issue still comes from this call."""

import logging
import struct
from bisect import bisect_right
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from typing import Any, cast, overload
from zoneinfo import ZoneInfo

import numpy as np
from django.db import connection, transaction
from django.db.models import Case, Q, QuerySet, When
from django.utils import timezone

from pyracast.accounts.fairness import advance_discovery_cursor, read_discovery_cursor
from pyracast.accounts.models import ServiceCursor
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import DatedFacts, DayForecast
from pyracast.forecast_method.levels import METER_LAG_DAYS, MIN_METER_DAYS
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import Plant
from pyracast.plants.morning_work import issuable_plant
from pyracast.shared_correction.base_record import InverterAcInService, PanelDcInService
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V7,
    DayAtIssue,
    DayMembers,
    DayPast,
    WithheldError,
    apply_day,
)
from pyracast.shared_correction.old_readings import at_age, last_reading

from . import issue, past_codec
from .assemble import history_digest, meter_digest
from .calculation import Calculation
from .gate import horizons
from .inputs import (
    DayCalculations,
    Prepared,
    PreparedCall,
    PreparedEvidence,
    WeatherSite,
    load_weather_history,
)
from .models import KeptPast
from .past_build import BUILD
from .past_codec import KeptWeather, StoredPast
from .past_inputs import Fingerprint, PastInputs

logger = logging.getLogger(__name__)
_JUDGED = "past:" + BUILD.hex()[:48]
PAST_DIFFERENCE = "past_difference"
PAST_JUDGING = "past_judging"
PAST_JUDGING_ALARM = timedelta(hours=1)
ZONE = ZoneInfo("Europe/Istanbul")
FULL_LOOKS = (5, 8)
_SAMPLES = tuple(f"past_sample_{i}" for i in range(5))


def _reason(error: Exception) -> str:
    state = str(getattr(error.__cause__, "sqlstate", ""))
    return {"55P03": "locked", "42501": "denied", "42P01": "missing_table", "57014": "timeout"}.get(
        state, type(error).__name__
    )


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


def kept_weather_for(prepared: Prepared, day: date) -> KeptWeather:
    selection = prepared.weather_selection
    if selection is None:
        raise ValueError("Prepared weather selection is required to keep a past.")
    zone = prepared.plant.timezone
    full_key = selection.digest(zone)
    full_sha = cast(str, prepared.manifest["history_sha256"])
    digests: list[tuple[str, str]] = [(full_key, full_sha)]
    last = day - timedelta(days=METER_LAG_DAYS)
    learnt_key = selection.digest(zone, up_to=last)
    if learnt_key != full_key:
        learnt_sha = history_digest(
            tuple(run for run in prepared.inputs.history if run.day <= last)
        )
        digests.append((learnt_key, learnt_sha))
    return KeptWeather(selection.first_history_day, tuple(digests))


def _effective_power(
    facts: Sequence[DatedFacts],
    inverter_ac: Sequence[InverterAcInService],
    panel_dc: Sequence[PanelDcInService],
    last: date,
    zone: str,
) -> tuple[tuple[tuple[datetime, float], ...], tuple[tuple[datetime, float], ...]]:
    """Effective panel DC and power cap by the minute up to the end of `last`, so an empty
    `panel_dc` and one filled by a future partial loss compare equal on the learnt period."""
    _, end = local_day_bounds(last, zone)
    base = [
        (local_day_bounds(fact.first_day, zone)[0], fact.dc_mw, fact.export_limit_mw)
        for fact in facts
        if fact.first_day <= last
    ]
    ac_changes = [
        (entry.starts_at.astimezone(UTC), entry.ac_mw)
        for entry in inverter_ac
        if entry.starts_at < end
    ]
    dc_changes = [
        (entry.starts_at.astimezone(UTC), entry.dc_mw)
        for entry in panel_dc
        if entry.starts_at < end
    ]
    base_keys = [moment for moment, _, _ in base]
    ac_keys = [moment for moment, _ in ac_changes]
    dc_keys = [moment for moment, _ in dc_changes]
    eff_dc: list[tuple[datetime, float]] = []
    eff_ac: list[tuple[datetime, float]] = []
    for moment in sorted({*base_keys, *ac_keys, *dc_keys}):
        bi = bisect_right(base_keys, moment) - 1
        if bi < 0:
            continue
        _, base_dc, base_cap = base[bi]
        ai = bisect_right(ac_keys, moment) - 1
        ac_override = ac_changes[ai][1] if ai >= 0 else None
        ac = base_cap if ac_override is None else min(base_cap, ac_override)
        di = bisect_right(dc_keys, moment) - 1
        dc_override = dc_changes[di][1] if di >= 0 else None
        dc = base_dc if dc_override is None else dc_override
        if not eff_dc or eff_dc[-1][1] != dc:
            eff_dc.append((moment, dc))
        if not eff_ac or eff_ac[-1][1] != ac:
            eff_ac.append((moment, ac))
    return tuple(eff_dc), tuple(eff_ac)


def _selection(prepared: PreparedCall, day: date) -> bytes:
    # A replay can be pinned to a subset of the rows now visible. Compare the actual
    # effect on the learnt period, including dated facts, layout, effective AC/DC by the
    # minute, learnt readings, hours left out, weather and weather centres.
    plant, inverter_ac = prepared.plant_for(day)
    panel_dc = prepared.panel_dc_for(day)
    last = day - timedelta(days=METER_LAG_DAYS)
    _, end = local_day_bounds(last, plant.timezone)
    if prepared.weather_selection is not None:
        weather: object = prepared.weather_selection.digest(plant.timezone, up_to=last)
    elif isinstance(prepared, Prepared):
        history = prepared.inputs.history
        weather = prepared.manifest["history_sha256"]
        if history and history[-1].day > last:
            weather = history_digest(tuple(run for run in history if run.day <= last))
    else:
        raise TypeError("Weather selection is required.")
    meter = prepared.manifest["meter_sha256"]
    if prepared.meter and prepared.meter[-1].start >= end:
        meter = meter_digest(tuple(hour for hour in prepared.meter if hour.start < end))
    eff_dc, eff_ac = _effective_power(
        plant.facts_by_date, inverter_ac, panel_dc, last, plant.timezone
    )
    evidence = (
        plant.site,
        plant.timezone,
        prepared.history_start,
        tuple(f for f in plant.facts_by_date if f.first_day <= last),
        tuple(f for f in plant.layouts_by_date if f.first_day <= last),
        eff_dc,
        eff_ac,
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
            ServiceCursor.objects.filter(scope=PAST_JUDGING, workspace_id=0).delete()
    return difference


def _samples(now: datetime) -> dict[str, int]:
    start, _ = local_day_bounds(now.astimezone(ZONE).date(), ZONE.key)
    return dict(
        ServiceCursor.objects.filter(
            scope__in=_SAMPLES, workspace_id=0, updated_at__gte=start
        ).values_list("scope", "last_item_id")
    )


def judge_due(plant: int, now: datetime) -> bool:
    judging = (
        ServiceCursor.objects.filter(scope=PAST_JUDGING, workspace_id=0)
        .values_list("last_item_id", "updated_at")
        .first()
    )
    if judging is not None:
        named, started = judging
        if named == plant or started <= now - LEASE:
            return True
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
            Q(last_item_id=plant) | Q(updated_at__lte=now - LEASE),
            scope=PAST_JUDGING,
            workspace_id=0,
        ).delete()
        checked = _samples(now)
        if plant not in checked.values():
            for scope in _SAMPLES:
                if scope not in checked:
                    advance_discovery_cursor(scope, plant, now)
                    break


def restore(row: KeptPast, tenant: int) -> StoredPast:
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
    history_sha256: str | None = None

    @classmethod
    def of(cls, source: PastInputs, prepared: PreparedCall) -> Candidate:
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

    def keep(self, past: DayPast, last: date | None, weather: KeptWeather) -> None:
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
        row.body = past_codec.encode(StoredPast(past, weather), _key(row, self.tenant))
        with storage():
            KeptPast.objects.bulk_create(
                [row],
                update_conflicts=True,
                unique_fields=["plant", "target_date", "members"],
                update_fields=["prepared_at", "last_read", "build", "inputs", "selection", "body"],
            )

    def applied(self, prepared: PreparedCall) -> tuple[Calculation, DayForecast] | None:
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

    def _apply(self, row: KeptPast, prepared: PreparedCall) -> tuple[Calculation, DayForecast]:
        stored = restore(row, self.tenant)
        past, kept_weather = stored.past, stored.weather
        day = self.source.day
        recorded = prepared.recorded
        if recorded is not None:
            if recorded.version != OPEN_BLEND_V7 or not recorded.corrected or not recorded.is_known:
                raise WithheldError("full_record_required")
            calculation = recorded
            old = recorded.old_readings
        else:
            first = issue.SERVED[0]
            old = at_age(row.last_read, issue.last_readable(prepared, day))
            calculation = replace(first, old_readings=old)
        if (
            past.day != day
            or past.fit != calculation.fit_on(day)
            or past.record_days < MIN_METER_DAYS
        ):
            raise WithheldError("full_record_required")
        if prepared.weather_selection is None:
            raise WithheldError("weather_evidence")
        selection_digest = prepared.weather_selection.digest(prepared.plant.timezone)
        history_sha = kept_weather.history_sha256(selection_digest, prepared.first_weather_day)
        if history_sha is None:
            raise WithheldError("weather_evidence")
        if (
            isinstance(prepared, Prepared)
            and "history_sha256" in prepared.manifest
            and prepared.manifest["history_sha256"] != history_sha
        ):
            raise WithheldError("weather_evidence")
        after = horizons(prepared.slot_at, prepared.plant.timezone)[1]
        dates = set(past.starts.astype("datetime64[D]").astype(object))
        weather = DayAtIssue(
            prepared.slot_at,
            tuple(r for r in prepared.runs if r.day == day),
            prepared.centre_on(day, calculation.version, dates),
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
        self.history_sha256 = history_sha
        return calculation, result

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
    full_reason: str | None = None

    @overload
    def begin(
        self,
        site: WeatherSite,
        prepared: Prepared,
        cutoff: datetime,
        *,
        days: tuple[date, ...] | None = None,
    ) -> Prepared: ...

    @overload
    def begin(
        self,
        site: WeatherSite,
        prepared: PreparedEvidence,
        cutoff: datetime,
        *,
        days: tuple[date, ...] | None = None,
    ) -> PreparedCall: ...

    def begin(
        self,
        site: WeatherSite,
        prepared: PreparedCall,
        cutoff: datetime,
        *,
        days: tuple[date, ...] | None = None,
    ) -> PreparedCall:
        self.candidates.clear()
        if not enabled() or issue.SERVED[0].version != OPEN_BLEND_V7:
            return (
                load_weather_history(prepared)
                if isinstance(prepared, PreparedEvidence)
                else prepared
            )
        asked = prepared.target_days if days is None else days
        work = DayCalculations()
        group: dict[date, Candidate] = {}
        try:
            known = datetime.fromisoformat(cast(str, prepared.manifest["as_of"]))
            if self.full_reason is not None:
                state = self.full_reason
            else:
                with storage():
                    state = _approval_state()
            use = state == "ready"
            for day in asked:
                source = PastInputs(site, day, known, cutoff)
                candidate = Candidate.of(source, prepared)
                group[day] = candidate
                if use:
                    if answer := candidate.applied(prepared):
                        work.applied[day] = answer
                        work.source[day] = "kept"
                    else:
                        work.source[day] = candidate.reason
                else:
                    work.source[day] = state
            self.candidates = group
        except Exception as error:
            reason = _reason(error)
            full = (
                load_weather_history(prepared)
                if isinstance(prepared, PreparedEvidence)
                else prepared
            )
            return replace(
                full,
                days=DayCalculations(
                    source={day: reason for day in asked},
                    keep=False,
                ),
            )
        if isinstance(prepared, PreparedEvidence):
            digests = {group[day].history_sha256 for day in asked if day in work.applied}
            if (
                len(work.applied) == len(asked)
                and len(digests) == 1
                and (history_sha := next(iter(digests))) is not None
            ):
                return replace(
                    prepared,
                    manifest={**prepared.manifest, "history_sha256": history_sha},
                    days=work,
                )
            full = load_weather_history(prepared)
            actual_sha = full.manifest["history_sha256"]
            for day in list(work.applied):
                if group[day].history_sha256 != actual_sha:
                    del work.applied[day]
                    group[day].used = None
                    group[day].ready = None
                    work.source[day] = "weather_evidence"
            return replace(full, days=work)
        return replace(prepared, days=work)

    def finish(self, prepared: PreparedCall) -> None:
        work = prepared.days
        if not isinstance(prepared, Prepared) or not work or not self.candidates:
            return
        for day, past in work.made.items():
            candidate = self.candidates.get(day)
            if candidate is None or past.fit != issue.SERVED[0].fit_on(day):
                continue
            with suppress(Exception):
                last = last_reading(prepared.record_for(day), day, prepared.unlearnt_hours)
                candidate.keep(past, last, kept_weather_for(prepared, day))

    def verify(self) -> None:
        valid = True
        for candidate in self.candidates.values():
            if candidate.used is None:
                continue
            ok = False
            with suppress(Exception):
                ok = candidate.current()
            if not ok:
                valid = False
                break
        self.candidates.clear()
        if not valid:
            self.full_reason = "changed"
            raise PastChangedError
