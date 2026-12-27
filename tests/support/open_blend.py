import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from math import cos, pi
from pathlib import Path
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

import numpy as np

from pyracast.forecast_method.chain import ArrayInService, LayoutInService
from pyracast.forecast_method.contract import (
    SUB_STEPS,
    BoolArray,
    ChainMatrices,
    DatedFacts,
    DatedLayout,
    DayForecast,
    DayStatus,
    FloatArray,
    HourSource,
    Member,
    MemberRun,
    MeterHour,
    MethodInput,
    MethodOutput,
    PanelArray,
    PlantFacts,
    Site,
    TimeArray,
    WeatherHour,
)
from pyracast.forecast_method.method import DEFAULT_TRACKER
from pyracast.forecast_method.open_blend import world_hours
from pyracast.shared_correction.base_record import InverterAcInService

FIXTURES = Path(__file__).parents[1] / "fixtures" / "forecast_method"
FIRST_DAY = date(2026, 1, 1)


class RunRecord(TypedDict):
    day: str
    initialised_at: str | None
    kind: Literal["single_run", "fixed_24h", "fixed_48h"]


class WeatherRecord(TypedDict):
    days: list[RunRecord]
    starts: list[str]
    ghi: list[float | None]
    dni: list[float | None]
    dhi: list[float | None]
    temperature_c: list[float | None]
    wind_ms: list[float | None]


class PlantRecord(TypedDict):
    site: dict[str, float]
    timezone: str
    facts_by_date: list[dict[str, str | float]]


class MeterRecord(TypedDict):
    starts: list[str]
    energy_mwh: list[float]


class ExpectedHour(TypedDict):
    start: str
    power_mw: float | None
    source: HourSource


class ExpectedDay(TypedDict):
    day: str
    status: DayStatus
    members_used: list[Member]
    levels: dict[Member, float]
    blend_mwh: float | None
    analog_history_hours: int
    meter_days: int
    hours: list[ExpectedHour]


class Case(TypedDict):
    name: str
    slot_at: str
    target_days: list[str]
    meter_until: str
    target_members: dict[str, list[Member]]
    expected: list[ExpectedDay]


class ParityFixture(TypedDict):
    plant: PlantRecord
    members: dict[Member, WeatherRecord]
    meter: MeterRecord
    cases: list[Case]


def tracker_layouts(first_day: date) -> tuple[DatedLayout, ...]:
    return (DatedLayout(first_day, (DEFAULT_TRACKER,)),)


def with_layouts(inputs: MethodInput, *layouts: DatedLayout) -> MethodInput:
    return replace(inputs, plant=replace(inputs.plant, layouts_by_date=layouts))


def one_layout(*arrays: tuple[PanelArray, FloatArray]) -> tuple[LayoutInService, ...]:
    hours = {dc_mw.size for _, dc_mw in arrays}
    assert len(hours) == 1
    return (
        LayoutInService(
            slice(0, hours.pop()),
            tuple(ArrayInService(array, dc_mw) for array, dc_mw in arrays),
        ),
    )


def read_parity() -> ParityFixture:
    fixture: ParityFixture = json.loads(
        (FIXTURES / "open_blend_parity.json").read_text(encoding="utf-8")
    )
    return fixture


def case_inputs(fixture: ParityFixture, case: Case) -> MethodInput:
    plant_record = fixture["plant"]
    facts = tuple(
        DatedFacts(
            date.fromisoformat(str(row["first_day"])),
            float(row["dc_mw"]),
            float(row["export_limit_mw"]),
        )
        for row in plant_record["facts_by_date"]
    )
    plant = PlantFacts(
        Site(**plant_record["site"]),
        plant_record["timezone"],
        facts,
        tracker_layouts(facts[0].first_day),
    )
    targets = tuple(map(date.fromisoformat, case["target_days"]))
    runs, history = [], []
    for member in Member:
        weather = fixture["members"][member]
        for run in member_runs(member, weather):
            if run.day < targets[0]:
                history.append(run)
            elif member in case["target_members"].get(run.day.isoformat(), ()):
                runs.append(run)

    until = datetime.fromisoformat(case["meter_until"])
    meter = tuple(
        MeterHour(start, amount)
        for timestamp, amount in zip(
            fixture["meter"]["starts"], fixture["meter"]["energy_mwh"], strict=True
        )
        if (start := datetime.fromisoformat(timestamp)) + timedelta(hours=1) <= until
    )
    return MethodInput(
        plant,
        datetime.fromisoformat(case["slot_at"]),
        targets,
        tuple(runs),
        tuple(history),
        meter,
    )


def member_runs(member: Member, weather: WeatherRecord) -> tuple[MemberRun, ...]:
    hours = tuple(
        WeatherHour(datetime.fromisoformat(start), ghi, dni, dhi, temperature, wind)
        for start, ghi, dni, dhi, temperature, wind in zip(
            weather["starts"],
            weather["ghi"],
            weather["dni"],
            weather["dhi"],
            weather["temperature_c"],
            weather["wind_ms"],
            strict=True,
        )
    )
    return tuple(
        MemberRun(
            member,
            date.fromisoformat(row["day"]),
            datetime.fromisoformat(row["initialised_at"])
            if row["initialised_at"] is not None
            else None,
            row["kind"],
            hours[index * 24 : (index + 1) * 24],
        )
        for index, row in enumerate(weather["days"])
    )


