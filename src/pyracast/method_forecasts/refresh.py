"""Continuous forecast refresh rules generalised from the pre-bid round.

Each minute the scheduler compares every plant's newest shown forecast of a coming day with what
is stored and usable now (hosted runs, weather-centre runs, meter readings). Newer arrivals gather
for 90 s of quiet (at most 3 min from the first) into one MethodSlotJob whose slot_at is the
read/arrival time of the newest unused input, so the same input never opens a second job.
"""

from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

import numpy as np
from django.db.models import Exists, Max, OuterRef, Q, QuerySet
from django.db.models.functions import Greatest

from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member, Site
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on
from pyracast.hosted_weather.points import coordinate_decimal, rounded_point
from pyracast.hosted_weather.selection import admissible_runs, summaries, summary
from pyracast.local_time import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.plants.issued_forecasts import issue_at_current_basis, issue_at_current_location
from pyracast.plants.measurements import current_meter_publications
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    ProductionObservation,
)
from pyracast.plants.morning_work import SlotStatus, issuable_plant, morning_phase
from pyracast.plants.present_version import PRESENT_VERSION, of_the_morning
from pyracast.stored_data import DamagedStoredDataError, decoding
from pyracast.update_clock import (
    GATHER_MAX,
    GATHER_QUIET,
    bid_finish_end,
    bid_sale_quiet_start,
    in_bid_closing_quiet,
    in_morning_protection,
    morning_of,
    refresh_slot_at,
)
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import values_at_point
from pyracast.weather_centres.runs import Source, bid_run

from .assemble import CoverageIndex, horizons, morning_day_over, slot_day
from .centre_weather import sources_of
from .gate import target_candidates
from .models import MethodSlotJob

DAY = timedelta(days=1)
_MET_OFFICE_RING = 2
_POINT_SOURCES = frozenset({Source.CLOUD_LAYERS, Source.WEATHERNEXT})
_OPEN_STATUSES = (SlotStatus.PENDING, SlotStatus.RETRY, SlotStatus.RUNNING)
_TERMINAL_STATUSES = (
    SlotStatus.SUCCEEDED,
    SlotStatus.NO_NEW_RUN,
    SlotStatus.FAILED,
    SlotStatus.STALE,
)


@dataclass(frozen=True, slots=True)
class RefreshPlan:
    days: tuple[date, ...]
    shown: Mapping[date, MethodIssue]
    point_run_ids: Mapping[date, tuple[int, ...]]
    other_newer: frozenset[date]


@dataclass(frozen=True, slots=True)
class RefreshHealth:
    expected: int
    done: int
    failed: int
    refused: int
    refused_reasons: tuple[tuple[str, int], ...]
    median_minutes: float | None
    max_minutes: float | None


def refresh_paused(now: datetime) -> bool:
    return in_morning_protection(now, LEASE) or in_bid_closing_quiet(now, LEASE)


