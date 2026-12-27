from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from math import isfinite
from typing import Literal, cast
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from pyracast.forecast_method import chain, sun
from pyracast.forecast_method.chain import LayoutInService
from pyracast.forecast_method.contract import (
    ChainMatrices,
    DatedFacts,
    DatedLayout,
    DayForecast,
    FixedMount,
    HourlyWeather,
    Member,
    MemberRun,
    MeterHour,
    MethodInput,
    MethodOutput,
    Mount,
    PanelArray,
    SingleAxisMount,
    Site,
    WeatherHour,
)
from pyracast.forecast_method.method import DEFAULT_TRACKER
from pyracast.shared_correction.base_record import BaseRecord
from tests.support.analog_7a088f26 import MIN_REFERENCE_MW
from tests.support.open_blend import (
    FIRST_DAY,
    ExpectedDay,
    ParityFixture,
    base_output,
    case_chains,
    case_inputs,
    fallback_days,
    fixed_weather_inputs,
    member_runs,
    one_layout,
    read_parity,
    with_layouts,
)

type IrradianceField = Literal["ghi", "dni", "dhi"]


@pytest.fixture(scope="module")
def parity() -> ParityFixture:
    return read_parity()


@pytest.fixture
def full_inputs(parity: ParityFixture) -> MethodInput:
    return case_inputs(parity, next(case for case in parity["cases"] if case["name"] == "full"))


def test_the_method_issues_the_local_slot_day(full_inputs: MethodInput) -> None:
    day = full_inputs.target_days[0]
    slot = datetime.combine(day, datetime.min.time(), ZoneInfo(full_inputs.plant.timezone))
    inputs = replace(
        full_inputs,
        slot_at=slot,
        target_days=(day,),
        runs=tuple(run for run in full_inputs.runs if run.day == day),
    )
    (result,) = base_output(inputs).days
    assert (result.day, result.status) == (day, "issued")


def test_tomorrows_forecast_is_the_same_with_or_without_the_second_day(
    full_inputs: MethodInput,
) -> None:
    tomorrow, _ = full_inputs.target_days
    alone = replace(
        full_inputs,
        target_days=(tomorrow,),
        runs=tuple(run for run in full_inputs.runs if run.day == tomorrow),
    )
    first, _ = base_output(full_inputs).days
    assert (first.day, first.status) == (tomorrow, "issued")
    assert base_output(alone).days == (first,)


@pytest.mark.parametrize("member", tuple(Member))
def test_member_weather_matches_the_reference_chain_matrices(
    parity: ParityFixture, full_inputs: MethodInput, member: Member
) -> None:
    daylight, elevation, reference = case_chains(full_inputs)
    rows = {
        hour.start: hour
        for run in member_runs(member, parity["members"][member])
        for hour in run.hours
    }
    first = datetime(2025, 12, 31, 21, tzinfo=UTC)
    instants = [first + timedelta(hours=offset) for offset in range(len(daylight))]
    absent = WeatherHour(first, None, None, None, None, None)
    weather = [rows.get(instant, absent) for instant in instants]
    starts = np.array([instant.replace(tzinfo=None) for instant in instants], dtype="datetime64[s]")
    series = HourlyWeather(
        starts,
        np.array([hour.ghi_wm2 for hour in weather], dtype=np.float64),
        np.array([hour.dni_wm2 for hour in weather], dtype=np.float64),
        np.array([hour.dhi_wm2 for hour in weather], dtype=np.float64),
        np.array([hour.temperature_c for hour in weather], dtype=np.float64),
        np.array([hour.wind_speed_ms for hour in weather], dtype=np.float64),
    )
    zone = ZoneInfo(full_inputs.plant.timezone)
    dc = np.array([92.0 if instant.astimezone(zone).month == 1 else 100.0 for instant in instants])

    actual = chain.hourly_chain(full_inputs.plant.site, one_layout((DEFAULT_TRACKER, dc)), series)

    np.testing.assert_allclose(actual.power_mw, reference[member].power_mw, atol=1e-6, rtol=0)
    np.testing.assert_allclose(actual.clear_mw, reference[member].clear_mw, atol=1e-6, rtol=0)
    np.testing.assert_array_equal(sun.daylight_hours(full_inputs.plant.site, starts), daylight)
    np.testing.assert_allclose(
        sun.hour_mid_elevation(full_inputs.plant.site, starts), elevation, atol=1e-6, rtol=0
    )


