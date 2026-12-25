from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from pyracast.forecast_method import sun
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
    MethodOutput,
    PanelArray,
    Site,
)
from pyracast.forecast_method.levels import fit_levels
from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER, open_blend_v4
from pyracast.shared_correction.base_record import BaseRecord, InverterAcInService
from pyracast.shared_correction.correction_file import SharedCorrection
from pyracast.shared_correction.hourly_inputs import weather_inputs
from pyracast.shared_correction.level_fits import LevelFits
from pyracast.shared_correction.repaired_base import _span
from pyracast.shared_correction.version import (
    NewBaseDiagnostics,
    _own_misses,
    open_blend_v5,
    open_blend_v5_shared,
)
from tests.support.open_blend import with_layouts
from tests.support.shared_correction import (
    AC_MW,
    BASE_CASES,
    CORRECTED_CASES,
    DAY,
    DC_MW,
    LABORATORY,
    SITE,
    SUMMER,
    TARGETS,
    invented_plant,
    local_day,
    midnight,
    with_facts,
    with_german_run_by_day,
    with_stations_out,
    without_meter_days,
    without_runs,
)

ROOF = PanelArray(1.0, FixedMount(20, 180), -0.0035, 29, 0)


def new_base(inputs: MethodInput, out: Sequence[InverterAcInService] = ()) -> MethodOutput:
    return open_blend_v5(BaseRecord(inputs, out))


def corrected(inputs: MethodInput, out: Sequence[InverterAcInService] = ()) -> MethodOutput:
    return open_blend_v5_shared(BaseRecord(inputs, out))


def mw(*days: DayForecast) -> FloatArray:
    return np.array([hour.power_mw for day in days for hour in day.hours], np.float64)


def diagnostics(day: DayForecast) -> NewBaseDiagnostics:
    assert isinstance(day.diagnostics, NewBaseDiagnostics)
    return day.diagnostics


def daylight(day: DayForecast) -> BoolArray:
    starts = [hour.start.replace(tzinfo=None) for hour in day.hours]
    return sun.daylight_hours(SITE, np.array(starts, "datetime64[s]"))


def laboratory(name: str) -> FloatArray:
    with np.load(LABORATORY, allow_pickle=False) as fixture:
        expected: FloatArray = fixture[name]
    return expected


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


@pytest.mark.parametrize("name", BASE_CASES)
def test_the_new_base_equals_the_laboratory_hour_by_hour(name: str) -> None:
    case = BASE_CASES[name]()

    result = new_base(case.inputs, case.inverter_ac)

    assert result.version == "open-blend-v5"
    assert {day.status for day in result.days} == {"issued"}
    np.testing.assert_allclose(mw(*result.days), laboratory(f"{name}_mw"), rtol=0, atol=1e-9)
    for day in result.days:
        assert diagnostics(day).model is None
        assert (mw(day)[~daylight(day)] == 0).all() or case.inputs.plant.site != SITE


@pytest.mark.parametrize(
    ("name", "record_days", "recent_from"),
    [
        ("counted_7", 7, None),
        ("counted_30", 30, None),
        ("counted_31", 31, TARGETS[0] - 31 * DAY),
        ("counted_300", 300, TARGETS[0] - 31 * DAY),
        # Three weeks without readings: the 30 days reach as much further back.
        ("gap", 80, TARGETS[0] - 51 * DAY),
        # The last 30 days give one weather model a level: the whole record speaks alone.
        ("window_without_levels", 70, None),
    ],
)
def test_the_recent_run_rests_on_the_last_thirty_counted_days(
    name: str, record_days: int, recent_from: date | None
) -> None:
    (day,) = new_base(BASE_CASES[name]().inputs).days

    assert (diagnostics(day).record_days, diagnostics(day).recent_from) == (
        record_days,
        recent_from,
    )


@pytest.mark.parametrize("version", [open_blend_v4, new_base, corrected])
def test_german_run_without_the_hours_of_night_gives_the_same_forecast(
    version: Callable[[MethodInput], MethodOutput], share_of_a_tenth: dict[str, FloatArray]
) -> None:
    inputs = BASE_CASES["counted_300"]().inputs

    without = with_german_run_by_day(inputs)

    assert without != inputs
    assert version(without) == version(inputs)


