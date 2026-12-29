import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from statistics import median_low
from typing import Literal, cast
from zoneinfo import ZoneInfo

from pyracast.energy import (
    ZERO_ENERGY_MWH,
    EnergyInputUnit,
    interval_energy_to_mwh,
    quantize_interval_energy_mwh,
)
from pyracast.plants.capacity import Row, in_force
from pyracast.plants.forecasting import power_ceiling_mw
from pyracast.plants.models import MeasurementBasis
from pyracast.plants.production_changes import PLAUSIBLE_CAPACITY_FACTOR
from pyracast.plants.production_import_clock import (
    WARNED_MINUTES,
    TimeShift,
    daylight_sample,
    time_shift,
)
from pyracast.plants.production_import_columns import heading_keys, time_columns
from pyracast.plants.production_import_reader import (
    QUALITIES,
    SOURCES,
    FileRefused,
    Record,
    RowRefusedError,
    Table,
    plain,
    unguarded,
)
from pyracast.plants.production_import_review import (
    ColumnOption,
    FindingKind,
    Findings,
    NamedDays,
    ProducingRow,
    Review,
    ShownWarning,
)
from pyracast.plants.production_import_slots import (
    MINUTE,
    Slot,
    read_slots,
    refuse_unsupported_steps,
)
from pyracast.plants.reading_checks import (
    HOUR,
    DayConditions,
    Fault,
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

UNITS: tuple[EnergyInputUnit, ...] = ("kW", "MW", "kWh", "MWh")
ENERGY_UNITS = ("kWh", "MWh")
NAMED_DAYS = 3
DAY = timedelta(days=1)
# kWh is also written kW/h, kW·h, kW-h, kW h or kW saat.
_ENERGY_UNIT = re.compile(r"(?<![a-z])(k|M)W\s*[/\u00b7.*-]?\s*(?:h|saat)(?![a-z])", re.I)
_POWER_UNIT = re.compile(r"(?<![a-z])(k|M)W(?![a-z])", re.I)
_GAP_MARK = re.compile(r"[-\u2013\u2014]*|nan|null|#?n/?a", re.I)
_REFUSED_FAULTS = {
    Fault.ABOVE_CAPACITY: "exceeds_capacity",
    Fault.SPIKE: "spike",
    Fault.FROZEN: "frozen",
}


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
    status_stated: bool = False
    # The energy that one step of the last written digit stands for.
    last_digit_mwh: Decimal = ZERO_ENERGY_MWH

    @property
    def length(self) -> timedelta:
        return self.ends_at - self.starts_at

    def refusal(self, reason: str) -> Refusal:
        return Refusal(self.record, self.stamp, self.value, reason)


@dataclass(slots=True)
class Analysis:
    review: Review = field(default_factory=Review)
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


def _unit(header: str) -> EnergyInputUnit | Literal[""]:
    if energy := _ENERGY_UNIT.search(header):
        return "kWh" if energy[1].lower() == "k" else "MWh"
    if power := _POWER_UNIT.search(header):
        return "kW" if power[1].lower() == "k" else "MW"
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


def _clocks(start: datetime, end: datetime, zone: ZoneInfo) -> str:
    return f"{start.astimezone(zone):%H:%M}\u2013{end.astimezone(zone):%H:%M}"


def _option(
    table: Table,
    slots: list[Slot | str],
    index: int,
    zone: ZoneInfo,
    ceilings: dict[date, float],
    explicit: bool,
) -> ColumnOption | None:
    label = table.columns[index]
    if table.holds_formulas(index):
        # Its values are unknown, so nothing says that it is not the production.
        return {
            "column": label,
            "non_empty": 0,
            "samples": [],
            "example_producing_row": {},
            "inferred_unit": "",
            "unit_choices": [],
            "fits_capacity": True,
            "refusal_code": "formula_column",
        }
    header = _unit(label)
    as_power: dict[date, list[float]] = defaultdict(list)
    as_energy: dict[date, list[float]] = defaultdict(list)
    best = None
    samples: list[str] = []
    count = 0
    for record, slot, written in zip(table.rows, slots, table.numbers(index), strict=True):
        if isinstance(written, str):
            continue
        value = float(written)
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
    example: ProducingRow = {}
    if best:
        _, slot, raw = best
        length = slot.minutes * MINUTE
        example = {
            "raw": f"{slot.stamp.astimezone(zone):%H:%M}",
            "value": raw,
            "start": _clocks(slot.stamp, slot.stamp + length, zone),
            "end": _clocks(slot.stamp - length, slot.stamp, zone),
        }
    result: ColumnOption = {
        "column": label,
        "non_empty": count,
        "samples": samples,
        "example_producing_row": example,
        "inferred_unit": "",
        "unit_choices": [],
        "fits_capacity": False,
    }
    power, energy = _usual_peak(as_power), _usual_peak(as_energy)
    ratios = (
        {
            u: float(
                interval_energy_to_mwh(
                    Decimal(str(energy if u in ENERGY_UNITS else power)),
                    u,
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
        quality = QUALITIES.get(plain(record.text(keys.index("quality"))), "")
        if quality == "mixed":
            raise RowRefusedError("mixed_status")
    if "source" in keys:
        source = unguarded(record.text(keys.index("source"))).strip()
        source = SOURCES.get(plain(source), source)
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
    for record, slot, number in zip(table.rows, slots, table.numbers(index), strict=True):
        raw = record.text(index)
        label = record.text(first)
        try:
            if isinstance(slot, str):
                raise RowRefusedError(slot)
            start, finish = slot.starts_at, slot.ends_at
            day = start.astimezone(zone).date()
            if (
                not slot.on_grid(zone)
                or (finish - timedelta(microseconds=1)).astimezone(zone).date() != day
            ):
                raise RowRefusedError("off_grid_timestamp")
            if finish > cutoff:
                raise RowRefusedError("interval_not_ended")
            if day not in capacities:
                raise RowRefusedError("uncovered_capacity_date")
            supplied[start] = slot
            quality, source = _quality(record, keys)
            if isinstance(number, str):
                raise RowRefusedError(number)
            try:
                value = quantize_interval_energy_mwh(
                    number, cast(EnergyInputUnit, unit), slot.minutes, allow_negative=True
                )
            except ValueError as exc:
                raise RowRefusedError("below_zero" if number < 0 else "exceeds_capacity") from exc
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
                    status_stated="quality" in keys,
                    last_digit_mwh=interval_energy_to_mwh(
                        Decimal(1).scaleb(cast(int, number.as_tuple().exponent)),
                        cast(EnergyInputUnit, unit),
                        slot.minutes,
                    ),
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


def _judge_times(review: Review, shift: TimeShift | None, step_minutes: int, edge: str) -> None:
    if shift is None:
        review["warnings"].append("sun_check_skipped")
        return
    review["offset_minutes"] = round(shift.minutes)
    if shift.periods:
        review["offset_periods"] = [
            {"first_day": first.isoformat(), "last_day": last.isoformat()}
            for first, last in shift.periods
        ]
    if shift.refused:
        review["refusal_code"] = "sun_offset_exceeded"
        return
    late = abs(shift.minutes)
    if late >= WARNED_MINUTES:
        review["warnings"].append("sun_offset_warning")
    opposite = shift.minutes + (step_minutes if edge == "end" else -step_minutes)
    if edge and not shift.periods and late >= 20 and late - abs(opposite) >= step_minutes / 2:
        review["warnings"].append("timestamp_edge_sun_mismatch")


def _clean(
    result: Analysis,
    days: dict[date, list[Reading]],
    conditions: dict[date, DayConditions],
    edge: str,
    site: Site,
) -> None:
    review = result.review
    steps = [rows[0].length // MINUTE for rows in days.values()]
    _judge_times(
        review, time_shift(days, conditions, site), median_low(steps) if steps else 0, edge
    )
    if "refusal_code" in review:
        return
    held = held_by_logger(days, conditions)
    found: dict[FindingKind, list[date]] = defaultdict(list)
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
                result.refused.append(row.refusal(_REFUSED_FAULTS[fault]))
                found[fault.value].append(day)
            else:
                result.rows.append(row)
        if produced_nothing(rows, conditions[day]):
            found["no_production"].append(day)
    review["findings"] = cast(Findings, {kind: named_days(dates) for kind, dates in found.items()})
    result.count_refusals()


def _without_negatives_and_night_output(
    result: Analysis,
    rows: list[Reading],
    condition: DayConditions,
    found: dict[FindingKind, list[date]],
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


def named_days(dates: Sequence[date]) -> NamedDays:
    days = sorted(set(dates))
    return {
        "count": len(dates),
        "days": len(days),
        "first_days": [day.isoformat() for day in days[:NAMED_DAYS]],
    }


def warnings_shown(review: Review) -> list[ShownWarning]:
    return [
        warning
        for warning in review["warnings"]
        if warning == "sun_offset_warning" or warning == "timestamp_edge_sun_mismatch"
    ]


def asks_nothing_new(confirmed: Review, review: Review) -> bool:
    """Whether a second reading leaves a person nothing to see that the confirmed one lacked."""
    return (
        not review.get("refusal_code")
        and not review["questions"]
        and set(warnings_shown(review)) <= set(warnings_shown(confirmed))
        and review["refused"] <= confirmed["refused"]
        and review["file_unit"] == confirmed["file_unit"]
    )


def _is_empty(table: Table, index: int) -> bool:
    return not any(record.text(index).strip() for record in table.rows)


def _states_status(table: Table, index: int) -> bool:
    """Whether a column speaks of the plant; a historian's own codes say nothing about it."""
    return any(plain(record.text(index)) in QUALITIES for record in table.rows)


def _has_number(table: Table, index: int) -> bool:
    return any(isinstance(number, Decimal) for number in table.numbers(index))


def _with_production(table: Table, candidates: list[int], chosen: str | None) -> Table:
    """Leave out rows without production, such as quarters of light beside hourly production."""
    numeric = [i for i in candidates if _has_number(table, i)]
    producing = (
        [i for i in numeric if table.columns[i] == chosen]
        or [i for i in numeric if _unit(table.columns[i])]
        or numeric
    )
    rows = [
        record
        for record in table.rows
        if any(not _GAP_MARK.fullmatch(record.text(i).strip()) for i in producing)
    ]
    return replace(table, rows=rows) if rows else table


def _rows_of_column(
    table: Table,
    slots: list[Slot | str],
    index: int,
    zone: ZoneInfo,
    first: int,
    last: int | None,
    edge: str,
) -> tuple[Table, list[Slot | str]]:
    """The rows a column fills, read at its own step, such as hourly energy beside quarters."""
    own = _with_production(table, [index], None)
    if len(own.rows) == len(table.rows):
        return table, slots
    try:
        return own, read_slots(own, zone, first, last, edge)
    except FileRefused:
        return table, slots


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


def analyse_file(  # noqa: C901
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
    keys = heading_keys(table)
    times = time_columns(table, keys, tz)
    table = whole = times.table
    first, last = times.first, times.last
    sensors = sensor_columns(table)
    described = {i for i, key in enumerate(keys) if key in {"quality", "source", "timezone"}}
    spoken_for = {first, last, times.hour, *described} - {None}
    others = spoken_for | {column.index for column in sensors}
    if len(others) == len(keys):
        # Without another column the file may hold production under an unusual heading.
        sensors, others = [], spoken_for
    written = [
        ""
        if (key == "quality" and not _states_status(table, i))
        or (key == "source" and _is_empty(table, i))
        else key
        for i, key in enumerate(keys)
    ]
    exported = [i for i, key in enumerate(keys) if key in {"kWh", "MWh"}]
    indices = exported or [i for i in range(len(keys)) if i not in others]
    chosen = answers.get("column")
    table = _with_production(table, indices, chosen)
    edge = answers.get("timestamp_edge", "") if last is None else ""
    slots = read_slots(table, tz, first, last, edge)
    read = [slot for slot in slots if isinstance(slot, Slot)]
    if last is None:
        refuse_unsupported_steps(read, tz)
    days = {slot.starts_at.astimezone(tz).date() for slot in read}
    lengths = sorted({s.minutes for s in read if s.on_grid(tz)} or {s.minutes for s in read})
    first_day, last_day = min(days), max(days)
    dated = {d: row for d in days if (row := in_force(capacities, d)) is not None}
    ceilings = {d: power_ceiling_mw(meter, row) for d, row in dated.items()}
    result = Analysis()
    review = result.review
    review.update(
        {
            "interval_minutes": lengths[0] if len(lengths) == 1 else None,
            "period": {
                "first_day": first_day.isoformat(),
                "last_day": last_day.isoformat(),
                "days": (last_day - first_day).days + 1,
            },
            "timezone": zone,
            "measurement_basis": basis,
            "questions": [],
            "warnings": [],
            "night_zeroed": 0,
            "daylight_rest_zeroed": 0,
            "standing_still": 0,
            "findings": {},
            "capacity_min_mw": min(ceilings.values(), default=None),
            "capacity_max_mw": max(ceilings.values(), default=None),
        }
    )
    if len(lengths) > 1:
        review["interval_lengths"] = lengths
    for label in (*table.columns, answers.get("measurement_basis", "")):
        named = (
            MeasurementBasis.AC_GENERATION
            if re.search("inverter_ac|ac_generation", label, re.I)
            else MeasurementBasis.NET_EXPORT
            if "net_export" in label.lower()
            else None
        )
        if named and named != basis:
            review.update({"refusal_code": "wrong_meter_basis", "file_basis": named})
            return result
    if ceilings and max(ceilings.values()) <= 0:
        review["refusal_code"] = "zero_power_ceiling"
        return result
    options = [
        opt
        for i in indices
        if (
            opt := _option(
                *_rows_of_column(table, slots, i, tz, first, last, edge),
                i,
                tz,
                ceilings,
                bool(exported),
            )
        )
        is not None
    ]
    options = [
        o for o in options if o["non_empty"] or o.get("refusal_code") == "formula_column"
    ] or options
    review["column_options"] = options
    if not options:
        raise FileRefused("no_production_column")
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
    review.update({"column": option["column"], "file_unit": unit, "timestamp_edge": edge})
    index = table.columns.index(option["column"])
    site = Site(zone, latitude, longitude)
    explicit = last is not None
    if review["questions"]:
        preview_unit = unit or (option["unit_choices"][0] if option["unit_choices"] else "")
        if preview_unit:
            preview_grouped = _readings(
                Analysis(), table, written, slots, first, index, tz, preview_unit, cutoff, dated
            )
            preview_conditions = day_conditions(
                meter, {day: dated[day] for day in preview_grouped}, zone, latitude, longitude
            )
            preview_edge: Literal["start", "end", ""] = (
                "" if explicit else cast(Literal["start", "end"], edge or "start")
            )
            if sample := daylight_sample(
                preview_grouped,
                preview_conditions,
                zone,
                explicit=explicit,
                base_edge=preview_edge,
                unit_known=bool(unit),
            ):
                review["daylight_sample"] = sample
        return result
    grouped = _readings(result, table, written, slots, first, index, tz, unit, cutoff, dated)
    conditions = day_conditions(
        meter, {day: dated[day] for day in grouped}, zone, latitude, longitude
    )
    sample = daylight_sample(
        grouped,
        conditions,
        zone,
        explicit=explicit,
        base_edge="" if explicit else cast(Literal["start", "end"], edge),
        unit_known=True,
    )
    _clean(result, grouped, conditions, edge, site)
    if "refusal_code" not in review and sample is not None:
        review["daylight_sample"] = sample
    result.sensors = [
        series
        for column in (light, fullest_temperature(sensors))
        if column and (series := _sensor_series(whole, column, first, last, edge, site, cutoff))
    ]
    review["sensors"] = [summary(series, site) for series in result.sensors]
    return result