def _assert_reference_day(actual: DayForecast, expected: ExpectedDay, inputs: MethodInput) -> None:
    assert actual.day == date.fromisoformat(expected["day"])
    assert actual.status == expected["status"]
    assert actual.members_used == tuple(expected["members_used"])
    diagnostics = actual.diagnostics
    assert dict(diagnostics.levels) == pytest.approx(expected["levels"], rel=0, abs=1e-4)
    assert dict(diagnostics.runs) == {
        run.member: run.initialised_at
        for run in inputs.runs
        if run.day == actual.day and run.member in actual.members_used
    }
    if expected["blend_mwh"] is None:
        assert diagnostics.blend_mwh is None
    else:
        assert diagnostics.blend_mwh == pytest.approx(expected["blend_mwh"], rel=0, abs=1e-4)
    assert diagnostics.analog_history_hours == expected["analog_history_hours"]
    assert diagnostics.meter_days == expected["meter_days"]
    for hour, entry in zip(actual.hours, expected["hours"], strict=True):
        assert hour.start == datetime.fromisoformat(entry["start"])
        assert hour.source == entry["source"]
        if entry["power_mw"] is None:
            assert hour.power_mw is None
        else:
            assert hour.power_mw == pytest.approx(entry["power_mw"], rel=0, abs=1e-4)


@pytest.mark.parametrize(
    "name",
    ["full", "icon_missing", "lone_member", "partial_slot_day", "short_analog", "short_meter"],
)
def test_forecast_matches_the_synthetic_reference(parity: ParityFixture, name: str) -> None:
    case = next(case for case in parity["cases"] if case["name"] == name)
    inputs = case_inputs(parity, case)

    # The synthetic reference fixes the low-sun boundary at 2 MW for every cap.
    with patch(
        "pyracast.forecast_method.open_blend.reference_boundary_mw", return_value=MIN_REFERENCE_MW
    ):
        actual = fallback_days(inputs)

    for day, expected in zip(actual, case["expected"], strict=True):
        _assert_reference_day(day, expected, inputs)


def test_forecast_is_independent_of_the_order_of_runs_and_meter(full_inputs: MethodInput) -> None:
    rng = np.random.default_rng(20261130)

    def shuffled[T](values: tuple[T, ...]) -> tuple[T, ...]:
        return tuple(values[index] for index in rng.permutation(len(values)))

    reordered = replace(
        full_inputs,
        runs=shuffled(full_inputs.runs),
        history=shuffled(full_inputs.history),
        meter=shuffled(full_inputs.meter),
    )

    assert base_output(reordered) == base_output(full_inputs)


def test_earlier_weather_without_production_changes_no_figure(full_inputs: MethodInput) -> None:
    first_day = min(run.day for run in full_inputs.history)
    unpaired = tuple(run for run in full_inputs.history if run.day == first_day)
    hours = {hour.start for run in unpaired for hour in run.hours}
    with_unpaired = replace(
        full_inputs, meter=tuple(hour for hour in full_inputs.meter if hour.start not in hours)
    )
    without_unpaired = replace(
        with_unpaired, history=tuple(run for run in full_inputs.history if run.day != first_day)
    )
    days = base_output(with_unpaired).days

    assert {day.status for day in days} == {"issued"}
    assert days == base_output(without_unpaired).days


def test_an_issued_day_keeps_zero_night_hours_without_weather(full_inputs: MethodInput) -> None:
    def without_night(hour: WeatherHour) -> WeatherHour:
        return WeatherHour(hour.start, None, None, None, None, None)

    target = full_inputs.target_days[-1]
    runs = tuple(
        replace(run, hours=run.hours[:-3] + tuple(map(without_night, run.hours[-3:])))
        if run.day == target
        else run
        for run in full_inputs.runs
    )

    actual = base_output(replace(full_inputs, runs=runs)).days[-1]

    assert actual.status == "issued"
    assert actual.members_used == tuple(Member)
    assert len(actual.hours) == 24
    assert [(hour.power_mw, hour.source) for hour in actual.hours[-3:]] == [(0, "blend")] * 3


