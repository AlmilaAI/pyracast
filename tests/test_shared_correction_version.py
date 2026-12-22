from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from pyracast.forecast_method.contract import (
    BoolArray,
    DatedFacts,
    DatedLayout,
    DayForecast,
    FixedMount,
    FloatArray,
    HourlyWeather,
    Member,
    MethodInput,
    PanelArray,
    Site,
)
from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER, open_blend_v4
from pyracast.forecast_method.open_blend import issue_day
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.correction_file import SharedCorrection
from pyracast.shared_correction.hourly_inputs import weather_inputs
from pyracast.shared_correction.version import (
    CorrectedDayDiagnostics,
    _own_misses,
    open_blend_v5,
)
from tests.support.open_blend import with_layouts
from tests.support.shared_correction import AC_MW, DAY, DC_MW, LABORATORY, SITE, invented_plant

TARGETS = (date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 24))
ROOF = PanelArray(1.0, FixedMount(20, 180), -0.0035, 29, 0)


def mw(day: DayForecast) -> FloatArray:
    return np.array([hour.power_mw for hour in day.hours], np.float64)


def diagnostics(day: DayForecast) -> CorrectedDayDiagnostics:
    assert isinstance(day.diagnostics, CorrectedDayDiagnostics)
    return day.diagnostics


def daylight(day: DayForecast) -> BoolArray:
    assert day.stages is not None
    return np.array(day.stages.daylight)


def local_day(inputs: MethodInput, start: datetime) -> date:
    return start.astimezone(ZoneInfo(inputs.plant.timezone)).date()


def without_meter_days(inputs: MethodInput, left_out: Callable[[date], bool]) -> MethodInput:
    return replace(
        inputs,
        meter=tuple(hour for hour in inputs.meter if not left_out(local_day(inputs, hour.start))),
    )


def with_facts(inputs: MethodInput, *facts: DatedFacts) -> MethodInput:
    return replace(inputs, plant=replace(inputs.plant, facts_by_date=facts))


def assert_equals_v4(inputs: MethodInput) -> None:
    for day, base in zip(open_blend_v5(inputs).days, open_blend_v4(inputs).days, strict=True):
        assert day.hours == base.hours


@pytest.fixture
def share_of_a_tenth(monkeypatch: pytest.MonkeyPatch) -> dict[str, FloatArray]:
    """The trees answer a tenth of AC in every hour; what they were asked is kept."""
    asked: dict[str, FloatArray] = {}

    def share(_: SharedCorrection, model: str, inputs: dict[str, FloatArray]) -> FloatArray:
        assert model == "long"
        asked.update(inputs)
        return np.full(len(inputs["kb"]), 0.1)

    monkeypatch.setattr(SharedCorrection, "share", share)
    return asked


def test_the_corrected_forecast_equals_the_laboratory_hour_by_hour() -> None:
    inputs = invented_plant(TARGETS, 130)

    result, base = open_blend_v5(inputs), open_blend_v4(inputs)

    assert (result.version, base.version) == ("open-blend-v5", "open-blend-v4")
    with np.load(LABORATORY, allow_pickle=False) as fixture:
        expected = fixture["corrected_mw"]
    for day, before, corrected in zip(result.days, base.days, expected, strict=True):
        np.testing.assert_allclose(mw(day), corrected, rtol=0, atol=1e-9)
        kept = mw(day) == mw(before)
        known = diagnostics(day)
        assert (known.model, known.record_days) == ("long", 130)
        assert known.uncorrected_hours == np.count_nonzero(kept & daylight(day)) > 0
        assert (mw(day)[~daylight(day)] == 0).all()
        assert replace(day, hours=before.hours, diagnostics=before.diagnostics) == before


