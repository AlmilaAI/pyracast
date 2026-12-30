from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import cached_property

from django.core.exceptions import ValidationError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import UNKNOWN_FORECAST
from pyracast.local_time import local_day_bounds
from pyracast.plants.compared_hours import (
    actual_interval_decimal,
    common_interval_minutes,
    curtailed_hours,
    decimal_interval_values,
)
from pyracast.plants.comparison_figure import Figure, comparison_figure
from pyracast.plants.day_overlays import Overlays, known_by_day, without_false_zeros
from pyracast.plants.forecast_selection import (
    ForecastOption,
    ForecastSelection,
    IntervalEnergies,
    IntervalKey,
    RequestedMode,
    automatic_selection,
    best_selection,
    live_selection,
    manual_selection,
)
from pyracast.plants.incident_forecasts import KnownOutages, load_counted_losses
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issued_forecasts import (
    IssueOptions,
    _forward_eligible_issues,
    _with_capacity,
    comparison_issues_by_id,
    issue_options,
    issues_by_id,
    morning_cutoff,
    versions_by_id,
)
from pyracast.plants.method_outlook import MorningForecast, OutageReplay
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant
from pyracast.plants.plan_comparison import load_official_plan_hours
from pyracast.plants.plan_source import (
    OfficialPlanRead,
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
    known: KnownOutages = field(default_factory=KnownOutages)
    morning: MorningForecast | None = None


def forward_issues_with_version(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    reference_until: datetime | None = None,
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
        plant_id, first, last, known_by=known_by, reference_until=reference_until
    ).annotate(latest_version_id=Subquery(latest_version))


def current_forward_days(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    reference_until: datetime | None = None,
) -> dict[date, Chosen]:
    issues = list(
        _with_capacity(
            forward_issues_with_version(
                plant_id, first, last, known_by=known_by, reference_until=reference_until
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
    """Exact Decimal actual MWh over daylight intervals without excluded spans
    and curtailed readings.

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

    @property
    def spans(self) -> tuple[tuple[date, date | None], ...]:
        return self._links

    def linked(self, day: date) -> bool:
        return has_official_plan_link(self._links, day)

    def filed(self, day: date) -> bool:
        return is_plan_day(self.plant.region.timezone, self._regime, self._links, day)

    def deadline(self, day: date) -> datetime | None:
        return plan_submission_deadline(day) if self.filed(day) else None

    def hours(self, days: Collection[date]) -> dict[date, Mapping[IntervalKey, Decimal]]:
        """The official plan of each linked day that can be compared with the plant's meter."""
        linked = [day for day in days if self.linked(day)]
        if not linked:
            return {}
        configuration = self.plant.current_configuration
        filed = load_official_plan_hours(
            self.plant,
            min(linked),
            max(linked),
            self.known_by,
            official_read=self.official_plan_read,
            zone_name=(configuration or self.plant.region).timezone,
            configuration=configuration,
        )
        return {day: filed[day] for day in linked if day in filed}


def day_selection_resolution(
    production: NativeProductionDay, pool: Sequence[ForecastOption], *, plan_day: bool
) -> int:
    """Quarters where the production and a forecast have them; a plan day compares by the hour."""
    by_quarter = (
        not plan_day
        and common_interval_minutes(production.slots) == 15
        and any(option.quarter_intervals is not None for option in pool)
    )
    return 15 if by_quarter else DEFAULT_FORECAST_INTERVAL_MINUTES


def pick_past_day(
    pool: tuple[ForecastOption, ...],
    scored_actuals: IntervalEnergies,
    *,
    mode: RequestedMode,
    resolution_minutes: int,
) -> ForecastSelection:
    """The forecast of `pool` closest to the day's production."""
    if resolution_minutes == 15:
        pool = tuple(replace(option, intervals=option.quarter_intervals) for option in pool)
    select = best_selection if mode == "best" else automatic_selection
    return select(pool, scored_actuals)


@dataclass(frozen=True, slots=True)
class PastDay:
    """A past day's forecasts, the one it is judged by and what that choice rests on."""

    options: tuple[ForecastOption, ...]
    pool: tuple[ForecastOption, ...]
    selection: ForecastSelection
    resolution_minutes: int
    production: NativeProductionDay
    overlays: Overlays
    plan_day: bool
    linked: bool
    plan_hours: Mapping[IntervalKey, Decimal]
    known: KnownOutages = field(default_factory=KnownOutages)
    figures: Mapping[int, Figure] = field(default_factory=dict)
    sources: Mapping[int, MethodIssue] = field(default_factory=dict)
    updating: tuple[IntervalKey, ...] = ()

    @property
    def marks(self) -> Overlays:
        return (*self.overlays, *(self.known.losses or ()), *self.known.orders)

    @property
    def picked(self) -> ForecastOption | None:
        return _option(self.pool, self.selection.forecast_id)


def _option(pool: Sequence[ForecastOption], forecast_id: int | None) -> ForecastOption | None:
    return next((option for option in pool if option.forecast_id == forecast_id), None)


def _adjusted_candidates(
    options: tuple[ForecastOption, ...], figures: Mapping[int, Figure], minutes: int
) -> tuple[tuple[ForecastOption, ...], set[IntervalKey]]:
    adjusted = []
    updating: set[IntervalKey] = set()
    for option in options:
        figure = figures[option.forecast_id]
        values = decimal_interval_values(figure.intervals, resolution_minutes=minutes)
        if figure.updating:
            original = option.intervals if minutes == 60 else option.quarter_intervals
            updating.update(set(original or ()) - set(values or ()))
        adjusted.append(
            replace(option, intervals=values)
            if minutes == 60
            else replace(option, quarter_intervals=values)
        )
    return tuple(adjusted), updating


def _whole_hour_stops(
    options: tuple[ForecastOption, ...], stops: Overlays, minutes: int
) -> tuple[ForecastOption, ...]:
    # A stop aligned to hours covers entire intervals at either resolution. Only a
    # split hour needs the power steps of every candidate before choosing one.
    adjusted = []
    for option in options:
        values = option.intervals if minutes == 60 else option.quarter_intervals
        if values:
            values = {
                key: Decimal(0)
                if any(stop.stops_plant and stop.overlaps(*key) for stop in stops)
                else value
                for key, value in values.items()
            }
            option = (
                replace(option, intervals=values)
                if minutes == 60
                else replace(option, quarter_intervals=values)
            )
        adjusted.append(option)
    return tuple(adjusted)


def past_days(
    plant: Plant,
    days: Collection[date],
    found: IssueOptions,
    plans: PlanDays,
    *,
    production: Mapping[date, NativeProductionDay] | None = None,
    mode: RequestedMode = "auto",
    with_plan_hours: bool = True,
    replay: OutageReplay | None = None,
    snapshot: tuple[dict[date, Overlays], KnownOutages] | None = None,
) -> dict[date, PastDay]:
    """Which of the morning's forecasts each day is judged by: the one rule for every page that
    names it."""
    if not days:
        return {}
    now = plans.known_by
    if production is None:
        read = native_production_days(plant, min(days), max(days), now)
        production = {row.date: row for row in read.days}
    if snapshot is None and found.has_incidents:
        snapshot = known_by_day(plant, days, now, production)
    overlays, known = snapshot or ({}, KnownOutages())
    bounds_by_day = {day: local_day_bounds(day, plant.region.timezone) for day in days}
    records = {day: known.during(*bounds) for day, bounds in bounds_by_day.items()}
    candidates = [
        option
        for day in days
        for option in found.day_ahead(day)
        if option.of_the_morning
        and (
            any(
                (edge - bounds_by_day[day][0]) % timedelta(hours=1)
                for stop in overlays.get(day, ())
                if stop.stops_plant
                for edge in (stop.starts_at, stop.ends_at)
                if edge is not None
            )
            or records[day].losses
            or (known.losses is not None and day in found.loss_days)
        )
    ]
    issues = comparison_issues_by_id(
        plant.pk, {o.forecast_id for o in candidates}, with_overlay_fields=True
    )
    versions = found.versions or versions_by_id(
        plant.pk, {o.version_id for o in candidates if o.version_id is not None}
    )
    if replay and candidates:
        load_counted_losses(
            plant.pk,
            (
                versions[o.version_id] if o.version_id is not None else issues[o.forecast_id]
                for o in candidates
            ),
        )
    production = without_false_zeros(plant, production, found.false_zeros, overlays)
    plan_hours = plans.hours(days) if with_plan_hours else {}

    judged: dict[date, PastDay] = {}
    for day in days:
        options = found.by_day.get(day, ())
        pool = found.day_ahead(day)
        mornings = tuple(option for option in pool if option.of_the_morning)
        measured = production.get(day) or NativeProductionDay(day, (), None, False, ())
        stops = overlays.get(day, ())
        current = records[day]
        if not current.losses and day not in found.loss_days:
            current = replace(current, losses=None)
        planned = plan_hours.get(day, {})
        plan_day = plans.filed(day)
        resolution = day_selection_resolution(measured, mornings, plan_day=plan_day)
        figures = {
            option.forecast_id: comparison_figure(
                issues[option.forecast_id],
                context="selection",
                resolution_minutes=resolution,
                version=versions.get(option.version_id) if option.version_id is not None else None,
                plant=plant,
                now=now,
                overlays=stops,
                losses=current.losses,
                replay=replay,
            )
            for option in mornings
            if option.forecast_id in issues
        }
        pending: set[IntervalKey] = set()
        if figures:
            mornings, pending = _adjusted_candidates(mornings, figures, resolution)
        elif stops:
            mornings = _whole_hour_stops(mornings, stops, resolution)
        actuals = scored_day_actuals(
            measured,
            (),
            zone_name=plant.region.timezone,
            resolution_minutes=resolution,
            compatible_plan_intervals=planned,
        )
        pick = pick_past_day(mornings, actuals, mode=mode, resolution_minutes=resolution)
        excluded: tuple[IntervalKey, ...] = ()
        if pick.forecast_id is None and pending:
            # Prefer full coverage. Only a pending update can relax the common scoring keys.
            excluded = tuple(pending.intersection(actuals))
            common = {key: value for key, value in actuals.items() if key not in pending}
            pick = pick_past_day(mornings, common, mode=mode, resolution_minutes=resolution)
        judged[day] = PastDay(
            options=options,
            pool=pool,
            selection=replace(pick, options=options),
            resolution_minutes=resolution,
            production=measured,
            overlays=stops,
            known=current,
            figures=figures,
            sources={key: issues[key] for key in figures},
            updating=excluded,
            plan_day=plan_day,
            linked=plans.linked(day),
            plan_hours=planned,
        )
    return judged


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
    replay: OutageReplay | None = None,
    include_retrospective: bool = False,
    include_morning: bool = False,
) -> dict[date, Chosen]:
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    today = plant_today(plant, now)
    plans = PlanDays(plant, now, official_plan_read)
    found = issue_options(
        plant.pk,
        days,
        known_by=now,
        today=today,
        include_retrospective=include_retrospective,
        include_morning=include_morning,
        include_quarter_intervals=plant_forecast_interval(plant) == 15,
        plan_deadline=plans.deadline if forecast_id is None else None,
        extra_pending_calls=extra_pending_calls,
    )
    snapshot = None
    if found.has_incidents and found.by_day:
        if preloaded_production is None and first < today:
            read = native_production_days(plant, first, min(last, today - timedelta(days=1)), now)
            preloaded_production = {row.date: row for row in read.days}
        snapshot = known_by_day(plant, days, now, preloaded_production or {})
    past = past_days(
        plant,
        [day for day in days if forecast_id is None and day < today and found.day_ahead(day)],
        found,
        plans,
        production=preloaded_production,
        snapshot=snapshot,
        replay=replay,
        mode=mode,
    )

    selected: dict[date, tuple[ForecastSelection, ForecastOption | None]] = {}
    for day in days:
        options = found.by_day.get(day, ())
        if day in past:
            selected[day] = past[day].selection, past[day].picked
            continue
        if forecast_id is not None:
            selection = _chosen_forecast(options, forecast_id)
        elif not options:
            continue
        elif day >= today:
            selection = live_selection(options, options[:1])
        else:
            selection = ForecastSelection(mode, "latest", None, options)
        selected[day] = selection, _option(options, selection.forecast_id)

    picks = [picked for _, picked in selected.values() if picked is not None]
    picks.extend(found.morning.values())
    issues = issues_by_id(plant.pk, {picked.forecast_id for picked in picks})
    versions = versions_by_id(
        plant.pk, {picked.version_id for picked in picks if picked.version_id is not None}
    )
    if replay and snapshot:
        load_counted_losses(
            plant.pk,
            (
                versions[o.version_id] if o.version_id is not None else issues[o.forecast_id]
                for o in picks
            ),
        )
    mornings = {
        day: MorningForecast(
            issues[early.forecast_id],
            versions[early.version_id] if early.version_id is not None else None,
            morning_cutoff(day, now),
            found.has_incidents,
        )
        for day, early in found.morning.items()
    }
    return dict.fromkeys(days, Chosen(None, None)) | {
        day: Chosen(None, selection)
        if picked is None
        else Chosen(
            issues[picked.forecast_id],
            selection,
            None if picked.version_id is None else versions.get(picked.version_id),
            snapshot[1].during(
                min(now, local_day_bounds(day, plant.region.timezone)[0]),
                local_day_bounds(day, plant.region.timezone)[1],
            )
            if snapshot
            else KnownOutages(),
            mornings.get(day),
        )
        for day, (selection, picked) in selected.items()
    }