def _assert_chain_received_irradiance(
    plant_chain: Mock, hour: WeatherHour, field: IrradianceField, value: float
) -> None:
    start = np.datetime64(hour.start.astimezone(UTC).replace(tzinfo=None), "s")
    assert any(
        np.any((weather.starts == start) & (getattr(weather, field) == value))
        for _, _, weather, _ in (call.args for call in plant_chain.call_args_list)
    )


@pytest.mark.parametrize(
    ("run_group", "field"),
    [
        ("runs", "ghi"),
        ("runs", "dni"),
        ("runs", "dhi"),
        ("history", "ghi"),
    ],
)
def test_negative_night_irradiance_reaches_the_chain_and_preserves_the_forecast(
    full_inputs: MethodInput,
    run_group: Literal["runs", "history"],
    field: IrradianceField,
) -> None:
    run, *other_runs = full_inputs.runs if run_group == "runs" else full_inputs.history
    hour, *later_hours = run.hours
    negative = -12.0

    def with_irradiance(value: float) -> MethodInput:
        changed_hour = replace(
            hour,
            ghi_wm2=value if field == "ghi" else hour.ghi_wm2,
            dni_wm2=value if field == "dni" else hour.dni_wm2,
            dhi_wm2=value if field == "dhi" else hour.dhi_wm2,
        )
        runs = (replace(run, hours=(changed_hour, *later_hours)), *other_runs)
        if run_group == "runs":
            return replace(full_inputs, runs=runs)
        return replace(full_inputs, history=runs)

    expected = base_output(with_irradiance(0.0))

    with patch.object(chain, "hourly_chain", wraps=chain.hourly_chain) as plant_chain:
        actual = base_output(with_irradiance(negative))

    assert actual == expected
    _assert_chain_received_irradiance(plant_chain, hour, field, negative)


def test_negative_daylight_ghi_reaches_the_chain_and_keeps_hourly_power_bounded(
    full_inputs: MethodInput,
) -> None:
    run, *other_runs = full_inputs.runs
    noon = 12
    negative = -12.0
    hour = replace(run.hours[noon], ghi_wm2=negative)
    hours = (*run.hours[:noon], hour, *run.hours[noon + 1 :])
    inputs = replace(full_inputs, runs=(replace(run, hours=hours), *other_runs))

    with patch.object(chain, "hourly_chain", wraps=chain.hourly_chain) as plant_chain:
        actual = base_output(inputs)

    _assert_chain_received_irradiance(plant_chain, hour, "ghi", negative)
    for day, target in zip(actual.days, inputs.target_days, strict=True):
        export_limit = next(
            facts.export_limit_mw
            for facts in reversed(inputs.plant.facts_by_date)
            if facts.first_day <= target
        )
        assert len(day.hours) == len(run.hours)
        for forecast_hour in day.hours:
            power = forecast_hour.power_mw
            assert power is not None
            assert isfinite(power)
            assert 0 <= power <= export_limit


def test_null_daylight_weather_keeps_the_run_and_leaves_the_hour_missing(
    full_inputs: MethodInput,
) -> None:
    baseline = base_output(full_inputs)
    target = baseline.days[-1]
    index = next(
        index
        for index, hour in enumerate(target.hours)
        if hour.power_mw is not None and isfinite(hour.power_mw) and hour.power_mw != 0
    )
    null_weather = WeatherHour(target.hours[index].start, None, None, None, None, None)
    runs = tuple(
        replace(run, hours=(*run.hours[:index], null_weather, *run.hours[index + 1 :]))
        if run.day == target.day and run.member != Member.GFS
        else run
        for run in full_inputs.runs
    )

    actual = base_output(replace(full_inputs, runs=runs))
    day = actual.days[-1]

    assert day.status == "missing_hours"
    assert day.members_used == tuple(Member)
    assert [hour.start for hour in day.hours] == [hour.start for hour in target.hours]
    assert (day.hours[index].power_mw, day.hours[index].source) == (None, "missing")
    assert actual.days[:-1] == baseline.days[:-1]


