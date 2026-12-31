"""Plants that have had all they need for a while and still have no forecast of tomorrow."""

from datetime import datetime, timedelta

from django.db.models import Exists, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Greatest, TruncDate

from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import latest_capacity, local_day
from pyracast.plants.layout import layout_filters, with_latest_capacity_id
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

# A past that is slow to arrive holds the first forecast for an hour, the longest pause of the
# rounds for another fifty minutes.
FIRST_FORECAST_WITHIN = timedelta(hours=2)
DAY = timedelta(days=1)
OURS_TO_END = {ForecastWaitCode.WAITING_FOR_WEATHER_DATA, ForecastWaitCode.GATHERING_HISTORY}


def _without_tomorrow(now: datetime) -> QuerySet[Plant]:
    """Of the plants that began long enough ago, those without a forecast since then of the day
    after they began or after the last morning. Once a morning has found a forecast in place,
    tomorrow has an alarm of its own, and so has a changed plant that lost its forecasts."""
    reference = missing_tomorrow_reference(now)
    issued = issued_as_the_plant_is_now(now)
    told = issued.filter(reference_at__gte=OuterRef("began"), target_date=OuterRef("tomorrow"))
    today = TruncDate(Greatest("began", Value(reference)), tzinfo=MARKET_ZONE)
    return (
        with_latest_capacity_id(Plant.objects.active(), now)
        .alias(began=beginning("region__", now))
        .alias(tomorrow=today + DAY)
        .filter(
            approved_at_current_revision("region__"),
            layout_filters().computable,
            Q(began__gt=reference) | ~Exists(issued.filter(reference_at__lte=reference)),
            ~Exists(told),
            began__lte=now - FIRST_FORECAST_WITHIN,
            region__timezone__in=QUALIFIED_ZONES,
        )
        .exclude(region__in=regions_with_stopped_forecasts(now))
    )


def _enough_for_the_method(plant: Plant, at: datetime) -> bool:
    """Of a plant with enough readings: whether enough of them count beside the weather and the
    outages known by then."""
    region, configuration = plant.region, plant.current_configuration
    facts = latest_site_facts(plant.pk, region, as_of=at)
    capacity = latest_capacity(plant.pk, as_of=at)
    if facts is None or capacity is None or configuration is None:
        return True
    facts.plant = plant
    site = WeatherSite(
        plant_facts(region, facts),
        facts,
        capacity,
        at,
        Mode.PAID,
        configuration.measurement_basis,
    )
    tomorrow = local_day(at, region.timezone) + DAY
    return history_refusal(site, (tomorrow,), HISTORY_THRESHOLDS, as_of=at) is None


def regions_without_their_first_forecast(now: datetime) -> tuple[int, ...]:
    """Judged by what the plants have, never by what was tried, so only a forecast or something
    that is missing again ends it. A plant that a person or its meter keeps waiting is not in it."""
    due = now - FIRST_FORECAST_WITHIN
    plants = list(with_readiness(_without_tomorrow(now), now))
    reasons = plants_forecast_reasons(plants, now=now)
    ours = [
        plant
        for plant in plants
        if (reasons[plant.pk] or plant.issued)
        and {reason.code for reason in reasons[plant.pk]} <= OURS_TO_END
    ]
    counted = reading_days([plant.pk for plant in ours], local_day(due, MARKET_ZONE.key), due)
    return tuple(
        plant.region_id
        for plant in ours
        if plant.pk in counted
        and counted[plant.pk].enough
        # Where no weather has come at all, only we can bring it.
        and (plant.facts_pk is None or _enough_for_the_method(plant, due))
    )