def case_chains(
    inputs: MethodInput,
) -> tuple[BoolArray, FloatArray, dict[Member, ChainMatrices]]:
    starts: TimeArray = world_hours(inputs)
    with np.load(FIXTURES / "open_blend_chain.npz", allow_pickle=False) as fixture:
        positions = fixture["starts"].searchsorted(starts)
        np.testing.assert_array_equal(fixture["starts"][positions], starts)
        return (
            fixture["daylight"][positions],
            fixture["mid_elevation"][positions],
            {
                member: ChainMatrices(
                    fixture[f"{member}_power"][positions], fixture[f"{member}_clear"][positions]
                )
                for member in Member
            },
        )


def synthetic_day_inputs(history_days: int, meter: FloatArray) -> MethodInput:
    slot_day = FIRST_DAY + timedelta(days=history_days)
    target = slot_day + timedelta(days=1)
    plant = PlantFacts(
        Site(39, 35, 1000), "UTC", (DatedFacts(FIRST_DAY, 100, 70),), tracker_layouts(FIRST_DAY)
    )
    history = (_synthetic_run(Member.ICON_GLOBAL, FIRST_DAY),)
    runs = tuple(_synthetic_run(member, target) for member in (Member.ICON_GLOBAL, Member.IFS025))
    first = datetime.combine(FIRST_DAY, datetime.min.time(), UTC)
    readings = tuple(
        MeterHour(first + timedelta(hours=row), float(energy))
        for row, energy in enumerate(meter.flat)
        if np.isfinite(energy)
    )
    return MethodInput(
        plant,
        datetime.combine(slot_day, datetime.min.time(), UTC),
        (target,),
        runs,
        history,
        readings,
    )


def _synthetic_run(member: Member, day: date) -> MemberRun:
    start = datetime.combine(day, datetime.min.time(), UTC)
    return MemberRun(
        member,
        day,
        None,
        "fixed_24h",
        tuple(
            WeatherHour(start + timedelta(hours=hour), 100, 100, 50, 20, 1) for hour in range(24)
        ),
    )


def sub_steps(hourly: FloatArray) -> FloatArray:
    return np.repeat(hourly.reshape(-1, 1), SUB_STEPS, axis=1)


def fixed_weather_inputs(
    targets: tuple[date, ...], history_days: int, site: Site, timezone: str
) -> MethodInput:
    day_step = timedelta(days=1)
    hour_step = timedelta(hours=1)
    zone = ZoneInfo(timezone)
    slot_day = targets[0] - day_step
    first_day = slot_day - history_days * day_step
    plant = PlantFacts(
        site, timezone, (DatedFacts(first_day, 100, 70),), tracker_layouts(first_day)
    )
    history: list[MemberRun] = []
    runs: list[MemberRun] = []
    meter: list[MeterHour] = []
    history_dates = tuple(first_day + offset * day_step for offset in range(history_days))
    for day in (*history_dates, *targets):
        start = datetime.combine(day, time.min, zone).astimezone(UTC)
        stop = datetime.combine(day + day_step, time.min, zone).astimezone(UTC)
        hours = []
        for offset in range((stop - start) // hour_step):
            instant = start + offset * hour_step
            local_hour = instant.astimezone(zone).hour + 0.5
            light = max(0, cos((local_hour - 12) * pi / 12))
            hours.append(WeatherHour(instant, 650 * light, 725 * light, 120 * light, 20, 1))
            if day < slot_day:
                meter.append(MeterHour(instant, 55 * light))
        day_runs = tuple(
            MemberRun(member, day, None, "fixed_24h", tuple(hours)) for member in Member
        )
        if day < slot_day:
            history.extend(day_runs)
        else:
            runs.extend(day_runs)
    return MethodInput(
        plant,
        datetime.combine(slot_day, time.min, zone),
        targets,
        tuple(runs),
        tuple(history),
        tuple(meter),
    )


def base_output(
    inputs: MethodInput, inverter_ac: Sequence[InverterAcInService] = ()
) -> MethodOutput:
    from pyracast.shared_correction.base_record import BaseRecord
    from pyracast.shared_correction.centre_version import OPEN_BLEND_V7
    from pyracast.shared_correction.version import base_forecast

    record = BaseRecord(inputs, inverter_ac)
    return MethodOutput(
        OPEN_BLEND_V7, tuple(base_forecast(record, day) for day in inputs.target_days)
    )


def fallback_days(inputs: MethodInput) -> tuple[DayForecast, ...]:
    from pyracast.forecast_method.open_blend import issue_day
    from pyracast.shared_correction.base_record import BaseRecord

    record = BaseRecord(inputs)
    return tuple(issue_day(record.world, record.chains, day) for day in inputs.target_days)