def _berlin_inputs(day: date) -> MethodInput:
    inputs = fixed_weather_inputs((day,), 75, Site(52.52, 13.4, 35), "Europe/Berlin")
    berlin = ZoneInfo("Europe/Berlin")
    runs = tuple(
        replace(
            run,
            hours=tuple(replace(hour, start=hour.start.astimezone(berlin)) for hour in run.hours),
        )
        for run in inputs.runs
    )
    return replace(inputs, runs=runs)


@pytest.mark.parametrize(
    ("day", "first", "count"),
    [
        (date(2026, 3, 29), datetime(2026, 3, 28, 23, tzinfo=UTC), 23),
        (date(2026, 10, 25), datetime(2026, 10, 24, 22, tzinfo=UTC), 25),
    ],
)
def test_forecast_returns_each_utc_hour_of_a_daylight_saving_transition_once(
    day: date, first: datetime, count: int
) -> None:
    (actual,) = base_output(_berlin_inputs(day)).days

    assert actual.status == "issued"
    assert [hour.start for hour in actual.hours] == [
        first + timedelta(hours=offset) for offset in range(count)
    ]
    assert all(hour.start.tzinfo is UTC for hour in actual.hours)


EAST = PanelArray(0.5, FixedMount(10, 90), -0.004, 15, 0)
WEST = PanelArray(0.5, FixedMount(10, 270), -0.004, 15, 0)
ROOF = PanelArray(0.4, FixedMount(15, 200), -0.004, 25, 1.2)
TRACKER_MOUNT = SingleAxisMount(180.0, 0.45, 55.0, True)


@dataclass(frozen=True)
class DualAxisMount:
    max_angle: float


def _with_wind(
    runs: tuple[MemberRun, ...], wind_ms: float, day: date | None = None
) -> tuple[MemberRun, ...]:
    def windy(run: MemberRun) -> MemberRun:
        noon = replace(run.hours[12], wind_speed_ms=wind_ms)
        return replace(run, hours=(*run.hours[:12], noon, *run.hours[13:]))

    return tuple(windy(run) if day in (None, run.day) else run for run in runs)


