from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from pyracast.plants.forecast_selection import (
    ForecastOption,
    day_total,
    is_day_ahead,
    live_selection,
    manual_selection,
    update_time,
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


def _option(forecast_id: int, hours: int) -> ForecastOption:
    return ForecastOption(forecast_id, SUNRISE + timedelta(hours=hours), day_ahead=True)


def test_a_live_answer_names_the_newest_supplying_fetch_only_when_it_is_an_option() -> None:
    options = (_option(2, 30), _option(1, 6))

    shown = live_selection(options, [_option(1, 6), _option(2, 30)])
    elsewhere = live_selection(options, [_option(3, 40), _option(2, 30)])
    nothing = live_selection(options, [])

    assert (shown.mode, shown.rule, shown.forecast_id) == ("auto", "latest", 2)
    assert elsewhere.forecast_id is None
    assert nothing.forecast_id is None
    assert shown.options == options


def test_a_chosen_forecast_must_be_an_option() -> None:
    options = (_option(2, 13), _option(1, 6))

    chosen = manual_selection(options, 1)

    assert chosen is not None
    assert (chosen.mode, chosen.rule, chosen.forecast_id) == ("manual", None, 1)
    assert manual_selection(options, 3) is None


def test_an_update_time_is_the_clock_of_a_day_ahead_slot() -> None:
    zone = ZoneInfo("Europe/Berlin")
    # The clock of the second pass through a repeated hour.
    slot = datetime(2026, 10, 25, 1, 50, 19, tzinfo=UTC)

    assert update_time(ForecastOption(1, slot, True, slot_at=slot), zone) == time(2, 50)
    assert update_time(ForecastOption(1, slot, True), zone) is None
    assert update_time(ForecastOption(1, slot, False, slot_at=slot), zone) is None


def test_the_approval_fetch_and_fetches_before_the_previous_sunrise_are_not_day_ahead() -> None:
    zone = ZoneInfo("Europe/Istanbul")
    target = date(2026, 11, 8)
    assert not is_day_ahead(None, target, zone)
    assert not is_day_ahead(datetime(2026, 11, 6, 23, 50, tzinfo=zone), target, zone)
    assert is_day_ahead(datetime(2026, 11, 7, 5, 0, tzinfo=zone), target, zone)
    assert is_day_ahead(datetime(2026, 11, 7, 17, 50, tzinfo=zone), target, zone)
    assert is_day_ahead(datetime(2026, 11, 8, 5, 0, tzinfo=zone), target, zone)
