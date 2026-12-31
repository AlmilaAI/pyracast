from itertools import combinations

import numpy as np
import pytest

from pyracast.forecast_method.contract import FloatArray
from pyracast.method_forecasts.settled_terms import (
    Days,
    Treatment,
    fault,
    in_the_dark,
    learn,
    non_negative_fit,
    translate,
)

LEARNT, OPEN = 60, 12
PROFILE = np.array(
    [0.0] * 7 + [1.0, 3.0, 6.0, 8.0, 9.0, 9.0, 8.0, 6.0, 3.0, 1.0] + [0.0] * 7, dtype=np.float64
)
DAYLIGHT = np.tile([6.5, 17.5], (LEARNT + OPEN, 1))


def truth() -> FloatArray:
    """Days of different weather, whose shapes differ too."""
    random = np.random.default_rng(7)
    brightness = random.uniform(0.3, 1.0, (LEARNT + OPEN, 1))
    clouds = random.uniform(0.7, 1.0, (LEARNT + OPEN, 24))
    return np.asarray(PROFILE * brightness * clouds)


def late(energy: FloatArray, hours: int) -> FloatArray:
    return np.roll(energy.ravel(), hours).reshape(energy.shape)


def days(live: FloatArray, settled: FloatArray, first_open: int = LEARNT) -> Days:
    known = settled.copy()
    known[first_open:] = np.nan
    return Days(
        live, known, DAYLIGHT, np.zeros(live.shape, bool), np.full(len(live), 5.0), first_open
    )


def no_light() -> FloatArray:
    raise AssertionError("The satellites are asked only about a change of scale.")


def nearest_by_every_subset(columns: FloatArray, wanted: FloatArray) -> FloatArray:
    best, least = np.zeros(columns.shape[1]), float(wanted @ wanted)
    for size in range(1, columns.shape[1] + 1):
        for chosen in combinations(range(columns.shape[1]), size):
            part = np.linalg.pinv(columns[:, chosen]) @ wanted
            missed = float(((columns[:, chosen] @ part - wanted) ** 2).sum())
            if (part >= 0).all() and missed < least - 1e-12:
                best, least = np.zeros(columns.shape[1]), missed
                best[list(chosen)] = part
    return best


@pytest.mark.parametrize("seed", range(12))
def test_the_fit_is_the_best_of_every_choice_of_columns(seed: int) -> None:
    random = np.random.default_rng(seed)
    base = random.uniform(0, 5, 46)
    # Neighbouring hours resemble each other as those of a sunny day do.
    columns = np.stack([base[n : n + 40] + random.normal(0, 0.3, 40) for n in range(7)], axis=1)
    wanted = columns @ random.uniform(-0.5, 1, 7) + random.normal(0, 0.2, 40)
    found = non_negative_fit(columns, wanted)
    assert (found >= 0).all()
    assert found == pytest.approx(nearest_by_every_subset(columns, wanted), abs=1e-8)


def test_a_column_that_the_others_nearly_say_takes_no_part() -> None:
    random = np.random.default_rng(3)
    columns = random.uniform(0, 1, (800, 7))
    columns[:, 5] = 1e-10 * random.uniform(0, 1, 800)
    columns[:, 6] = columns[:, 0] * (1 + 1e-15)
    wanted = columns[:, 0] + columns[:, 2]
    with np.errstate(all="raise"):
        weights = non_negative_fit(columns, wanted)
    assert np.abs(columns @ weights - wanted).max() < 1e-9
    assert weights[0] + weights[6] == pytest.approx(1)
    assert weights[2] == pytest.approx(1)


def test_a_first_choice_gives_way_to_the_columns_it_was_made_of() -> None:
    random = np.random.default_rng(0)
    parts = random.uniform(0, 1, (40, 2))
    noise = random.normal(0, 0.1, 40)
    columns = np.column_stack([parts.sum(axis=1) + noise, parts])
    wanted = parts.sum(axis=1) - noise
    found = non_negative_fit(columns, wanted)
    assert found[0] == 0
    assert found == pytest.approx(nearest_by_every_subset(columns, wanted), abs=1e-8)


def test_a_column_beneath_all_precision_takes_no_part() -> None:
    random = np.random.default_rng(0)
    columns = random.uniform(0, 1, (40, 3))
    wanted = columns[:, 0] + columns[:, 1] / 2 + random.normal(0, 0.3, 40)
    without = non_negative_fit(columns[:, :2], wanted)
    columns[:, 2] *= 1e-14
    assert non_negative_fit(columns, wanted).tolist() == [*without, 0]


def test_nothing_fits_a_wish_that_no_column_shares() -> None:
    assert not non_negative_fit(np.ones((5, 2)), -np.ones(5)).any()