def _forbid_calculations(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_calculation(*args: object) -> None:
        pytest.fail("Invalid input reached a forecast calculation")

    monkeypatch.setattr(sun, "daylight_hours", unexpected_calculation)
    monkeypatch.setattr(sun, "hour_mid_elevation", unexpected_calculation)
    monkeypatch.setattr(chain, "hourly_chain", unexpected_calculation)


class _NaiveOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> None:
        return None

    def tzname(self, dt: datetime | None) -> None:
        return None


@pytest.fixture
def refusal_inputs() -> dict[str, MethodInput]:
    first_target = FIRST_DAY + timedelta(days=3)
    targets = (first_target, first_target + timedelta(days=1))
    base = fixed_weather_inputs(targets, 2, Site(39, 35, 1000), "UTC")
    first, *other = base.runs
    hour, *later = first.hours
    slot = base.slot_at
    meter, *remaining = base.meter
    (facts,) = base.plant.facts_by_date

    def weather(replacement: WeatherHour) -> MethodInput:
        run = replace(first, hours=(replacement, *later))
        return replace(base, runs=(run, *other))

    def meter_hour(replacement: MeterHour) -> MethodInput:
        return replace(base, meter=(replacement, *remaining))

    def plant_facts(*dates: DatedFacts) -> MethodInput:
        return replace(base, plant=replace(base.plant, facts_by_date=dates))

    (layout,) = base.plant.layouts_by_date

    def arrays(*declared: PanelArray) -> MethodInput:
        return with_layouts(base, replace(layout, arrays=declared))

    def mounted(mount: Mount) -> MethodInput:
        return arrays(replace(DEFAULT_TRACKER, mount=mount))

    def shares(*values: float) -> MethodInput:
        return arrays(*(replace(EAST, dc_share=value) for value in values))

    return {
        "valid": base,
        "naive slot": replace(base, slot_at=slot.replace(tzinfo=None)),
        "naive run initialisation": replace(
            base, history=(replace(base.history[0], initialised_at=slot.replace(tzinfo=None)),)
        ),
        "naive weather hour": weather(
            replace(hour, start=hour.start.replace(tzinfo=_NaiveOffset()))
        ),
        "naive meter hour": meter_hour(replace(meter, start=meter.start.replace(tzinfo=None))),
        "empty targets": replace(base, target_days=()),
        "repeated target": replace(base, target_days=(first_target, first_target)),
        "unsorted targets": replace(base, target_days=targets[::-1]),
        "target before the local slot day": replace(
            base,
            slot_at=datetime.combine(
                first_target + timedelta(days=1), datetime.min.time(), ZoneInfo("Asia/Istanbul")
            ),
            plant=replace(base.plant, timezone="Asia/Istanbul"),
        ),
        "short weather run": replace(base, runs=(replace(first, hours=first.hours[:-1]), *other)),
        "wrong weather hour": weather(replace(hour, start=hour.start + timedelta(minutes=1))),
        "unordered weather hours": replace(
            base, runs=(replace(first, hours=first.hours[::-1]), *other)
        ),
        "repeated run": replace(base, history=(*base.history, base.history[0])),
        "untargeted run": replace(base, runs=(*base.runs, base.history[0])),
        "late history": replace(base, history=(*base.history, replace(first, member=Member.GFS))),
        "meter ends after slot": replace(
            meter_hour(replace(meter, start=slot)), slot_at=slot + timedelta(minutes=30)
        ),
        "repeated meter start": meter_hour(
            replace(
                base.meter[1], start=base.meter[1].start.astimezone(timezone(timedelta(hours=1)))
            )
        ),
        "off-hour meter": meter_hour(replace(meter, start=meter.start + timedelta(microseconds=1))),
        "negative meter": meter_hour(replace(meter, energy_mwh=-0.1)),
        "non-finite meter": meter_hour(replace(meter, energy_mwh=float("nan"))),
        "non-finite ghi": weather(replace(hour, ghi_wm2=float("nan"))),
        "non-finite dni": weather(replace(hour, dni_wm2=float("inf"))),
        "non-finite dhi": weather(replace(hour, dhi_wm2=float("-inf"))),
        "non-finite temperature": weather(replace(hour, temperature_c=float("nan"))),
        "non-finite wind": weather(replace(hour, wind_speed_ms=float("-inf"))),
        "unsorted facts": plant_facts(replace(facts, first_day=first_target), facts),
        "repeated facts": plant_facts(facts, facts),
        "non-positive dc": plant_facts(replace(facts, dc_mw=0.0)),
        "non-positive export limit": plant_facts(replace(facts, export_limit_mw=-1.0)),
        "non-finite capacity": plant_facts(replace(facts, dc_mw=float("inf"))),
        "missing facts": plant_facts(),
        "facts start after meter": replace(
            plant_facts(replace(facts, first_day=FIRST_DAY + timedelta(days=1))),
            history=base.history[len(Member) :],
        ),
        "fractional timezone offset": replace(
            base, plant=replace(base.plant, timezone="Asia/Kolkata")
        ),
        "fractional offset after the targets": fixed_weather_inputs(
            (date(2026, 4, 5),), 2, Site(39, 35, 1000), "Australia/Lord_Howe"
        ),
        "unknown timezone": replace(base, plant=replace(base.plant, timezone="Unknown/Plant")),
        "missing layouts": with_layouts(base),
        "unsorted layouts": with_layouts(base, replace(layout, first_day=first_target), layout),
        "repeated layouts": with_layouts(base, layout, layout),
        "layouts start after the first world day": with_layouts(
            base, replace(layout, first_day=layout.first_day + timedelta(days=1))
        ),
        "layout without arrays": arrays(),
        "shares sum to 0.9": shares(0.45, 0.45),
        "shares sum to 1.1": shares(0.55, 0.55),
        "zero share": shares(0.0, 1.0),
        "negative share": shares(-0.1, 1.1),
        "non-finite share": shares(float("nan"), 1.0),
        "share above 1": shares(1.5),
        "dual-axis mount": mounted(cast(Mount, DualAxisMount(55.0))),
        "dict mount": mounted(cast(Mount, {"tilt": 30.0, "azimuth": 180.0})),
        "negative tilt": mounted(FixedMount(-1.0, 200)),
        "tilt above 90": mounted(FixedMount(91.0, 200)),
        "non-finite tilt": mounted(FixedMount(float("nan"), 200)),
        "negative azimuth": mounted(FixedMount(15, -1.0)),
        "azimuth of 360": mounted(FixedMount(15, 360.0)),
        "axis azimuth of 360": mounted(replace(TRACKER_MOUNT, axis_azimuth=360.0)),
        "zero ground coverage": mounted(replace(TRACKER_MOUNT, gcr=0.0)),
        "ground coverage above 1": mounted(replace(TRACKER_MOUNT, gcr=1.01)),
        "zero rotation limit": mounted(replace(TRACKER_MOUNT, max_angle=0.0)),
        "rotation limit above 90": mounted(replace(TRACKER_MOUNT, max_angle=91.0)),
        "backtracking of 1": mounted(replace(TRACKER_MOUNT, backtrack=cast(bool, 1))),
        "zero constant heat loss": arrays(replace(DEFAULT_TRACKER, u_c=0.0)),
        "negative wind heat loss": arrays(replace(DEFAULT_TRACKER, u_v=-1.0)),
        "non-finite temperature coefficient": arrays(
            replace(DEFAULT_TRACKER, gamma_pdc=float("inf"))
        ),
        "negative wind under a wind-cooled array": replace(
            arrays(replace(ROOF, dc_share=0.4), replace(DEFAULT_TRACKER, dc_share=0.6)),
            history=_with_wind(base.history, -3.0),
        ),
    }


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("naive slot", "Slot must be timezone-aware"),
        ("naive run initialisation", "Run initialisation must be timezone-aware"),
        ("naive weather hour", "Weather hour must be timezone-aware"),
        ("naive meter hour", "Meter hour must be timezone-aware"),
        ("empty targets", "Target days must be non-empty and strictly increasing"),
        ("repeated target", "Target days must be non-empty and strictly increasing"),
        ("unsorted targets", "Target days must be non-empty and strictly increasing"),
        ("target before the local slot day", "Target days must not precede the local slot date"),
        ("short weather run", "Run hours must match the local day"),
        ("wrong weather hour", "Run hours must match the local day"),
        ("unordered weather hours", "Run hours must match the local day"),
        ("repeated run", "Duplicate member run for a local day"),
        ("untargeted run", "Run must belong to a target day"),
        ("late history", "History must precede the first target day"),
        ("meter ends after slot", "Meter hour ends after the slot"),
        ("repeated meter start", "Duplicate meter hour"),
        ("off-hour meter", "Meter hour must start on a whole UTC hour"),
        ("negative meter", "Meter energy must be finite and non-negative"),
        ("non-finite meter", "Meter energy must be finite and non-negative"),
        pytest.param("non-finite ghi", "^Radiation must be finite$", id="non-finite-ghi"),
        pytest.param("non-finite dni", "^Radiation must be finite$", id="non-finite-dni"),
        pytest.param("non-finite dhi", "^Radiation must be finite$", id="non-finite-dhi"),
        ("non-finite temperature", "Temperature and wind must be finite"),
        ("non-finite wind", "Temperature and wind must be finite"),
        ("unsorted facts", "Dated facts must be strictly increasing"),
        ("repeated facts", "Dated facts must be strictly increasing"),
        ("non-positive dc", "Capacities must be finite and positive"),
        ("non-positive export limit", "Capacities must be finite and positive"),
        ("non-finite capacity", "Capacities must be finite and positive"),
        ("missing facts", "Dated facts must cover the first world day"),
        ("facts start after meter", "Dated facts must cover the first world day"),
        ("fractional timezone offset", "Plant timezone must use whole-hour UTC offsets"),
        ("fractional offset after the targets", "Plant timezone must use whole-hour UTC offsets"),
        ("unknown timezone", "Unknown plant timezone"),
    ],
    ids=lambda value: value.lower().replace(" ", "-"),
)
def test_invalid_forecast_inputs_are_refused_before_solar_or_power_calculations(
    refusal_inputs: dict[str, MethodInput],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    message: str,
) -> None:
    _forbid_calculations(monkeypatch)

    with pytest.raises(ValueError, match=message):
        _ = BaseRecord(refusal_inputs[reason]).world


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("missing layouts", "Dated layouts must cover the first world day"),
        ("unsorted layouts", "Dated layouts must be strictly increasing"),
        ("repeated layouts", "Dated layouts must be strictly increasing"),
        (
            "layouts start after the first world day",
            "Dated layouts must cover the first world day",
        ),
        ("layout without arrays", "A dated layout must have at least one array"),
        ("shares sum to 0.9", "The DC shares of a layout must sum to 1"),
        ("shares sum to 1.1", "The DC shares of a layout must sum to 1"),
        ("zero share", "DC share must be above 0 and at most 1"),
        ("negative share", "DC share must be above 0 and at most 1"),
        ("non-finite share", "DC share must be above 0 and at most 1"),
        ("share above 1", "DC share must be above 0 and at most 1"),
        ("dual-axis mount", "^Unsupported mount: DualAxisMount$"),
        ("dict mount", "^Unsupported mount: dict$"),
        ("negative tilt", "Tilt must be between 0 and 90 degrees"),
        ("tilt above 90", "Tilt must be between 0 and 90 degrees"),
        ("non-finite tilt", "Tilt must be between 0 and 90 degrees"),
        ("negative azimuth", "Azimuth must be at least 0 and below 360 degrees"),
        ("azimuth of 360", "Azimuth must be at least 0 and below 360 degrees"),
        ("axis azimuth of 360", "Azimuth must be at least 0 and below 360 degrees"),
        ("zero ground coverage", "Ground coverage ratio must be above 0 and at most 1"),
        (
            "ground coverage above 1",
            "Ground coverage ratio must be above 0 and at most 1",
        ),
        ("zero rotation limit", "Rotation limit must be above 0 and at most 90"),
        ("rotation limit above 90", "Rotation limit must be above 0 and at most 90"),
        ("backtracking of 1", "Backtracking must be true or false"),
        ("zero constant heat loss", "Constant heat loss must be finite and positive"),
        (
            "negative wind heat loss",
            "Wind heat loss must be finite and non-negative",
        ),
        (
            "non-finite temperature coefficient",
            "Temperature coefficient must be finite",
        ),
        (
            "negative wind under a wind-cooled array",
            "Wind speed must not be negative",
        ),
    ],
    ids=lambda value: value.lower().replace(" ", "-"),
)
def test_invalid_layouts_are_refused_before_solar_or_power_calculations(
    refusal_inputs: dict[str, MethodInput],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    message: str,
) -> None:
    _forbid_calculations(monkeypatch)

    with pytest.raises(ValueError, match=message):
        base_output(refusal_inputs[reason])


