import io
import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from hashlib import sha256
from importlib.resources import files
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest

from pyracast.forecast_method import chain, irradiance, spa
from pyracast.forecast_method.chain import _MIDPOINT_OFFSETS, sun_path
from pyracast.forecast_method.contract import (
    SUB_STEPS,
    DatedFacts,
    DatedLayout,
    DayForecast,
    FixedMount,
    FloatArray,
    HourlyWeather,
    Member,
    MethodInput,
)
from pyracast.forecast_method.open_blend import layouts_in_service
from pyracast.shared_correction import day_net
from pyracast.shared_correction.base_record import BaseRecord, InverterAcInService
from pyracast.shared_correction.centre_base import CentreBase, _Recent
from pyracast.shared_correction.centre_light import (
    CentreWeather,
    HourSky,
    MetOfficeLight,
    ensemble_shares,
    hours_of,
    light_of_share,
    met_office_light,
)
from pyracast.shared_correction.centre_version import (
    CENTRE_VERSIONS,
    OPEN_BLEND_V6,
    OPEN_BLEND_V7,
    DayAtIssue,
    DayMembers,
    WithheldError,
    apply_day,
    centre_forecast,
    centre_net,
    centre_trees,
    prepare_day_past,
)
from pyracast.shared_correction.correction_file import DamagedCorrectionFileError
from pyracast.shared_correction.version import base_forecast
from tests.support import centre_weather as invented
from tests.support.shared_correction import (
    AC_MW,
    DAY,
    LABORATORY,
    SITE,
    TARGETS,
    invented_plant,
    midnight,
    with_german_run_by_day,
    with_stations_out,
    without_runs,
)

TOMORROW = TARGETS[0]
HISTORY = 75
REFERENCE = LABORATORY.with_name("day_net.npz")
(V6_FIT,) = CENTRE_VERSIONS[OPEN_BLEND_V6].fits
SHIPPED = files("pyracast.shared_correction")
type Change = Callable[[CentreWeather], CentreWeather]


@pytest.fixture(scope="module")
def inputs() -> MethodInput:
    return invented_plant(TARGETS[:2], HISTORY)


@pytest.fixture(scope="module")
def record(inputs: MethodInput) -> BaseRecord:
    return BaseRecord(inputs)


@pytest.fixture(scope="module")
def centre() -> CentreWeather:
    return invented.centre_weather(
        SITE, [TOMORROW - offset * DAY for offset in range(HISTORY - 5, -1, -1)]
    )


def open_blend_v6(record: BaseRecord, centre: CentreWeather, day: date) -> DayForecast:
    return centre_forecast(OPEN_BLEND_V6, record, centre, day)


def power(record: BaseRecord, centre: CentreWeather) -> FloatArray:
    day = open_blend_v6(record, centre, TOMORROW)
    assert (day.day, day.status) == (TOMORROW, "issued")
    return np.array([hour.power_mw for hour in day.hours], np.float64)


def models(record: BaseRecord, centre: CentreWeather) -> set[str]:
    return {str(member.value) for member in open_blend_v6(record, centre, TOMORROW).members_used}


FOUR = {member.value for member in Member}


def without(source: str) -> Change:
    def change(centre: CentreWeather) -> CentreWeather:
        held = getattr(centre, source)
        return replace(centre, **{source: {d: run for d, run in held.items() if d != TOMORROW}})

    return change


def test_the_run_of_the_met_office_takes_the_place_of_the_american_model(
    record: BaseRecord, centre: CentreWeather
) -> None:
    assert models(record, centre) == FOUR - {"gfs_global"} | {"ecmwf_ensemble", "ukmo_global"}
    assert models(record, without("met_office")(centre)) == FOUR | {"ecmwf_ensemble"}
    assert models(record, without("ensemble")(centre)) == FOUR - {"gfs_global"} | {"ukmo_global"}


def test_german_run_without_the_hours_of_night_gives_the_same_forecast(
    inputs: MethodInput, record: BaseRecord, centre: CentreWeather
) -> None:
    without_night = BaseRecord(with_german_run_by_day(inputs))

    assert open_blend_v6(without_night, centre, TOMORROW) == open_blend_v6(record, centre, TOMORROW)


