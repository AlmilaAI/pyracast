from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import cached_property
from typing import cast

from django.core.exceptions import ValidationError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import UNKNOWN_FORECAST
from pyracast.local_time import local_day_bounds
from pyracast.plants.compared_hours import (
    actual_interval_decimal,
    common_interval_minutes,
    curtailed_hours,
)
from pyracast.plants.day_overlays import Overlays, overlays_by_day
from pyracast.plants.false_zeros import without_false_zeros
from pyracast.plants.forecast_selection import (
    ForecastOption,
    ForecastSelection,
    IntervalKey,
    RequestedMode,
    automatic_selection,
    best_selection,
    live_selection,
    manual_selection,
)
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issued_forecasts import (
    IssueOptions,
    _forward_eligible_issues,
    _with_capacity,
    issue_options,
    issues_by_id,
    versions_by_id,
)
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant
from pyracast.plants.plan_source import (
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
    """Exact Decimal actual MWh over daylight intervals at `resolution_minutes`, without outages
    and curtailed hours.

    When `compatible_plan_intervals` overlaps at least one such interval (a paired plan day),
    intersects with those plan hours so selection and the error card score identical hours.
    """
    windows = tuple(
        (w_start.astimezone(UTC), w_end.astimezone(UTC))
        for w_start, w_end in production.daylight_windows
    )
    if not windows:
        return {}
    norm_slots = tuple(
        replace(
            slot,
            starts_at=slot.starts_at.astimezone(UTC),
            ends_at=slot.ends_at.astimezone(UTC),
        )
        for slot in production.slots
    )
    day_start, day_end = local_day_bounds(production.date, zone_name)
    norm_spans = (
        *(
            (s_start.astimezone(UTC), s_end.astimezone(UTC) if s_end is not None else None)
            for s_start, s_end in excluded_spans
        ),
        *curtailed_hours(norm_slots, day_start),
    )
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


def day_selection_resolution(
    production: NativeProductionDay | None, pool: Sequence[ForecastOption], *, plan_day: bool
) -> int:
    """Quarters where the production and a forecast have them; a plan day compares by the hour."""
    by_quarter = (
        not plan_day
        and production is not None
        and common_interval_minutes(production.slots) == 15
        and any(option.quarter_intervals is not None for option in pool)
    )
    return 15 if by_quarter else DEFAULT_FORECAST_INTERVAL_MINUTES


@dataclass(frozen=True, slots=True)
class PastDayPick:
    selection: ForecastSelection
    resolution_minutes: int


def pick_past_day(
    pool: tuple[ForecastOption, ...],
    production: NativeProductionDay | None,
    *,
    mode: RequestedMode = "auto",
    zone_name: str,
    excluded_spans: Sequence[tuple[datetime, datetime | None]],
    plan_day: bool,
    compatible_plan_intervals: Collection[IntervalKey] | None,
) -> PastDayPick:
    """The forecast of `pool` closest to the day's production, and the resolution it was
    measured at."""
    resolution = day_selection_resolution(production, pool, plan_day=plan_day)
    scored_actuals = (
        scored_day_actuals(
            production,
            excluded_spans,
            zone_name=zone_name,
            resolution_minutes=resolution,
            compatible_plan_intervals=compatible_plan_intervals,
        )
        if production is not None
        else None
    )
    options = (
        tuple(replace(option, intervals=option.quarter_intervals) for option in pool)
        if resolution == 15
        else pool
    )
    select = best_selection if mode == "best" else automatic_selection
    return PastDayPick(select(options, scored_actuals), resolution)


@dataclass(frozen=True)
class PlanDays:
    """The days on which a production plan is filed for the plant, read when first asked for."""

    plant: Plant
    known_by: datetime
    official_plan_read: OfficialPlanRead | None

    @cached_property
    def _links(self) -> tuple[tuple[date, date | None], ...]:
        if self.official_plan_read is None or self.plant.region.timezone != MARKET_ZONE.key:
            return ()
        return tuple(self.official_plan_read.spans(self.plant, known_by=self.known_by))

    @cached_property
    def _regime(self) -> tuple[RegimeRow, ...]:
        if self.plant.region.timezone != MARKET_ZONE.key:
            return ()
        loaded = plant_regime(self.plant)
        return () if loaded is None else loaded[1]

    def linked(self, day: date) -> bool:
        return has_official_plan_link(self._links, day)

    def filed(self, day: date) -> bool:
        return is_plan_day(self.plant.region.timezone, self._regime, self._links, day)

    def deadline(self, day: date) -> datetime | None:
        return plan_submission_deadline(day) if self.filed(day) else None


def _select_past_and_live_days(
    plant: Plant,
    days: list[date],
    *,
    now: datetime,
    today: date,
    mode: RequestedMode,
    forecast_id: int | None,
    preloaded_production: Mapping[date, NativeProductionDay] | None,
    official_plan_read: OfficialPlanRead | None,
    extra_pending_calls: Collection[tuple[datetime, datetime, str]]
    | Callable[[], Collection[tuple[datetime, datetime, str]]],
    retrospective_only: bool,
) -> tuple[dict[date, ForecastSelection], dict[date, int | None], IssueOptions]:
    zone_name = plant.region.timezone
    plan_days = PlanDays(plant, now, official_plan_read)
    found = issue_options(
        plant.pk,
        days,
        known_by=now,
        today=today,
        include_retrospective=retrospective_only,
        retrospective_only=retrospective_only,
        include_quarter_intervals=plant_forecast_interval(plant) == 15,
        plan_deadline=plan_days.deadline if forecast_id is None else None,
        extra_pending_calls=extra_pending_calls,
    )

    def selection_pool(target: date) -> tuple[ForecastOption, ...]:
        if target >= today or forecast_id is not None:
            return found.by_day.get(target, ())
        return found.day_ahead(target)

    scoring_days = [
        day for day in days if day < today and forecast_id is None and bool(selection_pool(day))
    ]
    prod_by_day: Mapping[date, NativeProductionDay] = {}
    if scoring_days:
        if preloaded_production is not None:
            prod_by_day = preloaded_production
        else:
            prod = native_production_days(plant, min(scoring_days), max(scoring_days), now)
            prod_by_day = {row.date: row for row in prod.days}

    overlays: dict[date, Overlays] = {}
    if scoring_days and found.has_incidents:
        overlays = overlays_by_day(plant, scoring_days, now, prod_by_day)
    prod_by_day = without_false_zeros(plant, prod_by_day, found.false_zeros, overlays)

    plan_hours_by_day: dict[date, dict[IntervalKey, Decimal]] = {}
    linked_scoring = [day for day in scoring_days if plan_days.linked(day)]
    if linked_scoring:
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
        all_opts = found.by_day.get(target, ())
        pool = selection_pool(target)
        if not all_opts and not pool and forecast_id is None:
            continue
        if forecast_id is not None:
            picked = _chosen_forecast(pool, forecast_id)
        elif target >= today:
            picked = live_selection(pool, pool[:1])
        else:
            picked = pick_past_day(
                pool,
                prod_by_day.get(target),
                mode=mode,
                zone_name=zone_name,
                excluded_spans=tuple(
                    (row.starts_at, row.ends_at) for row in overlays.get(target, ())
                ),
                plan_day=plan_days.filed(target),
                compatible_plan_intervals=(
                    plan_hours_by_day.get(target) if plan_days.linked(target) else None
                ),
            ).selection
        selection = ForecastSelection(picked.mode, picked.rule, picked.forecast_id, all_opts)
        selected[target] = selection
        chosen_opt = next((opt for opt in pool if opt.forecast_id == selection.forecast_id), None)
        chosen_version_ids[target] = None if chosen_opt is None else chosen_opt.version_id

    return selected, chosen_version_ids, found


def chosen_days(
    plant: Plant,
    first: date,
    last: date,
    *,
    now: datetime,
    mode: RequestedMode = "auto",
    forecast_id: int | None = None,
    preloaded_production: Mapping[date, NativeProductionDay] | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    extra_pending_calls: Collection[tuple[datetime, datetime, str]]
    | Callable[[], Collection[tuple[datetime, datetime, str]]] = (),
    has_incidents_out: list[bool] | None = None,
) -> dict[date, Chosen]:
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    if not days:
        return {}
    today = plant_today(plant, now)
    selected, chosen_version_ids, found = _select_past_and_live_days(
        plant,
        days,
        now=now,
        today=today,
        mode=mode,
        forecast_id=forecast_id,
        preloaded_production=preloaded_production,
        official_plan_read=official_plan_read,
        extra_pending_calls=extra_pending_calls,
        retrospective_only=False,
    )
    if has_incidents_out is not None:
        has_incidents_out.append(found.has_incidents)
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
    official_plan_read: OfficialPlanRead | None = None,
) -> MethodIssue | None:
    today = plant_today(plant, now)
    if target_date >= today:
        return None
    selected, _, found = _select_past_and_live_days(
        plant,
        [target_date],
        now=now,
        today=today,
        mode="auto",
        forecast_id=None,
        preloaded_production=None,
        official_plan_read=official_plan_read,
        extra_pending_calls=(),
        retrospective_only=True,
    )
    selection = selected.get(target_date)
    if selection is None or selection.forecast_id is None:
        return None
    return found.estimates.get(selection.forecast_id)
