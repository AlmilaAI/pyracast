"""Disposable forecast arithmetic. All evidence for the issue still comes from this call."""

import logging
import struct
from bisect import bisect_right
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from itertools import combinations
from typing import Any, cast, overload
from zoneinfo import ZoneInfo

import numpy as np
from django.db import connection, transaction
from django.db.models import Case, Q, QuerySet, When
from django.utils import timezone

from pyracast.accounts.fairness import advance_discovery_cursor, read_discovery_cursor
from pyracast.accounts.models import ServiceCursor
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import DatedFacts, DayForecast, Member
from pyracast.forecast_method.levels import MIN_METER_DAYS
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import Plant
from pyracast.plants.morning_work import issuable_plant
from pyracast.shared_correction.base_record import (
    InverterAcInService,
    PanelDcInService,
    cap_in_service,
    dc_in_service,
)
from pyracast.shared_correction.centre_base import MET_OFFICE, CentreModel
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V7,
    DayAtIssue,
    DayMembers,
    DayPast,
    NotLearntError,
    WithheldError,
    apply_day,
)
from pyracast.shared_correction.old_readings import at_age, last_reading

from . import issue, past_codec
from .assemble import WeatherSelection, history_digest
from .calculation import Calculation, shared_fit_applies
from .gate import horizons
from .inputs import (
    DayCalculations,
    Prepared,
    PreparedCall,
    PreparedEvidence,
    WeatherSite,
    for_target,
    load_weather_history,
)
from .models import KeptPast
from .past_build import BUILD
from .past_codec import KeptWeather, StoredPast
from .past_inputs import Fingerprint, PastInputs, fingerprints

logger = logging.getLogger(__name__)
_JUDGED = "past:" + BUILD.hex()[:48]
PAST_DIFFERENCE = "past_difference"
PAST_JUDGING = "past_judging"
# Lane scopes carry plant IDs so workspace erasure cannot delete the judgement.
_OPEN = f"past:{BUILD.hex()[:32]}:j:"
_DIFFERED = f"past:{BUILD.hex()[:32]}:d:"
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


_CENTRE_MODELS = tuple(cast(Member, model) for model in CentreModel)


def members_key(members: DayMembers, read_through: date | None = None) -> bytes:
    """A past that knows yesterday is kept beside the ordinary one of its day."""
    kept = members if read_through is None else (members, read_through)
    return sha256(repr(kept).encode()).digest()


def candidate_members_keys(prepared: PreparedCall, day: date) -> tuple[bytes, ...]:
    """Every `members_key` a kept past for `day` can match given `prepared.runs`.

    Ordinary members follow `prepared.runs`; centre participation also depends on historical IFS
    levels inside the kept past, so all centre subsets (with Met Office replacing GFS) stay open.
    """
    present = {run.member for run in prepared.runs if run.day == day}
    ordinary = tuple(member for member in Member if member in present)
    if not ordinary:
        return ()
    keys: list[bytes] = []
    for count in range(len(_CENTRE_MODELS) + 1):
        for centres in combinations(_CENTRE_MODELS, count):
            kept_ordinary = (
                tuple(member for member in ordinary if member is not Member.GFS)
                if MET_OFFICE in centres
                else ordinary
            )
            members = DayMembers(ordinary, (*kept_ordinary, *centres))
            keys.append(members_key(members, prepared.read_through))
    return tuple(keys)


def _key(row: KeptPast, tenant: int) -> bytes:
    identity = tenant, row.plant_id, row.target_date, row.last_read
    return sha256(
        repr(identity).encode() + row.members + row.build + row.inputs + row.selection
    ).digest()


