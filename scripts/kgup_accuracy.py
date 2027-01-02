"""Write the aggregate figures of the public KGÜP accuracy page from one private export of days."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import openpyxl

from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.sun import daylight_hours
from pyracast.metering.market_calendar import PLAN_DEADLINE, PRICES_FINAL

ISTANBUL = ZoneInfo("Europe/Istanbul")
SETTLED = "settlement_injection"
GROUPS = ("yekdem", "other")
TOTAL = "total"
FEWEST_PLANTS = 5
# The market's first prices come at 13:30 and may still change; these are final (docs/MARKET.md).
FINAL_PRICES_OUT = time(14)
# From 2027 final prices may come after plans are due (docs/MARKET.md): then only a receipt counts.
TIMETABLE_HOLDS_UNTIL = date(2026, 12, 31)
WH_PER_KWH = 1000
# Local days have no other length: Türkiye keeps one offset all year.
HOURS = 24
# A series in the wrong unit is off by a thousand; a real one peaks near its plant's AC power.
PEAK_SHARE_OF_AC = (Fraction(1, 10), Fraction(2))
# Same limit as settled-terms learning (`in_the_dark` in settled_terms.py): shifted EPİAŞ output
# cannot judge forecast or plan.
DARK_SHARE = Fraction(1, 10)


class RefusedInputError(ValueError):
    """The private input cannot carry a public figure."""


@dataclass(frozen=True)
class Plant:
    group: str
    ac_w: int
    site: Site
    # The export has to hold every day from here on.
    first_day: date


@dataclass
class Sums:
    """Paired daylight hours of one plant in one period, energies in Wh."""

    hours: int = 0
    output_wh: int = 0
    model_error_wh: int = 0
    plan_error_wh: int = 0

    def add(self, other: Sums) -> None:
        for field in fields(self):
            setattr(self, field.name, getattr(self, field.name) + getattr(other, field.name))


type PlantSums = Mapping[int, Mapping[str, Sums]]


@dataclass(frozen=True)
class Day:
    """Hourly kWh of one plant on one local day, by hour of the day."""

    method: str
    slot: datetime
    issue: int
    issued_at: datetime
    knew_outage: bool
    # For each low-price stop laid on the forecast, when we received the final prices of the day.
    # None: we read them only later, and that they were out in time is the market's timetable.
    stop_price_receipts: tuple[datetime | None, ...]
    learned_settled: bool
    weather_proven: bool
    meter: str | None
    model: Mapping[int, int]
    plan: Mapping[int, int]
    output: Mapping[int, int]

    @property
    def series(self) -> dict[str, Mapping[int, int]]:
        return {"model": self.model, "plan": self.plan, "output": self.output}


type PlantDays = Mapping[int, Mapping[date, Day]]


@dataclass(frozen=True)
class Forecasts:
    """What all forecasts of one export have in common, from the facts of its rows."""

    method: str
    round: time
    first_issued_at: datetime
    last_issued_at: datetime
    recorded_outages: bool
    stop_prices_known_from: Counter[str]
    learned_from_settled_output: bool
    weather_arrival_proven: bool


@dataclass
class Tally:
    plants: dict[int, dict[str, Sums]]
    days: dict[date, list[Sums]]
    # Daylight hours one series lacks: left out and only counted.
    gaps: Counter[str]
    # Plant-days left out because more than a tenth of settled energy lay outside daylight.
    days_in_the_dark: dict[int, list[date]]


@dataclass(frozen=True)
class YekList:
    """EPDK's final list, which holds for one calendar year."""

    year: int
    codes: Counter[str]


def read_yek_list(path: Path) -> YekList:
    sheet = openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0]
    title, header, *rows = sheet.iter_rows(max_col=3, values_only=True)
    year = re.match(r"(20\d\d) NİHAİ YEK LİSTESİ", str(title[0]))
    if year is None or not str(header[2]).startswith("ENTSO-E Kodu"):
        raise RefusedInputError("this is not a final YEK list")
    return YekList(int(year[1]), Counter(str(row[2]).strip() for row in rows if row[2]))


