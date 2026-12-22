import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from itertools import groupby
from statistics import median
from zoneinfo import ZoneInfo

from pyracast.plants.intervals import SUPPORTED_INTERVAL_MINUTES, aligned, runs
from pyracast.plants.models import LightPlane, SensorMark, SensorQuantity
from pyracast.plants.production_import_reader import RowRefusedError, Table, number
from pyracast.plants.production_import_slots import MINUTE, Slot
from pyracast.solar import Daylight, daylight_window, noon_sun_sine

_LIGHT = re.compile(
    r"(?<![a-z])k?w\s*(?:/\s*m(?![a-z])|m\s*\^?\s*-?\s*2)"
    r"|irradia|insolation|radiation|pyranomet|piranomet|isinim|radyasyon"
    r"|(?<![a-z])(?:isi[kg]|light(?![a-z])|(?:ghi|poa|gti)(?![a-z]))"
)
_TEMPERATURE = re.compile(r"temp|sicakl|(?:°|deg)\s*c(?![a-z])")
_PANEL = re.compile(r"panel|modul|hucre|(?<![a-z])(?:cell|pv)(?![a-z])|back\s?sheet")
_ON_PANEL_PLANE = re.compile(
    r"panel|modul|plane of array|in\s?-?plane|inclin|tilt|egi[km]|(?<![a-z])(?:poa|gti)(?![a-z])"
)
_HORIZONTAL_PLANE = re.compile(r"horizontal|yatay|(?<![a-z])ghi(?![a-z])")
_NOT_TOTAL_LIGHT = re.compile(
    r"diffuse|difuz|yayinik|direct|dogrudan|(?<![a-z])(?:dni|dhi)(?![a-z])|albedo|reflect|yansi"
    r"|rear|arka|satellite|uydu|forecast|tahmin|expected|beklenen|theoretical|teorik"
)
_PRODUCTION = re.compile(
    r"uretim|production|generation|yield|export|perform|energy|enerji"
    r"|(?<![a-z])(?:[km]?wh|[mk]j)(?![a-z])"
)
_NOT_PANEL = re.compile(r"ambient|ortam|cevre|hava|(?<![a-z])air(?![a-z])|inverter|evirici")

# W/m2; bright broken cloud passes 1,400 for minutes, and a good sensor reads a few below zero.
_PLAUSIBLE = {
    SensorQuantity.LIGHT: (-20.0, 1600.0),
    SensorQuantity.PANEL_TEMPERATURE: (-40.0, 100.0),
}
_LONGEST_CHANCE_REPEAT = {
    SensorQuantity.LIGHT: timedelta(hours=2),
    SensorQuantity.PANEL_TEMPERATURE: timedelta(hours=4),
}
_BRIGHTEST_KW_M2 = 2.0
_DARKEST_KW_M2 = 0.05
_NIGHT_LIGHT_W_M2 = 10.0
_JUMP_FACTOR = 1.5
_LEVEL_MONTHS = 3
_LEVEL_DAYS = 10
# Days before a file that can hold the months its first month is compared with.
LEVEL_HISTORY = timedelta(days=31 * (_LEVEL_MONTHS + 1))


@dataclass(frozen=True, slots=True)
class Site:
    timezone: str
    latitude: float
    longitude: float

    def day(self, moment: datetime) -> date:
        return moment.astimezone(ZoneInfo(self.timezone)).date()

    def daylight(self, day: date) -> Daylight:
        return _daylight(day, self)


@lru_cache(maxsize=1024)
def _daylight(day: date, site: Site) -> Daylight:
    return daylight_window(day, site.timezone, site.latitude, site.longitude)


@dataclass(frozen=True, slots=True)
class SensorColumn:
    index: int
    heading: str
    quantity: SensorQuantity
    plane: str
    # In W/m2 or degrees Celsius, one per table row; empty when the values cannot be this quantity.
    values: tuple[float | None, ...]


@dataclass(slots=True)
class SensorReading:
    starts_at: datetime
    minutes: int
    value: float
    mark: str = ""

    @property
    def ends_at(self) -> datetime:
        return self.starts_at + self.minutes * MINUTE


