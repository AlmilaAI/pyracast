import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import cast

import pytest

from pyracast.plants.outage_signals import (
    DetectionCheckpoint,
    DetectionHour,
    ObservationWindow,
    OutageSignal,
    ReferencePiece,
    advance_reference,
    continue_stop,
    daily_comparison,
    initial_checkpoint,
    recover_stop,
    short_stops,
)

START = datetime(2026, 5, 1, 8, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def hour(
    index: int,
    actual: float | None,
    *,
    raw: float = 40,
    start: datetime = START,
) -> DetectionHour:
    begin = start + index * HOUR
    return DetectionHour(
        begin,
        begin + HOUR,
        (ReferencePiece(0.25, raw * 0.5, 1), ReferencePiece(0.75, raw * 7 / 6, 2)),
        actual,
        ("manual",),
        (index + 1,),
        (),
        raw * 5,
    )


def test_stop_uses_native_clipped_reference_and_explicit_recovery() -> None:
    rows = (hour(0, 0), hour(1, 1), hour(2, 32))
    [stop] = short_stops(
        START.date(),
        rows,
        None,
        dc_mw=100,
        cap_mw=60,
        as_of=START + DAY,
        reference_source="solcast_estimated_actuals",
    )
    assert stop.status == "recovered"
    assert stop.starts_at == START
    assert stop.observed_through == stop.ends_at == START + 2 * HOUR
    assert stop.actual_mwh == 1
    assert stop.expected_mwh == pytest.approx(60)
    assert stop.severity == pytest.approx(59 / 60)
    assert stop.evidence["expected_lower_mwh"] == pytest.approx(48)
    assert stop.evidence["comparison_intervals"] == [
        [START.isoformat(), (START + 2 * HOUR).isoformat()],
    ]
    assert stop.evidence["reference_snapshot_ids"] == [1, 2]
    assert stop.evidence["meter_observation_ids"] == [1, 2]


@pytest.mark.parametrize(
    "measurements",
    [
        (0, None, 0),
        (0, -1, 0),
        (0, float("nan"), 0),
        (3, 8, 5),
        (None, 20, 22),
    ],
)
def test_stop_requires_contiguous_power_and_one_measured_near_zero(
    measurements: tuple[float | None, ...],
) -> None:
    assert not short_stops(
        START.date(),
        tuple(hour(i, value) for i, value in enumerate(measurements)),
        None,
        dc_mw=100,
        cap_mw=70,
        as_of=START + DAY,
        reference_source="solcast_estimated_actuals",
    )


def test_short_stop_distinguishes_missing_follow_up_from_later_recovery() -> None:
    rows = (hour(0, 0), hour(1, 0))
    arguments = {"dc_mw": 100.0, "cap_mw": 60.0}
    [pending] = short_stops(
        START.date(),
        rows,
        None,
        **arguments,
        as_of=START + DAY,
        reference_source="solcast_estimated_actuals",
    )
    assert pending.status == "ongoing"
    assert pending.ends_at is None
    assert (
        recover_stop(
            pending,
            START.date(),
            (hour(2, None), hour(3, 0, raw=9)),
            **arguments,
            as_of=START + DAY,
        )
        == pending
    )
    unauditable = replace(pending, evidence={})
    assert (
        recover_stop(unauditable, START.date(), (hour(0, 30),), **arguments, as_of=START + DAY)
        == unauditable
    )
    assert (
        recover_stop(pending, START.date(), (hour(0, 30),), **arguments, as_of=START + DAY)
        == pending
    )
    later = START + 20 * DAY
    stale = recover_stop(pending, later.date(), (), **arguments, as_of=later)
    assert stale.status == "stale"
    assert stale.ends_at is None
    again = recover_stop(stale, START.date(), (), **arguments, as_of=START + DAY)
    assert again.status == "ongoing"
    [stale_with_no_follow_up] = short_stops(
        START.date(),
        rows,
        None,
        **arguments,
        as_of=later,
        reference_source="solcast_estimated_actuals",
    )
    assert stale_with_no_follow_up == stale
    recovered = recover_stop(
        stale, later.date(), (hour(0, 30, start=later),), **arguments, as_of=later
    )
    assert recovered.status == "recovered"
    assert recovered.ends_at == later
    assert recovered.observed_through == START + 2 * HOUR


def day_measure(day: date, ratio: float, factor: float) -> ObservationWindow:
    as_dt = datetime.combine(day, START.timetz())
    window = daily_comparison(
        day,
        tuple(hour(i, 40 * ratio, start=as_dt) for i in range(4)),
        factor=factor,
        dc_mw=100,
        cap_mw=65,
    )
    assert window is not None
    return window


def test_months_of_low_output_neither_lower_the_reference_nor_hide_a_stop() -> None:
    state = _seeded()
    reference = state["baseline"]
    assert reference is not None
    assert reference["factor"] == pytest.approx(0.8)
    for offset in range(14, 145):
        state = _advance(state, offset, 0.6)
        state = cast(DetectionCheckpoint, json.loads(json.dumps(state)))
    assert state == {**initial_checkpoint(), "baseline": reference}

    begin = START + 145 * DAY
    [stop] = short_stops(
        begin.date(),
        tuple(hour(i, value, start=begin) for i, value in enumerate((24, 0, 0, 24))),
        state["baseline"],
        dc_mw=100,
        cap_mw=60,
        as_of=begin + DAY,
        reference_source="dwd_mtg_open_meteo",
    )
    assert (stop.starts_at, stop.ends_at) == (begin + HOUR, begin + 3 * HOUR)
    assert stop.expected_mwh == pytest.approx(64)
    assert stop.evidence["reference_factor"] == stop.evidence["baseline_factor"]
    assert stop.evidence["baseline_factor"] == pytest.approx(0.8)


def test_meter_coverage_and_cap_censoring_keep_false_loss_out_of_the_reference() -> None:
    day = START.date()
    normal = (hour(0, 32), hour(1, 32), hour(2, 32), hour(3, 32))
    settings = {"factor": 0.8, "dc_mw": 100.0, "cap_mw": 65.0}
    clipped = replace(hour(4, 32), reference=(ReferencePiece(1, 40, 1, clipped=True),))
    window = daily_comparison(
        day, (*normal, clipped, hour(5, 65), hour(6, None, raw=5)), **settings
    )
    assert window is not None
    assert window["compared_hours"] == 4
    assert window["actual_mwh"] == window["expected_mwh"] == pytest.approx(128)
    assert daily_comparison(day, (*normal[:3], hour(3, None), hour(4, None)), **settings) is None
    assert daily_comparison(day, (*normal[:2], hour(2, 20, raw=100)), **settings) is None
    assert (
        daily_comparison(day, (*normal, replace(hour(4, 10), reference=())), **settings) == window
    )


def test_unstable_and_extremely_low_data_do_not_define_a_healthy_reference() -> None:
    state = initial_checkpoint()
    for index in range(28):
        day = (START + index * DAY).date()
        ratio = 0.6 if index % 2 == 0 else 1.3
        state = advance_reference(state, day, day_measure(day, ratio, 1))
    assert state["baseline"] is None
    start = START + 80 * DAY
    assert advance_reference(state, start.date(), day_measure(start.date(), 0.3, 1)) == state
    state = advance_reference(state, start.date(), day_measure(start.date(), 0.8, 1))
    assert len(state["seed"]) == 1


def test_consecutive_sunlit_stops_with_no_recovery_keep_the_first_start() -> None:
    def detect(begin: datetime, readings: tuple[float, ...]) -> list[OutageSignal]:
        return short_stops(
            begin.date(),
            tuple(hour(i, value, start=begin) for i, value in enumerate(readings)),
            None,
            dc_mw=100,
            cap_mw=60,
            as_of=begin + DAY,
            reference_source="solcast_estimated_actuals",
        )

    [first] = detect(START, (32, 0, 0))
    [second] = detect(START + DAY, (0, 0, 32))
    continued = continue_stop(first, second, (START + DAY).date())
    assert continued is not None
    assert continued.starts_at == first.starts_at
    assert continued.observed_through == second.observed_through
    assert continued.ends_at == second.ends_at
    assert continued.actual_mwh == 0
    assert continued.expected_mwh == pytest.approx(120)
    assert continued.evidence["compared_hours"] == 4
    assert continued.evidence["observed_from"] == first.starts_at.isoformat()
    assert continued.evidence["comparison_intervals"] == second.evidence["comparison_intervals"]
    assert continue_stop(first, second, (START + 2 * DAY).date()) is None


def _advance(state: DetectionCheckpoint, offset: int, actual_factor: float) -> DetectionCheckpoint:
    day = (START + offset * DAY).date()
    baseline = state["baseline"]
    factor = baseline["factor"] if baseline is not None else 1.0
    return advance_reference(state, day, day_measure(day, actual_factor, factor))


def _seeded(actual_factor: float = 0.8) -> DetectionCheckpoint:
    state = initial_checkpoint()
    for offset in range(14):
        state = _advance(state, offset, actual_factor)
    return state


def test_low_onboarding_reference_can_only_follow_a_sustained_upward_change() -> None:
    state = _seeded(0.65)
    old = state["baseline"]
    assert old is not None
    for offset in range(14, 27):
        state = _advance(state, offset, 0.8)
    assert state["baseline"] == old
    state = _advance(state, 27, 1.50)
    assert state["seed"] == []
    state = _advance(state, 28, 0.8)
    state = _advance(state, 29, 0.72)
    assert state["seed"] == []
    for offset in range(30, 44):
        state = _advance(state, offset, 0.8)
    raised = state["baseline"]
    assert raised is not None
    assert old["factor"] == pytest.approx(0.65)
    assert raised["factor"] == pytest.approx(0.8)
    assert raised["windows"][0]["day"] == (START + 30 * DAY).date().isoformat()
    assert state["seed"] == []


def test_hours_at_the_cap_alone_give_no_day_to_compare() -> None:
    plateau = tuple(hour(i, 7.5, raw=18) for i in range(4))
    assert daily_comparison(START.date(), plateau, factor=0.8, dc_mw=12.0, cap_mw=10.0) is None


# The smallest positive float: less than half of it rounds to 0 MW.
VANISHING_MW = 5e-324


@pytest.mark.parametrize(
    ("power_mw", "dc_mw"), [(VANISHING_MW * 0.4, VANISHING_MW), (float("nan"), 100.0)]
)
def test_an_hour_without_positive_finite_expected_energy_is_not_compared(
    power_mw: float, dc_mw: float
) -> None:
    hours = tuple(
        DetectionHour(
            START + index * HOUR,
            START + (index + 1) * HOUR,
            (ReferencePiece(1, power_mw, None),),
            0.0,
        )
        for index in range(4)
    )
    assert daily_comparison(START.date(), hours, factor=1.0, dc_mw=dc_mw, cap_mw=65) is None
