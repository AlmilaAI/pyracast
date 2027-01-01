import enum
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from pyracast.incidents.evidence import producing_line, select_incidents
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasSnapshot
from pyracast.outage_engine.stops import DAYLIGHT_DEGREES
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    current_capacity,
    in_force,
    meters_only_panels,
)
from pyracast.plants.measurements import Measurement, select_production_measurements
from pyracast.plants.models import Plant, PlantConfiguration, ProductionObservation
from pyracast.plants.production import slot_value
from pyracast.plants.standing import ProducingLine, within_standing_power
from pyracast.provider_readings import decode_provider_reading
from pyracast.solar import daylight_window, sun_degrees

_HOUR = timedelta(hours=1)


class Output(enum.Enum):
    PRODUCING = enum.auto()
    LITTLE = enum.auto()
    UNKNOWN = enum.auto()


@dataclass(frozen=True, slots=True)
class DaylightHour:
    starts_at: datetime
    output: Output
    held_mwh: float | None = None

    def stands_still_with(self, following: DaylightHour) -> bool:
        return self.held_mwh is not None and self.held_mwh == following.held_mwh


@dataclass(frozen=True, slots=True)
class StopReading:
    resumed_at: datetime | None = None
    standing_at: datetime | None = None


def read_stop(hours: Iterable[DaylightHour], stated_at: datetime) -> StopReading:
    """What consecutive daylight hours since the start of an open stop say about it.

    Production that merely runs on from the recorded start until `stated_at` contradicts the
    start, not the stop: whoever recorded it later saw the plant standing.
    """
    ran_on = True
    standing_at: datetime | None = None
    previous: DaylightHour | None = None
    for hour in hours:
        if previous is not None and hour.starts_at - previous.starts_at != _HOUR:
            previous = None
        if hour.output is Output.UNKNOWN:
            ran_on = False
        elif previous is not None and previous.stands_still_with(hour):
            ran_on, standing_at = False, hour.starts_at
        elif (
            previous is not None
            and previous.output is hour.output is Output.PRODUCING
            and (not ran_on or previous.starts_at > stated_at)
        ):
            return StopReading(resumed_at=previous.starts_at)
        previous = hour
    return StopReading(standing_at=standing_at)


@dataclass(frozen=True, slots=True)
class AfterEnd:
    """What the readings right after a stated end say: the plant ran, or it went on standing."""

    stood: bool
    resumed_at: datetime | None = None


def read_after_end(hours: Iterable[DaylightHour]) -> AfterEnd | None:
    """None while the first hours that decide it are missing; a gap proves nothing."""
    following = list(hours)
    for hour, next_hour in pairwise(following):
        if Output.UNKNOWN in (hour.output, next_hour.output):
            return None
        if next_hour.starts_at - hour.starts_at != _HOUR:
            continue
        if hour.stands_still_with(next_hour):
            later = read_stop(following, stated_at=following[0].starts_at)
            return AfterEnd(stood=True, resumed_at=later.resumed_at)
        if hour.output is next_hour.output is Output.PRODUCING:
            return AfterEnd(stood=False)
    return None


def daylight_hours(
    plant: Plant, configuration: PlantConfiguration, since: datetime, now: datetime
) -> Iterator[DaylightHour]:
    """Plant-local hours from `since` that lie wholly in daylight, up to the last measured day."""
    if since >= now:
        return
    zone = ZoneInfo(configuration.timezone)
    first_day = since.astimezone(zone).date()
    selected = select_production_measurements(
        plant, configuration, local_day_bounds(first_day, zone.key)[0], now, now
    ).selection
    metered = {row.starts_at for row in selected.providers}
    readings: defaultdict[date, list[Measurement]] = defaultdict(list)
    for row in selected.effective:
        if row.quality != "invalid":
            readings[row.starts_at.astimezone(zone).date()].append(row)
    capacity = capacity_rows(current_capacity(plant.pk))
    line = producing_line(capacity, select_incidents(plant.pk, since, now, now), zone.key)
    for offset in range((max(readings, default=first_day) - first_day).days + 1):
        day = first_day + timedelta(days=offset)
        installed = in_force(capacity, day)
        starts = [start for start in hours_in_daylight(configuration, day) if start >= since]
        if installed is None or not meters_only_panels(installed):
            yield from (DaylightHour(start, Output.UNKNOWN) for start in starts)
            continue
        rows = readings.get(day, [])
        hours = [_measured_hour(rows, start, installed, line) for start in starts]
        if any(hour.output is Output.PRODUCING for hour in hours):
            corrected = _corrected_starts(plant, configuration, rows, metered)
            hours = [
                DaylightHour(hour.starts_at, Output.UNKNOWN)
                if hour.output is Output.PRODUCING
                and any(hour.starts_at <= moment < hour.starts_at + _HOUR for moment in corrected)
                else hour
                for hour in hours
            ]
        yield from hours


