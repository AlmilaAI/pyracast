from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from pyracast.forecasts.selection import (
    ForecastOption,
    automatic_selection,
    best_selection,
    day_total,
    is_day_ahead,
    live_selection,
    manual_selection,
    timed_selection,
    update_times,
)

SUNRISE = datetime(2026, 11, 7, 4, tzinfo=UTC)


@pytest.mark.parametrize(
    ("daylight", "expected"),
    [
        ({"complete": True, "status": "normal", "energy_mwh": 18}, 18),
        ({"complete": False, "status": "normal", "energy_mwh": None}, None),
        ({"complete": False, "status": "polar_night", "energy_mwh": 0}, 0),
        ({"complete": False, "status": "polar_night", "energy_mwh": None}, None),
    ],
)
def test_day_total_uses_the_daylight_summary(
    daylight: dict[str, object], expected: float | None
) -> None:
    assert day_total({"complete": True, "energy_mwh": 30, "daylight": daylight}) == expected


def _option(
    forecast_id: int, hours: int, total: float | None, *, day_ahead: bool = True
) -> ForecastOption:
    return ForecastOption(forecast_id, SUNRISE + timedelta(hours=hours), day_ahead, total)


def test_the_total_nearest_to_production_is_chosen_below_and_above() -> None:
    options = (_option(2, 13, 506), _option(1, 6, 520))

    below = automatic_selection(options, 500)
    above = automatic_selection(options, 530)

    assert (below.mode, below.rule, below.forecast_id) == ("auto", "closest_to_production", 2)
    assert (above.mode, above.rule, above.forecast_id) == ("auto", "closest_to_production", 1)
    assert [option.forecast_id for option in below.options] == [2, 1]


def test_equal_distances_choose_the_later_fetch() -> None:
    options = (_option(1, 13, 520), _option(2, 6, 480))

    assert automatic_selection(options, 500).forecast_id == 1


def test_distances_equal_at_the_published_precision_choose_the_later_fetch() -> None:
    options = (_option(2, 13, 0.3), _option(1, 6, 0.5))

    assert automatic_selection(options, 0.4).forecast_id == 2


def test_without_production_the_latest_day_ahead_forecast_is_chosen() -> None:
    options = (_option(3, 20, 300, day_ahead=False), _option(2, 13, 506), _option(1, 6, 520))

    selection = automatic_selection(options, None)

    assert (selection.rule, selection.forecast_id) == ("latest", 2)


def test_forecasts_without_a_day_total_are_not_compared_with_production() -> None:
    options = (_option(2, 13, None), _option(1, 6, 500))

    selection = automatic_selection(options, 500)
    assert (selection.forecast_id, selection.rule) == (1, "latest")
    assert automatic_selection((_option(2, 13, None),), 500).rule == "latest"


def test_only_selections_with_competing_totals_show_closeness() -> None:
    newer = _option(2, 6, 500)
    older = _option(1, -18, 0, day_ahead=False)
    options = (newer, older)
    automatic = automatic_selection(options, 500)
    best = best_selection(options, 0)

    assert (automatic.forecast_id, automatic.rule) == (2, "latest")
    assert (best.forecast_id, best.rule) == (1, "closest_to_production")


def test_best_with_one_usable_total_keeps_the_complete_forecast_without_a_closeness_tag() -> None:
    options = (_option(2, 13, None), _option(1, 6, 0))
    selection = best_selection(options, 0)
    assert (selection.forecast_id, selection.rule) == (1, "latest")


def test_zero_is_a_competing_day_ahead_total() -> None:
    options = (_option(2, 13, 5), _option(1, 6, 0))
    selection = automatic_selection(options, 0)
    assert (selection.forecast_id, selection.rule) == (1, "closest_to_production")


def test_without_a_day_ahead_forecast_the_latest_saved_one_is_chosen() -> None:
    options = (_option(1, 6, 500, day_ahead=False), _option(2, -3, 400, day_ahead=False))

    selection = automatic_selection(options, 500)

    assert (selection.rule, selection.forecast_id) == ("latest", 1)
    assert automatic_selection((), 500).forecast_id is None


def test_a_live_answer_names_the_newest_supplying_fetch_only_when_it_is_an_option() -> None:
    options = (_option(2, 30, None), _option(1, 6, 500))

    shown = live_selection(options, [_option(1, 6, None), _option(2, 30, None)])
    elsewhere = live_selection(options, [_option(3, 40, None), _option(2, 30, None)])
    nothing = live_selection(options, [])

    assert (shown.mode, shown.rule, shown.forecast_id) == ("auto", "latest", 2)
    assert elsewhere.forecast_id is None
    assert nothing.forecast_id is None
    assert shown.options == options


def test_a_chosen_forecast_must_be_an_option() -> None:
    options = (_option(2, 13, 400), _option(1, 6, 500))

    chosen = manual_selection(options, 1)

    assert chosen is not None
    assert (chosen.mode, chosen.rule, chosen.forecast_id) == ("manual", None, 1)
    assert manual_selection(options, 3) is None


def test_update_times_use_day_ahead_slots_on_the_plant_clock() -> None:
    zone = ZoneInfo("Europe/Berlin")
    first = datetime(2026, 10, 25, 0, 50, 19, tzinfo=UTC)
    repeated = datetime(2026, 10, 25, 1, 50, tzinfo=UTC)
    later = datetime(2026, 10, 25, 2, 50, tzinfo=UTC)
    options = [
        ForecastOption(1, first, True, slot_at=first),
        ForecastOption(2, repeated, True, slot_at=repeated),
        ForecastOption(3, later, True, slot_at=later),
        ForecastOption(4, later, True),
        ForecastOption(5, later, False, slot_at=later + timedelta(hours=1)),
    ]

    assert update_times(options, zone) == (time(3, 50), time(2, 50))


def test_a_chosen_update_time_names_the_first_matching_day_ahead_option() -> None:
    zone = ZoneInfo("Europe/Istanbul")
    slot = datetime(2026, 11, 7, 5, 50, tzinfo=UTC)
    older = slot - timedelta(days=1)
    options = (
        ForecastOption(4, slot, False, slot_at=slot),
        ForecastOption(3, slot + timedelta(minutes=7), True, slot_at=slot),
        ForecastOption(2, older, True, slot_at=older),
        ForecastOption(1, older, True),
    )

    pick = timed_selection(options, time(8, 50), zone)
    assert (pick.mode, pick.rule, pick.forecast_id) == ("manual", None, 3)
    assert pick.options == options
    missing = timed_selection(options, time(0, 0), zone)
    assert (missing.mode, missing.rule, missing.forecast_id) == ("manual", None, None)
    assert missing.options == options


def test_the_approval_fetch_and_fetches_before_the_previous_sunrise_are_not_day_ahead() -> None:
    assert is_day_ahead(SUNRISE, SUNRISE, by_approval=False)
    assert not is_day_ahead(SUNRISE - timedelta(seconds=1), SUNRISE, by_approval=False)
    assert not is_day_ahead(SUNRISE + timedelta(hours=6), SUNRISE, by_approval=True)