@pytest.mark.parametrize("source", ["met_office", "ensemble", "clouds"])
def test_a_missing_source_changes_the_forecast_and_does_not_stop_it(
    record: BaseRecord, centre: CentreWeather, source: str
) -> None:
    whole, left = power(record, centre), power(record, without(source)(centre))

    assert np.abs(whole - left).max() > 1e-4
    assert ((left >= 0) & (left <= AC_MW)).all()


def test_the_version_is_withheld_without_both_sources_of_light(
    record: BaseRecord, centre: CentreWeather
) -> None:
    neither = without("met_office")(without("ensemble")(centre))

    with pytest.raises(WithheldError, match="no_run_of_a_weather_centre"):
        open_blend_v6(record, neither, TOMORROW)


@pytest.mark.parametrize(
    ("never_held", "used"),
    [
        ("ensemble", FOUR - {"gfs_global"} | {"ukmo_global"}),
        ("met_office", FOUR | {"ecmwf_ensemble"}),
    ],
)
def test_one_source_of_light_is_enough_when_the_other_never_came(
    record: BaseRecord, centre: CentreWeather, never_held: str, used: set[str]
) -> None:
    assert models(record, replace(centre, **{never_held: {}})) == used


def test_the_ensemble_stays_out_without_the_single_run_that_gives_its_level(
    inputs: MethodInput, centre: CentreWeather
) -> None:
    without_ecmwf = BaseRecord(without_runs(inputs, lambda run: run.member is Member.IFS025))

    assert models(without_ecmwf, centre) == {"icon_global", "ecmwf_aifs025_single", "ukmo_global"}


@pytest.mark.parametrize(
    ("ensemble_held", "reason"), [(False, "too_few_members"), (True, "no_hour_to_answer_for")]
)
def test_one_weather_model_for_the_day_withholds_the_version(
    inputs: MethodInput, centre: CentreWeather, reason: str, *, ensemble_held: bool
) -> None:
    alone = BaseRecord(
        without_runs(inputs, lambda run: run.day == TOMORROW and run.member is not Member.GFS)
    )
    held = centre if ensemble_held else without("ensemble")(centre)

    with pytest.raises(WithheldError, match=reason):
        open_blend_v6(alone, held, TOMORROW)


def test_runs_and_readings_that_come_later_change_nothing(
    inputs: MethodInput, record: BaseRecord, centre: CentreWeather
) -> None:
    after = TOMORROW + DAY
    later = invented.centre_weather(SITE, [after], lambda _: 0.1)
    more = CentreWeather(
        {**centre.ensemble, **later.ensemble},
        {**centre.met_office, **later.met_office},
        centre.clouds,
    )
    first_unknown = midnight(inputs, TOMORROW - DAY)
    read = replace(inputs, meter=tuple(hour for hour in inputs.meter if hour.start < first_unknown))

    np.testing.assert_array_equal(power(record, more), power(record, centre))
    np.testing.assert_array_equal(power(BaseRecord(read), centre), power(record, centre))


def test_more_light_in_the_runs_gives_more_power(record: BaseRecord, centre: CentreWeather) -> None:
    def with_share(share: float) -> CentreWeather:
        own = invented.centre_weather(SITE, [TOMORROW], lambda _: share)
        return replace(
            centre,
            ensemble={**centre.ensemble, **own.ensemble},
            met_office={**centre.met_office, **own.met_office},
        )

    assert power(record, with_share(0.9)).sum() > 1.1 * power(record, with_share(0.3)).sum()


def test_an_input_that_the_net_never_saw_withholds_the_day(
    record: BaseRecord, centre: CentreWeather
) -> None:
    clouds = {TOMORROW: np.full((3, 24), 101.0)}

    with pytest.raises(WithheldError, match="outside_what_was_learnt:cloud_low"):
        open_blend_v6(record, replace(centre, clouds=clouds), TOMORROW)