def test_the_weather_inputs_equal_the_laboratory() -> None:
    with np.load(LABORATORY, allow_pickle=False) as fixture:
        held = dict(fixture)
    members = (Member.ICON_GLOBAL, Member.GFS, Member.IFS025, Member.AIFS025)
    starts = held["starts"].astype("datetime64[s]")
    unused = np.zeros(len(starts))
    runs = {
        member: HourlyWeather(starts, ghi, unused, unused, temperature, wind)
        for member, ghi, temperature, wind in zip(
            members, held["ghi"], held["temperature_c"], held["wind_ms"], strict=True
        )
    }

    inputs = weather_inputs(SITE, starts, runs)

    assert {f"input_{name}" for name in inputs} == {n for n in held if n.startswith("input_")}
    for name, values in inputs.items():
        np.testing.assert_allclose(values, held[f"input_{name}"], rtol=0, atol=1e-9, err_msg=name)


def assert_past_days_equal_v4(inputs: MethodInput) -> set[str]:
    in_hand = {(run.member, run.day) for run in (*inputs.history, *inputs.runs)}
    record = BaseRecord(inputs)
    first_target = record.world.days.index(inputs.target_days[0])
    last_past = record.world.days.index(inputs.target_days[-1]) - 2
    statuses: set[str] = set()
    for index in range(max(0, first_target - 61), last_past + 1):
        day = issue_day(record.world, record._chains, record.world.days[index])
        rebuilt = record.past_mw[record.world.day_index == index]
        statuses.add(day.status)
        if day.status == "issued":
            assert set(day.members_used) == {member for member, held in in_hand if held == day.day}
            np.testing.assert_array_equal(rebuilt, mw(day), err_msg=str(day.day))
        else:
            assert np.isnan(rebuilt).all(), day.day
    outside = (record.world.day_index < first_target - 61) | (record.world.day_index > last_past)
    assert np.isnan(record.past_mw[outside]).all()
    return statuses


def test_a_past_day_is_what_v4_gave_with_the_models_capacity_and_readings_of_that_day() -> None:
    inputs = invented_plant(TARGETS, 95)
    first = inputs.plant.facts_by_date[0].first_day
    changed = date(2026, 11, 20)
    inputs = with_facts(
        inputs, DatedFacts(first, DC_MW, AC_MW), DatedFacts(changed, 1.2 * DC_MW, 1.1 * AC_MW)
    )
    inputs = with_layouts(
        inputs,
        DatedLayout(first, (OPEN_BLEND_V2_TRACKER,)),
        DatedLayout(changed, (ROOF,)),
    )
    inputs = without_meter_days(inputs, lambda day: date(2026, 11, 25) <= day <= date(2026, 11, 28))
    only_one = date(2026, 12, 1)
    without_radiation = date(2026, 12, 5)

    def held(member: Member, day: date) -> bool:
        if day == only_one:
            return member is Member.GFS
        return not (member is Member.IFS025 and day.day % 5 == 0)

    history = tuple(run for run in inputs.history if held(run.member, run.day))
    inputs = replace(
        inputs,
        runs=tuple(run for run in inputs.runs if run.member is not Member.ICON_GLOBAL),
        history=tuple(
            replace(run, hours=tuple(replace(hour, ghi_wm2=None) for hour in run.hours))
            if run.day == without_radiation
            else run
            for run in history
        ),
    )

    statuses = assert_past_days_equal_v4(inputs)

    assert statuses == {"issued", "too_few_members", "short_analog_history", "missing_hours"}
    result = open_blend_v5(inputs)
    for day, base in zip(result.days, open_blend_v4(inputs).days, strict=True):
        assert diagnostics(day).model == "long"
        assert Member.ICON_GLOBAL not in day.members_used
        assert replace(day, hours=base.hours, diagnostics=base.diagnostics) == base