def kept_weather_for(prepared: Prepared, day: date) -> KeptWeather:
    selection = cast(WeatherSelection, prepared.weather_selection)
    zone = prepared.plant.timezone
    full_key = selection.digest(zone)
    full_sha = cast(str, prepared.manifest["history_sha256"])
    digests: list[tuple[str, str]] = [(full_key, full_sha)]
    last = prepared.learnt_until(day)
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
    first: date,
    last: date,
    zone: str,
) -> tuple[bytes, bytes]:
    """Hourly effective panel DC and power cap on `[first, last]` as BaseRecord computes them,
    preserving intra-hour segment arithmetic while ignoring changes after `last`."""
    if first > last:
        return b"", b""
    tz = ZoneInfo(zone)
    days = tuple(first + timedelta(days=offset) for offset in range((last - first).days + 1))
    day_starts = np.array(
        [
            np.datetime64(
                datetime.combine(d, time.min, tz).astimezone(UTC).replace(tzinfo=None), "s"
            )
            for d in days
        ],
        dtype="datetime64[s]",
    )
    end_s = np.datetime64(
        datetime.combine(last + timedelta(days=1), time.min, tz)
        .astimezone(UTC)
        .replace(tzinfo=None),
        "s",
    )
    starts = np.arange(day_starts[0], end_s, np.timedelta64(1, "h"), dtype="datetime64[s]")
    day_index = np.searchsorted(day_starts[1:], starts, side="right")
    changes = tuple(fact.first_day for fact in facts)
    by_day = [facts[max(0, bisect_right(changes, d) - 1)] for d in days]
    base_dc = np.array([fact.dc_mw for fact in by_day], dtype=np.float64)[day_index]
    base_cap = np.array([fact.export_limit_mw for fact in by_day], dtype=np.float64)[day_index]
    eff_dc = dc_in_service(base_dc, starts, panel_dc)
    eff_ac = cap_in_service(base_cap, starts, inverter_ac)
    return sha256(eff_dc.tobytes()).digest(), sha256(eff_ac.tobytes()).digest()


def _selection(prepared: PreparedCall, day: date) -> bytes:
    # A replay can be pinned to a subset of the rows now visible. Compare the actual
    # effect on the learnt period: dated facts, layout, hourly effective AC/DC using the
    # calculation's own arithmetic, learnt readings, hours left out, weather and weather centres.
    selection = cast(WeatherSelection, prepared.weather_selection)
    plant, inverter_ac = prepared.plant_for(day)
    panel_dc = prepared.panel_dc_for(day)
    last = prepared.learnt_until(day)
    _, end = local_day_bounds(last, plant.timezone)
    weather = selection.digest(plant.timezone, up_to=last)
    meter = prepared.meter_digest_before(end)
    tz = ZoneInfo(plant.timezone)
    first = min(
        day,
        prepared.first_weather_day or day,
        prepared.meter[0].start.astimezone(tz).date() if prepared.meter else day,
    )
    eff_dc, eff_ac = _effective_power(
        plant.facts_by_date, inverter_ac, panel_dc, first, last, plant.timezone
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


def _difference_since(now: datetime) -> datetime:
    return local_day_bounds(now.astimezone(ZONE).date(), ZONE.key)[0]


def difference_alarm(now: datetime) -> Q:
    return Q(workspace_id=0) & (
        Q(scope=PAST_DIFFERENCE)
        | Q(scope__startswith=_DIFFERED, updated_at__gte=_difference_since(now))
        | Q(scope__startswith=_OPEN, updated_at__lte=now - timedelta(hours=1))
    )


def _approval_state(plant: int, *, lock: bool = False) -> str:
    if lock:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM accounts_servicecursor"
                " WHERE scope = %s AND workspace_id = 0 FOR SHARE",
                [_JUDGED],
            )
            if cursor.fetchone() is None:
                return "not_approved"
    pending, differed = f"{_OPEN}{plant}", f"{_DIFFERED}{plant}"
    scopes = set(
        ServiceCursor.objects.filter(
            Q(scope__in=(PAST_DIFFERENCE, pending))
            | Q(scope=_JUDGED, last_item_id__gt=0)
            | Q(scope=differed, updated_at__gte=_difference_since(timezone.now())),
            workspace_id=0,
        ).values_list("scope", flat=True)
    )
    if PAST_DIFFERENCE in scopes or differed in scopes:
        return PAST_DIFFERENCE
    if pending in scopes:
        return PAST_JUDGING
    return "ready" if _JUDGED in scopes else "not_approved"