def test_similar_hours_are_asked_from_forty_hours_on() -> None:
    (enough,), (short,) = (
        new_base(BASE_CASES[name]().inputs).days for name in ("hours_40", "hours_39")
    )

    assert (diagnostics(enough).analog_history_hours, enough.hours[12].source) == (40, "analog")
    assert (diagnostics(short).analog_history_hours, short.hours[12].source) == (39, "blend")
    assert enough.hours[17].source == "low_sun"


def test_levels_start_at_their_floor_after_early_standstills() -> None:
    (day,) = new_base(BASE_CASES["standstills"]().inputs).days

    level = diagnostics(day).mean_level
    assert level is not None
    assert 0.3 <= level < 0.4


def test_an_hour_the_recent_run_cannot_give_keeps_the_whole_records_figure() -> None:
    """Two weather models have a level from the last 30 days and one of them lacks an hour."""
    last = TARGETS[0] - DAY
    inputs = without_runs(
        invented_plant(TARGETS[:1], 90),
        lambda run: (
            run.member in (Member.ICON_GLOBAL, Member.GFS) and last - 45 * DAY < run.day <= last
        ),
    )
    noon = 12
    gapped = replace(
        inputs,
        runs=tuple(
            replace(
                run,
                hours=tuple(
                    replace(hour, ghi_wm2=None) if index == noon else hour
                    for index, hour in enumerate(run.hours)
                ),
            )
            if run.member is Member.IFS025
            else run
            for run in inputs.runs
        ),
    )

    (day,) = new_base(gapped).days

    assert day.status == "issued"
    assert diagnostics(day).recent_from is not None
    assert (day.hours[noon].source, day.hours[noon].power_mw) != ("missing", None)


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


def as_it_was_known(inputs: MethodInput, day: date) -> MethodInput:
    """What the morning before `day` held of the same plant."""
    runs = (*inputs.history, *inputs.runs)
    return replace(
        inputs,
        slot_at=datetime.combine(day - DAY, time(9), ZoneInfo(inputs.plant.timezone)),
        target_days=(day,),
        runs=tuple(run for run in runs if run.day == day),
        history=tuple(run for run in runs if run.day < day),
        meter=tuple(h for h in inputs.meter if local_day(inputs, h.start) <= day - 2 * DAY),
    )


def test_a_past_day_is_what_the_base_gave_on_the_morning_before_it() -> None:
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
    only_one, without_radiation = date(2026, 12, 1), date(2026, 12, 5)
    inputs = without_runs(
        inputs,
        lambda run: (
            (run.day == only_one and run.member is not Member.GFS)
            or (run.member is Member.IFS025 and run.day.day % 5 == 0)
            or (run.member is Member.ICON_GLOBAL and run.day in TARGETS)
        ),
    )
    inputs = replace(
        inputs,
        history=tuple(
            replace(run, hours=tuple(replace(hour, ghi_wm2=None) for hour in run.hours))
            if run.day == without_radiation
            else run
            for run in inputs.history
        ),
    )
    out = (InverterAcInService(midnight(inputs, date(2026, 12, 8)), 0.4 * AC_MW),)
    record = BaseRecord(inputs, out)
    statuses = set()

    for past in (
        TARGETS[0] - 61 * DAY,
        changed - DAY,
        changed,
        date(2026, 11, 30),
        only_one,
        without_radiation,
        date(2026, 12, 10),
        TARGETS[0],
    ):
        (day,) = new_base(as_it_was_known(inputs, past), out).days
        rebuilt = record.past_mw[record.world.day_index == record.world.days.index(past)]
        statuses.add(day.status)
        if day.status == "issued":
            np.testing.assert_allclose(rebuilt, mw(day), rtol=0, atol=1e-9, err_msg=str(past))
        else:
            assert np.isnan(rebuilt).all(), past

    assert statuses == {"issued", "too_few_members", "missing_hours"}
    first_target = record.world.days.index(TARGETS[0])
    outside = (record.world.day_index < first_target - 61) | (record.world.day_index > first_target)
    assert np.isnan(record.past_mw[outside]).all()


def test_a_past_day_of_23_hours_is_rebuilt_whole() -> None:
    target, past = date(2026, 4, 20), date(2026, 3, 29)
    inputs = invented_plant((target,), 75, site=Site(48, 11, 500), timezone="Europe/Berlin")
    record = BaseRecord(inputs)

    (day,) = new_base(as_it_was_known(inputs, past)).days
    rebuilt = record.past_mw[record.world.day_index == record.world.days.index(past)]

    assert len(rebuilt) == 23
    np.testing.assert_allclose(rebuilt, mw(day), rtol=0, atol=1e-9)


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