def read_roster(path: Path, listed: Counter[str]) -> dict[int, Plant]:
    plants: dict[int, Plant] = {}
    codes: set[str] = set()
    with path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            number, code = int(row["plant_id"]), row["eic"].strip()
            if number in plants or code in codes or listed[code] > 1:
                raise RefusedInputError(f"plant {number} is ambiguous")
            codes.add(code)
            plants[number] = Plant(
                group="yekdem" if listed[code] else "other",
                ac_w=_ac_w(row["ac_mw"], number),
                site=Site(float(row["latitude"]), float(row["longitude"]), 0.0),
                first_day=_first_day(row["first_day"], number),
            )
    return plants


def _ac_w(text: str, number: int) -> int:
    try:
        watts = Decimal(text) * 1_000_000
    except InvalidOperation:
        raise RefusedInputError(f"plant {number} has no AC power") from None
    if not watts.is_finite() or watts <= 0 or watts != watts.to_integral_value():
        raise RefusedInputError(f"plant {number} has an invalid AC power")
    return int(watts)


def _first_day(text: str, number: int) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise RefusedInputError(f"plant {number} has no first day") from None


def _hourly_kwh(values: Any) -> dict[int, int]:
    if not isinstance(values, list) or len(values) != HOURS:
        raise RefusedInputError(f"a day has {HOURS} hours")
    if any(value is not None and (type(value) is not int or value < 0) for value in values):
        raise RefusedInputError("an hour is not a whole number of kWh")
    return {hour: value for hour, value in enumerate(values) if value is not None}


def _instant(text: Any) -> datetime:
    instant = datetime.fromisoformat(text)
    if instant.tzinfo is None:
        raise RefusedInputError(f"{text} has no time zone")
    return instant


def _price_receipt(stop: Mapping[str, Any]) -> datetime | None:
    match stop["prices_known_from"], stop["prices_known_at"]:
        case "receipt", str(received_at):
            return _instant(received_at)
        case "timetable", None:
            return None
    raise RefusedInputError("a stop does not say how the prices of its day were known")


def _day(row: Mapping[str, Any]) -> Day:
    lists = row["outages"], row["stops"]
    truths = row["learned_settled"], row["weather_proven"]
    if not (row["method"] and type(row["issue"]) is int):
        raise RefusedInputError("a day does not name its forecast")
    if not (
        all(isinstance(ids, list) for ids in lists)
        and all(isinstance(truth, bool) for truth in truths)
    ):
        raise RefusedInputError("a day does not say what its forecast knew")
    return Day(
        method=row["method"],
        slot=_instant(row["slot"]),
        issue=row["issue"],
        issued_at=_instant(row["issued_at"]),
        knew_outage=bool(row["outages"]),
        stop_price_receipts=tuple(_price_receipt(stop) for stop in row["stops"]),
        learned_settled=row["learned_settled"],
        weather_proven=row["weather_proven"],
        meter=row["meter"],
        model=_hourly_kwh(row["model"]),
        plan=_hourly_kwh(row["plan"]),
        output=_hourly_kwh(row["output"]),
    )


def read_export(path: Path) -> tuple[date, PlantDays]:
    """The local day of the export and its plant-days."""
    plants: dict[int, dict[date, Day]] = defaultdict(dict)
    try:
        export = json.loads(path.read_text(encoding="utf-8"))
        exported_on = _instant(export["exported_at"]).astimezone(ISTANBUL).date()
        for row in export["days"]:
            number, day = row["plant"], date.fromisoformat(row["day"])
            if day in plants[number]:
                raise RefusedInputError(f"plant {number} has {day} twice")
            plants[number][day] = _day(row)
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise RefusedInputError(f"the export cannot be read: {error!r}") from error
    return exported_on, plants


def _incomplete(number: int, first: date, last: date, days: Iterable[date]) -> list[str]:
    got = set(days)
    expected = {first + timedelta(days=n) for n in range(max((last - first).days, 0) + 1)}
    found = []
    if lacking := sorted(expected - got):
        count = f"{len(lacking)} day{'s' if len(lacking) > 1 else ''}"
        found.append(f"plant {number} lacks {count} from {lacking[0]}")
    if got - expected:
        found.append(f"plant {number} has days before {first}")
    return found


