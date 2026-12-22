from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, current_capacity, in_force
from pyracast.plants.forecasting import physical_power_ceiling_mw
from pyracast.plants.measurements import (
    Measurement,
    ProductionMeasurements,
    select_production_measurements,
)
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.production import slot_value
from pyracast.plants.standing import within_standing_power
from pyracast.solar import daylight_window

PRODUCING_SHARE_OF_AC_CAPACITY = 0.02
_HOUR = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class MeasuredHour:
    starts_at: datetime
    energy_mwh: float
    producing: bool
    within_standing_power: bool

    def stands_still_with(self, following: MeasuredHour) -> bool:
        return (
            self.within_standing_power
            and following.within_standing_power
            and self.energy_mwh == following.energy_mwh
        )


@dataclass(frozen=True, slots=True)
class StopReading:
    resumed_at: datetime | None = None
    standing_at: datetime | None = None


def read_stop(hours: Iterable[MeasuredHour], stated_at: datetime) -> StopReading:
    """What consecutive measured daylight hours say about a stop recorded as open.

    Production in hours before `stated_at` ends the stop only once the readings showed it
    standing: without that, a start entered too early would end a real stop.
    """
    resumed_at: datetime | None = None
    standing_at: datetime | None = None
    for first, second in pairwise(hours):
        if second.starts_at - first.starts_at != _HOUR:
            continue
        if first.stands_still_with(second):
            standing_at, resumed_at = second.starts_at, None
        elif (
            resumed_at is None
            and first.producing
            and second.producing
            and (standing_at is not None or first.starts_at > stated_at)
        ):
            resumed_at = first.starts_at
    return StopReading(resumed_at, None if resumed_at else standing_at)


def measured_daylight_hours(
    plant: Plant, configuration: PlantConfiguration, since: datetime, now: datetime
) -> Iterator[MeasuredHour]:
    """Plant-local hours from `since` that lie wholly in daylight and are wholly measured."""
    if since >= now:
        return
    zone = ZoneInfo(configuration.timezone)
    day = since.astimezone(zone).date()
    selected = select_production_measurements(
        plant, configuration, local_day_bounds(day, zone.key)[0], now, now
    )
    corrected = _corrected_values(selected)
    readings: defaultdict[date, list[Measurement]] = defaultdict(list)
    for row in selected.selection.effective:
        if row.quality != "invalid" and row.pk not in corrected:
            readings[row.starts_at.astimezone(zone).date()].append(row)
    capacity = capacity_rows(current_capacity(plant.pk))
    for day in sorted(readings):
        installed = in_force(capacity, day)
        if installed is None or not _meters_only_panels(installed):
            continue
        threshold = PRODUCING_SHARE_OF_AC_CAPACITY * physical_power_ceiling_mw(installed)
        for start in _daylight_hours(configuration, day):
            if start < since:
                continue
            value = slot_value(readings[day], start, start + _HOUR)
            if value is not None:
                energy = value["energy_mwh"]
                yield MeasuredHour(
                    start,
                    energy,
                    producing=energy > threshold,
                    within_standing_power=within_standing_power(energy, installed),
                )


def _daylight_hours(configuration: PlantConfiguration, day: date) -> Iterator[datetime]:
    windows = daylight_window(
        day, configuration.timezone, configuration.latitude, configuration.longitude
    ).windows
    start, end = local_day_bounds(day, configuration.timezone)
    while start < end:
        if any(begin <= start and start + _HOUR <= finish for begin, finish in windows):
            yield start
        start += _HOUR


def _corrected_values(selected: ProductionMeasurements) -> set[int]:
    """Entered values that replaced an earlier one, whether entered or read from the meter."""
    metered = {row.starts_at for row in selected.selection.providers}
    return {
        row.pk
        for row in selected.eligible_manual
        if row.supersedes_id is not None
        or row.starts_at.replace(minute=0, second=0, microsecond=0) in metered
    }


def _meters_only_panels(installed: Row) -> bool:
    """A battery or another source can feed the meter while the panels stand still."""
    return not installed.storage.present and not installed.other_generation.present
