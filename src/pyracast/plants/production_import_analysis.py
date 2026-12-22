import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import groupby, pairwise
from math import isfinite
from statistics import median
from typing import Any, cast
from zoneinfo import ZoneInfo

from pyracast.energy import (
    ZERO_ENERGY_MWH,
    EnergyInputUnit,
    interval_energy_to_mwh,
    quantize_interval_energy_mwh,
)
from pyracast.plants.capacity import Row, in_force
from pyracast.plants.forecasting import power_ceiling_mw, power_limit
from pyracast.plants.intervals import SUPPORTED_INTERVAL_MINUTES, aligned
from pyracast.plants.production_changes import PLAUSIBLE_CAPACITY_FACTOR
from pyracast.plants.production_import_reader import (
    HEADERS,
    QUALITIES,
    FileRefused,
    Record,
    RowRefusedError,
    Table,
    number,
    timestamp,
    unguarded,
)
from pyracast.plants.sensor_readings import (
    SensorColumn,
    SensorSeries,
    Site,
    fullest_temperature,
    light_choices,
    read_series,
    sensor_columns,
    summary,
)
from pyracast.plants.standing import within_standing_power
from pyracast.solar import TimeWindows, daylight_window

UNITS = ("kW", "MW", "kWh", "MWh")
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
LONGEST_CHANCE_REPEAT = 2 * HOUR


@dataclass(frozen=True, slots=True)
class Meter:
    measurement_basis: str


@dataclass(frozen=True, slots=True)
class Refusal:
    record: Record
    stamp: str
    value: str
    reason: str


@dataclass(slots=True)
class Reading:
    record: Record
    stamp: str
    value: str
    starts_at: datetime
    ends_at: datetime
    day: date
    energy_mwh: Decimal
    quality: str
    source: str

    def refusal(self, reason: str) -> Refusal:
        return Refusal(self.record, self.stamp, self.value, reason)


@dataclass(slots=True)
class Analysis:
    review: dict[str, Any] = field(default_factory=dict)
    rows: list[Reading] = field(default_factory=list)
    refused: list[Refusal] = field(default_factory=list)
    sensors: list[SensorSeries] = field(default_factory=list)
    hours: int = 0

    def count_refusals(self) -> None:
        if self.hours:
            refused = {r.record for r in self.refused}
            valid = Counter(
                row.starts_at.replace(minute=0)
                for row in self.rows
                if row.quality == "valid" and row.record not in refused
            )
            self.review["incomplete_hours"] = self.hours - sum(
                n * self.review["interval_minutes"] == 60 for n in valid.values()
            )
        self.review["refused_by_reason"] = dict(Counter(r.reason for r in self.refused))
        self.review["refused"] = len(self.refused)