@pytest.mark.parametrize("name", CORRECTED_CASES)
def test_the_corrected_forecast_equals_the_laboratory_hour_by_hour(name: str) -> None:
    case = CORRECTED_CASES[name]()

    result = corrected(case.inputs, case.inverter_ac)

    assert result.version == "open-blend-v5-shared"
    expected = laboratory(f"{name}_corrected_mw")
    np.testing.assert_allclose(mw(*result.days), expected, rtol=0, atol=1e-9)
    for day, base in zip(result.days, new_base(case.inputs, case.inverter_ac).days, strict=True):
        kept = (mw(day) == mw(base)) & daylight(day)
        assert diagnostics(day).model == "long"
        assert diagnostics(day).uncorrected_hours == np.count_nonzero(kept) > 0
        assert np.count_nonzero(daylight(day) & ~kept) >= 6


@pytest.mark.parametrize(("target", "hours"), [(date(2026, 10, 25), 25), (date(2026, 3, 29), 23)])
def test_days_of_23_and_25_hours_are_corrected(target: date, hours: int) -> None:
    inputs = BASE_CASES[f"hours_{hours}"]().inputs

    (day,), (base,) = corrected(inputs).days, new_base(inputs).days

    assert (day.day, len(day.hours)) == (target, hours)
    assert [hour.start for hour in day.hours] == [hour.start for hour in base.hours]
    assert (mw(day) != mw(base)).sum() >= 6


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

    corrected(inputs)

    assert (share_of_a_tenth["tracker"] == expected).all()


def test_a_plant_with_stations_out_reads_like_a_smaller_sound_one(
    share_of_a_tenth: dict[str, FloatArray],
) -> None:
    case = CORRECTED_CASES["out_since_ten_days"]()
    left = 0.7 * AC_MW

    (day,) = corrected(case.inputs, case.inverter_ac).days
    (base,) = new_base(case.inputs, case.inverter_ac).days

    np.testing.assert_allclose(mw(day), np.minimum(mw(base) + 0.1 * left, left), atol=1e-12)
    np.testing.assert_allclose(share_of_a_tenth["dcac"], DC_MW / AC_MW)
    np.testing.assert_allclose(share_of_a_tenth["base"], mw(base) / left)
    assert diagnostics(day).lowest_cap_mw == pytest.approx(left)


def test_the_cap_falls_from_the_hour_the_stations_stop() -> None:
    case = BASE_CASES["out_from_noon"]()

    (day,), (sound,) = (
        new_base(case.inputs, case.inverter_ac).days,
        new_base(case.inputs).days,
    )

    np.testing.assert_array_equal(mw(day)[:12], mw(sound)[:12])
    assert mw(day)[:12].max() > 0.5 * AC_MW
    assert mw(sound)[12:].max() > 0.5 * AC_MW == mw(day)[12:].max()
    assert (diagnostics(day).lowest_cap_mw, diagnostics(sound).lowest_cap_mw) == (
        0.5 * AC_MW,
        AC_MW,
    )


@pytest.mark.parametrize("ac_mw", [None, 27 / 28 * 1.1 * AC_MW])
def test_an_outage_without_inverter_ac_or_with_enough_left_keeps_the_cap(
    ac_mw: float | None,
) -> None:
    case = with_stations_out(invented_plant((SUMMER,), 69), SUMMER - 5 * DAY, SUMMER + DAY, 1 / 28)
    out = tuple(replace(entry, ac_mw=ac_mw) for entry in case.inverter_ac)

    assert new_base(case.inputs, out) == new_base(case.inputs)
    assert corrected(case.inputs, out) == corrected(case.inputs)


@pytest.mark.parametrize(
    ("days", "ac_mw", "fault"),
    [((0, 0), (10.0, 20.0), "increasing"), ((0, 1), (10.0, 0.0), "positive")],
)
def test_unsound_inverter_ac_is_refused(
    days: Sequence[int], ac_mw: Sequence[float], fault: str
) -> None:
    inputs = invented_plant(TARGETS[:1], 8)
    out = tuple(
        InverterAcInService(midnight(inputs, TARGETS[0] + day * DAY), ac)
        for day, ac in zip(days, ac_mw, strict=True)
    )

    with pytest.raises(ValueError, match=fault):
        new_base(inputs, out)