def approved(plant: int) -> bool:
    return _approval_state(plant) == "ready"


def _record_difference(judgement: ServiceCursor, now: datetime) -> None:
    if ServiceCursor.objects.filter(pk=judgement.pk).delete()[0]:
        plant = judgement.last_item_id
        advance_discovery_cursor(f"{_DIFFERED}{plant}", plant, now)
        with storage():
            KeptPast.objects.filter(plant_id=plant, prepared_at__isnull=False).update(
                prepared_at=None, body=b""
            )


def begin_judge(plant: int) -> ServiceCursor:
    now = timezone.now()
    scope = f"{_OPEN}{plant}"
    with transaction.atomic():
        ServiceCursor.objects.get_or_create(
            scope=_JUDGED, workspace_id=0, defaults={"updated_at": now}
        )
        _lock_judged()
        if previous := ServiceCursor.objects.filter(scope=scope, workspace_id=0).first():
            _record_difference(previous, now)
        return ServiceCursor.objects.create(scope=scope, last_item_id=plant, updated_at=now)


def compare(
    judgement: ServiceCursor,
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
            judgement.last_item_id,
            full.day,
            difference,
        )
        with transaction.atomic():
            _lock_judged()
            _record_difference(judgement, timezone.now())
    else:
        approve(judgement)
    return difference


def _samples(now: datetime) -> dict[str, int]:
    start, _ = local_day_bounds(now.astimezone(ZONE).date(), ZONE.key)
    return dict(
        ServiceCursor.objects.filter(
            scope__in=_SAMPLES, workspace_id=0, updated_at__gte=start
        ).values_list("scope", "last_item_id")
    )


def judge_due(plant: int, now: datetime) -> bool:
    unfinished = list(
        ServiceCursor.objects.filter(
            Q(last_item_id=plant) | Q(updated_at__lte=now - LEASE),
            scope__startswith=_OPEN,
            workspace_id=0,
        )
    )
    if unfinished:
        with transaction.atomic():
            _lock_judged()
            for judgement in unfinished:
                _record_difference(judgement, now)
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


