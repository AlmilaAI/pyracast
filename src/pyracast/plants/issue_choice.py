from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from typing import cast
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import UNKNOWN_FORECAST
from pyracast.forecasts.selection import (
    Day,
    ForecastOption,
    ForecastSelection,
    IntervalEnergies,
    IntervalKey,
    RequestedMode,
    automatic_selection,
    best_selection,
    day_of,
    live_selection,
    manual_selection,
    timed_selection,
    update_time,
)
from pyracast.irradiance import local_day_bounds
from pyracast.plants.compared_hours import actual_interval_decimal, common_interval_minutes
from pyracast.plants.incident_forecasts import has_incident_revisions, overlay_records
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issued_forecasts import (
    _forward_eligible_issues,
    _with_capacity,
    issue_options,
    issues_by_id,
    versions_by_id,
)
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant
from pyracast.plants.plan_source import (
    PLAN_GATE_DEADLINE,
    OfficialPlanHour,
    OfficialPlanRead,
    compatible_plan_hours_by_day,
    has_official_plan_link,
    is_plan_day,
    plan_submission_deadline,
)
from pyracast.plants.production import NativeProductionDay, native_production_days, plant_today
from pyracast.plants.regime import RegimeRow, plant_regime


@dataclass(frozen=True, slots=True)
class Chosen:
    issue: MethodIssue | None
    selection: ForecastSelection | None
    version: MethodIssueVersion | None = None


def forward_issues_with_version(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    slot_until: datetime | None = None,
) -> QuerySet[MethodIssue]:
    latest_version = (
        MethodIssueVersion.objects.filter(
            plant_id=plant_id,
            issue_id=OuterRef("pk"),
            committed_at__lte=known_by,
        )
        .order_by("-version_number")
        .values("pk")[:1]
    )
    return _forward_eligible_issues(
        plant_id, first, last, known_by=known_by, slot_until=slot_until
    ).annotate(latest_version_id=Subquery(latest_version))


def current_forward_days(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    slot_until: datetime | None = None,
) -> dict[date, Chosen]:
    issues = list(
        _with_capacity(
            forward_issues_with_version(
                plant_id, first, last, known_by=known_by, slot_until=slot_until
            )
        )
    )
    version_ids = [
        version_id
        for issue in issues
        if (version_id := getattr(issue, "latest_version_id", None)) is not None
    ]
    versions = versions_by_id(plant_id, version_ids) if version_ids else {}
    return {
        issue.target_date: Chosen(
            issue,
            None,
            versions.get(version_id)
            if (version_id := getattr(issue, "latest_version_id", None)) is not None
            else None,
        )
        for issue in issues
    }


def _chosen_forecast(options: tuple[ForecastOption, ...], forecast_id: int) -> ForecastSelection:
    selection = manual_selection(options, forecast_id)
    if selection is None:
        raise ValidationError({"forecast_id": [UNKNOWN_FORECAST]})
    return selection


def _overlaps_any(
    start: datetime, end: datetime, spans: Sequence[tuple[datetime, datetime | None]]
) -> bool:
    return any(s_start < end and (s_end is None or s_end > start) for s_start, s_end in spans)


def scored_day_actuals(
    production: NativeProductionDay,
    excluded_spans: Sequence[tuple[datetime, datetime | None]],
    *,
    zone_name: str,
    resolution_minutes: int,
    compatible_plan_intervals: Collection[IntervalKey] | None = None,
) -> dict[IntervalKey, Decimal]:
    """Exact Decimal actual MWh over daylight non-outage intervals at `resolution_minutes`.

    When `compatible_plan_intervals` overlaps at least one such interval (a paired plan day),
    intersects with those plan hours so selection and the error card score identical hours.
    """
    windows = tuple(
        (w_start.astimezone(UTC), w_end.astimezone(UTC))
        for w_start, w_end in production.daylight_windows
    )
    if not windows:
        return {}
    norm_spans = tuple(
        (s_start.astimezone(UTC), s_end.astimezone(UTC) if s_end is not None else None)
        for s_start, s_end in excluded_spans
    )
    norm_slots = tuple(
        replace(
            slot,
            starts_at=slot.starts_at.astimezone(UTC),
            ends_at=slot.ends_at.astimezone(UTC),
        )
        for slot in production.slots
    )
    day_start, day_end = local_day_bounds(production.date, zone_name)
    step = timedelta(minutes=resolution_minutes)
    actuals: dict[IntervalKey, Decimal] = {}
    cursor = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    while cursor < end_utc:
        next_step = cursor + step
        in_daylight = any(cursor < w_end and next_step > w_start for w_start, w_end in windows)
        if in_daylight and not _overlaps_any(cursor, next_step, norm_spans):
            actual, _ = actual_interval_decimal(norm_slots, cursor, next_step)
            if actual is not None:
                actuals[(cursor, next_step)] = actual
        cursor = next_step
    if compatible_plan_intervals is not None:
        paired = {key: value for key, value in actuals.items() if key in compatible_plan_intervals}
        if paired:
            return paired
    return actuals