@pytest.fixture
def wind_inputs(refusal_inputs: dict[str, MethodInput]) -> MethodInput:
    return refusal_inputs["valid"]


@dataclass(frozen=True)
class _ChainCall:
    layouts: tuple[LayoutInService, ...]
    weather: HourlyWeather
    result: ChainMatrices


@dataclass(frozen=True)
class _RecordedReplay:
    output: MethodOutput
    chain_calls: tuple[_ChainCall, ...]


def _recorded_replay(inputs: MethodInput) -> _RecordedReplay:
    calls: list[_ChainCall] = []
    hourly_chain = chain.hourly_chain

    def recorded(
        site: Site, layouts: Sequence[LayoutInService], weather: HourlyWeather, path: sun.SunPath
    ) -> ChainMatrices:
        result = hourly_chain(site, layouts, weather, path)
        calls.append(_ChainCall(tuple(layouts), weather, result))
        return result

    with patch.object(chain, "hourly_chain", recorded):
        output = base_output(inputs)
    return _RecordedReplay(output, tuple(calls))


def _assert_negative_wind_leaves_forecast_unchanged(
    calm: _RecordedReplay, windy: _RecordedReplay
) -> None:
    assert windy.output == calm.output
    assert len(windy.chain_calls) == len(Member)
    for before, after in zip(calm.chain_calls, windy.chain_calls, strict=True):
        negative = after.weather.wind_ms == -3.0
        assert np.any(negative)
        assert np.all(after.result.power_mw[negative] > 0)
        np.testing.assert_array_equal(after.result.power_mw, before.result.power_mw)
        np.testing.assert_array_equal(after.result.clear_mw, before.result.clear_mw)