def check_complete(days: PlantDays, plants: Mapping[int, Plant]) -> None:
    """Names every plant and day that is missing: left out silently they would change the result.

    What to expect comes from the roster, never from the export that is checked.
    """
    last = max((day for plant_days in days.values() for day in plant_days), default=date.min)
    problems = [
        f"plant {number} is not on the roster" for number in sorted(days.keys() - plants.keys())
    ]
    for number, plant in sorted(plants.items()):
        problems += _incomplete(number, plant.first_day, last, days.get(number, {}))
    if problems:
        raise RefusedInputError("the export is not complete: " + "; ".join(problems))


def _on_the_day_before(day: date, instant: datetime, earliest: time) -> bool:
    """Whether it lies on the day before delivery, from `earliest` until plans were due."""
    local = instant.astimezone(ISTANBUL)
    return local.date() == day - timedelta(days=1) and earliest <= local.time() < PLAN_DEADLINE


def forecasts(plants: PlantDays) -> Forecasts:
    """Refuses days of several methods or rounds, which a half-finished renewal would leave."""
    records = [(day, record) for days in plants.values() for day, record in days.items()]
    methods = {record.method for _, record in records}
    rounds = {record.slot.astimezone(ISTANBUL).time() for _, record in records}
    if len(methods) != 1 or len(rounds) != 1:
        raise RefusedInputError(f"mixed forecasts: {sorted(methods)}, {sorted(map(str, rounds))}")
    [method], [at] = methods, rounds
    if not all(_on_the_day_before(day, record.slot, time.min) for day, record in records):
        raise RefusedInputError("a forecast is not from before the plan of its day was due")
    # Apart from the round: a stop may be laid on a forecast made with the weather of the morning.
    stops = [(day, receipt) for day, record in records for receipt in record.stop_price_receipts]
    for day, receipt in stops:
        if receipt is None:
            if day > TIMETABLE_HOLDS_UNTIL:
                raise RefusedInputError(
                    f"the timetable does not prove the prices of a stop on {day}"
                )
        elif not _on_the_day_before(day, receipt, FINAL_PRICES_OUT):
            raise RefusedInputError(
                f"the final prices of a stop on {day} were not known in time: {receipt}"
            )
    if len({record.issue for _, record in records}) != len(records):
        raise RefusedInputError("one forecast stands for two days")
    return Forecasts(
        method=method,
        round=at,
        first_issued_at=min(record.issued_at for _, record in records),
        last_issued_at=max(record.issued_at for _, record in records),
        recorded_outages=any(record.knew_outage for _, record in records),
        stop_prices_known_from=Counter(
            "timetable" if receipt is None else "receipt" for _, receipt in stops
        ),
        learned_from_settled_output=any(record.learned_settled for _, record in records),
        weather_arrival_proven=all(record.weather_proven for _, record in records),
    )


def _light_hours(site: Site, days: Iterable[date]) -> dict[date, list[int]]:
    """Local hours of each day with the sun up, by the daylight rule of the forecast method."""
    ordered = sorted(days)
    midnights = [
        datetime.combine(day, time(), ISTANBUL).astimezone(UTC).replace(tzinfo=None)
        for day in ordered
    ]
    starts = np.array(midnights, "datetime64[s]")[:, None] + np.arange(HOURS) * np.timedelta64(
        1, "h"
    )
    light = daylight_hours(site, starts.ravel()).reshape(starts.shape)
    return {day: np.flatnonzero(row).tolist() for day, row in zip(ordered, light, strict=True)}


def _paired(day: Day, hours: Iterable[int]) -> Sums:
    sums = Sums()
    for hour in hours:
        if hour in day.model and hour in day.plan and hour in day.output:
            output = day.output[hour]
            sums.add(
                Sums(
                    1,
                    output * WH_PER_KWH,
                    abs(day.model[hour] - output) * WH_PER_KWH,
                    abs(day.plan[hour] - output) * WH_PER_KWH,
                )
            )
    return sums


