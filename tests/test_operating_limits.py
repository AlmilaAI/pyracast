from datetime import UTC, datetime, timedelta

from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.operating_limits import OperatingLimit, affected_power

START = datetime(2026, 11, 1, 10, tzinfo=UTC)
END = START + timedelta(hours=1)


def test_a_stop_splits_native_power_before_hourly_clipping() -> None:
    half = START + timedelta(minutes=30)
    pieces = affected_power(
        (PowerInterval(START, half, 80), PowerInterval(half, END, 120)),
        (OperatingLimit(START + timedelta(minutes=15), END - timedelta(minutes=15), stopped=True),),
        normal_limit_mw=100,
        factor=1,
    )
    result = forecast(pieces, start=START, end=END, resolution_minutes=60, limit_mw=None)
    assert [piece.power_mw for piece in pieces] == [80, 0, 0, 100]
    assert result["energy_mwh"] == 45
    assert result["complete"] is True


def test_a_stop_proves_zero_even_without_weather() -> None:
    pieces = affected_power(
        (PowerInterval(START, END, None),),
        (OperatingLimit(START, None, stopped=True),),
        normal_limit_mw=None,
        factor=0.9,
    )
    assert pieces == (PowerInterval(START, END, 0),)


def test_an_unknown_effect_is_missing_and_free_hours_are_scaled_and_capped() -> None:
    source = (PowerInterval(START, END, 120),)
    unknown = (OperatingLimit(START, END, stopped=False),)
    assert affected_power(source, unknown, normal_limit_mw=None, factor=0.9)[0].power_mw is None
    assert affected_power(source, (), normal_limit_mw=None, factor=0.9)[0].power_mw == 108
    assert affected_power(source, (), normal_limit_mw=100, factor=0.9)[0].power_mw == 100
    missing = (PowerInterval(START, END, None),)
    assert affected_power(missing, (), normal_limit_mw=None, factor=0.9)[0].power_mw is None
