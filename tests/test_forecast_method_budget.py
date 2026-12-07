from datetime import date
from time import perf_counter
from tracemalloc import get_traced_memory, start, stop

from pyracast.forecast_method.contract import Member, Site
from tests.support.open_blend import fixed_weather_inputs


def test_forecast_stays_within_the_time_and_memory_budget() -> None:
    from pyracast.forecast_method.method import forecast

    targets = (date(2026, 11, 30), date(2026, 12, 1))
    inputs = fixed_weather_inputs(targets, 395, Site(39, 35, 1000), "Europe/Istanbul")

    start()
    started = perf_counter()
    try:
        result = forecast("open-blend-v2", inputs)
        elapsed = perf_counter() - started
        _, peak = get_traced_memory()
    finally:
        stop()

    print(f"Forecast budget: {elapsed:.3f} s, {peak / 1_000_000:.3f} MB peak traced allocation")
    assert elapsed <= 60
    assert peak <= 300_000_000
    assert tuple(day.day for day in result.days) == targets
    for day in result.days:
        assert day.status == "issued"
        assert day.members_used == tuple(Member)
        assert day.diagnostics.analog_history_hours >= 400
        assert len(day.hours) == 24