@pytest.mark.parametrize("hours", [-3, -1, 2, 3])
def test_a_clock_that_runs_early_or_late_is_put_right(hours: int) -> None:
    settled = truth()
    shown = days(late(settled, hours), settled)
    found = fault(shown)
    assert found.proven
    assert found.pairs == 59
    assert found.gap_hours == pytest.approx(hours, abs=0.05)
    assert found.ratio == pytest.approx(1, abs=0.01)
    mapping = learn(shown)
    assert mapping is not None
    assert mapping.helps
    assert mapping.days == 59
    # The settled hour stands `hours` later on the live clock.
    assert mapping.weights[3 - hours] == pytest.approx(1, abs=1e-6)
    values, treatments = translate(shown, mapping, no_light)
    assert treatments == (Treatment.SETTLED_TERMS,) * OPEN
    # The last hours of the last day would need the first ones of the next.
    known = np.isfinite(values)
    assert known[:-1].all()
    assert known[-1].sum() == 24 - max(0, hours)
    assert values[known] == pytest.approx(settled[LEARNT:][known], abs=1e-6)


def test_two_meters_that_agree_prove_no_fault_and_gain_nothing() -> None:
    settled = truth()
    shown = days(settled * np.random.default_rng(1).uniform(0.99, 1.01, settled.shape), settled)
    assert not fault(shown).proven
    mapping = learn(shown)
    assert mapping is not None
    assert not mapping.helps


@pytest.mark.parametrize(("pairs", "proven"), [(24, False), (25, True)])
def test_a_fault_is_proven_on_twenty_five_days_and_not_before(pairs: int, proven: bool) -> None:
    settled = truth()
    live = late(settled, 3)
    live[: LEARNT - pairs, 12] = np.nan
    found = fault(days(live, settled))
    assert (found.pairs, found.proven) == (pairs, proven)


@pytest.mark.parametrize(
    ("ratio", "proven"), [(1.14, False), (1.16, True), (1 / 1.14, False), (1 / 1.16, True)]
)
def test_a_wrong_scale_is_a_fault_beyond_fifteen_percent(ratio: float, proven: bool) -> None:
    settled = truth()
    assert fault(days(settled * ratio, settled)).proven is proven


def test_a_day_the_live_meter_missed_is_not_a_clock_fault() -> None:
    settled = truth()
    live = late(settled, 2)
    live[10] = 0
    shown = days(live, settled)
    assert fault(shown).pairs == 58
    mapping = learn(shown)
    assert mapping is not None
    assert mapping.days == 58
    assert mapping.weights[1] == pytest.approx(1, abs=1e-6)


def test_days_settled_in_the_dark_prove_and_teach_nothing() -> None:
    settled = truth()
    live = late(settled, 2)
    wrong = settled.copy()
    wrong[5:15] = late(settled, 12)[5:15]
    assert in_the_dark(wrong, DAYLIGHT).nonzero()[0].tolist() == list(range(5, 15))
    shown = days(live, wrong)
    assert fault(shown).pairs == 49
    mapping = learn(shown)
    assert mapping is not None
    assert mapping.days == 49


def test_a_tenth_of_the_energy_may_lie_outside_daylight() -> None:
    energy = np.zeros((2, 24))
    energy[:, 12], energy[0, 0], energy[1, 0] = 9, 1, 1.01
    # The hour in which the sun rises is not outside.
    energy[:, 6] = 0.0
    assert in_the_dark(energy, DAYLIGHT[:2]).tolist() == [False, True]


def test_readings_that_are_right_again_are_taken_as_they_are() -> None:
    settled = truth()
    live = late(settled, 3)
    live[LEARNT + 4 :] = settled[LEARNT + 4 :]
    shown = days(live, settled)
    mapping = learn(shown)
    assert mapping is not None
    values, treatments = translate(shown, mapping, no_light)
    assert treatments[0] == Treatment.SETTLED_TERMS
    assert treatments[-5:] == (Treatment.AS_READ,) * 5
    assert values[-5:].tolist() == live[-5:].tolist()


def test_readings_that_fit_neither_way_are_left_out() -> None:
    settled = truth()
    live = late(settled, 1)
    live[LEARNT:] = late(settled, -3)[LEARNT:]
    shown = days(live, settled)
    mapping = learn(shown)
    assert mapping is not None
    values, treatments = translate(shown, mapping, no_light)
    assert treatments[-3:] == (Treatment.LEFT_OUT,) * 3
    assert np.isnan(values[-3:]).all()


def test_a_mapping_that_does_not_fit_leaves_every_open_day_out() -> None:
    settled = truth()
    random = np.random.default_rng(3)
    live = late(settled, 3) * random.uniform(0.2, 1.8, settled.shape)
    shown = days(live, settled)
    mapping = learn(shown)
    assert mapping is not None
    assert mapping.error_after > 0.15
    values, treatments = translate(shown, mapping, no_light)
    assert treatments == (Treatment.LEFT_OUT,) * OPEN
    assert np.isnan(values).all()