def _in_the_dark(output: Mapping[int, int], daylight: Sequence[int]) -> bool:
    lit = set(daylight)
    dark = sum(kwh for hour, kwh in output.items() if hour not in lit)
    return dark > DARK_SHARE * sum(output.values())


def tally(days: PlantDays, plants: Mapping[int, Plant]) -> Tally:
    result = Tally(
        defaultdict(lambda: defaultdict(Sums)),
        defaultdict(list),
        Counter(),
        defaultdict(list),
    )
    for number, plant_days in days.items():
        light = _light_hours(plants[number].site, plant_days)
        for day, record in plant_days.items():
            for name, series in record.series.items():
                result.gaps[name] += sum(hour not in series for hour in light[day])
            sums = _paired(record, light[day])
            if not sums.hours:
                continue
            if record.meter != SETTLED:
                raise RefusedInputError(f"the output of {day} is not settled: {record.meter!r}")
            if _in_the_dark(record.output, light[day]):
                result.days_in_the_dark[number].append(day)
                continue
            month = f"{day:%Y-%m}"
            for period in (month, TOTAL):
                result.plants[number][period].add(sums)
            result.days[day].append(sums)
        if number in result.plants:
            _check_units(number, plants[number], plant_days.values())
    return result


def _check_units(number: int, plant: Plant, days: Iterable[Day]) -> None:
    low, high = PEAK_SHARE_OF_AC
    peaks: Counter[str] = Counter()
    for day in days:
        for name, series in day.series.items():
            peaks[name] = max(peaks[name], *series.values(), 0)
    for name, peak in peaks.items():
        if not low <= Fraction(peak * WH_PER_KWH, plant.ac_w) <= high:
            raise RefusedInputError(f"plant {number}: {name} does not fit its AC power")


def _share(error_wh: int, sums: Sums, plant: Plant) -> Fraction:
    return Fraction(error_wh, sums.hours * plant.ac_w)


def _members(compared: PlantSums, plants: Mapping[int, Plant], group: str, period: str) -> set[int]:
    return {n for n, periods in compared.items() if plants[n].group == group and period in periods}


def _energies(rows: Sequence[Sums]) -> dict[str, int]:
    return {
        "plants": len(rows),
        "output_wh": sum(row.output_wh for row in rows),
        "model_error_wh": sum(row.model_error_wh for row in rows),
        "plan_error_wh": sum(row.plan_error_wh for row in rows),
    }


def _cell(chosen: Sequence[tuple[Plant, Sums]]) -> dict[str, float]:
    return {
        **_energies([sums for _, sums in chosen]),
        # Error / (AC power x paired hours), added over plants. Divided by `plants` it is the mean.
        "model_error_shares": float(sum(_share(s.model_error_wh, s, p) for p, s in chosen)),
        "plan_error_shares": float(sum(_share(s.plan_error_wh, s, p) for p, s in chosen)),
    }


def small_groups(compared: PlantSums, plants: Mapping[int, Plant]) -> list[str]:
    """Published figures of fewer than five plants, too few to say something about a group."""
    periods = {period for sums in compared.values() for period in sums}
    counts = {
        f"{group} {period}": len(_members(compared, plants, group, period))
        for group in GROUPS
        for period in sorted(periods)
    }
    return [f"{label}: {count}" for label, count in counts.items() if count < FEWEST_PLANTS]


def _check_year(days: Iterable[date], year: int) -> None:
    if any(day.year != year for day in days):
        raise RefusedInputError(f"the YEK list of {year} does not cover every day")


