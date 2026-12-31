"""What another first past day would bring, before it is recorded."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Min

from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM
from pyracast.metering.collection_models import EpiasSourceKind, MeterSubscription
from pyracast.plants.capacity import history_start
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.past_start import PRODUCTION_DAYS_NEEDED, first_past_day, learning_start
from pyracast.plants.production import plant_today
from pyracast.regions.models import RegionStatus
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import CENTRE_SOURCES, HOSTED_SOURCES, Source

from .deleted_days import deleted_days
from .operator import facts_that_begin_too_late
from .retrospective import latest_inputs

DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class StartEffect:
    """The days without a forecast between two first days: added by the earlier one, and no longer
    calculated by the later one."""

    plants: int
    days: int


def start_effect(setting: date, now: datetime) -> StartEffect:
    recorded, proposed = first_past_day(), first_past_day(setting)
    low, high = min(recorded, proposed), max(recorded, proposed)
    if low == high:
        return StartEffect(0, 0)
    learning_from = learning_start(low)
    begins_earlier = set(facts_that_begin_too_late(learning_from).values_list("pk", flat=True))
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
        learnt = facts.history_from
        if facts.pk in begins_earlier:
            learnt = max(learning_from, record.production_start)
        start = _with_production(record, history_start(learnt, capacity))
        if start is None:
            continue
        first = max(low, start + PRODUCTION_DAYS_NEEDED * DAY)
        if days := _empty_days(plant.pk, first, min(high, plant_today(plant, now))):
            counts.append(days)
    return StartEffect(len(counts), sum(counts))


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
    return {
        source: SINGLE_RUNS_FROM.date() if source in HOSTED_SOURCES else held.get(source)
        for source in (*CENTRE_SOURCES, *HOSTED_SOURCES)
    }
