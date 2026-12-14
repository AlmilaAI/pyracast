from collections.abc import Callable
from datetime import datetime

from .contract import WeatherHour


def missing_daylight(
    hours: tuple[WeatherHour, ...], is_daylight: Callable[[datetime], bool]
) -> tuple[datetime, ...]:
    return tuple(
        hour.start
        for hour in hours
        if None in (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2, hour.temperature_c)
        and is_daylight(hour.start)
    )