@pytest.mark.parametrize(
    "arrays",
    [
        (replace(EAST, dc_share=0.1), replace(WEST, dc_share=0.2), replace(ROOF, dc_share=0.7)),
        (replace(EAST, dc_share=0.4), replace(WEST, dc_share=0.6000000005)),
    ],
    ids=["exact", "within-tolerance"],
)
def test_shares_that_sum_to_one_are_used_as_given(
    wind_inputs: MethodInput, arrays: tuple[PanelArray, ...]
) -> None:
    (layout,) = wind_inputs.plant.layouts_by_date
    (facts,) = wind_inputs.plant.facts_by_date

    replay = _recorded_replay(with_layouts(wind_inputs, replace(layout, arrays=arrays)))

    assert [day.day for day in replay.output.days] == list(wind_inputs.target_days)
    assert len(replay.chain_calls) == len(Member)
    for call in replay.chain_calls:
        (in_service,) = call.layouts
        hours = len(call.weather.starts)
        assert tuple(array.array for array in in_service.arrays) == arrays
        for array in in_service.arrays:
            expected = np.full(hours, facts.dc_mw * array.array.dc_share)
            np.testing.assert_array_equal(array.dc_mw, expected)


def test_a_negative_wind_is_accepted_where_no_array_reads_wind(wind_inputs: MethodInput) -> None:
    calm = _recorded_replay(wind_inputs)

    windy = _recorded_replay(replace(wind_inputs, history=_with_wind(wind_inputs.history, -3.0)))

    _assert_negative_wind_leaves_forecast_unchanged(calm, windy)


