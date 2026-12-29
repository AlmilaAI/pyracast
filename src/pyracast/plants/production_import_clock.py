"""Judge whether the times of a file agree with the light on the plant's panels."""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from itertools import groupby
from statistics import median
from typing import Literal

import numpy as np

from pyracast.forecast_method import irradiance, sun
from pyracast.forecast_method.chain import LINKE_TURBIDITY
from pyracast.forecast_method.contract import FixedMount, FloatArray, Mount, Site
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import CapacityArray, Row
from pyracast.plants.intervals import runs
from pyracast.plants.layout import panel_mount
from pyracast.plants.production_import_review import DaylightSample
from pyracast.plants.reading_checks import HOUR, DayConditions, MeterReading, mean_power_mw
from pyracast.plants.sensor_readings import Site as PlantSite

MINUTE = timedelta(minutes=1)
WARNED_MINUTES = 45
# A clock that is wrong by an hour reads as 50 to 70 minutes.
REFUSED_MINUTES = 50
# More than the seasons move the output of most one-sided roofs, less than a clock change.
CLOCK_CHANGE_MINUTES = 45
JUDGED_DAYS = 3
JUDGED_DAYS_OF_A_MONTH = 5
PRODUCING_SHARE = 0.1
# Share of the brightest days' output, against a clear sky, from which a day counts as clear.
CLEAR_SHARE = 0.7
ANY_DIRECTION = ((1.0, FixedMount(tilt=0.0, azimuth=180.0)),)
ONE_SIDED_ROOF = ((1.0, FixedMount(tilt=45.0, azimuth=90.0)),)
_STEPS = 144
_AIR_TEMPERATURE_C = 12.0

type Panels = tuple[tuple[float, Mount], ...]


@dataclass(frozen=True, slots=True)
class TimeShift:
    """Minutes by which production comes too late; negative when it comes too early."""

    minutes: float
    refused: bool
    # First and last days of the shifted months, when other months of the file are right.
    periods: tuple[tuple[date, date], ...] = ()


@dataclass(frozen=True, slots=True)
class _Day:
    """Middle of production in minutes after the middle of the day's light."""

    day: date
    middle: float
    clear_middle: float
    brightness: float
    # How far a one-sided roof could move the middle, where nobody stated the direction.
    unknown: float


def time_shift[R: MeterReading](
    days: Mapping[date, Sequence[R]], conditions: Mapping[date, DayConditions], site: PlantSite
) -> TimeShift | None:
    """None when too few days show when the plant produced."""
    if not all(conditions[day].solar_only for day in days):
        return None
    judged = _judged_days(days, conditions, site)
    if len(judged) < JUDGED_DAYS:
        return None
    offsets = _clearest_offsets(judged)
    if len(offsets) < JUDGED_DAYS:
        return _shift([(d, _outside_any_weather(d)) for d in judged])
    seasons = _shifted_seasons(offsets)
    if not seasons:
        return _shift(offsets)
    shift = _shift([item for season in seasons for item in season])
    return replace(shift, periods=tuple(_months_of(season, days) for season in seasons))


def _clearest_offsets(judged: Sequence[_Day]) -> list[tuple[_Day, float]]:
    """Offsets of the clear days; a month without enough of them gives its brightest days."""
    clear = _clear_brightness(judged)
    offsets = []
    for _, found in groupby(judged, key=_month):
        month = list(found)
        least = clear
        if sum(d.brightness >= clear for d in month) < JUDGED_DAYS_OF_A_MONTH <= len(month):
            # Snow, shade or panels of unknown tilt can dim a whole season, and so can clouds.
            least = min(clear, _clear_brightness(month))
        offsets += [
            (d, d.middle - d.clear_middle if d.brightness >= clear else _outside_any_weather(d))
            for d in month
            if d.brightness >= least
        ]
    return offsets


def _clear_brightness(days: Sequence[_Day]) -> float:
    return CLEAR_SHARE * float(np.quantile([d.brightness for d in days], 0.9))


def _month(judged: _Day) -> tuple[int, int]:
    return judged.day.year, judged.day.month


def _shift(offsets: Sequence[tuple[_Day, float]]) -> TimeShift:
    minutes = _middle_offset(offsets)
    unknown = median(d.unknown for d, _ in offsets)
    return TimeShift(minutes, abs(minutes) >= max(REFUSED_MINUTES, unknown))