def approve(judgement: ServiceCursor) -> None:
    now = timezone.now()
    with transaction.atomic():
        _lock_judged()
        if not ServiceCursor.objects.filter(pk=judgement.pk).delete()[0]:
            return
        plant = judgement.last_item_id
        advance_discovery_cursor(_JUDGED, plant, now)
        advance_discovery_cursor("past_rotation", plant, now)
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
    def of_group(
        cls,
        site: WeatherSite,
        days: Sequence[tuple[date, PreparedCall]],
        known: datetime,
        cutoff: datetime,
    ) -> dict[date, Candidate]:
        if not days:
            return {}
        # A call that knows yesterday has one target day.
        read_through = days[0][1].read_through
        with storage():
            tenant = site.facts.plant.region.tenant_id
            selections = {day: _selection(prepared, day) for day, prepared in days}
            by_day = fingerprints(site, tuple(selections), known, cutoff, read_through=read_through)
        return {
            day: cls(
                PastInputs(site, day, known, cutoff, read_through), by_day[day], selection, tenant
            )
            for day, selection in selections.items()
        }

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
            members=members_key(past.members, self.source.read_through),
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

    def refresh_weather(self, row: KeptPast, past: DayPast, weather: KeptWeather) -> bool:
        body = past_codec.encode(StoredPast(past, weather), _key(row, self.tenant))
        with storage():
            # A judgement can invalidate the past while fresh weather evidence is prepared.
            return bool(
                self.rows()
                .filter(pk=row.pk, prepared_at=row.prepared_at, body=row.body)
                .update(body=body)
            )

    def applied(self, prepared: PreparedCall) -> tuple[Calculation, DayForecast] | None:
        allowed_keys = candidate_members_keys(prepared, self.source.day)
        with storage():
            choices = self.rows().filter(prepared_at__isnull=False)
            # The preparation begins with the weather models that a day normally has.
            rows = (
                list(
                    choices.filter(
                        build=BUILD,
                        inputs=self.fingerprint.past,
                        selection=self.selection,
                        members__in=allowed_keys,
                    ).order_by("prepared_at")
                )
                if allowed_keys
                else []
            )
            if not rows:
                self.reason = self._why_none(choices, has_target_runs=bool(allowed_keys))
        for row in rows:
            try:
                return self._apply(row, prepared)
            except NotLearntError as error:
                self.reason = str(error)
                return None
            except (WithheldError, past_codec.DamagedPastError) as error:
                self.reason = str(error)
        return None

    def _why_none(self, choices: QuerySet[KeptPast], *, has_target_runs: bool) -> str:
        rows = list(choices.order_by("-prepared_at").values_list("build", "inputs", "selection"))
        if not rows:
            return "missing"
        if any(
            build == BUILD and inputs == self.fingerprint.past and selection == self.selection
            for build, inputs, selection in rows
        ):
            return "different_weather_models" if has_target_runs else "no_target_weather"
        build, inputs, _ = rows[0]
        if build != BUILD:
            return "build"
        return "inputs" if inputs != self.fingerprint.past else "selection"

    def _apply(self, row: KeptPast, prepared: PreparedCall) -> tuple[Calculation, DayForecast]:
        stored = restore(row, self.tenant)
        past, kept_weather = stored.past, stored.weather
        day = self.source.day
        recorded = prepared.recorded
        if recorded is not None:
            calculation = recorded
            old = recorded.old_readings
        else:
            first = issue.SERVED[0]
            old = at_age(row.last_read, issue.last_readable(prepared, day))
            calculation = replace(first, old_readings=old, read_through=prepared.read_through)
        if (
            past.day != day
            or past.fit != calculation.fit_on(day)
            or past.record_days < MIN_METER_DAYS
        ):
            raise WithheldError("full_record_required")
        selection = cast(WeatherSelection, prepared.weather_selection)
        selection_digest = selection.digest(prepared.plant.timezone)
        history_sha = kept_weather.history_sha256(selection_digest, prepared.first_weather_day)
        if history_sha is None:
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

    def _row_current(self, used: KeptPast) -> bool:
        current = self.rows().filter(pk=used.pk, prepared_at=self.ready).first()
        if current is None:
            self.reason = "missing"
            return False
        if current.body != used.body or _key(current, self.tenant) != _key(used, self.tenant):
            self.reason = "replaced"
            return False
        return True

    def current(self) -> bool:
        return _verify_candidates((self,))


def _verify_candidates(candidates: Sequence[Candidate]) -> bool:
    used: list[tuple[Candidate, KeptPast]] = []
    groups: dict[tuple[int, datetime, datetime, date | None], list[Candidate]] = {}
    for candidate in candidates:
        if candidate.used is None:
            candidate.reason = "not_approved"
            return False
        used.append((candidate, candidate.used))
        source = candidate.source
        key = (id(source.site), source.known, source.cutoff, source.read_through)
        groups.setdefault(key, []).append(candidate)
    with storage():
        for group in groups.values():
            first = group[0].source
            fresh = fingerprints(
                first.site,
                tuple(candidate.source.day for candidate in group),
                first.known,
                first.cutoff,
                read_through=first.read_through,
            )
            for candidate in group:
                if candidate.fingerprint != fresh[candidate.source.day]:
                    candidate.reason = "inputs"
                    return False
        for candidate, row in used:
            if not candidate._row_current(row):
                return False
        # Check approval with FOR SHARE last so a fleet stop inserted during row checks
        # is never missed and no judgement difference can commit before publication.
        checked_plants: set[int] = set()
        for candidate, _ in used:
            if candidate.plant not in checked_plants:
                if _approval_state(candidate.plant, lock=True) != "ready":
                    candidate.reason = "not_approved"
                    return False
                checked_plants.add(candidate.plant)
    return True