def figures(result: Tally, plants: Mapping[int, Plant]) -> dict[str, Any]:
    compared = result.plants
    daily = []
    period_days: dict[str, list[date]] = defaultdict(list)
    for day, rows in sorted(result.days.items()):
        if len(rows) < FEWEST_PLANTS:
            raise RefusedInputError(f"fewer than five plants: {day}: {len(rows)}")
        daily.append({"day": day.isoformat(), **_energies(rows)})
        period_days[f"{day:%Y-%m}"].append(day)
        period_days[TOTAL].append(day)
    periods = {}
    for period, days in period_days.items():
        entry: dict[str, Any] = {
            "first_day": min(days).isoformat(),
            "last_day": max(days).isoformat(),
        }
        for group in GROUPS:
            chosen = [
                (plants[n], compared[n][period])
                for n in sorted(_members(compared, plants, group, period))
            ]
            entry[group] = _cell(chosen)
            if period == TOTAL:
                leads = [sums.plan_error_wh - sums.model_error_wh for _, sums in chosen]
                entry[group]["model_closer"] = sum(lead > 0 for lead in leads)
        periods[period] = entry
    total = periods.pop(TOTAL)
    return {
        "total": total,
        "months": [{"month": month, **entry} for month, entry in periods.items()],
        "days": daily,
        "plant_days": sum(map(len, result.days.values())),
        "daylight_hours": sum(sums[TOTAL].hours for sums in compared.values()),
    }


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(path: Path, content: object) -> None:
    text = json.dumps(content, indent=4, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, required=True, help="plant-days with their facts")
    parser.add_argument(
        "--roster", type=Path, required=True, help="plants with place, AC power, first day"
    )
    parser.add_argument("--excluded", type=Path, required=True, help="plants left out, by stage")
    parser.add_argument("--yek-list", type=Path, required=True, help="final YEK list of EPDK, xlsx")
    parser.add_argument("--evidence", type=Path, required=True, help="private, never in git")
    parser.add_argument("--out", type=Path, required=True)
    options = parser.parse_args(arguments)

    yek_list = read_yek_list(options.yek_list)
    plants = read_roster(options.roster, yek_list.codes)
    exported_on, days = read_export(options.export)
    check_complete(days, plants)
    common = forecasts(days)
    result = tally(days, plants)
    _check_year(result.days, yek_list.year)
    if too_small := small_groups(result.plants, plants):
        raise RefusedInputError("fewer than five plants: " + "; ".join(too_small))
    with options.excluded.open(encoding="utf-8", newline="") as stream:
        left_out = sum(row["stage"] == "candidate" for row in csv.DictReader(stream))
    _write(
        options.evidence,
        {
            "forecasts": {
                "round": f"{common.round:%H:%M} of the day before",
                "first_issued_at": common.first_issued_at.astimezone(UTC).isoformat(),
                "last_issued_at": common.last_issued_at.astimezone(UTC).isoformat(),
                "stop_prices_known_from": dict(sorted(common.stop_prices_known_from.items())),
            },
            "sha256": {
                name: _digest(path)
                for name, path in (
                    ("export", options.export),
                    ("roster", options.roster),
                    ("excluded", options.excluded),
                    ("yek_list", options.yek_list),
                    ("generator", Path(__file__)),
                )
            },
            "left_out": dict(sorted(result.gaps.items())),
            "never_compared": sorted(plants.keys() - result.plants.keys()),
            "days_in_the_dark": {
                number: [day.isoformat() for day in sorted(dark_days)]
                for number, dark_days in sorted(result.days_in_the_dark.items())
            },
            "groups": {number: plant.group for number, plant in sorted(plants.items())},
            "plants": {
                number: {period: asdict(sums) for period, sums in sorted(periods.items())}
                for number, periods in sorted(result.plants.items())
            },
        },
    )
    _write(
        options.out,
        {
            "calculated_on": exported_on.isoformat(),
            "method": common.method,
            "after_prices": common.round >= PRICES_FINAL,
            "low_price_stops": bool(common.stop_prices_known_from),
            "learned_from_settled_output": common.learned_from_settled_output,
            "recorded_outages": common.recorded_outages,
            "weather_arrival_proven": common.weather_arrival_proven,
            "yek_list_year": yek_list.year,
            "plants_with_public_output": len(plants) + left_out,
            "output_in_the_dark": {
                "plants": len(result.days_in_the_dark),
                "days": sum(len(dark_days) for dark_days in result.days_in_the_dark.values()),
            },
            **figures(result, plants),
        },
    )


if __name__ == "__main__":
    main()