def _months_of(season: Sequence[tuple[_Day, float]], days: Iterable[date]) -> tuple[date, date]:
    first, last = season[0][0].day.replace(day=1), season[-1][0].day
    months = [
        day for day in days if first <= day and (day.year, day.month) <= (last.year, last.month)
    ]
    return min(months), max(months)


def _outside_any_weather(day: _Day) -> float:
    """Clouds move the middle of one-sided panels from its clear-sky place towards noon."""
    first, last = sorted((0.0, day.clear_middle))
    return day.middle - min(max(day.middle, first), last)


def _shifted_seasons(
    offsets: Sequence[tuple[_Day, float]],
) -> list[list[tuple[_Day, float]]]:
    """Runs of months that a clock change sets apart from the other months of the file."""
    months = [
        month
        for _, found in groupby(offsets, key=lambda item: _month(item[0]))
        if len(month := list(found)) >= JUDGED_DAYS_OF_A_MONTH
    ]
    seasons = list(runs(months, lambda before, month: _side(before) == _side(month)))
    shifted = [season for season in seasons if _side(season[0])]
    others = [month for season in seasons if not _side(season[0]) for month in season]
    if not shifted or not others:
        return []
    side = _side(max(shifted, key=len)[0])
    apart = [
        [item for month in season for item in month]
        for season in shifted
        if _side(season[0]) == side
    ]
    contrast = _middle_offset(item for season in apart for item in season) - _middle_offset(
        item for month in others for item in month
    )
    return apart if abs(contrast) >= CLOCK_CHANGE_MINUTES else []


def _middle_offset(offsets: Iterable[tuple[_Day, float]]) -> float:
    return median(offset for _, offset in offsets)


def _side(month: Sequence[tuple[_Day, float]]) -> int:
    minutes = _middle_offset(month)
    return 0 if abs(minutes) < WARNED_MINUTES else 1 if minutes > 0 else -1


def _judged_days[R: MeterReading](
    days: Mapping[date, Sequence[R]], conditions: Mapping[date, DayConditions], site: PlantSite
) -> list[_Day]:
    middles = {
        day: middle
        for day, rows in days.items()
        if conditions[day].daylight
        and conditions[day].ceiling_mw > 0
        and (middle := _middle(rows, conditions[day])) is not None
    }
    judged = []
    for capacity, found in groupby(middles, key=lambda day: conditions[day].capacity):
        group = list(found)
        light = [(conditions[d].daylight[0][0], conditions[d].daylight[-1][1]) for d in group]
        panels = _known_panels(capacity)
        clear_middles, clear_output = _clear_days(light, panels or ANY_DIRECTION, site)
        unknown = np.zeros(len(group)) if panels else _clear_days(light, ONE_SIDED_ROOF, site)[0]
        for i, day in enumerate(group):
            energy = sum(float(row.energy_mwh) for row in days[day])
            judged.append(
                _Day(
                    day,
                    middles[day],
                    float(clear_middles[i]),
                    energy / (capacity.dc_capacity_mw * max(float(clear_output[i]), 1.0)),
                    abs(float(unknown[i])),
                )
            )
    return judged


def _middle[R: MeterReading](rows: Sequence[R], conditions: DayConditions) -> float | None:
    values = [mean_power_mw(row) for row in rows]
    read = sum((row.ends_at - row.starts_at for row in rows), timedelta())
    floor = max(0.0, float(np.quantile(values, 0.1))) if read >= 18 * HOUR else 0.0
    swing = max(values) - floor
    least = 0.005 * conditions.ceiling_mw
    if min(values) == max(values) or swing <= least:
        return None
    threshold = floor + max(least, PRODUCING_SHARE * swing)
    producing = [row for row, value in zip(rows, values, strict=True) if value > threshold]
    if len(producing) < 4:
        return None
    start = producing[0].starts_at
    span = producing[-1].ends_at - start
    if span < 3 * HOUR:
        return None
    begin, end = conditions.daylight[0][0], conditions.daylight[-1][1]
    return (start + span / 2 - (begin + (end - begin) / 2)) / MINUTE


def _known_panels(capacity: Row) -> Panels:
    """The panels in force; empty when the direction of some is not stated."""
    if any(_direction_assumed(array) for array in capacity.arrays):
        return ()
    try:
        return tuple((float(array.dc_share), panel_mount(array)) for array in capacity.arrays)
    except ValueError:
        return ()


