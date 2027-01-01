from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import cached_property
from typing import Any, NamedTuple

from django.core.exceptions import ValidationError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import UNKNOWN_FORECAST
from pyracast.local_time import local_day_bounds
from pyracast.plants.comparison_figure import Figure, comparison_figure, of_hours
from pyracast.plants.day_overlays import (
    Overlays,
    hours_of_day,
    known_by_day,
    without_false_zeros,
)
from pyracast.plants.forecast_selection import (
    ForecastOption,
    ForecastSelection,
    IntervalKey,
    live_selection,
    manual_selection,
    past_selection,
)
from pyracast.plants.incident_forecasts import KnownOutages, load_counted_losses
from pyracast.plants.issued_forecasts import (
    IssueOptions,
    PastRounds,
    _forward_eligible_issues,
    _with_capacity,
    comparison_issues_by_id,
    issue_options,
    issues_by_id,
    versions_by_id,
)
from pyracast.plants.method_outlook import OutageReplay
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
from pyracast.plants.standing_forecast import GATES, MARKET_CHOICES, Gate, MarketChoice


@dataclass(frozen=True, slots=True)
class Chosen:
    issue: MethodIssue | None
    selection: ForecastSelection | None
    version: MethodIssueVersion | None = None
    known: KnownOutages = field(default_factory=KnownOutages)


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


@dataclass(frozen=True, slots=True)
class Source:
    """A forecast and the hours of the day that are judged by it, None for all of them."""

    option: ForecastOption
    hours: frozenset[datetime] | None = None
    intraday: bool = False

    @property
    def key(self) -> tuple[int, bool]:
        return self.option.forecast_id, self.intraday


@dataclass(frozen=True, slots=True)
class Judged:
    """What a past day is judged by."""

    sources: tuple[Source, ...] = ()
    # A forecast stood, and what is stored of it cannot be read.
    damaged: bool = False

    @property
    def only(self) -> ForecastOption | None:
        """The forecast of a day judged by a single one."""
        return self.sources[0].option if len(self.sources) == 1 else None

    def source_of(self, hour: datetime) -> Source | None:
        if hour.minute:
            hour = hour.astimezone(UTC).replace(minute=0)
        return next((row for row in self.sources if row.hours is None or hour in row.hours), None)


def judged_by(
    rounds: PastRounds | None,
    gate: Gate,
    hours: Collection[datetime],
) -> Judged:
    """Of every hour the last round that customers could open before its gate closed, with that
    round's newest update: outages count as they are known now, whenever they were recorded.
    Production has no say, and a damaged round is never replaced by another one."""
    if rounds is None:
        return Judged()
    hours_of: defaultdict[datetime, set[datetime]] = defaultdict(set)
    for hour in hours:
        hours_of[gate(hour)].add(hour)
    stood: dict[tuple[int, bool], tuple[Any, set[datetime]]] = {}
    for closes, closing in hours_of.items():
        if (row := rounds.standing(closes)) is not None:
            at = getattr(row, "intraday_at", None)
            look = at is not None and datetime.fromisoformat(at) < closes
            stood.setdefault((row.pk, look), (row, set()))[1].update(closing)
    sources = tuple(
        Source(
            replace(option, slot_at=datetime.fromisoformat(row.intraday_at)) if look else option,
            None if len(judges) == len(hours) else frozenset(judges),
            look,
        )
        for (_, look), (row, judges) in stood.items()
        if (option := rounds.option(row)) is not None
    )
    return Judged(sources, damaged=bool(stood) and not sources)


@dataclass(frozen=True, slots=True)
class PastDay:
    """A past day's forecasts, what it is judged by and what its hours are measured with."""

    judged: Judged
    # Our forecast of the plan's gate, where that is what the judged one is set beside.
    beside: Judged | None
    production: NativeProductionDay
    overlays: Overlays
    plan_day: bool
    linked: bool
    plan_hours: Mapping[IntervalKey, Decimal]
    known: KnownOutages = field(default_factory=KnownOutages)

    @property
    def marks(self) -> Overlays:
        return (*self.overlays, *(self.known.losses or ()), *self.known.orders)