def eligible_selection_pool(
    pool: tuple[ForecastOption, ...],
    *,
    day: Day,
    forecast_id: int | None,
    at: time | None,
    zone: tzinfo,
) -> tuple[ForecastOption, ...]:
    """Candidates that may compete for `day`, `forecast_id`, and `at`."""
    if day != "past" or forecast_id is not None:
        return pool
    if at is not None:
        return tuple(option for option in pool if update_time(option, zone) == at)
    return tuple(option for option in pool if option.day_ahead)


def day_selection_resolution(
    plant_interval_minutes: int,
    production: NativeProductionDay | None,
    pool: Sequence[ForecastOption],
    quarter_intervals: Mapping[tuple[int, int | None], IntervalEnergies],
    *,
    plan_day: bool,
) -> int:
    # Every plan day (licensed or linked) selects and compares at 60 minutes.
    if plan_day or plant_interval_minutes != 15 or production is None:
        return DEFAULT_FORECAST_INTERVAL_MINUTES
    if common_interval_minutes(15, production.slots) != 15:
        return DEFAULT_FORECAST_INTERVAL_MINUTES
    if any((opt.forecast_id, opt.version_id) in quarter_intervals for opt in pool):
        return 15
    return DEFAULT_FORECAST_INTERVAL_MINUTES


def options_at_resolution(
    pool: tuple[ForecastOption, ...],
    resolution_minutes: int,
    quarter_intervals: Mapping[tuple[int, int | None], IntervalEnergies],
) -> tuple[ForecastOption, ...]:
    if resolution_minutes != 15:
        return pool
    return tuple(
        replace(opt, intervals=quarter_intervals.get((opt.forecast_id, opt.version_id)))
        for opt in pool
    )


def choose(
    options: tuple[ForecastOption, ...],
    *,
    day: Day,
    mode: RequestedMode,
    forecast_id: int | None,
    scored_actuals: IntervalEnergies | None,
    at: time | None,
    zone: tzinfo,
) -> ForecastSelection:
    if forecast_id is not None:
        return _chosen_forecast(options, forecast_id)
    if at is not None:
        return timed_selection(options, at, zone)
    if day != "past":
        return live_selection(options, options[:1])
    if mode == "best":
        return best_selection(options, scored_actuals)
    return automatic_selection(options, scored_actuals)


def _regime_rows_for_plant(
    plant: Plant, preloaded: Sequence[RegimeRow] | None
) -> tuple[RegimeRow, ...]:
    if preloaded is not None:
        return tuple(preloaded)
    loaded = plant_regime(plant)
    return () if loaded is None else loaded[1]