def hours_after_end(
    plant: Plant, configuration: PlantConfiguration, ends_at: datetime, now: datetime
) -> Iterator[DaylightHour]:
    """The hours that can show a standstill: under a low sun a healthy plant reads zero too."""
    for hour in daylight_hours(plant, configuration, ends_at, now):
        if hour.output is not Output.LITTLE or (
            sun_degrees(configuration.latitude, configuration.longitude, hour.starts_at + _HOUR / 2)
            >= DAYLIGHT_DEGREES
        ):
            yield hour


def hours_in_daylight(configuration: PlantConfiguration, day: date) -> Iterator[datetime]:
    windows = daylight_window(
        day, configuration.timezone, configuration.latitude, configuration.longitude
    ).windows
    start, end = local_day_bounds(day, configuration.timezone)
    while start < end:
        if any(begin <= start and start + _HOUR <= finish for begin, finish in windows):
            yield start
        start += _HOUR


def _measured_hour(
    rows: list[Measurement], start: datetime, installed: Row, line: ProducingLine
) -> DaylightHour:
    value = slot_value(rows, start, start + _HOUR)
    if value is None:
        return DaylightHour(start, Output.UNKNOWN)
    energy = value["energy_mwh"]
    if energy <= 0:
        return DaylightHour(start, Output.LITTLE, held_mwh=0.0)
    if line.produced(energy, start):
        return DaylightHour(start, Output.PRODUCING)
    intervals = {row.energy_mwh for row in rows if start <= row.starts_at < start + _HOUR}
    held = len(intervals) == 1 and within_standing_power(energy, installed)
    return DaylightHour(start, Output.LITTLE, held_mwh=energy if held else None)


def _corrected_starts(
    plant: Plant,
    configuration: PlantConfiguration,
    rows: Sequence[Measurement],
    metered: set[datetime],
) -> set[datetime]:
    """Starts of one day's values that replaced an entered value, a meter reading, or the
    standstill that the same meter published before."""
    entered = [row for row in rows if row.pk is not None]
    earlier = (
        ProductionObservation.objects.filter(
            plant=plant,
            measurement_basis=configuration.measurement_basis,
            starts_at__lt=max(row.ends_at for row in entered),
            ends_at__gt=min(row.starts_at for row in entered),
        )
        if entered
        else ()
    )
    replaced = [(row.pk, row.starts_at, row.ends_at) for row in earlier]
    corrected = {
        row.starts_at
        for row in entered
        if row.starts_at.replace(minute=0) in metered
        or any(
            pk < (row.pk or 0) and starts_at < row.ends_at and ends_at > row.starts_at
            for pk, starts_at, ends_at in replaced
        )
    }
    for snapshot in {row.snapshot.pk: row.snapshot for row in rows if row.snapshot}.values():
        corrected |= _published_as_standing_before(snapshot)
    return corrected


def _published_as_standing_before(snapshot: EpiasSnapshot) -> set[datetime]:
    editions = EpiasSnapshot.objects.filter(
        connection_id=snapshot.connection_id,
        source_kind=snapshot.source_kind,
        provider_plant__id=snapshot.provider_plant.get("id"),
        target_date=snapshot.target_date,
        pk__lt=snapshot.pk,
    ).values_list("readings", flat=True)
    readings = (decode_provider_reading(value) for edition in editions for value in edition)
    return {
        reading.start for reading in readings if reading is not None and reading.energy_mwh <= 0
    }
