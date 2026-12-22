from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from pyracast.forecast_method import sun
from pyracast.forecast_method.contract import (
    DatedFacts,
    FloatArray,
    Member,
    MemberRun,
    MeterHour,
    MethodInput,
    PlantFacts,
    Site,
    WeatherHour,
)
from tests.support.open_blend import tracker_layouts

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
SITE = Site(39, 35, 1000)
AC_MW, DC_MW = 70.0, 91.0
LABORATORY = Path(__file__).parents[1] / "fixtures" / "shared_correction" / "laboratory.npz"


def invented_plant(
    targets: tuple[date, ...],
    history_days: int,
    *,
    site: Site = SITE,
    timezone: str = "Europe/Istanbul",
) -> MethodInput:
    """An invented tracker plant under changing cloud, forecast on the morning before the first
    target day; every weather model misses the cloud in its own way."""
    draw = np.random.default_rng(20261222)
    zone = ZoneInfo(timezone)
    slot_day = targets[0] - DAY
    days = [slot_day - offset * DAY for offset in range(history_days, 0, -1)]
    runs: dict[Member, list[MemberRun]] = {member: [] for member in Member}
    meter: list[MeterHour] = []
    for day in (*days, slot_day, *targets):
        midnight = datetime.combine(day, time.min, zone).astimezone(UTC)
        count = (datetime.combine(day + DAY, time.min, zone).astimezone(UTC) - midnight) // HOUR
        starts = [midnight + offset * HOUR for offset in range(count)]
        height = _sine_of_sun(site, starts)
        cloud = np.clip(draw.uniform(0.3, 1.0) + draw.normal(0, 0.1, count), 0.1, 1.0)
        for number, member in enumerate(Member):
            seen = np.clip(cloud * (0.9 + 0.06 * number) + draw.normal(0, 0.06, count), 0.05, 1.1)
            hours = tuple(
                WeatherHour(
                    start,
                    float(1000 * sine * share),
                    float(800 * share**2 * (sine > 0)),
                    float(150 * sine),
                    10.0 + number,
                    2.0 + number,
                )
                for start, sine, share in zip(starts, height, seen, strict=True)
            )
            runs[member].append(MemberRun(member, day, None, "fixed_24h", hours))
        if day < slot_day:
            power = np.minimum(DC_MW * 0.95 * height**0.6 * cloud, AC_MW)
            meter.extend(
                MeterHour(start, float(energy)) for start, energy in zip(starts, power, strict=True)
            )
    first_day = days[0]
    return MethodInput(
        PlantFacts(
            site,
            timezone,
            (DatedFacts(first_day, DC_MW, AC_MW),),
            tracker_layouts(first_day),
        ),
        datetime.combine(slot_day, time(9), zone),
        targets,
        tuple(run for held in runs.values() for run in held if run.day in targets),
        tuple(run for held in runs.values() for run in held if run.day < targets[0]),
        tuple(meter),
    )


def _sine_of_sun(site: Site, starts: list[datetime]) -> FloatArray:
    hours = np.array([start.replace(tzinfo=None) for start in starts], "datetime64[s]")
    sine: FloatArray = np.sin(np.radians(np.maximum(sun.hour_mid_elevation(site, hours), 0)))
    return sine
