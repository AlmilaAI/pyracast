"""What another first past day would bring, before it is recorded."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Min

from pyracast.hosted_weather.plan import (
    COPIED_RUNS_FROM,
    SINGLE_RUNS_FROM,
    TWO_DAYS_LEAD_FROM,
)
from pyracast.metering.collection_models import EpiasSourceKind, MeterSubscription
from pyracast.plants.capacity import history_start
from pyracast.plants.issued_forecasts import days_shown_live
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.past_start import (
    PRODUCTION_DAYS_NEEDED,
    first_day_with_weather,
    first_past_day,
    learning_start,
    recorded_first_day,
)
from pyracast.plants.production import plant_today
from pyracast.regions.models import RegionStatus
from pyracast.weather_centres.country import COUNTRY_SOURCES
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import CENTRE_SOURCES, HOSTED_SOURCES, Source

from .deleted_days import deleted_days
from .inputs import facts_that_begin_too_late
from .retrospective import latest_inputs

DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class StartEffect:
    """`days` lie between the two first days without a forecast: added by the earlier one, no longer
    calculated by the later one. `renewed` have one that is calculated again, because its plant
    then learns from an earlier month."""

    plants: int
    days: int
    renewed: int = 0


def start_effect(setting: date, now: datetime) -> StartEffect:
    recorded = recorded_first_day()
    low, high = sorted((first_past_day(recorded), first_past_day(setting)))
    learning_from = learning_start(min(recorded, setting))
    if low == high and learning_from == learning_start(recorded):
        return StartEffect(0, 0)
    learns_earlier = set(facts_that_begin_too_late(learning_from).values_list("pk", flat=True))
    counts = []
    for plant in (
        Plant.objects.active()
        .filter(region__status=RegionStatus.APPROVED, region__tenant__is_internal=False)
        .select_related("region", "current_configuration")
    ):
        record = plant.current_configuration
        inputs = latest_inputs(plant, now)
        if inputs is None or record is None:
            continue
        facts, capacity = inputs
        today = plant_today(plant, now)
        learnt, days, renewed = facts.history_from, 0, 0
        if facts.pk in learns_earlier:
            learnt = max(learning_from, record.production_start)
            renewed = _renewed_days(plant.pk, today, now) if setting < recorded else 0
        start = _with_production(record, history_start(learnt, capacity))
        if start is not None:
            first = max(low, start + PRODUCTION_DAYS_NEEDED * DAY)
            days = _empty_days(plant.pk, first, min(high, today))
        if days or renewed:
            counts.append((days, renewed))
    return StartEffect(
        len(counts), sum(days for days, _ in counts), sum(renewed for _, renewed in counts)
    )


def _with_production(record: PlantConfiguration, start: date) -> date | None:
    """From `start` on at a settled meter, whose months are asked for, else from the first reading
    that somebody uploaded."""
    if MeterSubscription.objects.filter(
        plant=record.plant_id, active=True, source_kind=EpiasSourceKind.SETTLEMENT_INJECTION
    ).exists():
        return start
    uploaded: datetime | None = ProductionObservation.objects.filter(
        plant=record.plant_id,
        code_run=record.code_run,
        measurement_basis=record.measurement_basis,
        is_current=True,
    ).aggregate(at=Min("starts_at"))["at"]
    if uploaded is None:
        return None
    return max(start, uploaded.astimezone(ZoneInfo(record.timezone)).date())


def _renewed_days(plant_id: int, today: date, now: datetime) -> int:
    calculated = set(
        MethodIssue.objects.filter(
            plant=plant_id, origin=MethodIssueOrigin.RETROSPECTIVE, target_date__lt=today
        ).values_list("target_date", flat=True)
    )
    return len(calculated - days_shown_live(plant_id, calculated, now))


def _empty_days(plant_id: int, first: date, stop: date) -> int:
    shown = set(
        MethodIssue.objects.filter(
            plant=plant_id,
            status=MethodIssueStatus.ISSUED,
            target_date__gte=first,
            target_date__lt=stop,
        ).values_list("target_date", flat=True)
    )
    deleted = {day for day in deleted_days([plant_id])[plant_id] if first <= day < stop}
    return max(0, (stop - first).days - len(shown | deleted))


def first_days_with_data() -> Mapping[Source, date | None]:
    """The first UTC day that each weather source has forecasts for, None before its first run."""
    held = dict(
        CentreRun.objects.filter(gap="")
        .order_by()
        .values_list("source")
        .annotate(first=Min("day"))
        .values_list("source", "first")
    )
    named = first_day_with_weather() >= SINGLE_RUNS_FROM.date()
    hosted = {
        source: SINGLE_RUNS_FROM.date()
        if named
        else COPIED_RUNS_FROM.date()
        if source in COUNTRY_SOURCES
        else TWO_DAYS_LEAD_FROM
        for source in HOSTED_SOURCES
    }
    return {source: held.get(source) for source in CENTRE_SOURCES} | hosted