def _select_past_and_live_days(
    plant: Plant,
    days: list[date],
    *,
    now: datetime,
    today: date,
    mode: RequestedMode,
    forecast_id: int | None,
    at: time | None,
    preloaded_production: Mapping[date, NativeProductionDay] | None,
    official_plan_read: OfficialPlanRead | None,
    official_plan_hours: Sequence[OfficialPlanHour] | None,
    regime_rows: Sequence[RegimeRow] | None,
    extra_pending_calls: Collection[tuple[datetime, datetime, str]]
    | Callable[[], Collection[tuple[datetime, datetime, str]]],
    has_incidents_out: list[bool] | None,
    retrospective_only: bool,
    retrospective_rows_out: dict[int, MethodIssue] | None = None,
) -> tuple[dict[date, ForecastSelection], dict[date, int | None]]:
    zone_name = plant.region.timezone
    zone = ZoneInfo(zone_name)
    plant_interval = plant_forecast_interval(plant, None)
    has_past_in_range = any(day < today for day in days)

    plan_days: set[date] = set()
    linked_days: set[date] = set()

    def plan_limits(candidate_past_days: Collection[date]) -> dict[date, datetime]:
        if zone_name != MARKET_ZONE.key:
            return {}
        spans = (
            tuple(official_plan_read.spans(plant, known_by=now))
            if official_plan_read is not None
            else ()
        )
        rows = _regime_rows_for_plant(plant, regime_rows)
        limits: dict[date, datetime] = {}
        for day in candidate_past_days:
            if has_official_plan_link(spans, day):
                linked_days.add(day)
            if is_plan_day(zone_name, rows, spans, day):
                plan_days.add(day)
                limits[day] = plan_submission_deadline(day)
        return limits

    has_incidents: list[bool] = []
    pre_deadline: dict[date, tuple[ForecastOption, ...]] = {}
    quarter_intervals: dict[tuple[int, int | None], IntervalEnergies] = {}
    available = issue_options(
        plant.pk,
        days,
        known_by=now,
        today=today,
        include_retrospective=retrospective_only,
        retrospective_only=retrospective_only,
        include_quarter_intervals=has_past_in_range and plant_interval == 15,
        plan_day_limits=plan_limits if has_past_in_range and forecast_id is None else None,
        pre_deadline_out=pre_deadline if has_past_in_range and forecast_id is None else None,
        quarter_intervals_out=quarter_intervals
        if has_past_in_range and plant_interval == 15
        else None,
        extra_pending_calls=extra_pending_calls,
        has_incidents_expr=has_incident_revisions(plant.pk, now),
        has_incidents_out=has_incidents,
        retrospective_rows_out=retrospective_rows_out,
    )
    if has_incidents_out is not None and has_incidents:
        has_incidents_out.append(has_incidents[0])

    def selection_pool(target: date) -> tuple[ForecastOption, ...]:
        all_opts = available.get(target, ())
        use_all = (
            target >= today
            or forecast_id is not None
            or target not in plan_days
            or (at is not None and at >= PLAN_GATE_DEADLINE)
        )
        base = all_opts if use_all else pre_deadline.get(target, ())
        return eligible_selection_pool(
            base, day=day_of(target, today), forecast_id=forecast_id, at=at, zone=zone
        )

    scoring_days = [
        day
        for day in days
        if day < today and forecast_id is None and at is None and bool(selection_pool(day))
    ]
    prod_by_day: Mapping[date, NativeProductionDay] = {}
    if scoring_days:
        if preloaded_production is not None:
            prod_by_day = preloaded_production
        else:
            prod = native_production_days(plant, min(scoring_days), max(scoring_days), now)
            prod_by_day = {row.date: row for row in prod.days}

    outage_spans_by_day: dict[date, tuple[tuple[datetime, datetime | None], ...]] = {}
    if scoring_days and has_incidents and has_incidents[0]:
        range_start, _ = local_day_bounds(min(scoring_days), zone_name)
        _, range_end = local_day_bounds(max(scoring_days), zone_name)
        overlays = overlay_records(plant.pk, range_start, range_end, now)
        if overlays:
            for target in scoring_days:
                d_start, d_end = local_day_bounds(target, zone_name)
                day_spans = tuple(
                    (row.starts_at, row.ends_at)
                    for row in overlays
                    if row.starts_at < d_end and (row.ends_at is None or row.ends_at > d_start)
                )
                if day_spans:
                    outage_spans_by_day[target] = day_spans

    plan_hours_by_day: dict[date, dict[IntervalKey, Decimal]] = {}
    linked_scoring = [day for day in scoring_days if day in linked_days]
    if linked_scoring:
        if official_plan_hours is not None:
            raw_plan_hours = official_plan_hours
        else:
            # linked_days is only populated when official_plan_read is present.
            link_start, _ = local_day_bounds(min(linked_scoring), MARKET_ZONE.key)
            _, link_end = local_day_bounds(max(linked_scoring), MARKET_ZONE.key)
            raw_plan_hours = cast(OfficialPlanRead, official_plan_read).hours(
                plant, link_start, link_end, known_by=now
            )
        if raw_plan_hours:
            config = plant.current_configuration
            plan_zone = config.timezone if config is not None else zone_name
            plan_hours_by_day = compatible_plan_hours_by_day(
                plant, raw_plan_hours, zone_name=plan_zone, configuration=config
            )

    selected: dict[date, ForecastSelection] = {}
    chosen_version_ids: dict[date, int | None] = {}
    for target in days:
        all_opts = available.get(target, ())
        pool = selection_pool(target)
        if not all_opts and not pool and forecast_id is None:
            continue
        day_kind = day_of(target, today)
        plan_day = target in plan_days
        if day_kind == "past" and forecast_id is None and at is None:
            prod_day = prod_by_day.get(target)
            resolution = day_selection_resolution(
                plant_interval,
                prod_day,
                pool,
                quarter_intervals,
                plan_day=plan_day,
            )
            scored_actuals = (
                scored_day_actuals(
                    prod_day,
                    outage_spans_by_day.get(target, ()),
                    zone_name=zone_name,
                    resolution_minutes=resolution,
                    compatible_plan_intervals=plan_hours_by_day.get(target)
                    if target in linked_days
                    else None,
                )
                if prod_day is not None
                else None
            )
            scoring_pool = options_at_resolution(pool, resolution, quarter_intervals)
            picked = choose(
                scoring_pool,
                day="past",
                mode=mode,
                forecast_id=None,
                scored_actuals=scored_actuals,
                at=None,
                zone=zone,
            )
            selection = ForecastSelection(picked.mode, picked.rule, picked.forecast_id, all_opts)
        else:
            picked = choose(
                pool,
                day=day_kind,
                mode=mode,
                forecast_id=forecast_id,
                scored_actuals=None,
                at=at,
                zone=zone,
            )
            selection = ForecastSelection(picked.mode, picked.rule, picked.forecast_id, all_opts)
        selected[target] = selection
        chosen_opt = next((opt for opt in pool if opt.forecast_id == selection.forecast_id), None)
        chosen_version_ids[target] = None if chosen_opt is None else chosen_opt.version_id

    return selected, chosen_version_ids


