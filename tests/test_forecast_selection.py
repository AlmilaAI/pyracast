from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from pyracast.plants.forecast_selection import (
    ForecastOption,
    IntervalKey,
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
H10: IntervalKey = (
    datetime(2026, 11, 8, 7, tzinfo=UTC),
    datetime(2026, 11, 8, 8, tzinfo=UTC),
)
H11: IntervalKey = (
    datetime(2026, 11, 8, 8, tzinfo=UTC),
    datetime(2026, 11, 8, 9, tzinfo=UTC),
)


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
    forecast_id: int,
    hours: int,
    values: dict[IntervalKey, Decimal] | Decimal | int | float | None,
    *,
    day_ahead: bool = True,
) -> ForecastOption:
    if values is None:
        intervals = None
    elif isinstance(values, dict):
        intervals = values
    else:
        intervals = {H10: Decimal(str(values))}
    return ForecastOption(forecast_id, SUNRISE + timedelta(hours=hours), day_ahead, intervals)


def test_the_interval_error_nearest_to_production_is_chosen_below_and_above() -> None:
    options = (_option(2, 13, 506), _option(1, 6, 520))

    below = automatic_selection(options, {H10: Decimal("500")})
    above = automatic_selection(options, {H10: Decimal("530")})

    assert (below.mode, below.rule, below.forecast_id) == ("auto", "closest_to_production", 2)
    assert (above.mode, above.rule, above.forecast_id) == ("auto", "closest_to_production", 1)
    assert [option.forecast_id for option in below.options] == [2, 1]


def test_cancelling_day_total_loses_to_smaller_interval_absolute_error_sum() -> None:
    cancelling = _option(2, 13, {H10: Decimal("25"), H11: Decimal("15")})
    closer = _option(1, 6, {H10: Decimal("21"), H11: Decimal("21")})

    selection = automatic_selection((cancelling, closer), {H10: Decimal("20"), H11: Decimal("20")})

    assert (selection.rule, selection.forecast_id) == ("closest_to_production", 1)


def test_equal_distances_choose_the_later_fetch() -> None:
    options = (_option(1, 13, 520), _option(2, 6, 480))

    assert automatic_selection(options, {H10: Decimal("500")}).forecast_id == 1


def test_distances_equal_at_the_published_precision_choose_the_later_fetch() -> None:
    options = (_option(2, 13, 0.3), _option(1, 6, 0.5))

    assert automatic_selection(options, {H10: Decimal("0.4")}).forecast_id == 2
    sub_wh = (_option(2, 13, Decimal("10.0000001")), _option(1, 6, Decimal("10")))
    assert automatic_selection(sub_wh, {H10: Decimal("10")}).forecast_id == 2


def test_without_production_the_latest_day_ahead_forecast_is_chosen() -> None:
    options = (_option(3, 20, 300, day_ahead=False), _option(2, 13, 506), _option(1, 6, 520))

    selection = automatic_selection(options, None)
    empty = automatic_selection(options, {})

    assert (selection.rule, selection.forecast_id) == ("latest", 2)
    assert (empty.rule, empty.forecast_id) == ("latest", 2)


def test_forecasts_missing_a_scored_interval_do_not_compete_and_never_fallback() -> None:
    actuals = {H10: Decimal("20"), H11: Decimal("20")}
    incomplete = _option(2, 13, {H10: Decimal("20")})
    complete = _option(1, 6, {H10: Decimal("25"), H11: Decimal("25")})

    selection = automatic_selection((incomplete, complete), actuals)
    assert (selection.forecast_id, selection.rule) == (1, "latest")
    only_incomplete = automatic_selection((incomplete,), actuals)
    assert (only_incomplete.forecast_id, only_incomplete.rule) == (None, "latest")
    only_missing = automatic_selection((_option(2, 13, None),), actuals)
    assert (only_missing.forecast_id, only_missing.rule) == (None, "latest")
    best_only_incomplete = best_selection((incomplete,), actuals)
    assert (best_only_incomplete.forecast_id, best_only_incomplete.rule) == (None, "latest")
    negative = _option(3, 14, {H10: Decimal("-1"), H11: Decimal("20")})
    assert automatic_selection((negative,), actuals).forecast_id is None


def test_only_selections_with_competing_complete_options_show_closeness() -> None:
    newer = _option(2, 6, 500)
    older = _option(1, -18, 0, day_ahead=False)
    options = (newer, older)
    automatic = automatic_selection(options, {H10: Decimal("500")})
    best = best_selection(options, {H10: Decimal("0")})

    assert (automatic.forecast_id, automatic.rule) == (2, "latest")
    assert (best.forecast_id, best.rule) == (2, "latest")


def test_best_with_one_usable_option_keeps_the_complete_forecast_without_a_closeness_tag() -> None:
    options = (_option(2, 13, None), _option(1, 6, 0))
    selection = best_selection(options, {H10: Decimal("0")})
    assert (selection.forecast_id, selection.rule) == (1, "latest")
    assert best_selection(options, None).forecast_id == 2


def test_zero_is_a_competing_day_ahead_interval_value() -> None:
    options = (_option(2, 13, 5), _option(1, 6, 0))
    selection = automatic_selection(options, {H10: Decimal("0")})
    assert (selection.forecast_id, selection.rule) == (1, "closest_to_production")


def test_without_a_day_ahead_forecast_automatic_and_best_return_no_pick() -> None:
    options = (_option(1, 6, 500, day_ahead=False), _option(2, -3, 400, day_ahead=False))

    auto_scored = automatic_selection(options, {H10: Decimal("500")})
    auto_unmeasured = automatic_selection(options, None)
    best_scored = best_selection(options, {H10: Decimal("500")})
    best_unmeasured = best_selection(options, None)

    assert (auto_scored.rule, auto_scored.forecast_id) == ("latest", None)
    assert (auto_unmeasured.rule, auto_unmeasured.forecast_id) == ("latest", None)
    assert (best_scored.rule, best_scored.forecast_id) == ("latest", None)
    assert (best_unmeasured.rule, best_unmeasured.forecast_id) == ("latest", None)
    assert automatic_selection((), {H10: Decimal("500")}).forecast_id is None
    assert best_selection((), {H10: Decimal("500")}).forecast_id is None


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
    zone = ZoneInfo("Europe/Istanbul")
    target = date(2026, 11, 8)
    assert not is_day_ahead(None, target, zone)
    assert not is_day_ahead(datetime(2026, 11, 6, 23, 50, tzinfo=zone), target, zone)
    assert is_day_ahead(datetime(2026, 11, 7, 5, 0, tzinfo=zone), target, zone)
    assert is_day_ahead(datetime(2026, 11, 7, 17, 50, tzinfo=zone), target, zone)
    assert is_day_ahead(datetime(2026, 11, 8, 5, 0, tzinfo=zone), target, zone)
# Run once beside this change.