def test_the_light_tells_a_scale_that_came_back_from_bright_days() -> None:
    settled = truth()
    live = late(settled, 2) * 4
    live[LEARNT:] /= 4
    shown = days(live, settled)
    assert fault(shown).ratio == pytest.approx(4, rel=0.01)
    mapping = learn(shown)
    assert mapping is not None
    assert mapping.scale == pytest.approx(0.25, abs=1e-6)
    received = settled.sum(axis=1) * 100
    values, treatments = translate(shown, mapping, lambda: received)
    assert treatments == (Treatment.CLOCK_ONLY,) * OPEN
    known = np.isfinite(values)
    assert values[known] == pytest.approx(settled[LEARNT:][known], abs=1e-6)
    # Without a word of the satellites nothing speaks against the learnt scale.
    _, blind = translate(shown, mapping, lambda: np.zeros(LEARNT + OPEN))
    assert blind == (Treatment.SETTLED_TERMS,) * OPEN


AFTERNOON = slice(12, 17)


def test_recorded_stops_prove_nothing_and_speak_against_no_open_day() -> None:
    settled = truth()
    settled[LEARNT + 4 :, AFTERNOON] = 0
    settled[LEARNT - 25 : LEARNT, AFTERNOON] = 0
    shown = days(late(settled, 3), settled)
    mapping = learn(shown)
    assert mapping is not None
    assert fault(shown).pairs == 59
    assert Treatment.SETTLED_TERMS not in translate(shown, mapping, no_light)[1][-4:]
    shown.stopped[LEARNT + 4 :, AFTERNOON] = True
    shown.stopped[LEARNT - 25 : LEARNT, AFTERNOON] = True
    assert fault(shown).pairs == 59 - 25
    values, treatments = translate(shown, mapping, no_light)
    assert treatments == (Treatment.SETTLED_TERMS,) * OPEN
    known = np.isfinite(values)
    assert values[known] == pytest.approx(settled[LEARNT:][known], abs=1e-6)


def test_a_stop_in_the_night_disturbs_no_day() -> None:
    shown = days(late(truth(), 3), truth())
    shown.stopped[:, 22:] = True
    assert fault(shown).pairs == 59
    # Three hours late, it reaches into the first light.
    shown.stopped[:, 4] = True
    assert fault(shown).pairs == 0


def quarter() -> tuple[FloatArray, FloatArray, FloatArray]:
    """Settled output, its live readings two hours late and four times as high, and the light."""
    settled = truth()
    return settled, late(settled, 2) * 4, settled.sum(axis=1) * 100


def test_a_plant_that_grew_is_not_left_out() -> None:
    settled, live, received = quarter()
    grown = slice(LEARNT + 2, None)
    settled[grown] *= 2.2
    live[grown] *= 2.2
    shown = days(live, settled)
    mapping = learn(shown)
    assert mapping is not None
    assert translate(shown, mapping, lambda: received)[1][-4:] == (Treatment.LEFT_OUT,) * 4
    shown.installed[grown] *= 3
    _, treatments = translate(shown, mapping, lambda: received)
    assert treatments == (Treatment.SETTLED_TERMS,) * OPEN


def test_a_day_with_missing_hours_says_nothing_about_the_scale() -> None:
    settled, live, received = quarter()
    live[LEARNT:, slice(10, 15)] = np.nan
    shown = days(live, settled)
    mapping = learn(shown)
    assert mapping is not None
    values, treatments = translate(shown, mapping, lambda: received)
    assert treatments == (Treatment.SETTLED_TERMS,) * OPEN
    assert np.isnan(values[:, slice(8, 13)]).all()


def test_too_few_hours_with_both_readings_teach_no_mapping() -> None:
    settled = truth()
    live = late(settled, 1)
    # Only the hours from ten to one stand with all their neighbours.
    live[:, [6, 16]] = np.nan
    settled[: LEARNT - 14] = np.nan
    assert learn(days(live, settled)) is None
    settled = truth()
    assert learn(days(live, settled)) is not None


def test_a_live_meter_that_shares_no_hour_teaches_no_mapping() -> None:
    settled = np.where(np.arange(24) == 8, truth(), 0)
    live = np.where(np.arange(24) == 15, truth(), 0)
    assert learn(days(live, settled)) is None


def test_too_few_settled_days_teach_no_mapping() -> None:
    settled = truth()
    settled[: LEARNT - 6] = np.nan
    assert learn(days(late(settled, 3), settled)) is None
    assert fault(days(settled * np.nan, settled)).pairs == 0
