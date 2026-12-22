import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from statistics import median, median_low
from typing import Any, cast
from zoneinfo import ZoneInfo

from pyracast.energy import (
    ZERO_ENERGY_MWH,
    EnergyInputUnit,
    interval_energy_to_mwh,
    quantize_interval_energy_mwh,
)
from pyracast.plants.capacity import Row, in_force
from pyracast.plants.forecasting import power_ceiling_mw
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
    unguarded,
)
from pyracast.plants.production_import_slots import MINUTE, Slot, read_slots
from pyracast.plants.reading_checks import (
    HOUR,
    DayConditions,
    day_conditions,
    held_by_logger,
    judge_readings,
    mean_power_mw,
    produced_nothing,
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

UNITS = ("kW", "MW", "kWh", "MWh")
ENERGY_UNITS = ("kWh", "MWh")
NAMED_DAYS = 3
DAY = timedelta(days=1)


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

    @property
    def length(self) -> timedelta:
        return self.ends_at - self.starts_at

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
            covered: dict[datetime, timedelta] = defaultdict(timedelta)
            for row in self.rows:
                if row.quality == "valid" and row.record not in refused:
                    covered[row.starts_at.replace(minute=0)] += row.length
            self.review["incomplete_hours"] = self.hours - sum(
                length == HOUR for length in covered.values()
            )
        self.review["refused_by_reason"] = dict(Counter(r.reason for r in self.refused))
        self.review["refused"] = len(self.refused)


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


def _usual_peak(daily: dict[date, list[float]]) -> float:
    peaks = [max(day) for day in daily.values() if min(day) != max(day)]
    if not peaks:
        peaks = [max(day) for day in daily.values()]
    return _percentile(peaks, 0.95) if peaks else 0


def _option(
    table: Table,
    index: int,
    slots: list[Slot | str],
    zone: ZoneInfo,
    ceilings: dict[date, float],
    explicit: bool,
) -> dict[str, Any] | None:
    label = table.columns[index]
    header = _unit(label)
    as_power: dict[date, list[float]] = defaultdict(list)
    as_energy: dict[date, list[float]] = defaultdict(list)
    best = None
    samples: list[str] = []
    count = 0
    for record, slot in zip(table.rows, slots, strict=True):
        try:
            value = float(number(record.cells[index], table.decimal_comma))
        except RowRefusedError:
            continue
        raw = record.text(index)
        count += 1
        if len(samples) < 3:
            samples.append(raw)
        if isinstance(slot, Slot):
            day = slot.starts_at.astimezone(zone).date()
            if ceilings.get(day, 0) > 0:
                share = value / ceilings[day]
                as_power[day].append(share)
                as_energy[day].append(share * 60 / slot.minutes)
            if best is None or value > best[0]:
                best = value, slot, raw
    if not count and not header:
        return None
    example = {}
    if best:
        _, slot, raw = best
        length = slot.minutes * MINUTE
        example = {"raw": f"{slot.stamp.astimezone(zone):%H:%M}", "value": raw}
        for edge, start in (("start", slot.stamp), ("end", slot.stamp - length)):
            example[edge] = (
                f"{start.astimezone(zone):%H:%M}\u2013{(start + length).astimezone(zone):%H:%M}"
            )
    result: dict[str, Any] = {
        "column": label,
        "non_empty": count,
        "samples": samples,
        "example_producing_row": example,
        "inferred_unit": "",
        "unit_choices": [],
    }
    power, energy = _usual_peak(as_power), _usual_peak(as_energy)
    ratios = (
        {
            u: float(
                interval_energy_to_mwh(
                    Decimal(str(energy if u in ENERGY_UNITS else power)),
                    cast(EnergyInputUnit, u),
                    60,
                )
            )
            for u in UNITS
        }
        if isfinite(power) and isfinite(energy)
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
    slots: list[Slot | str],
    first: int,
    index: int,
    zone: ZoneInfo,
    unit: str,
    cutoff: datetime,
    capacities: dict[date, Row],
) -> dict[date, list[Reading]]:
    groups: dict[datetime, list[Reading]] = defaultdict(list)
    supplied: dict[datetime, Slot] = {}
    for record, slot in zip(table.rows, slots, strict=True):
        raw = record.text(index)
        label = record.text(first)
        try:
            if isinstance(slot, str):
                raise RowRefusedError(slot)
            start, finish = slot.starts_at, slot.ends_at
            day = start.astimezone(zone).date()
            if (
                not aligned(start, finish, zone, SUPPORTED_INTERVAL_MINUTES)
                or (finish - timedelta(microseconds=1)).astimezone(zone).date() != day
            ):
                raise RowRefusedError("off_grid_timestamp")
            if finish > cutoff:
                raise RowRefusedError("interval_not_ended")
            if day not in capacities:
                raise RowRefusedError("uncovered_capacity_date")
            supplied[start] = slot
            quality, source = _quality(record, keys)
            parsed = number(record.cells[index], table.decimal_comma)
            try:
                value = quantize_interval_energy_mwh(
                    parsed, cast(EnergyInputUnit, unit), slot.minutes, allow_negative=True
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
        begin, end = min(supplied).astimezone(zone).date(), max(supplied).astimezone(zone).date()
        result.review["gap_intervals"] = _gaps(supplied.values(), begin, end, zone)
        result.hours = _between(begin, end + DAY, zone) // HOUR
    return days


def _between(first: date, last: date, zone: ZoneInfo) -> timedelta:
    start, end = (datetime.combine(day, time(), zone).astimezone(UTC) for day in (first, last))
    return end - start


def _gaps(slots: Iterable[Slot], first: date, last: date, zone: ZoneInfo) -> int:
    """Missing intervals, counted at the step of their day; an empty day has the usual step."""
    days: dict[date, list[int]] = defaultdict(list)
    for slot in slots:
        days[slot.starts_at.astimezone(zone).date()].append(slot.minutes)
    usual = Counter(n for lengths in days.values() for n in lengths).most_common(1)[0][0]
    empty = _between(first, last + DAY, zone)
    gaps = 0
    for day, lengths in days.items():
        whole = _between(day, day + DAY, zone)
        empty -= whole
        gaps += (whole - sum(lengths) * MINUTE) // (min(lengths) * MINUTE)
    return gaps + empty // (usual * MINUTE)


def _offset(rows: list[Reading], ceiling: float, noon: datetime) -> float | None:
    values = [mean_power_mw(row) for row in rows]
    read = sum((row.length for row in rows), timedelta())
    floor = max(0.0, _percentile(values.copy(), 0.1)) if read >= 18 * HOUR else 0.0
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


def _clean(
    result: Analysis,
    days: dict[date, list[Reading]],
    conditions: dict[date, DayConditions],
    edge: str,
) -> None:
    review = result.review
    offsets: list[float] = []
    steps: list[int] = []
    for day, rows in days.items():
        if not conditions[day].solar_only:
            offsets = []
            break
        daylight, ceiling = conditions[day].daylight, conditions[day].ceiling_mw
        if daylight and ceiling > 0:
            begin, end = daylight[0][0], daylight[-1][1]
            offset = _offset(rows, ceiling, begin + (end - begin) / 2)
            if offset is not None:
                offsets.append(offset)
                steps.append(rows[0].length // MINUTE)
    if len(offsets) >= 3:
        delta = median(offsets)
        review["offset_minutes"] = round(delta)
        if abs(delta) >= 60:
            review["refusal_code"] = "sun_offset_exceeded"
            return
        if abs(delta) >= 45:
            review["warnings"].append("sun_offset_warning")
        minutes = median_low(steps)
        opposite = delta + (minutes if edge == "end" else -minutes)
        if edge and abs(delta) >= 20 and abs(delta) - abs(opposite) >= minutes / 2:
            review["warnings"].append("timestamp_edge_sun_mismatch")
    else:
        review["warnings"].append("sun_check_skipped")
    held = held_by_logger(days, conditions)
    found: dict[str, list[date]] = defaultdict(list)
    cleaned = {
        day: _without_negatives_and_night_output(result, rows, conditions[day], found)
        for day, rows in days.items()
    }
    judgement = judge_readings(cleaned, conditions, held)
    review["standing_still"] = judgement.standing_still
    if judgement.plateau:
        review["warnings"].append("plateau")
    for day, rows in cleaned.items():
        for row in rows:
            if fault := judgement.faults.get(row.starts_at):
                row.quality = "invalid"
                found[fault].append(day)
        if produced_nothing(rows, conditions[day]):
            found["no_production"].append(day)
        result.rows.extend(rows)
    review["findings"] = {kind: named_days(dates) for kind, dates in found.items()}
    result.count_refusals()


def _without_negatives_and_night_output(
    result: Analysis, rows: list[Reading], condition: DayConditions, found: dict[str, list[date]]
) -> list[Reading]:
    """Zero solar nights and small negatives, and refuse the larger negatives."""
    review = result.review
    kept = []
    for row in rows:
        solar_night = condition.solar_only and condition.is_dark(row)
        if solar_night and row.quality == "valid" and row.energy_mwh != 0:
            power = mean_power_mw(row)
            if power > 0 and not within_standing_power(power, condition.capacity):
                found["night_output"].append(row.day)
            row.energy_mwh = ZERO_ENERGY_MWH
            review["night_zeroed"] += 1
        elif float(row.energy_mwh) < -0.005 * condition.ceiling_mw * (row.length / HOUR):
            result.refused.append(row.refusal("below_zero"))
            continue
        elif row.energy_mwh < 0:
            row.energy_mwh = ZERO_ENERGY_MWH
            review["daylight_rest_zeroed"] += 1
        kept.append(row)
    return kept


def named_days(dates: Sequence[date]) -> dict[str, Any]:
    days = sorted(set(dates))
    return {
        "count": len(dates),
        "days": len(days),
        "first_days": [day.isoformat() for day in days[:NAMED_DAYS]],
    }


def _is_empty(table: Table, index: int) -> bool:
    return not any(record.text(index).strip() for record in table.rows)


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
        slots = read_slots(measured, ZoneInfo(site.timezone), first, last, edge)
    except FileRefused:
        return None
    values = (value for _, value in samples)
    return read_series(column, zip(slots, values, strict=True), site, cutoff)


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
    written = [
        "" if key in {"quality", "source"} and _is_empty(table, i) else key
        for i, key in enumerate(keys)
    ]
    exported = [i for i, key in enumerate(keys) if key in {"kWh", "MWh"}]
    indices = exported or [i for i in range(len(keys)) if i not in others]
    chosen = answers.get("column")
    if sensors:
        table = _with_production(table, indices, chosen)
    edge = answers.get("timestamp_edge", "") if last is None else ""
    slots = read_slots(table, tz, first, last, edge)
    read = [slot for slot in slots if isinstance(slot, Slot)]
    days = {slot.starts_at.astimezone(tz).date() for slot in read}
    lengths = sorted({slot.minutes for slot in read})
    first_day, last_day = min(days), max(days)
    dated = {d: row for d in days if (row := in_force(capacities, d)) is not None}
    ceilings = {d: power_ceiling_mw(meter, row) for d, row in dated.items()}
    result = Analysis()
    review = result.review
    review.update(
        interval_minutes=lengths[0] if len(lengths) == 1 else None,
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
        standing_still=0,
        findings={},
        capacity_min_mw=min(ceilings.values(), default=None),
        capacity_max_mw=max(ceilings.values(), default=None),
    )
    if len(lengths) > 1:
        review["interval_lengths"] = lengths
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
        if (opt := _option(table, i, slots, tz, ceilings, bool(exported))) is not None
    ]
    options = [o for o in options if o["non_empty"]] or options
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
    grouped = _readings(result, table, written, slots, first, index, tz, unit, cutoff, dated)
    conditions = day_conditions(
        meter, {day: dated[day] for day in grouped}, zone, latitude, longitude
    )
    _clean(result, grouped, conditions, edge)
    site = Site(zone, latitude, longitude)
    result.sensors = [
        series
        for column in (light, fullest_temperature(sensors))
        if column and (series := _sensor_series(whole, column, first, last, edge, site, cutoff))
    ]
    review["sensors"] = [summary(series, site) for series in result.sensors]
    return result