def _direction_assumed(array: CapacityArray) -> bool:
    return array.provenance.get("azimuth") == "assumed"


def _clear_days(
    light: Sequence[tuple[datetime, datetime]], panels: Panels, plant: PlantSite
) -> tuple[FloatArray, FloatArray]:
    """Middle of each day's output under a clear sky, and that output in any one unit."""
    site = Site(plant.latitude, plant.longitude, 0.0)
    begins = np.array([b.astimezone(UTC).replace(tzinfo=None) for b, _ in light], "datetime64[s]")
    seconds = np.array([(end - begin).total_seconds() for begin, end in light])
    passed = (np.arange(_STEPS) + 0.5) / _STEPS * seconds[:, None]
    times = begins[:, None] + passed.astype("timedelta64[s]")
    position = sun.solar_positions(site, times, _AIR_TEMPERATURE_C)
    extra = irradiance.extra_radiation(times)
    sky = irradiance.clear_sky(
        position.shape_zenith, sun.pressure_pa(0.0), 0.0, LINKE_TURBIDITY, extra
    )
    output = np.zeros_like(position.zenith)
    for share, mount in panels:
        plane = irradiance.mount_plane(mount, position.zenith, position.azimuth)
        output += share * np.nan_to_num(irradiance.effective_irradiance(plane, sky, extra))
    producing = output > PRODUCING_SHARE * output.max(axis=1, keepdims=True)
    first = producing.argmax(axis=1)
    last = _STEPS - producing[:, ::-1].argmax(axis=1)
    middle = ((first + last) / (2 * _STEPS) - 0.5) * seconds / 60
    return middle, output.mean(axis=1) * seconds


def daylight_sample[R: MeterReading](
    days: Mapping[date, Sequence[R]],
    conditions: Mapping[date, DayConditions],
    zone: str,
    *,
    explicit: bool,
    base_edge: Literal["start", "end", ""],
    unit_known: bool,
) -> DaylightSample | None:
    """Representative solar-only day for visual sunrise/sunset alignment during review."""
    best_key: tuple[int, float, date] | None = None
    best: tuple[date, list[R], datetime, datetime, datetime, datetime] | None = None
    for day, rows in days.items():
        cond = conditions.get(day)
        if cond is None or not cond.solar_only or len(cond.daylight) != 1:
            continue
        valid = [r for r in rows if r.quality == "valid" and r.energy_mwh >= 0]
        if not valid or (not unit_known and len({r.ends_at - r.starts_at for r in valid}) > 1):
            continue
        powers = [mean_power_mw(r) for r in valid]
        covered = sum((r.ends_at - r.starts_at for r in valid), timedelta())
        floor = max(0.0, float(np.quantile(powers, 0.1))) if covered >= 18 * HOUR else 0.0
        swing = max(powers) - floor
        if swing <= 1e-6:
            continue
        noise = floor + max(swing * 0.015, 1e-6)
        if sum(p > noise for p in powers) < 4:
            continue
        day_start, day_end = local_day_bounds(day, zone)
        sunrise, sunset = cond.daylight[0]
        if not (day_start < sunrise < sunset < day_end):
            continue
        complete = 1 if covered >= (day_end - day_start) * 0.9 else 0
        energy = sum(
            max(0.0, p - floor) * ((r.ends_at - r.starts_at) / HOUR)
            for r, p in zip(valid, powers, strict=True)
        )
        key = (complete, energy, day)
        if best_key is None or key > best_key:
            best_key = key
            best = (day, valid, day_start, day_end, sunrise, sunset)
    if best is None:
        return None
    day, chosen, day_start, day_end, sunrise, sunset = best
    step_minutes = Counter(int((r.ends_at - r.starts_at) // MINUTE) for r in chosen).most_common(1)[
        0
    ][0]
    return {
        "day": day.isoformat(),
        "day_start": day_start.isoformat(),
        "day_end": day_end.isoformat(),
        "sunrise": sunrise.isoformat(),
        "sunset": sunset.isoformat(),
        "interval_minutes": step_minutes,
        "explicit": explicit,
        "base_edge": "" if explicit else base_edge,
        "points": [
            {
                "start": r.starts_at.isoformat(),
                "end": r.ends_at.isoformat(),
                "power_mw": round(mean_power_mw(r), 6),
            }
            for r in sorted(chosen, key=lambda r: r.starts_at)
        ],
    }