def test_a_later_reading_leaves_a_past_day_alone() -> None:
    inputs = invented_plant(TARGETS[:1], 70)
    past = date(2026, 12, 10)
    moved = replace(
        inputs,
        meter=tuple(
            replace(hour, energy_mwh=0.5 * hour.energy_mwh)
            if local_day(inputs, hour.start) > past - 2 * DAY
            else hour
            for hour in inputs.meter
        ),
    )
    before, after = BaseRecord(inputs), BaseRecord(moved)
    index = before.world.days.index(past)

    until_past = before.world.day_index <= index
    later = before.world.day_index == index + 1

    np.testing.assert_array_equal(before.past_mw[until_past], after.past_mw[until_past])
    assert (before.past_mw[later] != after.past_mw[later]).any()


@pytest.mark.parametrize(
    ("target", "past_change", "hours"),
    [
        (date(2026, 10, 25), None, 25),
        (date(2026, 3, 29), None, 23),
        (date(2026, 4, 20), date(2026, 3, 29), 24),
    ],
)
def test_days_of_23_and_25_hours_are_corrected(
    target: date, past_change: date | None, hours: int
) -> None:
    inputs = invented_plant((target,), 75, site=Site(48, 11, 500), timezone="Europe/Berlin")

    (day,), (base,) = open_blend_v5(inputs).days, open_blend_v4(inputs).days

    assert len(day.hours) == hours
    assert [hour.start for hour in day.hours] == [hour.start for hour in base.hours]
    assert diagnostics(day).model == "long"
    assert (mw(day) != mw(base)).sum() >= 6
    if past_change is not None:
        record = BaseRecord(inputs)
        index = record.world.days.index(past_change)
        rebuilt = record.past_mw[record.world.day_index == index]
        assert len(rebuilt) == 23
        assert np.isfinite(rebuilt).all()


@pytest.mark.parametrize(("tracking", "expected"), [(0.4, 0.0), (0.5, 1.0), (0.7, 1.0)])
def test_a_plant_counts_as_tracking_when_half_its_panels_turn(
    share_of_a_tenth: dict[str, FloatArray], tracking: float, expected: float
) -> None:
    inputs = invented_plant(TARGETS[:1], 65)
    first = inputs.plant.facts_by_date[0].first_day
    mixed = (
        replace(OPEN_BLEND_V2_TRACKER, dc_share=tracking),
        replace(ROOF, dc_share=1 - tracking),
    )
    inputs = with_layouts(
        inputs, DatedLayout(first, (ROOF,)), DatedLayout(TARGETS[0] - 30 * DAY, mixed)
    )

    open_blend_v5(inputs)

    assert (share_of_a_tenth["tracker"] == expected).all()


def test_the_correction_is_a_share_of_the_full_cap_while_stations_are_out(
    share_of_a_tenth: dict[str, FloatArray],
) -> None:
    inputs = invented_plant(TARGETS[:1], 65)
    facts = inputs.plant.facts_by_date
    inputs = with_facts(inputs, *facts, DatedFacts(TARGETS[0], 0.9 * DC_MW, AC_MW))

    (day,), (base,) = open_blend_v5(inputs).days, open_blend_v4(inputs).days

    np.testing.assert_allclose(mw(day), np.minimum(mw(base) + 0.1 * AC_MW, AC_MW), atol=1e-12)
    np.testing.assert_allclose(share_of_a_tenth["dcac"], 0.9 * DC_MW / AC_MW)
    np.testing.assert_allclose(share_of_a_tenth["base"], mw(base) / AC_MW)


def test_a_tenth_of_the_stations_out_keeps_the_correction_and_a_third_ends_it() -> None:
    inputs = invented_plant(TARGETS[:1], 65)
    facts = inputs.plant.facts_by_date

    def with_stations_out(share: float) -> MethodInput:
        return with_facts(inputs, *facts, DatedFacts(TARGETS[0], (1 - share) * DC_MW, AC_MW))

    tenth = with_stations_out(0.1)
    (day,), (base,) = open_blend_v5(tenth).days, open_blend_v4(tenth).days
    assert (mw(day) != mw(base)).any()
    assert np.abs(mw(day) - mw(base)).max() <= 0.2 * AC_MW
    for share in (0.3, 0.5):
        out = with_stations_out(share)
        assert_equals_v4(out)
        (kept,) = open_blend_v5(out).days
        assert diagnostics(kept).uncorrected_hours == np.count_nonzero(daylight(kept))