def chosen_days(
    plant: Plant,
    first: date,
    last: date,
    *,
    now: datetime,
    mode: RequestedMode = "auto",
    forecast_id: int | None = None,
    at: time | None = None,
    preloaded_production: Mapping[date, NativeProductionDay] | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    official_plan_hours: Sequence[OfficialPlanHour] | None = None,
    regime_rows: Sequence[RegimeRow] | None = None,
    extra_pending_calls: Collection[tuple[datetime, datetime, str]]
    | Callable[[], Collection[tuple[datetime, datetime, str]]] = (),
    has_incidents_out: list[bool] | None = None,
) -> dict[date, Chosen]:
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    if not days:
        return {}
    today = plant_today(plant, now)
    selected, chosen_version_ids = _select_past_and_live_days(
        plant,
        days,
        now=now,
        today=today,
        mode=mode,
        forecast_id=forecast_id,
        at=at,
        preloaded_production=preloaded_production,
        official_plan_read=official_plan_read,
        official_plan_hours=official_plan_hours,
        regime_rows=regime_rows,
        extra_pending_calls=extra_pending_calls,
        has_incidents_out=has_incidents_out,
        retrospective_only=False,
    )
    issues = issues_by_id(
        plant.pk,
        {
            selection.forecast_id
            for selection in selected.values()
            if selection.forecast_id is not None
        },
    )
    versions = versions_by_id(
        plant.pk,
        {vid for vid in chosen_version_ids.values() if vid is not None},
    )
    return dict.fromkeys(days, Chosen(None, None)) | {
        target: Chosen(
            issues[selection.forecast_id] if selection.forecast_id is not None else None,
            selection,
            versions.get(vid) if (vid := chosen_version_ids[target]) is not None else None,
        )
        for target, selection in selected.items()
    }


def chosen_retrospective_day(
    plant: Plant,
    target_date: date,
    *,
    now: datetime,
    preloaded_production: Mapping[date, NativeProductionDay] | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    official_plan_hours: Sequence[OfficialPlanHour] | None = None,
    regime_rows: Sequence[RegimeRow] | None = None,
) -> MethodIssue | None:
    today = plant_today(plant, now)
    if target_date >= today:
        return None
    retrospective_rows: dict[int, MethodIssue] = {}
    selected, _ = _select_past_and_live_days(
        plant,
        [target_date],
        now=now,
        today=today,
        mode="auto",
        forecast_id=None,
        at=None,
        preloaded_production=preloaded_production,
        official_plan_read=official_plan_read,
        official_plan_hours=official_plan_hours,
        regime_rows=regime_rows,
        extra_pending_calls=(),
        has_incidents_out=None,
        retrospective_only=True,
        retrospective_rows_out=retrospective_rows,
    )
    selection = selected.get(target_date)
    if selection is None or selection.forecast_id is None:
        return None
    return retrospective_rows.get(selection.forecast_id)