def test_inverter_ac_needs_a_time_zone() -> None:
    noon = datetime(2026, 12, 22, 12)

    with pytest.raises(ValueError, match="timezone-aware"):
        new_base(invented_plant(TARGETS[:1], 8), (InverterAcInService(noon, 10.0),))


def test_inverter_ac_is_ordered_by_instant_when_the_clock_goes_back() -> None:
    """Out from the first 02:00 to the second, one hour later."""
    inputs = BASE_CASES["hours_25"]().inputs
    first = datetime(2026, 10, 25, 2, tzinfo=ZoneInfo("Europe/Berlin"))
    out = (InverterAcInService(first, 10.0), InverterAcInService(first.replace(fold=1), None))

    record = BaseRecord(inputs, out)

    lowered = record.world.starts[record.world.cap_mw == 10.0]
    assert lowered.tolist() == [datetime(2026, 10, 25)]


def test_days_counted_with_changing_weather_models_do_not_start_the_correction() -> None:
    """One model on all 60 days and two others in turn: the recent run has its days, the second
    model only half of them."""
    in_turn = (Member.GFS, Member.IFS025)
    inputs = without_runs(
        invented_plant(TARGETS[:1], 60),
        lambda run: (
            run.day != TARGETS[0]
            and run.member not in (Member.ICON_GLOBAL, in_turn[run.day.toordinal() % 2])
        ),
    )

    (day,) = corrected(inputs).days

    assert diagnostics(day).record_days == 30
    assert diagnostics(day).recent_from == TARGETS[0] - 31 * DAY
    assert diagnostics(day).model is None


@pytest.mark.parametrize(
    ("whole_days", "scarce_members", "model"),
    [(59, 0, None), (60, 0, "long"), (60, 2, "long"), (60, 3, None)],
)
def test_the_correction_needs_sixty_counted_days_of_the_second_best_weather_model(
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
    )
    inputs = without_runs(inputs, lambda run: run.member in scarce and run.day == last)

    (day,), (base,) = corrected(inputs).days, new_base(inputs).days

    counted = whole_days - (scarce_members == 3)
    assert (diagnostics(day).model, diagnostics(day).record_days) == (model, counted)
    assert (day == base) == (model is None)
    assert (day.hours == base.hours) == (model is None)
    assert (diagnostics(day).uncorrected_hours > 0) == (model is not None)


def test_only_a_day_v4_refuses_for_its_models_or_levels_is_refused() -> None:
    first, second = TARGETS[:2]
    young = without_runs(
        invented_plant((first, second), 20),
        lambda run: run.day == second and run.member is not Member.GFS,
    )
    younger = invented_plant((first,), 6)

    for version in (new_base, corrected):
        issued, alone = version(young).days
        (without_level,) = version(younger).days

        assert (issued.status, len(issued.hours)) == ("issued", 24)
        assert open_blend_v4(young).days[0].status == "short_analog_history"
        assert (alone.status, alone.hours) == ("too_few_members", ())
        assert (without_level.status, without_level.hours) == ("short_meter_history", ())
        assert diagnostics(without_level).record_days == 6
        assert diagnostics(without_level).member_meter_counts
        assert diagnostics(without_level).mean_level is None


def test_a_refused_day_still_names_its_lowest_cap() -> None:
    inputs = without_runs(
        invented_plant(TARGETS[:1], 20),
        lambda run: run.day == TARGETS[0] and run.member is not Member.GFS,
    )
    out = (InverterAcInService(midnight(inputs, TARGETS[0]), 0.4 * AC_MW),)

    (day,) = new_base(inputs, out).days

    assert day.status == "too_few_members"
    assert diagnostics(day).lowest_cap_mw == pytest.approx(0.4 * AC_MW)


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


def test_one_fit_gives_every_span_of_the_record_its_own_levels() -> None:
    record = BaseRecord(invented_plant(TARGETS[:1], 60))
    last = len(record.world.days) - 1
    for member, matrices in record.chains.items():
        fits = LevelFits.of(record.world, matrices.power_mw)
        for first, end in ((0, last), (0, 40), (17, 50), (last - 32, last)):
            world, chains = _span(record.world, record.chains, first, end)
            expected = fit_levels(world, chains[member].power_mw, world.meter_mwh)
            assert np.isfinite(expected).any()
            np.testing.assert_array_equal(fits.levels(first, end), expected)