@pytest.mark.parametrize(
    ("whole_days", "scarce_members", "model"),
    [(59, 0, None), (60, 0, "long"), (60, 2, "long"), (60, 3, None)],
)
def test_the_second_best_weather_model_needs_sixty_counted_days(
    whole_days: int, scarce_members: int, model: str | None
) -> None:
    """The 60 days count up to two days before the target; two hours a day do not count."""
    inputs = invented_plant(TARGETS[:1], 70)
    last = TARGETS[0] - 2 * DAY
    zone = ZoneInfo(inputs.plant.timezone)
    scarce = tuple(Member)[:scarce_members]
    inputs = replace(
        inputs,
        meter=tuple(
            hour
            for hour in inputs.meter
            if local_day(inputs, hour.start) > last - whole_days * DAY
            or hour.start.astimezone(zone).hour in (11, 12)
        ),
        history=tuple(
            run for run in inputs.history if not (run.member in scarce and run.day == last)
        ),
    )

    (day,), (base,) = open_blend_v5(inputs).days, open_blend_v4(inputs).days

    assert base.status == "issued"
    counted = whole_days - (scarce_members == 3)
    assert (diagnostics(day).model, diagnostics(day).record_days) == (model, counted)
    assert (day.hours == base.hours) == (model is None)
    assert (diagnostics(day).uncorrected_hours > 0) == (model is not None)


def test_a_day_v4_refuses_is_returned_as_it_is() -> None:
    inputs = invented_plant(TARGETS[:2], 20)
    first, second = TARGETS[:2]
    inputs = replace(
        inputs,
        runs=tuple(run for run in inputs.runs if run.day == first or run.member is Member.GFS),
    )

    short, alone = open_blend_v5(inputs).days

    assert (short.day, short.status, short.hours) == (first, "short_analog_history", ())
    assert (alone.day, alone.status, alone.hours) == (second, "too_few_members", ())
    assert (diagnostics(short).record_days, diagnostics(alone).record_days) == (20, 0)
    assert diagnostics(short).model is diagnostics(alone).model is None
    assert diagnostics(short).member_meter_counts


def test_own_misses_cover_fourteen_and_sixty_days_up_to_two_days_before() -> None:
    """Without a forecast or reading elsewhere, one noon reading shows in the spans that hold it."""
    record = BaseRecord(invented_plant(TARGETS[:1], 130))
    world = record.world
    target = world.days.index(TARGETS[0])
    from_noon = np.tile(np.arange(24) - 12.0, len(world.days))
    record.past_mw = np.zeros(len(world.starts))

    def noon_miss(days_before: int, energy_mwh: float) -> tuple[float, float]:
        meter = np.zeros(len(world.starts))
        meter[(world.day_index == target - days_before) & (from_noon == 0)] = energy_mwh
        record.world = replace(world, meter_mwh=meter)
        recent, long = _own_misses(record, target, from_noon)
        assert recent[7] == long[7] == recent[16] == long[16] == 0
        return float(recent[12]), float(long[12])

    within_14, within_60 = 0.1 / (14 * 5 + 5), 0.1 / (60 * 5 + 5)
    assert noon_miss(1, 0.1 * AC_MW) == (0, 0)
    assert noon_miss(2, 0.1 * AC_MW) == pytest.approx((within_14, within_60))
    assert noon_miss(15, 0.1 * AC_MW) == pytest.approx((within_14, within_60))
    assert noon_miss(16, 0.1 * AC_MW) == pytest.approx((0, within_60))
    assert noon_miss(61, 0.1 * AC_MW) == pytest.approx((0, within_60))
    assert noon_miss(62, 0.1 * AC_MW) == (0, 0)
    assert noon_miss(2, 2 * AC_MW) == pytest.approx((10.5 * within_14, 10.5 * within_60))