def _hours(plant: Plant, day: date, production: NativeProductionDay | None) -> list[datetime]:
    """The day's hours in daylight, or all of them where the daylight is not known."""
    hours = [hour.astimezone(UTC) for hour in hours_of_day(day, plant.region.timezone)]
    windows = production.daylight_windows if production is not None else ()
    lit = [
        hour
        for hour in hours
        if any(hour < ends and hour + timedelta(hours=1) > starts for starts, ends in windows)
    ]
    return lit or hours


def _judged_and_beside(
    plant: Plant,
    rounds: PastRounds | None,
    choice: MarketChoice,
    day: date,
    production: NativeProductionDay | None,
    *,
    filed: bool,
) -> tuple[Judged, Judged | None]:
    if choice != "plan" and not filed:
        return Judged(), None
    hours = _hours(plant, day, production)
    if choice != "intraday":
        return judged_by(rounds, GATES[choice](day), hours), None
    told = rounds.intraday() if rounds is not None else None
    return (
        judged_by(told, GATES["intraday"](day), hours),
        judged_by(told, GATES["plan"](day), hours),
    )


def market_choices(
    days: Collection[date], found: IssueOptions, plans: PlanDays
) -> tuple[MarketChoice, ...]:
    """The market decisions whose forecasts can be told apart on these days, none where there is
    only one to show."""
    live = {
        day: rounds.intraday()
        for day in days
        if (rounds := found.rounds.get(day)) is not None
        and (rounds.has_look or any(row.issued_at < row.cutoff_at for row in rounds.live))
        and plans.filed(day)
    }
    if not live:
        return ()

    def standing(choice: MarketChoice, day: date) -> Any | None:
        start = local_day_bounds(day, plans.plant.region.timezone)[0]
        return live[day].standing(GATES[choice](day)(start))

    apart = any(standing("sale", day) is not standing("plan", day) for day in live)
    return tuple(choice for choice in MARKET_CHOICES if apart or choice != "sale")


def past_days(
    plant: Plant,
    days: Collection[date],
    found: IssueOptions,
    plans: PlanDays,
    *,
    production: Mapping[date, NativeProductionDay],
    choice: MarketChoice = "plan",
    snapshot: tuple[dict[date, Overlays], KnownOutages] | None = None,
) -> dict[date, PastDay]:
    if snapshot is None and found.has_incidents:
        snapshot = known_by_day(plant, days, plans.known_by, production)
    overlays, known = snapshot or ({}, KnownOutages())
    production = without_false_zeros(
        plant, production, found.false_zeros, overlays, known.losses or ()
    )
    plan_hours = plans.hours(days)

    past: dict[date, PastDay] = {}
    for day in days:
        current = known.during(*local_day_bounds(day, plant.region.timezone))
        if not current.losses and day not in found.loss_days:
            current = replace(current, losses=None)
        judged, beside = _judged_and_beside(
            plant,
            found.rounds.get(day),
            choice,
            day,
            production.get(day),
            filed=plans.filed(day),
        )
        past[day] = PastDay(
            judged=judged,
            beside=beside,
            production=production.get(day) or NativeProductionDay(day, (), None, False, ()),
            overlays=overlays.get(day, ()),
            known=current,
            plan_day=plans.filed(day),
            linked=plans.linked(day),
            plan_hours=plan_hours.get(day, {}),
        )
    return past


class PastFigures(NamedTuple):
    by_day: Mapping[date, Figure]
    beside: Mapping[date, Figure]
    issues: Mapping[int, MethodIssue]


