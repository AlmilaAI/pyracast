"""Plants that have had all they need for a while and still have no forecast of tomorrow."""

from datetime import date, datetime, timedelta

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import capacity_rows, latest_capacity, local_day
from pyracast.plants.layout import (
    forecast_rows,
    layout_filters,
    method_serves_rows,
    with_latest_capacity_id,
)
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import MARKET_ZONE
from pyracast.regions.models import approved_at_current_revision
from pyracast.regions.review import beginning
from pyracast.update_clock import QUALIFIED_ZONES

from .inputs import WeatherSite, history_refusal, latest_site_facts
from .issue import HISTORY_THRESHOLDS
from .readiness import (
    ForecastWaitCode,
    issued_as_the_plant_is_now,
    plants_forecast_reasons,
    with_readiness,
)
from .reading_days import reading_days
from .runtime import plant_facts
from .scheduler import missing_tomorrow_reference, regions_with_stopped_forecasts

# Alarm two hours after approval, computable layout and enough usable readings for due's tomorrow,
# checked against current weather facts when present or with no weather at all.
FIRST_FORECAST_WITHIN = timedelta(hours=2)
DAY = timedelta(days=1)
OURS_TO_END = {ForecastWaitCode.WAITING_FOR_WEATHER_DATA, ForecastWaitCode.GATHERING_HISTORY}


def _without_tomorrow(now: datetime, due: datetime, tomorrow: date) -> QuerySet[Plant]:
    reference = missing_tomorrow_reference(now)
    issued = issued_as_the_plant_is_now(now)
    told = issued.filter(reference_at__gte=OuterRef("began"), target_date=tomorrow)
    return (
        with_latest_capacity_id(Plant.objects.active(), now)
        .alias(began=beginning("region__", now))
        .filter(
            approved_at_current_revision("region__"),
            layout_filters().computable,
            Q(began__gt=reference) | ~Exists(issued.filter(reference_at__lte=reference)),
            ~Exists(told),
            began__lte=due,
            region__timezone__in=QUALIFIED_ZONES,
        )
        .exclude(region__in=regions_with_stopped_forecasts(now))
    )


def _ready_at_due(plant: Plant, due: datetime, now: datetime, tomorrow: date) -> bool:
    region, configuration = plant.region, plant.current_configuration
    capacity = latest_capacity(plant.pk, as_of=due)
    if (
        capacity is None
        or configuration is None
        or not method_serves_rows(
            forecast_rows(capacity_rows(capacity), tomorrow - DAY), configuration.measurement_basis
        )
    ):
        return False
    facts = latest_site_facts(plant.pk, region, as_of=now)
    if facts is None:
        return True
    facts.plant = plant
    site = WeatherSite(
        plant_facts(region, facts), facts, capacity, due, Mode.PAID, configuration.measurement_basis
    )
    return history_refusal(site, (tomorrow,), HISTORY_THRESHOLDS, as_of=now) is None


def regions_without_their_first_forecast(now: datetime) -> tuple[int, ...]:
    due = now - FIRST_FORECAST_WITHIN
    today = local_day(due, MARKET_ZONE.key)
    tomorrow = today + DAY
    plants = list(with_readiness(_without_tomorrow(now, due, tomorrow), now))
    reasons = plants_forecast_reasons(plants, now=now)
    ours = [
        plant
        for plant in plants
        if (reasons[plant.pk] or plant.issued)
        and {reason.code for reason in reasons[plant.pk]} <= OURS_TO_END
    ]
    counted = reading_days([plant.pk for plant in ours], today, due)
    return tuple(
        plant.region_id
        for plant in ours
        if plant.pk in counted
        and counted[plant.pk].enough
        and _ready_at_due(plant, due, now, tomorrow)
    )