def morning_issues(morning: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.customer_visible().filter(
        of_the_morning(),
        reference_at=morning,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )


def kept_bid_run(tomorrow: date, morning: datetime, now: datetime) -> CentreRun | None:
    return (
        CentreRun.objects.filter(
            source=Source.WEATHERNEXT,
            starts_at=bid_run(tomorrow).starts_at,
            gap="",
            published_at__lte=now,
            read_at__lte=now,
        )
        .defer("content")
        .first()
    )


def _axis_covers(along: object, degrees: float, ring: int) -> bool:
    if not isinstance(along, Mapping):
        raise ValueError("corrupt_layout")
    first, step, count = along.get("first"), along.get("step"), along.get("count")
    if not (
        isinstance(first, (int, float))
        and isinstance(step, (int, float))
        and isinstance(count, int)
        and step != 0
    ):
        raise ValueError("corrupt_layout")
    index = round((degrees - first) / step)
    return ring <= index < count - ring


def centre_run_covers_site(run: CentreRun, site: Site, *, strict: bool = True) -> bool:
    layout = run.layout
    if not isinstance(layout, Mapping):
        if strict:
            raise ValueError("corrupt_layout")
        return True
    source = Source(run.source)
    if source in _POINT_SOURCES:
        points = layout.get("points")
        if not isinstance(points, list):
            if strict:
                raise ValueError("corrupt_layout")
            return True
        point = rounded_point(site.latitude, site.longitude)
        return [point.latitude, point.longitude] in points
    ring = _MET_OFFICE_RING if source == Source.MET_OFFICE else 0
    try:
        return _axis_covers(layout.get("latitudes"), site.latitude, ring) and _axis_covers(
            layout.get("longitudes"), site.longitude, ring
        )
    except ValueError:
        if strict:
            raise
        return True


def point_values_usable(run_id: int, point: Point) -> bool:
    run = CentreRun.objects.filter(pk=run_id).first()
    if run is None or run.gap:
        return False
    try:
        with decoding("centre_run", run.pk):
            values = values_at_point(run, point.latitude, point.longitude)
    except DamagedStoredDataError:
        return False
    return values is not None and bool(np.isfinite(values).all())


def component_regressed(
    candidate_inputs: Mapping[str, Any], previous_inputs: Mapping[str, Any]
) -> bool:
    for prev_map, curr_map, key in (
        (
            previous_inputs.get("target_runs") or {},
            candidate_inputs.get("target_runs") or {},
            "initialised_at",
        ),
        (
            (previous_inputs.get("centre_runs") or {}).get("target") or {},
            (candidate_inputs.get("centre_runs") or {}).get("target") or {},
            "starts_at",
        ),
    ):
        for name, prev in prev_map.items():
            curr = curr_map.get(name)
            if not curr or datetime.fromisoformat(curr[key]) < datetime.fromisoformat(prev[key]):
                return True
    return False


def _weather_advanced(
    candidate_inputs: Mapping[str, Any], previous_inputs: Mapping[str, Any]
) -> bool:
    for prev_map, curr_map, key in (
        (
            previous_inputs.get("target_runs") or {},
            candidate_inputs.get("target_runs") or {},
            "initialised_at",
        ),
        (
            (previous_inputs.get("centre_runs") or {}).get("target") or {},
            (candidate_inputs.get("centre_runs") or {}).get("target") or {},
            "starts_at",
        ),
    ):
        for name, curr in curr_map.items():
            prev = prev_map.get(name)
            if not prev or datetime.fromisoformat(curr[key]) > datetime.fromisoformat(prev[key]):
                return True
    return False


def _meter_days(row: MethodIssue) -> int | None:
    diagnostics = row.diagnostics if isinstance(row.diagnostics, Mapping) else {}
    method = diagnostics.get("method") if isinstance(diagnostics, Mapping) else None
    days = method.get("meter_days") if isinstance(method, Mapping) else None
    return days if isinstance(days, int) and not isinstance(days, bool) else None


def accepts_refresh_row(row: MethodIssue, previous: MethodIssue) -> tuple[bool, str]:
    if row.status != MethodIssueStatus.ISSUED:
        return False, row.status
    if component_regressed(row.inputs, previous.inputs):
        return False, "older_weather"
    if _weather_advanced(row.inputs, previous.inputs):
        return True, ""
    curr_sha = row.inputs.get("meter_sha256")
    prev_sha = previous.inputs.get("meter_sha256")
    if curr_sha and curr_sha != prev_sha:
        curr_days, prev_days = _meter_days(row), _meter_days(previous)
        if curr_days is not None and prev_days is not None:
            if curr_days > prev_days:
                return True, ""
            if curr_days == prev_days and row.inputs.get(
                "incident_revision_ids"
            ) == previous.inputs.get("incident_revision_ids"):
                return True, ""
    return False, "not_newer"


def _shown_meter_cutoff(issue: MethodIssue) -> datetime:
    raw = issue.inputs.get("meter_known_by") if isinstance(issue.inputs, Mapping) else None
    if isinstance(raw, str):
        return datetime.fromisoformat(raw)
    return issue.reference_at


def _coming_days(morning: datetime, zone: str) -> tuple[date, date, date]:
    today = slot_day(morning, zone)
    tomorrow, after = horizons(morning, zone)
    return today, tomorrow, after


def newest_shown_issues(
    plant_ids: Collection[int], days: Collection[date], now: datetime
) -> dict[tuple[int, date], MethodIssue]:
    if not plant_ids or not days:
        return {}
    rows = (
        MethodIssue.objects.customer_visible()
        .filter(
            issue_at_current_location(),
            issue_at_current_basis(),
            plant_id__in=plant_ids,
            target_date__in=days,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
            issued_at__lte=now,
        )
        .select_related("facts")
        .only(
            "id",
            "plant_id",
            "target_date",
            "reference_at",
            "slot_at",
            "issued_at",
            "inputs",
            "diagnostics",
            "facts__history_from",
        )
        .order_by("plant_id", "target_date", "-reference_at", "-slot_at", "-issued_at", "-pk")
        .distinct("plant_id", "target_date")
    )
    return {(row.plant_id, row.target_date): row for row in rows}


def _centre_runs_by_day(days: Collection[date], now: datetime) -> dict[date, list[CentreRun]]:
    sources = sources_of(PRESENT_VERSION)
    if not days or not sources:
        return {}
    by_day: dict[date, list[CentreRun]] = defaultdict(list)
    rows = (
        CentreRun.objects.filter(
            source__in=sources,
            day__in=days,
            gap="",
            published_at__lte=now,
            read_at__lte=now,
        )
        .defer("content")
        .order_by("source", "starts_at")
    )
    for row in rows:
        by_day[row.day].append(row)
    return by_day


def _hosted_coverage_by_point(
    points: Collection[Point], morning: datetime, days: Collection[date], now: datetime
) -> dict[tuple[float, float], CoverageIndex]:
    if not points or not days:
        return {}
    candidate_hours = {
        run_time
        for day in days
        for member in Member
        for run_time in target_candidates(member, morning, day).ordered
    }
    point_filter = Q()
    for point in points:
        point_filter |= Q(
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
        )
    rows = summaries(
        admissible_runs(Mode.PAID, now).filter(
            point_filter,
            kind="single_run",
            first_hour__in=candidate_hours,
        )
    )
    grouped: dict[tuple[float, float], list[Any]] = defaultdict(list)
    for row in rows:
        key = (float(row.latitude), float(row.longitude))
        grouped[key].append(summary(row))
    return {key: CoverageIndex(items) for key, items in grouped.items()}


def _meter_arrivals(
    plants: list[Plant],
    earliest_cutoff: datetime,
    latest_day_end: datetime,
    today: date,
    now: datetime,
) -> tuple[
    dict[int, list[tuple[str, datetime, datetime]]],
    dict[int, list[tuple[int, date, datetime]]],
]:
    plant_ids = [plant.pk for plant in plants]
    obs_by_plant: dict[int, list[tuple[str, datetime, datetime]]] = defaultdict(list)
    obs_rows = ProductionObservation.objects.filter(
        plant_id__in=plant_ids,
        is_current=True,
        is_reverted=False,
        created_at__gt=earliest_cutoff,
        created_at__lte=now,
        starts_at__lt=latest_day_end,
    ).values_list("plant_id", "measurement_basis", "starts_at", "created_at")
    for plant_id, basis, starts_at, created_at in obs_rows:
        obs_by_plant[plant_id].append((basis, starts_at, created_at))

    snap_by_plant: dict[int, list[tuple[int, date, datetime]]] = defaultdict(list)
    snap_rows = (
        current_meter_publications(now)
        .filter(configuration__plant_id__in=plant_ids, target_date__lt=today)
        .annotate(arrived_at=Greatest("available_at", "collected_at"))
        .filter(arrived_at__gt=earliest_cutoff)
        .values_list("configuration__plant_id", "pk", "target_date", "arrived_at")
    )
    for plant_id, snap_id, target_date, arrived_at in snap_rows:
        snap_by_plant[plant_id].append((snap_id, target_date, arrived_at))
    return obs_by_plant, snap_by_plant


def _day_arrivals(
    plant: Plant,
    day: date,
    today: date,
    morning: datetime,
    shown: MethodIssue,
    centres: list[CentreRun],
    coverage: CoverageIndex | None,
    observations: list[tuple[str, datetime, datetime]],
    snapshots: list[tuple[int, date, datetime]],
    *,
    strict: bool,
) -> tuple[list[datetime], list[int], bool]:
    """Return (arrival timestamps, newer point-stored CentreRun IDs, has non-point newer input)."""
    region = plant.region
    site = Site(region.latitude, region.longitude, 0.0)
    zone = region.timezone
    arrivals: list[datetime] = []
    point_runs: list[int] = []
    other_newer = False

    shown_centres = (shown.inputs.get("centre_runs") or {}).get("target") or {}
    newest_by_source: dict[Source, CentreRun] = {}
    for run in centres:
        if centre_run_covers_site(run, site, strict=strict):
            source = Source(run.source)
            prev = newest_by_source.get(source)
            if prev is None or run.starts_at > prev.starts_at:
                newest_by_source[source] = run
    for source, run in newest_by_source.items():
        prev_entry = shown_centres.get(source.name.lower())
        prev_starts = (
            datetime.fromisoformat(prev_entry["starts_at"])
            if isinstance(prev_entry, dict)
            else None
        )
        if prev_starts is None or run.starts_at > prev_starts:
            arrivals.append(run.read_at)
            if source in _POINT_SOURCES:
                point_runs.append(run.pk)
            else:
                other_newer = True

    if coverage is not None:
        shown_targets = shown.inputs.get("target_runs") or {}
        sun_up = daylight_starts(site, hours_on(day, zone))
        for member in Member:
            best = next(
                coverage.complete(member, target_candidates(member, morning, day).ordered, sun_up),
                None,
            )
            if best is None:
                continue
            prev_target = shown_targets.get(member.value)
            prev_init = (
                datetime.fromisoformat(prev_target["initialised_at"])
                if isinstance(prev_target, dict)
                else None
            )
            if prev_init is None or best.first_hour > prev_init:
                arrivals.append(best.available_at)
                other_newer = True

    max_meter_day = min(day - METER_LAG_DAYS * DAY, today - DAY)
    meter_cutoff = _shown_meter_cutoff(shown)
    history_from = shown.facts.history_from
    history_start_at = local_day_bounds(history_from, zone)[0]
    meter_end_at = local_day_bounds(max_meter_day + DAY, zone)[0]
    basis = plant.current_configuration.measurement_basis if plant.current_configuration else None
    for obs_basis, starts_at, created_at in observations:
        if (
            obs_basis == basis
            and history_start_at <= starts_at < meter_end_at
            and created_at > meter_cutoff
        ):
            arrivals.append(created_at)
            other_newer = True

    used_snapshots = set(shown.inputs.get("meter_snapshot_ids") or ())
    for snap_id, snap_day, arrived_at in snapshots:
        if (
            history_from <= snap_day <= max_meter_day
            and snap_id not in used_snapshots
            and arrived_at > meter_cutoff
        ):
            arrivals.append(arrived_at)
            other_newer = True

    return arrivals, point_runs, other_newer


def due_refreshes(
    morning: datetime, now: datetime, *, exclude_plant_ids: Collection[int] = ()
) -> list[tuple[int, datetime]]:
    """Return (plant_id, slot_at) for plants whose unused newer inputs have finished gathering."""
    open_refresh = MethodSlotJob.objects.filter(
        morning_phase(),
        plant_id=OuterRef("pk"),
        slot_at__gt=morning,
        slot_at__lt=morning + DAY,
        status__in=_OPEN_STATUSES,
    )
    had_morning = morning_issues(morning).filter(plant_id=OuterRef("pk"))
    plants = list(
        Plant.objects.filter(issuable_plant(), Exists(had_morning), ~Exists(open_refresh))
        .exclude(pk__in=exclude_plant_ids)
        .select_related("region", "current_configuration")
    )
    plants = [p for p in plants if not morning_day_over(morning, p.region.timezone, now)]
    if not plants:
        return []

    plant_ids = [p.pk for p in plants]
    morning_days: dict[int, set[date]] = defaultdict(set)
    for plant_id, day in (
        morning_issues(morning)
        .filter(plant_id__in=plant_ids)
        .values_list("plant_id", "target_date")
        .distinct()
    ):
        morning_days[plant_id].add(day)

    all_days: set[date] = set()
    plant_coming: dict[int, tuple[date, date, date]] = {}
    for plant in plants:
        coming = _coming_days(morning, plant.region.timezone)
        plant_coming[plant.pk] = coming
        all_days.update(d for d in coming if d in morning_days[plant.pk])
    if not all_days:
        return []

    shown_map = newest_shown_issues(plant_ids, all_days, now)
    if not shown_map:
        return []

    last_tried: dict[int, datetime] = dict(
        MethodSlotJob.objects.filter(
            morning_phase(),
            plant_id__in=plant_ids,
            slot_at__gt=morning,
            slot_at__lt=morning + DAY,
            status__in=_TERMINAL_STATUSES,
        )
        .values("plant_id")
        .annotate(last=Max("slot_at"))
        .values_list("plant_id", "last")
    )

    centres_by_day = _centre_runs_by_day(all_days, now)
    points = {rounded_point(p.region.latitude, p.region.longitude) for p in plants}
    hosted_by_point = _hosted_coverage_by_point(points, morning, all_days, now)

    earliest_cutoff = min(_shown_meter_cutoff(issue) for issue in shown_map.values())
    latest_today = max(coming[0] for coming in plant_coming.values())
    latest_day_end = max(
        local_day_bounds(plant_coming[p.pk][0], p.region.timezone)[0] for p in plants
    )
    obs_by_plant, snap_by_plant = _meter_arrivals(
        plants, earliest_cutoff, latest_day_end, latest_today, now
    )

    ready: list[tuple[int, datetime]] = []
    for plant in plants:
        today, tomorrow, after = plant_coming[plant.pk]
        point = rounded_point(plant.region.latitude, plant.region.longitude)
        coverage = hosted_by_point.get((point.latitude, point.longitude))
        arrivals: list[datetime] = []
        for day in (today, tomorrow, after):
            if day not in morning_days[plant.pk]:
                continue
            shown = shown_map.get((plant.pk, day))
            if shown is None:
                continue
            day_arr, _, _ = _day_arrivals(
                plant,
                day,
                today,
                morning,
                shown,
                centres_by_day.get(day, []),
                coverage,
                obs_by_plant.get(plant.pk, []),
                snap_by_plant.get(plant.pk, []),
                strict=False,
            )
            arrivals.extend(day_arr)
        prev_slot = last_tried.get(plant.pk)
        untried = [at for at in arrivals if prev_slot is None or at > prev_slot]
        if not untried:
            continue
        first_at, last_at = min(untried), max(untried)
        ready_at = min(last_at + GATHER_QUIET, first_at + GATHER_MAX)
        if now < ready_at:
            continue
        slot = refresh_slot_at(morning, last_at)
        if prev_slot is not None and slot <= prev_slot:
            slot = prev_slot + timedelta(seconds=1)
        ready.append((plant.pk, slot))
    return ready


def plan_plant_refresh(
    plant: Plant, morning: datetime, now: datetime, *, strict: bool = True
) -> RefreshPlan | str:
    """Derive which coming days of `plant` have unused newer inputs at `now`."""
    coming = _coming_days(morning, plant.region.timezone)
    today = coming[0]
    m_days = set(
        morning_issues(morning)
        .filter(plant_id=plant.pk, target_date__in=coming)
        .values_list("target_date", flat=True)
        .distinct()
    )
    if not m_days:
        return "no_morning_forecast"
    shown_map = newest_shown_issues([plant.pk], m_days, now)
    if not shown_map:
        return "no_morning_forecast"

    centres_by_day = _centre_runs_by_day(m_days, now)
    point = rounded_point(plant.region.latitude, plant.region.longitude)
    hosted_by_point = _hosted_coverage_by_point({point}, morning, m_days, now)
    coverage = hosted_by_point.get((point.latitude, point.longitude))
    earliest_cutoff = min(_shown_meter_cutoff(issue) for issue in shown_map.values())
    day_end = local_day_bounds(today, plant.region.timezone)[0]
    obs_by_plant, snap_by_plant = _meter_arrivals([plant], earliest_cutoff, day_end, today, now)

    days: list[date] = []
    shown_for_days: dict[date, MethodIssue] = {}
    point_runs_by_day: dict[date, tuple[int, ...]] = {}
    other_newer_days: set[date] = set()
    missing_point_candidate = False
    for day in coming:
        if day not in m_days:
            continue
        shown = shown_map.get((plant.pk, day))
        if shown is None:
            continue
        arrivals, point_runs, other_newer = _day_arrivals(
            plant,
            day,
            today,
            morning,
            shown,
            centres_by_day.get(day, []),
            coverage,
            obs_by_plant.get(plant.pk, []),
            snap_by_plant.get(plant.pk, []),
            strict=strict,
        )
        if arrivals:
            days.append(day)
            shown_for_days[day] = shown
            if point_runs:
                point_runs_by_day[day] = tuple(point_runs)
            if other_newer:
                other_newer_days.add(day)
        else:
            shown_centres = (shown.inputs.get("centre_runs") or {}).get("target") or {}
            for run in centres_by_day.get(day, []):
                if Source(run.source) in _POINT_SOURCES:
                    prev_entry = shown_centres.get(Source(run.source).name.lower())
                    prev_starts = (
                        datetime.fromisoformat(prev_entry["starts_at"])
                        if isinstance(prev_entry, dict)
                        else None
                    )
                    if (prev_starts is None or run.starts_at > prev_starts) and not (
                        centre_run_covers_site(
                            run,
                            Site(plant.region.latitude, plant.region.longitude, 0.0),
                            strict=strict,
                        )
                    ):
                        missing_point_candidate = True
    if not days:
        return "point_missing" if missing_point_candidate else "no_new_run"
    return RefreshPlan(tuple(days), shown_for_days, point_runs_by_day, frozenset(other_newer_days))


def bid_round_pending_plant_ids(morning: datetime, now: datetime) -> set[int]:
    """Plants whose open refresh job still needs WeatherNext 00 UTC before plan cutoff."""
    if now >= bid_finish_end(morning):
        return set()
    tomorrow = morning.date() + DAY
    kept = kept_bid_run(tomorrow, morning, now)
    if kept is None:
        return set()
    open_jobs = list(
        MethodSlotJob.objects.filter(
            morning_phase(),
            slot_at__gt=morning,
            slot_at__lt=morning + DAY,
            status__in=_OPEN_STATUSES,
        )
        .select_related("plant__region")
        .only("plant_id", "plant__region__latitude", "plant__region__longitude")
    )
    if not open_jobs:
        return set()
    candidates = {
        job.plant_id
        for job in open_jobs
        if centre_run_covers_site(
            kept, Site(job.plant.region.latitude, job.plant.region.longitude, 0.0), strict=False
        )
    }
    if not candidates:
        return set()
    shown = newest_shown_issues(candidates, (tomorrow,), now)
    target_iso = kept.starts_at.isoformat()
    pending: set[int] = set()
    for plant_id in candidates:
        issue = shown.get((plant_id, tomorrow))
        wn = (
            ((issue.inputs.get("centre_runs") or {}).get("target") or {}).get("weathernext")
            if issue is not None
            else None
        )
        if not isinstance(wn, dict) or wn.get("starts_at") != target_iso:
            pending.add(plant_id)
    return pending


def bid_round_settled(plant: Plant, target_date: date, morning: datetime, now: datetime) -> bool:
    """Whether tomorrow's pre-bid round is already done or given up before the sale gate."""
    if now >= bid_sale_quiet_start(morning):
        return True
    if target_date != slot_day(morning, plant.region.timezone) + DAY:
        return True
    if Source.WEATHERNEXT not in sources_of(PRESENT_VERSION):
        return True
    bid = bid_run(target_date)
    shown = newest_shown_issues([plant.pk], (target_date,), now).get((plant.pk, target_date))
    if shown is not None:
        wn = ((shown.inputs.get("centre_runs") or {}).get("target") or {}).get("weathernext")
        if isinstance(wn, dict) and datetime.fromisoformat(wn["starts_at"]) >= bid.starts_at:
            return True
    run = (
        CentreRun.objects.filter(source=Source.WEATHERNEXT, starts_at=bid.starts_at)
        .defer("content")
        .first()
    )
    if run is None:
        return False
    if run.gap:
        return True
    if run.published_at is None or run.published_at > now or run.read_at > now:
        return False
    if not centre_run_covers_site(
        run, Site(plant.region.latitude, plant.region.longitude, 0.0), strict=False
    ):
        return True
    slot = refresh_slot_at(morning, run.read_at)
    return MethodSlotJob.objects.filter(
        morning_phase(),
        plant_id=plant.pk,
        slot_at__gte=slot,
        slot_at__lt=morning + DAY,
        status__in=_TERMINAL_STATUSES,
    ).exists()


def day_refresh_state(plant: Plant, target_date: date, morning: datetime, now: datetime) -> str:
    """Whether a newer weather/meter refresh for `target_date` is calculating or failed."""
    if morning_day_over(morning, plant.region.timezone, now):
        return "none"
    today = slot_day(morning, plant.region.timezone)
    if target_date < today or target_date > today + 2 * DAY:
        return "none"
    jobs = list(
        MethodSlotJob.objects.filter(
            morning_phase(),
            plant_id=plant.pk,
            slot_at__gt=morning,
            slot_at__lt=morning + DAY,
        )
        .only("status", "slot_at", "finished_at")
        .order_by("-slot_at", "-pk")
    )
    if not jobs:
        return "none"
    has_open = any(job.status in _OPEN_STATUSES for job in jobs)
    latest = jobs[0]
    if not has_open and latest.status != SlotStatus.FAILED:
        return "none"
    plan = plan_plant_refresh(plant, morning, now, strict=False)
    if isinstance(plan, RefreshPlan) and target_date in plan.days:
        return "calculating" if has_open else "failed"
    return "none"


def refresh_health_summary(now: datetime) -> RefreshHealth:
    """Today's customer-plant refreshes: counts, refusal reasons and arrival-to-page minutes."""
    ref = morning_of(now)
    rows = list(
        MethodSlotJob.objects.filter(
            morning_phase(),
            slot_at__gt=ref,
            slot_at__lt=ref + DAY,
            plant__region__tenant__is_internal=False,
        ).values_list("status", "last_error", "slot_at", "finished_at")
    )
    done = 0
    failed = 0
    refused = 0
    reasons: Counter[str] = Counter()
    latencies: list[float] = []
    for status, error, slot_at, finished_at in rows:
        if status == SlotStatus.SUCCEEDED:
            done += 1
            if finished_at is not None:
                latencies.append(max(0.0, (finished_at - slot_at).total_seconds() / 60.0))
        elif status == SlotStatus.FAILED:
            failed += 1
        elif status == SlotStatus.NO_NEW_RUN:
            refused += 1
            reasons[error or "no_new_run"] += 1
    return RefreshHealth(
        expected=len(rows),
        done=done,
        failed=failed,
        refused=refused,
        refused_reasons=tuple(sorted(reasons.items(), key=lambda item: (-item[1], item[0]))),
        median_minutes=round(median(latencies), 1) if latencies else None,
        max_minutes=round(max(latencies), 1) if latencies else None,
    )