def test_a_recorded_partial_outage_caps_the_version(
    inputs: MethodInput, centre: CentreWeather
) -> None:
    case = with_stations_out(inputs, TOMORROW - 10 * DAY, TOMORROW + DAY, 0.6)
    sunny = invented.centre_weather(SITE, [TOMORROW], lambda _: 1.1)
    bright = replace(
        centre,
        ensemble={**centre.ensemble, **sunny.ensemble},
        met_office={**centre.met_office, **sunny.met_office},
    )

    reduced = power(BaseRecord(case.inputs, case.inverter_ac), bright)

    assert 0 < reduced.max() <= 0.4 * AC_MW < power(BaseRecord(inputs), bright).max()


def test_panels_far_above_the_inverters_withhold_the_day(
    inputs: MethodInput, centre: CentreWeather
) -> None:
    out = (InverterAcInService(midnight(inputs, TOMORROW), 0.2 * AC_MW),)

    with pytest.raises(WithheldError, match="outside_what_was_learnt:dcac"):
        open_blend_v6(BaseRecord(inputs, out), centre, TOMORROW)


def test_the_base_keeps_its_figures_beside_the_reserve(
    inputs: MethodInput, record: BaseRecord, centre: CentreWeather
) -> None:
    power(record, centre)

    for day in record.target_days:
        assert base_forecast(record, day) == base_forecast(BaseRecord(inputs), day)


def test_the_american_model_stays_on_days_without_the_other_run(
    record: BaseRecord, centre: CentreWeather
) -> None:
    gap = TOMORROW - 9 * DAY
    held = {day: run for day, run in centre.met_office.items() if day != gap}
    days = record.world.days
    base = CentreBase(
        record,
        replace(centre, met_office=held),
        centre_net(V6_FIT).direct_share,
        days.index(TOMORROW),
    ).base

    assert Member.GFS in base.levelled(days.index(gap))
    assert Member.GFS not in base.levelled(days.index(gap + DAY))


def test_every_share_gives_the_hourly_chain_with_one_clear_sky_per_array() -> None:
    inputs = invented_plant((TOMORROW,), 3)
    first = inputs.plant.facts_by_date[0]
    tracker = replace(inputs.plant.layouts_by_date[0].arrays[0], dc_share=0.6)
    east = replace(tracker, dc_share=0.4, mount=FixedMount(25, 90))
    west = replace(east, mount=FixedMount(35, 270), u_c=15)
    plant = replace(
        inputs.plant,
        facts_by_date=(first, DatedFacts(TOMORROW - 2 * DAY, 83, AC_MW)),
        layouts_by_date=(
            DatedLayout(first.first_day, (tracker, east)),
            DatedLayout(TOMORROW - DAY, (west, tracker)),
        ),
    )
    record = BaseRecord(replace(inputs, plant=plant))
    world = record.world
    days = np.array([day for day in world.days if day != TOMORROW - 2 * DAY], "datetime64[s]")
    sky = HourSky.over(SITE, days)
    direct = np.linspace(0.01, 0.93, 70 * 21).reshape(70, 21)
    with (
        patch.object(irradiance, "mount_plane", wraps=irradiance.mount_plane) as planes,
        patch.object(
            irradiance, "effective_irradiance", wraps=irradiance.effective_irradiance
        ) as effective,
    ):
        table, clear = _Recent(record, 0).power_by_share(days, sky, direct)

    air = record.weather[Member.IFS025]
    hours = hours_of(days)
    covered = np.isin(world.starts, hours)

    def placed(values: FloatArray) -> FloatArray:
        result = np.full(len(world.starts), np.nan)
        result[covered] = values[np.isin(hours, world.starts)]
        return result

    layouts = layouts_in_service(world, record.layouts)
    assert len(table) == 28
    for index, share in enumerate(np.linspace(0, 1.35, 28)):
        light = light_of_share(np.full(len(hours), share), sky, direct)
        dni, dhi = sky.beam_and_diffuse(light)
        weather = HourlyWeather(
            world.starts,
            placed(light.total),
            placed(dni),
            placed(dhi),
            air.temperature_c,
            air.wind_ms,
        )
        expected = chain.hourly_chain(SITE, layouts, weather)
        np.testing.assert_array_equal(table[index], expected.power_mw)
        np.testing.assert_array_equal(clear, expected.clear_mw)
    assert planes.call_count == 4
    assert effective.call_count == 4 * (28 + 1)

    with patch.object(irradiance, "mount_plane", wraps=irradiance.mount_plane) as reused_planes:
        table_again, clear_again = _Recent(record, 0).power_by_share(days, sky, direct)
    assert reused_planes.call_count == 0
    np.testing.assert_array_equal(table_again, table)
    np.testing.assert_array_equal(clear_again, clear)


