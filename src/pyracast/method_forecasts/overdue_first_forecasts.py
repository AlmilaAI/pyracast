"""Plants that have had all they need for a while and still have no forecast."""

from datetime import datetime, timedelta

from pyracast.forecast_method.levels import MIN_METER_DAYS
from pyracast.local_time import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import latest_capacity, local_day
from pyracast.plants.measurements import select_production_measurements
from pyracast.plants.models import Plant

from .inputs import WeatherSite, history_refusal, latest_site_facts
from .issue import HISTORY_THRESHOLDS
from .readiness import (
    ForecastWaitCode,
    not_forecast_yet_plants,
    plants_forecast_reasons,
    with_readiness,
)
from .runtime import plant_facts
from .scheduler import regions_with_stopped_forecasts

# A past that is slow to arrive holds the first forecast for an hour, the longest pause of the
# rounds for another fifty minutes.
FIRST_FORECAST_WITHIN = timedelta(hours=2)
YEAR = timedelta(days=365)
OURS_TO_END = {ForecastWaitCode.WAITING_FOR_WEATHER_DATA, ForecastWaitCode.GATHERING_HISTORY}


def _had_enough_readings(plant: Plant, at: datetime) -> bool:
    zone = plant.region.timezone
    today = local_day(at, zone)
    start, _ = local_day_bounds(today - YEAR, zone)
    end, _ = local_day_bounds(today, zone)
    read = select_production_measurements(plant, plant.current_configuration, start, end, at)
    days = {local_day(row.starts_at, zone) for row in read.selection.effective}
    return len(days) >= MIN_METER_DAYS


def _was_ready(plant: Plant, at: datetime) -> bool:
    """Whether the method would have found enough of the readings and weather known by then.
    Where no weather has come at all, the readings decide: nobody but us can bring it."""
    region, configuration = plant.region, plant.current_configuration
    facts = latest_site_facts(plant.pk, region, as_of=at)
    capacity = latest_capacity(plant.pk, as_of=at)
    if facts is None or capacity is None or configuration is None:
        return _had_enough_readings(plant, at)
    facts.plant = plant
    site = WeatherSite(
        plant_facts(region, facts),
        facts,
        capacity,
        at,
        Mode.PAID,
        configuration.measurement_basis,
    )
    tomorrow = local_day(at, region.timezone) + timedelta(days=1)
    return history_refusal(site, (tomorrow,), HISTORY_THRESHOLDS, as_of=at) is None


def regions_without_their_first_forecast(now: datetime) -> tuple[int, ...]:
    """Judged by what the plants have, never by what was tried, so only a forecast or something
    that is missing again ends it. A plant that a person or its meter keeps waiting is not in it,
    nor one that lost its forecasts to a change, once that has its own alarm."""
    due = now - FIRST_FORECAST_WITHIN
    plants = list(
        with_readiness(
            not_forecast_yet_plants(now)
            .filter(region__approved_at__lte=due)
            .exclude(region__in=regions_with_stopped_forecasts(now)),
            now,
        )
    )
    reasons = plants_forecast_reasons(plants, now=now)
    return tuple(
        plant.region_id
        for plant in plants
        if reasons[plant.pk]
        and {reason.code for reason in reasons[plant.pk]} <= OURS_TO_END
        and _was_ready(plant, due)
    )