class PastChangedError(Exception):
    pass


@dataclass
class Trial:
    candidates: dict[date, Candidate] = field(default_factory=dict)
    changed: bool = False
    _state: str | None = field(default=None, init=False, repr=False)

    def may_serve(self, plant: int) -> bool:
        """Whether a kept past may serve this call, caching non-ready states for `begin`."""
        if not enabled() or self.changed or issue.SERVED[0].version != OPEN_BLEND_V7:
            return False
        try:
            with storage():
                state = _approval_state(plant)
        except Exception:
            self._state = None
            return False
        if state == "ready":
            self._state = None
            return True
        self._state = state
        return False

    def _resolve_state(self, plant: int) -> str:
        if self.changed:
            return "changed"
        if self._state is not None:
            state, self._state = self._state, None
            return state
        with storage():
            return _approval_state(plant)

    def _apply_group(
        self,
        site: WeatherSite,
        prepared: PreparedCall,
        asked: tuple[date, ...],
        cutoff: datetime,
    ) -> tuple[DayCalculations, dict[date, Candidate]]:
        work = DayCalculations()
        asked = tuple(
            day for day in asked if shared_fit_applies(prepared.plant.layouts_by_date, day)
        )
        if not asked:
            return work, {}
        known = datetime.fromisoformat(cast(str, prepared.manifest["as_of"]))
        state = self._resolve_state(site.facts.plant_id)
        selected_by_day = {day: for_target(prepared, day) for day in asked}
        group = Candidate.of_group(site, tuple(selected_by_day.items()), known, cutoff)
        for day, selected in selected_by_day.items():
            candidate = group[day]
            if state != "ready":
                work.source[day] = state
            elif answer := candidate.applied(selected):
                work.applied[day] = answer
                work.source[day] = "kept"
            else:
                work.source[day] = candidate.reason
        return work, group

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
        try:
            work, group = self._apply_group(site, prepared, asked, cutoff)
            self.candidates = group
        except Exception as error:
            reason = _reason(error)
            full = (
                load_weather_history(prepared)
                if isinstance(prepared, PreparedEvidence)
                else prepared
            )
            return replace(
                full, days=DayCalculations(source=dict.fromkeys(asked, reason), keep=False)
            )
        if not isinstance(prepared, PreparedEvidence):
            return replace(prepared, days=work)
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
        return replace(load_weather_history(prepared), days=work)

    def finish(self, prepared: PreparedCall) -> None:
        work = prepared.days
        if not isinstance(prepared, Prepared) or not work or not self.candidates:
            return
        if prepared.read_through and prepared.filed is None:
            # A round takes a kept past that knows yesterday without judging yesterday again, and
            # an issue that follows its record never judged it.
            return
        for day, past in work.made.items():
            candidate = self.candidates.get(day)
            if candidate is None or past.fit != issue.SERVED[0].fit_on(day):
                continue
            with suppress(Exception):
                selected = for_target(prepared, day)
                last = last_reading(
                    selected.record_for(day),
                    day,
                    selected.unlearnt_hours,
                    lag=(day - selected.learnt_until(day)).days,
                )
                candidate.keep(past, last, kept_weather_for(selected, day))

    def verify(self) -> None:
        used = [candidate for candidate in self.candidates.values() if candidate.used is not None]
        if not used:
            self.candidates.clear()
            return
        ok = False
        with suppress(Exception):
            ok = _verify_candidates(used)
        self.candidates.clear()
        if not ok:
            self.changed = True
            raise PastChangedError