def test_one_forecast_computes_no_position_of_the_sun_twice(
    inputs: MethodInput, centre: CentreWeather, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = BaseRecord(inputs)
    asked: list[FloatArray] = []
    geometric_position = spa.geometric_position

    def counted(moments: FloatArray, *site: float) -> tuple[FloatArray, FloatArray]:
        asked.append(moments)
        return geometric_position(moments, *site)

    monkeypatch.setattr(spa, "geometric_position", counted)

    open_blend_v6(record, centre, TOMORROW)
    base_forecast(record, TOMORROW)

    of_the_record = (record.world.starts[:, None] + _MIDPOINT_OFFSETS).astype(np.float64)
    sub_hours = [moments for moments in asked if moments.shape[1:] == (SUB_STEPS,)]
    np.testing.assert_array_equal(sub_hours[0], of_the_record)
    every_moment = np.concatenate(sub_hours).ravel()
    assert len(np.unique(every_moment)) == len(every_moment)
    with pytest.raises(ValueError, match="read-only"):
        record.sun_path.elevation[0] = 0


@pytest.mark.parametrize("beyond", [0, 5])
def test_the_suns_path_reaches_beyond_the_record(record: BaseRecord, beyond: int) -> None:
    starts = record.world.starts
    around = np.arange(-beyond, len(starts) + beyond, 7) * np.timedelta64(1, "h")
    hours = starts[0] + around

    path, alone = record.sun_path_at(hours), sun_path(SITE, hours)

    for name, values in vars(alone).items():
        np.testing.assert_array_equal(getattr(path, name), values, err_msg=name)


def test_plants_computed_side_by_side_get_what_each_gets_alone(
    inputs: MethodInput, centre: CentreWeather
) -> None:
    by_the_sea = replace(inputs, plant=replace(inputs.plant, site=replace(SITE, altitude_m=0)))

    def versions(record: BaseRecord) -> tuple[object, ...]:
        return open_blend_v6(record, centre, TOMORROW), base_forecast(record, TOMORROW)

    alone = [versions(BaseRecord(plant)) for plant in (inputs, by_the_sea)]
    beside = [BaseRecord(plant) for plant in (inputs, by_the_sea)]
    paths = [record.sun_path for record in beside]

    assert not np.array_equal(paths[0].elevation, paths[1].elevation)
    assert [versions(record) for record in beside] == alone
    assert alone[0] != alone[1]


def test_days_that_only_one_source_holds_keep_their_own_sky(
    record: BaseRecord, centre: CentreWeather
) -> None:
    gap = TOMORROW - 9 * DAY
    other_gap = TOMORROW - 4 * DAY
    uneven = replace(
        centre,
        ensemble={d: run for d, run in centre.ensemble.items() if d != gap},
        met_office={d: run for d, run in centre.met_office.items() if d != other_gap},
        weathernext={TOMORROW: invented.weathernext_light(SITE, TOMORROW, 0.5)},
    )
    index = record.world.days.index(TOMORROW)
    direct_share = centre_net(V6_FIT).direct_share

    with patch.object(HourSky, "over", wraps=HourSky.over) as skies:
        first_base = CentreBase(record, uneven, direct_share, index)
        for held in (uneven.ensemble, uneven.met_office, uneven.weathernext):
            days = np.array(sorted(held), "datetime64[s]")
            shared = first_base._sky_on(days)
            for name, values in vars(HourSky.over(SITE, days)).items():
                np.testing.assert_array_equal(getattr(shared, name), values, err_msg=name)
        before_reuse = skies.call_count
        second_base = CentreBase(record, uneven, direct_share, index)
        repeat = second_base._sky_on(np.array([TOMORROW], "datetime64[s]"))
        assert skies.call_count == before_reuse

    for name, values in vars(HourSky.over(SITE, np.array([TOMORROW], "datetime64[s]"))).items():
        np.testing.assert_array_equal(getattr(repeat, name), values, err_msg=name)


# --- light ----------------------------------------------------------------------------------------


def sky_of(day: date) -> tuple[Any, HourSky]:
    days = np.array([day], "datetime64[s]")
    return days, HourSky.over(SITE, days)


@pytest.mark.parametrize("day", [date(2026, 6, 21), date(2026, 12, 21)])
def test_half_of_the_clear_light_stays_half_on_either_clock(day: date) -> None:
    days, sky = sky_of(day)
    starts = days[0] + np.arange(3, 18) * np.timedelta64(1, "h")
    tenth = HourSky.over(SITE, days)
    of_the_hour = MetOfficeLight(0.5 * tenth.clear[3:18], 0.2 * tenth.clear[3:18], False)
    ends = np.interp(np.arange(3, 18), np.arange(24) + 0.5, sky.clear)
    at_the_stamp = MetOfficeLight(0.5 * ends, 0.2 * ends, True)

    mean = met_office_light(SITE, days, [of_the_hour], sky)
    instant = met_office_light(SITE, days, [at_the_stamp], sky)

    assert len(starts) == 15
    np.testing.assert_allclose(mean.total, 0.5 * sky.clear, atol=1e-9)
    assert (mean.direct <= mean.total).all()
    bright = sky.clear > 200
    np.testing.assert_allclose(instant.total[bright], 0.5 * sky.clear[bright], rtol=0.08)


def test_a_block_of_the_ensemble_keeps_its_share_and_dark_ones_take_the_next() -> None:
    _, sky = sky_of(date(2026, 12, 21))
    blocks = sky.clear.reshape(8, 3).mean(axis=1)
    light = blocks[1:6, None] * np.array([[0.2, 0.4]] * 2 + [[0.6, 0.8]] * 3)

    shares = ensemble_shares([light], sky)

    assert shares.shape == (24, 2)
    np.testing.assert_allclose(shares[:9], np.broadcast_to([0.2, 0.4], (9, 2)))
    np.testing.assert_allclose(shares[9:], np.broadcast_to([0.6, 0.8], (15, 2)))


def test_the_learnt_share_of_direct_light_grows_with_a_clear_sky() -> None:
    _, sky = sky_of(date(2026, 6, 21))
    table = centre_net(V6_FIT).direct_share

    clear, dull = (light_of_share(np.full(24, k), sky, table) for k in (1.0, 0.3))

    np.testing.assert_allclose(clear.total, sky.clear)
    assert clear.direct[9] / clear.total[9] > 0.6 > 0.1 > dull.direct[9] / dull.total[9]


# --- files ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("day", ["winter", "summer"])
def test_the_shipped_net_gives_what_the_laboratory_gives(day: str) -> None:
    net = centre_net(V6_FIT)
    with np.load(REFERENCE, allow_pickle=False) as fixture:
        rows, hours, asked, expected = (
            fixture[f"{day}_{name}"] for name in ("rows", "hours", "asked", "share")
        )
    by_name = dict(zip([rule.name for rule in net.inputs], rows.T, strict=True))

    share = net.share(by_name, hours, asked)

    assert np.abs(expected).max() > 0.05
    np.testing.assert_allclose(share, expected, rtol=0, atol=2e-6)


@pytest.mark.parametrize(
    ("name", "value", "asked", "left"),
    [
        ("icon_power", 1.0000000002, True, False),
        ("icon_power", 1.001, True, True),
        ("aifs_power", np.nan, True, False),
        ("kb", np.nan, True, True),
        ("dcac", 1.12, True, True),
        # An hour with a low sun, which the net sees and does not answer for.
        ("wind", 61.0, False, True),
        ("sun", 0.02, False, False),
        ("sun", 0.02, True, True),
        ("kb", np.nan, False, False),
    ],
)
def test_the_net_names_an_input_that_leaves_what_it_learnt(
    name: str, value: float, *, asked: bool, left: bool
) -> None:
    net = centre_net(V6_FIT)
    inputs = {rule.name: np.full(3, (rule.low + rule.high) / 2) for rule in net.inputs}
    inputs[name] = np.array([inputs[name][0], value, inputs[name][0]])

    assert net.outside(inputs, np.array([True, asked, True])) == ((name,) if left else ())


def _changed(change: Callable[[dict[str, Any]], None]) -> bytes:
    with np.load(io.BytesIO(SHIPPED.joinpath(V6_FIT.net).read_bytes())) as stored:
        arrays = {name: stored[name] for name in stored.files}
    change(arrays)
    out = io.BytesIO()
    np.savez(out, **arrays)
    return out.getvalue()


def _other_format(arrays: dict[str, Any]) -> None:
    meta = json.loads(bytes(arrays["meta"]))
    arrays["meta"] = np.frombuffer(json.dumps(meta | {"format": "other"}).encode(), np.uint8)


def _short_mean(arrays: dict[str, Any]) -> None:
    arrays["mean"] = arrays["mean"][:-1]


def _short_layer(arrays: dict[str, Any]) -> None:
    arrays["near.1.weight"] = arrays["near.1.weight"][..., :-1]


def _no_meta(arrays: dict[str, Any]) -> None:
    del arrays["meta"]


def _missing_number(arrays: dict[str, Any]) -> None:
    arrays["mean"] = np.where(np.arange(len(arrays["mean"])) == 0, np.nan, arrays["mean"])


@pytest.mark.parametrize(
    "change", [_other_format, _short_mean, _short_layer, _missing_number, _no_meta]
)
def test_a_net_that_does_not_fit_together_is_refused(
    change: Callable[[dict[str, Any]], None],
) -> None:
    content = _changed(change)

    with pytest.raises(DamagedCorrectionFileError):
        day_net.read_net(content, sha256(content).hexdigest())
    with pytest.raises(DamagedCorrectionFileError, match="fingerprint"):
        day_net.read_net(content, V6_FIT.net_sha256)


@pytest.mark.parametrize(
    ("version", "trees_alone", "models"),
    [
        (OPEN_BLEND_V6, 0, ["seed21", "seed22", "seed23"]),
        (OPEN_BLEND_V7, 31, ["T21", "T22", "T23", "F21", "F22", "F23"]),
    ],
)
def test_trees_and_net_are_asked_the_same_of_a_plant(
    version: str, trees_alone: int, models: list[str]
) -> None:
    """But for the last days, which only trees read and whose limits hold for every plant."""
    for fit in CENTRE_VERSIONS[version].fits:
        trees, net = centre_trees(fit), centre_net(fit)
        limits = {rule.name: rule for rule in net.inputs}

        assert list(trees.models) == models
        alone = [rule for rule in trees.inputs if rule.name not in limits]
        assert len(alone) == trees_alone
        assert all(rule.may_be_missing for rule in alone)
        assert all(limits[rule.name] == rule for rule in trees.inputs if rule not in alone)


def test_a_file_that_is_not_the_fits_own_is_refused() -> None:
    fit = replace(V6_FIT, trees_sha256="0" * 64, net_sha256="0" * 64)

    for read in (centre_trees, centre_net):
        with pytest.raises(DamagedCorrectionFileError, match="fingerprint"):
            read(fit)
        with pytest.raises(DamagedCorrectionFileError, match="unreadable"):
            read(replace(fit, trees="gone.npz", net="gone.npz"))


def test_a_fit_answers_for_the_same_days_for_good() -> None:
    """A new fit may only add a line: another one here changes days that were issued."""
    listed = [
        (version, fit.first_day, *(digest[:8] for digest in fit.digests.values()))
        for version, known in CENTRE_VERSIONS.items()
        for fit in known.fits
    ]

    assert listed == [
        (OPEN_BLEND_V6, date.min, "5f5e08a6", "f2593e35"),
        (OPEN_BLEND_V7, date.min, "894ae33b", "d564121a"),
        (OPEN_BLEND_V7, date(2026, 12, 22), "28a01ed9", "140a634a"),
        (OPEN_BLEND_V7, date.min, "894ae33b", "d564121a", "c3c7029e"),
        (OPEN_BLEND_V7, date(2026, 12, 22), "28a01ed9", "140a634a", "50a6a5f2"),
    ]


@pytest.mark.parametrize(
    ("day", "position"),
    [
        (date(2026, 4, 4), 2),
        (date(2026, 12, 21), 2),
        (date(2026, 12, 22), 3),
        (date(2027, 6, 1), 3),
    ],
)
def test_the_forecast_day_chooses_a_fit_that_never_saw_it(day: date, position: int) -> None:
    known = CENTRE_VERSIONS[OPEN_BLEND_V7]

    fit = known.fit_on(day)
    assert fit == known.fits[position]
    assert fit.learnt_until < day
    # An issue from before the second learner names two files and finds them again.
    before = known.fits[position - 2]
    assert (before.second, before.learnt_until) == (None, fit.learnt_until)
    assert known.fit_with(before.digests) == before
    assert known.fit_with(fit.digests) == fit


def test_optional_centre_without_a_level_issues_the_original_blend_with_stages(
    inputs: MethodInput,
) -> None:
    day = TARGETS[1]
    pair = without_runs(
        inputs, lambda run: run.day == day and run.member not in (Member.GFS, Member.ICON_GLOBAL)
    )
    weather = replace(invented.centre_weather(SITE, [day]), ensemble={})
    result = centre_forecast(OPEN_BLEND_V7, BaseRecord(pair), weather, day, needs_a_run=False)
    assert result.status == "issued"
    assert result.stages is not None

    error = ArithmeticError("Stage capture failed")
    with patch("pyracast.forecast_method.open_blend._stages", side_effect=error):
        partial = centre_forecast(OPEN_BLEND_V7, BaseRecord(pair), weather, day, needs_a_run=False)
    assert partial.hours == result.hours
    assert partial.stages is None
    assert partial.stages_error is error


def test_no_road_asks_a_fit_about_a_day_that_taught_it() -> None:
    """Whatever an issue recorded: the reading of that day would answer for itself."""
    inputs = invented_plant((TOMORROW,), 20)
    empty = CentreWeather({}, {}, {})
    members = DayMembers(tuple(Member), tuple(Member))
    record = BaseRecord(replace(inputs, runs=()))
    at_issue = DayAtIssue(inputs.slot_at, inputs.runs, empty, None, needs_a_run=False)

    def answers(learnt_until: date) -> Iterator[Callable[[], object]]:
        fit = replace(CENTRE_VERSIONS[OPEN_BLEND_V7].fits[0], learnt_until=learnt_until)
        past = prepare_day_past(OPEN_BLEND_V7, record, empty, TOMORROW, members)
        yield lambda: centre_forecast(
            OPEN_BLEND_V7, BaseRecord(inputs), empty, TOMORROW, fit=fit, needs_a_run=False
        )
        yield lambda: prepare_day_past(OPEN_BLEND_V7, record, empty, TOMORROW, members, fit=fit)
        yield lambda: apply_day(replace(past, fit=fit), at_issue, inputs.plant)

    for answer in answers(TOMORROW - DAY):
        answer()
    for answer in answers(TOMORROW):
        with pytest.raises(WithheldError, match="learnt_that_day"):
            answer()


def test_only_the_full_record_can_supply_missing_levels() -> None:
    inputs = invented_plant((TOMORROW,), 20)
    empty = CentreWeather({}, {}, {})
    members = DayMembers(tuple(Member), tuple(Member))
    history = replace(inputs, runs=())
    at_issue = DayAtIssue(inputs.slot_at, inputs.runs, empty, None, needs_a_run=False)
    past = prepare_day_past(OPEN_BLEND_V7, BaseRecord(history), empty, TOMORROW, members)
    full = centre_forecast(OPEN_BLEND_V7, BaseRecord(inputs), empty, TOMORROW, needs_a_run=False)
    with patch("pyracast.shared_correction.level_fits.LevelFits.of", side_effect=AssertionError):
        assert apply_day(past, at_issue, inputs.plant) == full
    with pytest.raises(WithheldError, match="no_run_of_a_weather_centre"):
        apply_day(past, replace(at_issue, needs_a_run=True), inputs.plant)
    with pytest.raises(ValueError, match="same site and target hours"):
        apply_day(past, at_issue, replace(inputs.plant, site=replace(SITE, altitude_m=1.0)))
    short = prepare_day_past(
        OPEN_BLEND_V7, BaseRecord(replace(history, meter=())), empty, TOMORROW, members
    )
    with pytest.raises(WithheldError, match="full_record_required"):
        apply_day(short, at_issue, inputs.plant)