@dataclass(frozen=True, slots=True)
class SensorSeries:
    column: SensorColumn
    readings: list[SensorReading]

    @property
    def interval_minutes(self) -> int | None:
        lengths = {r.minutes for r in self.readings}
        return lengths.pop() if len(lengths) == 1 else None


def _plain(heading: str) -> str:
    decomposed = unicodedata.normalize("NFKD", heading.casefold().replace("_", " "))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).replace("\u0131", "i")


def _meaning(heading: str) -> tuple[SensorQuantity, str] | None:
    words = _plain(heading)
    if _PRODUCTION.search(words):
        return None
    if _TEMPERATURE.search(words):
        if _PANEL.search(words) and not _NOT_PANEL.search(words):
            return SensorQuantity.PANEL_TEMPERATURE, ""
        return None
    if not _LIGHT.search(words) or _NOT_TOTAL_LIGHT.search(words):
        return None
    if _HORIZONTAL_PLANE.search(words):
        return SensorQuantity.LIGHT, LightPlane.HORIZONTAL
    if _ON_PANEL_PLANE.search(words):
        return SensorQuantity.LIGHT, LightPlane.PANEL
    return SensorQuantity.LIGHT, LightPlane.UNKNOWN


def _quantile(values: Iterable[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[round(q * (len(ordered) - 1))]


def _scale(quantity: SensorQuantity, values: list[float]) -> float | None:
    """Factor to the stored unit, judged by the values: headings often name the wrong unit."""
    if not values or min(values) == max(values):
        return None
    high = _quantile(values, 0.99)
    lowest, highest = _PLAUSIBLE[quantity]
    if quantity == SensorQuantity.LIGHT:
        if _DARKEST_KW_M2 < high <= _BRIGHTEST_KW_M2:
            return 1000.0
        return 1.0 if _BRIGHTEST_KW_M2 < high <= highest else None
    return 1.0 if _quantile(values, 0.01) >= lowest and high <= highest else None


def sensor_columns(table: Table) -> list[SensorColumn]:
    found = []
    for index, heading in enumerate(table.columns):
        if (meaning := _meaning(heading)) is None:
            continue
        quantity, plane = meaning
        values: list[float | None] = []
        for record in table.rows:
            try:
                values.append(float(number(record.cells[index], table.decimal_comma)))
            except RowRefusedError:
                values.append(None)
        scale = _scale(quantity, [v for v in values if v is not None])
        scaled = () if scale is None else tuple(v if v is None else v * scale for v in values)
        found.append(SensorColumn(index, heading, quantity, plane, scaled))
    return found


def light_choices(columns: Iterable[SensorColumn]) -> list[SensorColumn]:
    lights = [c for c in columns if c.quantity == SensorQuantity.LIGHT and c.values]
    # Light on the panels tells more about their output than light on level ground.
    on_panels = [c for c in lights if c.plane == LightPlane.PANEL]
    return on_panels if len(on_panels) == 1 else lights


def fullest_temperature(columns: Iterable[SensorColumn]) -> SensorColumn | None:
    return max(
        (c for c in columns if c.quantity == SensorQuantity.PANEL_TEMPERATURE and c.values),
        key=lambda c: sum(v is not None for v in c.values),
        default=None,
    )


def read_series(
    column: SensorColumn,
    samples: Iterable[tuple[Slot | str, float]],
    site: Site,
    cutoff: datetime,
) -> SensorSeries | None:
    zone = ZoneInfo(site.timezone)
    by_start: dict[datetime, set[tuple[int, float]]] = defaultdict(set)
    for slot, value in samples:
        if isinstance(slot, str):
            continue
        start, finish = slot.starts_at, slot.ends_at
        if finish <= cutoff and aligned(start, finish, zone, SUPPORTED_INTERVAL_MINUTES):
            by_start[start].add((slot.minutes, value))
    readings = [
        SensorReading(start, *found.pop())
        for start, found in sorted(by_start.items())
        if len(found) == 1
    ]
    if not readings:
        return None
    series = SensorSeries(column, readings)
    _mark_impossible_and_night(series, site)
    _mark_frozen(series, site)
    return series


def _lit(reading: SensorReading, site: Site) -> bool:
    windows = site.daylight(site.day(reading.starts_at)).windows
    return any(begin <= reading.starts_at and reading.ends_at <= end for begin, end in windows)


def _dark(reading: SensorReading, site: Site) -> bool:
    windows = site.daylight(site.day(reading.starts_at)).windows
    return not any(reading.starts_at < end and reading.ends_at > begin for begin, end in windows)


def _mark_impossible_and_night(series: SensorSeries, site: Site) -> None:
    quantity = series.column.quantity
    lowest, highest = _PLAUSIBLE[quantity]
    for reading in series.readings:
        if not lowest <= reading.value <= highest:
            reading.mark = SensorMark.IMPOSSIBLE
        elif (
            quantity == SensorQuantity.LIGHT
            and abs(reading.value) > _NIGHT_LIGHT_W_M2
            and _dark(reading, site)
        ):
            reading.mark = SensorMark.NIGHT_OFFSET


def _mark_frozen(series: SensorSeries, site: Site) -> None:
    longest = _LONGEST_CHANCE_REPEAT[series.column.quantity]
    for run in runs(
        series.readings, lambda before, r: (r.value, r.starts_at) == (before.value, before.ends_at)
    ):
        lit = (r for r in run if _lit(r, site))
        for _, same_day in groupby(lit, key=lambda r: site.day(r.starts_at)):
            held = list(same_day)
            if sum(r.minutes for r in held) * MINUTE > longest:
                for reading in held:
                    reading.mark = reading.mark or SensorMark.FROZEN


def _monthly_levels(
    readings: Iterable[SensorReading], site: Site
) -> list[tuple[tuple[int, int], float]]:
    """How bright the best days of a month read, set against the height of the noon sun."""
    peaks: dict[date, float] = defaultdict(float)
    for reading in readings:
        if reading.mark in ("", SensorMark.JUMP):
            day = site.day(reading.starts_at)
            peaks[day] = max(peaks[day], reading.value)
    months: dict[tuple[int, int], list[float]] = defaultdict(list)
    for day, peak in peaks.items():
        height = noon_sun_sine(site.daylight(day), site.latitude, site.longitude)
        if height > 0.1:
            months[day.year, day.month].append(peak / height)
    return [
        (month, _quantile(levels, 0.95))
        for month, levels in sorted(months.items())
        if len(levels) >= _LEVEL_DAYS
    ]


def mark_light_jumps(series: SensorSeries, earlier: Iterable[SensorReading], site: Site) -> None:
    """Mark months far from the level before them; a lasting new level stops being a jump."""
    levels = _monthly_levels([*earlier, *series.readings], site)
    jumped = set()
    for i, (month, level) in enumerate(levels):
        if not i:
            continue
        usual = median(value for _, value in levels[max(0, i - _LEVEL_MONTHS) : i])
        if level > usual * _JUMP_FACTOR or level * _JUMP_FACTOR < usual:
            jumped.add(month)
    for reading in series.readings:
        day = site.day(reading.starts_at)
        if not reading.mark and (day.year, day.month) in jumped:
            reading.mark = SensorMark.JUMP


def summary(series: SensorSeries, site: Site) -> dict[str, object]:
    first, last = site.day(series.readings[0].starts_at), site.day(series.readings[-1].starts_at)
    days = {site.day(r.starts_at) for r in series.readings}
    daylight = sum(
        ((end - begin) for day in days for begin, end in site.daylight(day).windows), timedelta()
    )
    # Days without a reading count as long as the days that have one.
    expected = daylight * ((last - first).days + 1) / len(days)
    covered = sum(r.minutes for r in series.readings if not _dark(r, site)) * MINUTE
    return {
        "quantity": series.column.quantity.value,
        "plane": str(series.column.plane),
        "column": series.column.heading,
        "interval_minutes": series.interval_minutes,
        "first_day": first.isoformat(),
        "last_day": last.isoformat(),
        "coverage_percent": min(100, int(100 * covered / expected)) if expected else 0,
    }
