from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

import pytest

from pyracast.outage_engine.stops import Output, Proof, Reading, Stop, find_stops, silenced

type Light = tuple[float | None, ...]

HOUR = timedelta(hours=1)
MONDAY = date(2026, 11, 2)
BRIGHT: Light = (400.0, 420.0, 380.0)
STANDING, PRODUCING, MISSING = Output.STANDING, Output.PRODUCING, Output.MISSING


def at(hour: float, day: int = 0) -> datetime:
    return datetime(2026, 11, 2 + day, tzinfo=UTC) + hour * HOUR


def day_of(
    outputs: dict[int, Output],
    *,
    day: int = 0,
    light: dict[int, Light] | None = None,
    minutes: int = 60,
) -> list[Reading]:
    """A day lit from 06:00 to 18:00 whose hours produce unless `outputs` says otherwise."""
    step = timedelta(minutes=minutes)
    rows = []
    for index in range(24 * 60 // minutes):
        start = at(0, day) + index * step
        lit = 6 <= start.hour < 18
        seen = (light or {}).get(start.hour, BRIGHT) if lit else (0.0, 0.0, 0.0)
        output = outputs.get(start.hour, PRODUCING if lit else STANDING)
        rows.append(
            Reading(
                start,
                start + step,
                MONDAY + timedelta(days=day),
                output,
                seen,
                30.0 if lit else -30.0,
            )
        )
    return rows


def hours(first: int, last: int, output: Output = STANDING) -> dict[int, Output]:
    return dict.fromkeys(range(first, last), output)


def only(readings: Sequence[Reading]) -> Stop:
    [stop] = find_stops(readings)
    return stop


@pytest.mark.parametrize("minutes", [60, 15])
def test_one_bright_hour_at_zero_proves_a_stop_and_gives_its_hours(minutes: int) -> None:
    stop = only(day_of(hours(11, 12), minutes=minutes))
    assert (stop.proof, stop.span) == (Proof.PROVEN, (at(11), at(12)))
    assert (stop.until_dusk, stop.resumed) == (False, True)


def test_less_than_an_hour_is_no_stop() -> None:
    readings = day_of({}, minutes=15)
    for index in (44, 45, 46):
        row = readings[index]
        readings[index] = Reading(
            row.starts_at, row.ends_at, row.day, STANDING, row.light_wm2, row.sun_degrees
        )
    assert find_stops(readings) == ()


@pytest.mark.parametrize(
    ("light", "proof"),
    [
        ((250.0, 210.0, 200.0), Proof.PROVEN),
        ((250.0, None, 200.0), Proof.PROVEN),
        # A satellite with a hole reports zero under a sky that the others see bright.
        ((250.0, 0.0, 200.0), Proof.PROVEN),
        ((900.0, 900.0, 30.0), Proof.LIGHT_DISPUTED),
        ((900.0, None, None), Proof.LIGHT_MISSING),
        ((None, None, None), Proof.LIGHT_MISSING),
        ((150.0, 150.0, 150.0), Proof.LIGHT_DISPUTED),
    ],
)
def test_every_satellite_present_must_see_a_bright_hour(light: Light, proof: Proof) -> None:
    assert only(day_of(hours(11, 12), light={11: light})).proof is proof


def test_two_weaker_hours_need_all_three_satellites() -> None:
    weak: Light = (120.0, 130.0, 110.0)
    assert only(day_of(hours(11, 13), light={11: weak, 12: weak})).proof is Proof.PROVEN
    two: Light = (120.0, None, 110.0)
    stop = only(day_of(hours(11, 13), light={11: two, 12: two}))
    assert stop.proof is Proof.LIGHT_DISPUTED


def test_a_dark_day_at_zero_is_no_stop() -> None:
    dark: Light = (20.0, 30.0, 25.0)
    assert find_stops(day_of(hours(6, 18), light=dict.fromkeys(range(6, 18), dark))) == ()


def test_a_proven_stop_reaches_over_dimmer_hours_beside_it() -> None:
    dim: Light = (80.0, 70.0, 90.0)
    stop = only(day_of(hours(11, 18), light=dict.fromkeys(range(13, 18), dim)))
    assert stop.span == (at(11), at(18))
    assert [row.starts_at for row in stop.proven] == [at(11), at(12)]
    assert (stop.until_dusk, stop.resumed) == (True, False)


def test_missing_readings_never_prove_or_join_a_stop() -> None:
    assert find_stops(day_of(hours(6, 18, MISSING))) == ()
    stops = find_stops(day_of(hours(8, 10) | hours(10, 13, MISSING) | hours(13, 15)))
    assert [stop.span for stop in stops] == [(at(8), at(10)), (at(13), at(15))]


def test_a_missing_reading_in_weak_light_cuts_a_stop() -> None:
    readings = day_of(hours(10, 13) | hours(11, 12, MISSING), light={11: (30.0, 30.0, 30.0)})
    assert [stop.span for stop in find_stops(readings)] == [(at(10), at(11)), (at(12), at(13))]


def test_every_bright_part_of_a_stop_proves_it() -> None:
    dim: Light = (80.0, 80.0, 80.0)
    stop = only(day_of(hours(8, 13), light={9: dim, 11: dim}))
    assert [row.starts_at for row in stop.proven] == [at(8), at(10), at(12)]


def test_a_stop_goes_on_over_the_night_only_when_the_next_morning_stands_too() -> None:
    evening = day_of(hours(15, 18))
    assert only([*evening, *day_of(hours(6, 9), day=1)]).span == (at(15), at(9, day=1))
    resumed = only([*evening, *day_of({}, day=1)])
    assert (resumed.span, resumed.until_dusk, resumed.resumed) == ((at(15), at(18)), True, True)
    silent = only([*evening, *day_of(hours(0, 24, MISSING), day=1)])
    assert (silent.until_dusk, silent.resumed) == (True, False)


def test_a_day_that_produces_at_night_proves_nothing() -> None:
    shifted = day_of(hours(0, 3, PRODUCING) | hours(11, 13))
    assert only(shifted).proof is Proof.CLOCK_DOUBTED


def test_silenced_hours_leave_only_what_they_do_not_cover() -> None:
    readings = day_of(hours(8, 16))
    [stop] = find_stops(silenced(readings, [(at(7.5), at(13.5))]))
    assert stop.span == (at(14), at(16))
    assert find_stops(silenced(readings, [(at(0), at(24))])) == ()