def _intraday_issue(parent: MethodIssue) -> MethodIssue:
    look = parent.diagnostics["intraday"]
    row = copy(parent)
    row.slot_at = datetime.fromisoformat(look["at"])
    row.payloads = look["payloads"]
    row.steps = look["steps"]
    row.stages = look["stages"]
    row.__dict__.pop("whole_plant", None)
    row.__dict__.pop("equipment_slices", None)
    row.outage_scenarios = look["outage_scenarios"]
    row.diagnostics = look["diagnostics"]
    row.inputs = look["inputs"]
    return row


def past_figures(
    plant: Plant,
    past: Mapping[date, PastDay],
    versions: Mapping[int, MethodIssueVersion],
    *,
    context: str,
    minutes_of: Callable[[PastDay], int],
    now: datetime,
    replay: OutageReplay | None,
) -> PastFigures:
    """The energy of what each day is judged by and set beside; each forecast is replayed once."""
    picks = {
        source.key: (row, source.option)
        for row in past.values()
        for judged in (row.judged, row.beside or Judged())
        for source in judged.sources
    }
    issues = comparison_issues_by_id(
        plant.pk,
        {pk for pk, _ in picks},
        with_intraday=any(look for _, look in picks),
        with_overlay_fields=any(
            row.overlays or row.known.losses is not None for row, _ in picks.values()
        ),
    )

    def version_of(option: ForecastOption) -> MethodIssueVersion | None:
        return None if option.version_id is None else versions[option.version_id]

    if replay:
        load_counted_losses(
            plant.pk,
            (
                version_of(option) or issues[issue_id]
                for (issue_id, _), (row, option) in picks.items()
                if row.known.losses is not None
            ),
        )
    figures = {
        (issue_id, look): comparison_figure(
            _intraday_issue(issues[issue_id]) if look else issues[issue_id],
            context=context,
            resolution_minutes=minutes_of(row),
            version=version_of(option),
            plant=plant,
            now=now,
            overlays=row.overlays,
            losses=row.known.losses,
            replay=replay,
        )
        for (issue_id, look), (row, option) in picks.items()
    }

    def composed(judged: Judged) -> Figure:
        return of_hours([(figures[row.key], row.hours) for row in judged.sources])

    return PastFigures(
        {day: composed(row.judged) for day, row in past.items() if row.judged.sources},
        {
            day: composed(row.beside)
            for day, row in past.items()
            if row.beside and row.beside.sources
        },
        issues,
    )


def chosen_days(
    plant: Plant,
    first: date,
    last: date,
    *,
    now: datetime,
    forecast_id: int | None = None,
    preloaded_production: Mapping[date, NativeProductionDay] | None = None,
    replay: OutageReplay | None = None,
    include_retrospective: bool = False,
) -> dict[date, Chosen]:
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    today = plant_today(plant, now)
    found = issue_options(
        plant.pk,
        days,
        known_by=now,
        today=today,
        include_retrospective=include_retrospective,
    )
    selected: dict[date, tuple[ForecastSelection, ForecastOption | None]] = {}
    for day in days:
        options = found.by_day.get(day, ())
        picked: ForecastOption | None = None
        if forecast_id is not None:
            selection = _chosen_forecast(options, forecast_id)
            picked = next(option for option in options if option.forecast_id == forecast_id)
        elif day < today:
            picked = judged_by(
                found.rounds.get(day), GATES["plan"](day), _hours(plant, day, None)
            ).only
            if picked is None and not options:
                continue
            selection = past_selection(options, picked)
        elif options:
            selection, picked = live_selection(options, options[:1]), options[0]
        else:
            continue
        selected[day] = selection, picked

    snapshot = None
    if found.has_incidents and selected:
        if preloaded_production is None and first < today:
            read = native_production_days(plant, first, min(last, today - timedelta(days=1)), now)
            preloaded_production = {row.date: row for row in read.days}
        snapshot = known_by_day(plant, days, now, preloaded_production or {})

    picks = [picked for _, picked in selected.values() if picked is not None]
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
        )
        for day, (selection, picked) in selected.items()
    }