def _stamps(
    table: Table, zone: ZoneInfo, first: int, last: int | None
) -> tuple[list[datetime | str], int]:
    times: list[datetime | str] = []
    spans = set()
    for record in table.rows:
        try:
            stamp = timestamp(record.text(first), zone)
            if last is not None:
                finish = timestamp(record.text(last), zone)
                duration = finish - stamp
                if duration not in {n * MINUTE for n in SUPPORTED_INTERVAL_MINUTES}:
                    raise FileRefused("unsupported_interval")
                spans.add(duration // MINUTE)
            times.append(stamp)
        except RowRefusedError as exc:
            times.append(str(exc))
    if last is None:
        ordered = sorted(
            {
                s
                for s in times
                if isinstance(s, datetime)
                and not (s.second or s.microsecond)
                and s.minute % 15 == 0
            }
        )
        deltas = Counter((b - a) // MINUTE for a, b in pairwise(ordered))
        cadence = [
            delta for delta, _ in deltas.most_common() if delta in SUPPORTED_INTERVAL_MINUTES
        ]
        if cadence:
            spans.add(cadence[0])
            if any(delta % cadence[0] and n > 1 for delta, n in deltas.items()):
                raise FileRefused("unsupported_interval")
    if len(spans) != 1:
        raise FileRefused("unsupported_interval")
    return times, spans.pop()


def _unit(header: str) -> str:
    for unit in UNITS:
        if re.search(rf"(?<![a-z]){unit}(?![a-z])", header, re.I):
            return unit
    return ""


def _percentile(values: list[float], q: float) -> float:
    values.sort()
    position = q * (len(values) - 1)
    index = int(position)
    return values[index] + (values[min(index + 1, len(values) - 1)] - values[index]) * (
        position - index
    )


def _option(
    table: Table,
    index: int,
    times: list[datetime | str],
    zone: ZoneInfo,
    minutes: int,
    shift: timedelta,
    ceilings: dict[date, float],
    explicit: bool,
) -> dict[str, Any] | None:
    label = table.columns[index]
    header = _unit(label)
    daily: dict[date, list[float]] = defaultdict(list)
    best = None
    samples: list[str] = []
    count = 0
    for record, stamp in zip(table.rows, times, strict=True):
        try:
            value = float(number(record.cells[index], table.decimal_comma))
        except RowRefusedError:
            continue
        raw = record.text(index)
        count += 1
        if len(samples) < 3:
            samples.append(raw)
        if isinstance(stamp, datetime):
            day = (stamp - shift).astimezone(zone).date()
            if ceilings.get(day, 0) > 0:
                daily[day].append(value / ceilings[day])
            if best is None or value > best[0]:
                best = value, stamp, raw
    if not count and not header:
        return None
    example = {}
    if best:
        _, stamp, raw = best
        local = stamp.astimezone(zone)
        example = {"raw": f"{local:%H:%M}", "value": raw}
        for edge, start in (("start", stamp), ("end", stamp - minutes * MINUTE)):
            example[edge] = (
                f"{start.astimezone(zone):%H:%M}\u2013"
                f"{(start + minutes * MINUTE).astimezone(zone):%H:%M}"
            )
    result: dict[str, Any] = {
        "column": label,
        "non_empty": count,
        "samples": samples,
        "example_producing_row": example,
        "inferred_unit": "",
        "unit_choices": [],
    }
    peaks = [max(day) for day in daily.values() if min(day) != max(day)]
    if not peaks:
        peaks = [max(day) for day in daily.values()]
    peak = _percentile(peaks, 0.95) if peaks else 0
    ratios = (
        {
            u: float(interval_energy_to_mwh(Decimal(str(peak)), cast(EnergyInputUnit, u), minutes))
            * 60
            / minutes
            for u in UNITS
        }
        if isfinite(peak)
        else {}
    )
    possible = [u for u, v in ratios.items() if v <= PLAUSIBLE_CAPACITY_FACTOR]
    fits = [u for u in possible if ratios[u] >= 0.05]
    result["fits_capacity"] = bool(fits)
    if not possible:
        result["refusal_code"] = "no_unit_fits"
    elif header in possible and (explicit or not fits or header in fits):
        result["inferred_unit"] = header
    elif not header and len(fits) == 1:
        result["inferred_unit"] = fits[0]
    else:
        result["unit_choices"] = [u for u in possible if not fits or u in fits or u == header]
    return result


def _quality(record: Record, keys: list[str]) -> tuple[str, str]:
    quality = "valid"
    source = "meter"
    if "quality" in keys:
        quality = QUALITIES.get(record.text(keys.index("quality")).strip().lower(), "")
        if quality == "mixed":
            raise RowRefusedError("mixed_status")
    if "source" in keys:
        source = unguarded(record.text(keys.index("source"))).strip()
    if not quality or not source or len(source) > 200:
        raise RowRefusedError("invalid_status_or_source")
    return quality, source


def _readings(
    result: Analysis,
    table: Table,
    keys: list[str],
    times: list[datetime | str],
    first: int,
    index: int,
    zone: ZoneInfo,
    shift: timedelta,
    minutes: int,
    unit: str,
    cutoff: datetime,
    capacities: dict[date, Row],
) -> dict[date, list[Reading]]:
    groups: dict[datetime, list[Reading]] = defaultdict(list)
    supplied = set()
    for record, stamp in zip(table.rows, times, strict=True):
        raw = record.text(index)
        label = record.text(first)
        try:
            if isinstance(stamp, str):
                raise RowRefusedError(stamp)
            start = stamp - shift
            finish = start + minutes * MINUTE
            local = start.astimezone(zone)
            day = local.date()
            if (
                not aligned(start, finish, zone, (minutes,))
                or (finish - timedelta(microseconds=1)).astimezone(zone).date() != day
            ):
                raise RowRefusedError("off_grid_timestamp")
            if finish > cutoff:
                raise RowRefusedError("interval_not_ended")
            if day not in capacities:
                raise RowRefusedError("uncovered_capacity_date")
            supplied.add(start)
            quality, source = _quality(record, keys)
            parsed = number(record.cells[index], table.decimal_comma)
            try:
                value = quantize_interval_energy_mwh(
                    parsed, cast(EnergyInputUnit, unit), minutes, allow_negative=True
                )
            except ValueError as exc:
                raise RowRefusedError("below_zero" if parsed < 0 else "exceeds_capacity") from exc
            groups[start].append(
                Reading(
                    record,
                    label,
                    raw,
                    start,
                    finish,
                    day,
                    value,
                    quality,
                    source,
                )
            )
        except RowRefusedError as exc:
            result.refused.append(Refusal(record, label, raw, str(exc)))
    days: dict[date, list[Reading]] = defaultdict(list)
    duplicates = 0
    for _, group in sorted(groups.items()):
        if len({(r.energy_mwh, r.quality, r.source) for r in group}) > 1:
            result.refused.extend(r.refusal("conflicting_duplicate") for r in group)
        else:
            duplicates += len(group) - 1
            days[group[0].day].append(group[0])
    result.review["duplicates"] = duplicates
    if supplied:
        begin = datetime.combine(
            min(supplied).astimezone(zone).date(), datetime.min.time(), zone
        ).astimezone(UTC)
        end = datetime.combine(
            max(supplied).astimezone(zone).date() + timedelta(days=1), datetime.min.time(), zone
        ).astimezone(UTC)
        result.review["gap_intervals"] = (end - begin) // (minutes * MINUTE) - len(supplied)
        result.hours = (end - begin) // HOUR
    return days


def _solar_only(capacity: Row) -> bool:
    return not (capacity.storage.present or capacity.other_generation.present)


def _offset(rows: list[Reading], minutes: int, ceiling: float, noon: datetime) -> float | None:
    values = [float(row.energy_mwh) * 60 / minutes for row in rows]
    floor = max(0.0, _percentile(values.copy(), 0.1)) if len(rows) * minutes >= 1080 else 0.0
    swing = max(values) - floor
    if min(values) == max(values) or swing <= 0.005 * ceiling:
        return None
    threshold = floor + max(0.005 * ceiling, 0.1 * swing)
    producing = [r for r, v in zip(rows, values, strict=True) if v > threshold]
    if len(producing) < 4:
        return None
    start = producing[0].starts_at
    span = producing[-1].ends_at - start
    if span < 3 * HOUR:
        return None
    return (start + span / 2 - noon) / MINUTE


def _constant_runs(rows: Iterable[Reading], minutes: int) -> Iterator[list[Reading]]:
    for _, items in groupby(
        enumerate(rows),
        key=lambda pair: (pair[1].energy_mwh, pair[1].starts_at - pair[0] * minutes * MINUTE),
    ):
        yield [row for _, row in items]


def _held_by_logger(
    days: dict[date, list[Reading]], windows: dict[date, TimeWindows], minutes: int
) -> set[datetime]:
    """Starts of readings that one value holds through a night and the daylight on both sides.

    A night alone proves nothing: some meters repeat their last value until morning.
    """
    held: set[datetime] = set()
    valid = (row for rows in days.values() for row in rows if row.quality == "valid")
    for run in _constant_runs(valid, minutes):
        lit = Counter(
            row.day
            for row in run
            if any(begin <= row.starts_at and row.ends_at <= end for begin, end in windows[row.day])
        )
        if sum(count * minutes * MINUTE > LONGEST_CHANCE_REPEAT for count in lit.values()) > 1:
            held.update(row.starts_at for row in run)
    return held


def _frozen(
    rows: list[Reading],
    minutes: int,
    capacity: Row,
    ceiling: float,
    limit: float | None,
    begin: datetime,
    end: datetime,
    held_by_logger: set[datetime],
    review: dict[str, Any],
) -> None:
    daylight = [
        r
        for r in rows
        if r.quality == "valid" and r.energy_mwh > 0 and r.starts_at < end and r.ends_at > begin
    ]
    peak = max((float(r.energy_mwh) for r in daylight), default=0.0)
    for group in _constant_runs(daylight, minutes):
        duration = minutes * MINUTE * sum(r.starts_at >= begin and r.ends_at <= end for r in group)
        if duration <= LONGEST_CHANCE_REPEAT:
            continue
        energy = float(group[0].energy_mwh)
        power = energy * 60 / minutes
        frozen = (
            power < 0.90 * ceiling
            if limit
            else (energy < 0.98 * peak or power < 0.45 * capacity.dc_capacity_mw)
        )
        standing = (
            within_standing_power(power, capacity) and group[0].starts_at not in held_by_logger
        )
        if frozen and standing:
            review["standing_still"] += len(group)
        elif frozen:
            for r in group:
                r.quality = "invalid"
            review["frozen_invalid"] += len(group)
        elif duration > 4 * HOUR and "plateau" not in review["warnings"]:
            review["warnings"].append("plateau")


def _clean(
    result: Analysis,
    days: dict[date, list[Reading]],
    capacities: dict[date, Row],
    ceilings: dict[date, float],
    meter: Meter,
    zone: str,
    latitude: float,
    longitude: float,
    edge: str,
) -> None:
    review = result.review
    minutes = review["interval_minutes"]
    windows = {day: daylight_window(day, zone, latitude, longitude).windows for day in days}
    offsets: list[float] = []
    for day, rows in days.items():
        if not _solar_only(capacities[day]):
            offsets = []
            break
        if windows[day] and ceilings[day] > 0:
            begin, end = windows[day][0][0], windows[day][-1][1]
            offset = _offset(rows, minutes, ceilings[day], begin + (end - begin) / 2)
            if offset is not None:
                offsets.append(offset)
    if len(offsets) >= 3:
        delta = median(offsets)
        review["offset_minutes"] = round(delta)
        if abs(delta) >= 60:
            review["refusal_code"] = "sun_offset_exceeded"
            return
        if abs(delta) >= 45:
            review["warnings"].append("sun_offset_warning")
        opposite = delta + (minutes if edge == "end" else -minutes)
        if edge and abs(delta) >= 20 and abs(delta) - abs(opposite) >= minutes / 2:
            review["warnings"].append("timestamp_edge_sun_mismatch")
    else:
        review["warnings"].append("sun_check_skipped")
    held_by_logger = _held_by_logger(days, windows, minutes)
    for day, rows in days.items():
        capacity = capacities[day]
        ceiling = ceilings[day]
        allowed = ceiling * minutes / 60
        kept = []
        for row in rows:
            dark = not any(row.starts_at < b and row.ends_at > a for a, b in windows[day])
            if dark and _solar_only(capacity) and row.quality == "valid" and row.energy_mwh != 0:
                row.energy_mwh = ZERO_ENERGY_MWH
                review["night_zeroed"] += 1
            elif (
                float(row.energy_mwh) < -0.005 * allowed
                or float(row.energy_mwh) > PLAUSIBLE_CAPACITY_FACTOR * allowed
            ):
                result.refused.append(
                    row.refusal("below_zero" if row.energy_mwh < 0 else "exceeds_capacity")
                )
                continue
            elif row.energy_mwh < 0:
                row.energy_mwh = ZERO_ENERGY_MWH
                review["daylight_rest_zeroed"] += 1
            kept.append(row)
        for begin, end in windows[day]:
            _frozen(
                kept,
                minutes,
                capacity,
                ceiling,
                power_limit(meter, capacity),
                begin,
                end,
                held_by_logger,
                review,
            )
        result.rows.extend(kept)
    result.count_refusals()


def _has_number(table: Table, index: int) -> bool:
    for record in table.rows:
        try:
            number(record.cells[index], table.decimal_comma)
        except RowRefusedError:
            continue
        return True
    return False


def _with_production(table: Table, candidates: list[int], chosen: str | None) -> Table:
    """Leave out rows without production, such as quarters of light beside hourly production."""
    numeric = [i for i in candidates if _has_number(table, i)]
    producing = (
        [i for i in numeric if table.columns[i] == chosen]
        or [i for i in numeric if _unit(table.columns[i])]
        or numeric
    )
    rows = [r for r in table.rows if any(r.text(i).strip() for i in producing)]
    return replace(table, rows=rows) if rows else table


def _sensor_series(
    table: Table,
    column: SensorColumn,
    first: int,
    last: int | None,
    edge: str,
    site: Site,
    cutoff: datetime,
) -> SensorSeries | None:
    samples = [
        (record, value)
        for record, value in zip(table.rows, column.values, strict=True)
        if value is not None
    ]
    measured = replace(table, rows=[record for record, _ in samples])
    try:
        times, minutes = _stamps(measured, ZoneInfo(site.timezone), first, last)
    except FileRefused:
        return None
    shift = minutes * MINUTE if edge == "end" else timedelta()
    values = (value for _, value in samples)
    return read_series(column, zip(times, values, strict=True), minutes, shift, site, cutoff)


def analyse_file(
    table: Table,
    answers: dict[str, str],
    *,
    zone: str,
    latitude: float,
    longitude: float,
    basis: str,
    capacities: tuple[Row, ...],
    cutoff: datetime,
) -> Analysis:
    tz = ZoneInfo(zone)
    meter = Meter(basis)
    keys = [HEADERS.get(c.lower(), c.lower()) for c in table.columns]
    first = (
        keys.index("start")
        if "start" in keys
        else next(
            (
                i
                for i, key in enumerate(keys)
                if key
                in {"time", "timestamp", "datetime", "date", "tarih", "tarih saat", "zaman", "saat"}
            ),
            0,
        )
    )
    last = keys.index("end") if "end" in keys and "start" in keys else None
    whole = table
    sensors = sensor_columns(table)
    described = {i for i, key in enumerate(keys) if key in {"quality", "source", "timezone"}}
    others = {first, last, *described, *(column.index for column in sensors)}
    if len(others - {None}) == len(keys):
        # Without another column the file may hold production under an unusual heading.
        sensors, others = [], {first, last, *described}
    exported = [i for i, key in enumerate(keys) if key in {"kWh", "MWh"}]
    indices = exported or [i for i in range(len(keys)) if i not in others]
    chosen = answers.get("column")
    if sensors:
        table = _with_production(table, indices, chosen)
    times, minutes = _stamps(table, tz, first, last)
    edge = answers.get("timestamp_edge", "") if last is None else ""
    shift = minutes * MINUTE if edge == "end" else timedelta()
    days = {(t - shift).astimezone(tz).date() for t in times if isinstance(t, datetime)}
    first_day, last_day = min(days), max(days)
    dated = {d: row for d in days if (row := in_force(capacities, d)) is not None}
    ceilings = {d: power_ceiling_mw(meter, row) for d, row in dated.items()}
    result = Analysis()
    review = result.review
    review.update(
        interval_minutes=minutes,
        period={
            "first_day": first_day.isoformat(),
            "last_day": last_day.isoformat(),
            "days": (last_day - first_day).days + 1,
        },
        timezone=zone,
        measurement_basis=basis,
        questions=[],
        warnings=[],
        night_zeroed=0,
        daylight_rest_zeroed=0,
        frozen_invalid=0,
        standing_still=0,
        capacity_min_mw=min(ceilings.values(), default=None),
        capacity_max_mw=max(ceilings.values(), default=None),
    )
    for label in (*table.columns, answers.get("measurement_basis", "")):
        named = (
            "ac_generation"
            if re.search("inverter_ac|ac_generation", label, re.I)
            else "net_export"
            if "net_export" in label.lower()
            else ""
        )
        if named and named != basis:
            review.update(refusal_code="wrong_meter_basis", file_basis=named)
            return result
    if ceilings and max(ceilings.values()) <= 0:
        review["refusal_code"] = "zero_power_ceiling"
        return result
    options = [
        opt
        for i in indices
        if (opt := _option(table, i, times, tz, minutes, shift, ceilings, bool(exported)))
        is not None
    ]
    review["column_options"] = options
    if not options:
        raise FileRefused("incompatible_columns")
    option = (
        next((o for o in options if o["column"] == chosen), None)
        if chosen or len(options) > 1
        else options[0]
    )
    if option is None:
        review["questions"].append("column")
    elif "refusal_code" in option:
        review["refusal_code"] = option["refusal_code"]
        return result
    if last is None and not edge:
        review["questions"].append("timestamp_edge")
    lights = light_choices(sensors)
    light = next((c for c in lights if c.heading == answers.get("light_column")), None)
    if len(lights) == 1:
        light = lights[0]
    elif lights and light is None:
        review["questions"].append("light_column")
        review["light_options"] = [c.heading for c in lights]
    if option is None:
        return result
    unit = answers.get("unit") or option["inferred_unit"]
    if not unit:
        review["questions"].append("unit")
    elif unit not in [option["inferred_unit"], *option["unit_choices"]]:
        review["refusal_code"] = "no_unit_fits"
        return result
    review.update(column=option["column"], file_unit=unit, timestamp_edge=edge)
    if review["questions"]:
        return result
    index = table.columns.index(option["column"])
    grouped = _readings(
        result, table, keys, times, first, index, tz, shift, minutes, unit, cutoff, dated
    )
    _clean(result, grouped, dated, ceilings, meter, zone, latitude, longitude, edge)
    site = Site(zone, latitude, longitude)
    result.sensors = [
        series
        for column in (light, fullest_temperature(sensors))
        if column and (series := _sensor_series(whole, column, first, last, edge, site, cutoff))
    ]
    review["sensors"] = [summary(series, site) for series in result.sensors]
    return result