def test_a_negative_wind_is_refused_only_on_days_whose_layout_reads_wind(
    wind_inputs: MethodInput,
) -> None:
    first_day = wind_inputs.plant.layouts_by_date[0].first_day
    wind_from = first_day + timedelta(days=1)
    calm = DatedLayout(first_day, (EAST, WEST))
    cooled = DatedLayout(
        wind_from, (replace(EAST, dc_share=0.3), replace(WEST, dc_share=0.3), ROOF)
    )
    inputs = with_layouts(wind_inputs, calm, cooled)
    history = wind_inputs.history
    assert {run.day for run in history} == {first_day, wind_from}

    before = replace(inputs, history=_with_wind(history, -3.0, first_day))
    on_first_day = replace(inputs, history=_with_wind(history, -3.0, wind_from))
    never_in_force = with_layouts(
        replace(inputs, history=_with_wind(history, -3.0)),
        calm,
        replace(cooled, first_day=wind_inputs.target_days[-1] + timedelta(days=1)),
    )

    _assert_negative_wind_leaves_forecast_unchanged(
        _recorded_replay(inputs), _recorded_replay(before)
    )
    with pytest.raises(ValueError, match="Wind speed must not be negative"):
        base_output(on_first_day)
    assert base_output(never_in_force).days


def test_a_layout_from_a_skipped_local_day_hands_its_hours_to_the_next_layout() -> None:
    inputs = fixed_weather_inputs((date(2012, 1, 1),), 9, Site(-13.8, -171.8, 2), "Pacific/Apia")
    (layout,) = inputs.plant.layouts_by_date
    skipped = date(2011, 12, 30)
    dated = with_layouts(
        inputs,
        layout,
        replace(layout, first_day=skipped),
        replace(layout, first_day=skipped + timedelta(days=1)),
    )

    assert base_output(dated) == base_output(inputs)
