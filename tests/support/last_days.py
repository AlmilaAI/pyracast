"""Invented plants on which the laboratory computed `open-blend-v7`."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date

import numpy as np

from pyracast.forecast_method.contract import FixedMount, MethodInput, Site
from pyracast.shared_correction.centre_light import CentreWeather
from tests.support.centre_weather import centre_weather, cloud_of, weathernext_light
from tests.support.shared_correction import (
    DAY,
    HOUR,
    TARGETS,
    BaseCase,
    invented_plant,
    midnight,
    with_meter,
    with_stations_out,
    without_meter_days,
)

TOMORROW = TARGETS[0]


@dataclass(frozen=True)
class CentreCase:
    plant: BaseCase
    centre: CentreWeather

    @property
    def day(self) -> date:
        return self.plant.inputs.target_days[0]


def _with_centres(plant: BaseCase, days: int = 60, weathernext_days: int = 60) -> CentreCase:
    """The runs of so many days up to the forecast's own; WeatherNext sees a little more light."""
    site, last = plant.inputs.plant.site, plant.inputs.target_days[0]
    centre = centre_weather(site, [last - back * DAY for back in range(days - 1, -1, -1)])
    held = [last - back * DAY for back in range(weathernext_days)]
    light = {day: weathernext_light(site, day, 0.1 + 0.95 * cloud_of(day)) for day in held}
    return CentreCase(plant, replace(centre, weathernext=light))


def _tracker() -> CentreCase:
    return _with_centres(BaseCase(invented_plant((TOMORROW,), 75)))


def _fixed() -> CentreCase:
    inputs = invented_plant((TOMORROW,), 75)
    (layout,) = inputs.plant.layouts_by_date
    roof = replace(layout, arrays=(replace(layout.arrays[0], mount=FixedMount(20, 180)),))
    return _with_centres(
        BaseCase(replace(inputs, plant=replace(inputs.plant, layouts_by_date=(roof,))))
    )


def _clock_change(target: date) -> Callable[[], CentreCase]:
    def case() -> CentreCase:
        site = Site(48, 11, 500)
        return _with_centres(
            BaseCase(invented_plant((target,), 75, site=site, timezone="Europe/Berlin"))
        )

    return case


def _stations_out() -> CentreCase:
    """Since ten days, with one of them unread."""
    case = with_stations_out(
        invented_plant((TOMORROW,), 75), TOMORROW - 10 * DAY, TOMORROW + DAY, 0.3
    )
    unread = TOMORROW - 4 * DAY
    return _with_centres(
        replace(case, inputs=without_meter_days(case.inputs, lambda day: day == unread))
    )


def _weathernext_alone_on_some_days() -> CentreCase:
    """It is new and lacks a day and some hours; on two days it has no other run beside it."""
    case = _with_centres(BaseCase(invented_plant((TOMORROW,), 75)), weathernext_days=20)
    alone = {TOMORROW - 6 * DAY, TOMORROW - 13 * DAY}
    held = {day: hours.copy() for day, hours in case.centre.weathernext.items()}
    del held[TOMORROW - 5 * DAY]
    held[TOMORROW - 3 * DAY][:9] = np.nan
    held[TOMORROW][8:10] = np.nan
    return replace(
        case,
        centre=replace(
            case.centre,
            ensemble={d: run for d, run in case.centre.ensemble.items() if d not in alone},
            met_office={d: run for d, run in case.centre.met_office.items() if d not in alone},
            weathernext=held,
        ),
    )


def _short_record() -> CentreCase:
    return _with_centres(BaseCase(invented_plant((TOMORROW,), 9)), days=9, weathernext_days=9)


def without_readings_since(inputs: MethodInput, first: date) -> MethodInput:
    return without_meter_days(inputs, lambda day: day >= first)


def _old_readings() -> CentreCase:
    """The newest is that of the seventeenth day before."""
    return _with_centres(
        BaseCase(without_readings_since(invented_plant((TOMORROW,), 75), TOMORROW - 16 * DAY))
    )


def _readings_late() -> CentreCase:
    """Five days before is the newest that was read; the plant stood on it and in the afternoon of
    the day before it."""
    inputs = without_readings_since(invented_plant((TOMORROW,), 75), TOMORROW - 4 * DAY)
    noon = midnight(inputs, TOMORROW - 6 * DAY) + 12 * HOUR
    return _with_centres(
        BaseCase(
            with_meter(
                inputs,
                lambda h: 0.0 if h.start >= noon else h.energy_mwh,
            )
        )
    )


CENTRE_CASES: Mapping[str, Callable[[], CentreCase]] = {
    "tracker": _tracker,
    "fixed": _fixed,
    "hours_23": _clock_change(date(2026, 3, 29)),
    "hours_25": _clock_change(date(2026, 10, 25)),
    "stations_out": _stations_out,
    "weathernext_alone": _weathernext_alone_on_some_days,
    "short_record": _short_record,
    "old_readings": _old_readings,
}


# Also computed by the laboratory with the second learner, which is silent on old readings.
SECOND_CASES: Mapping[str, Callable[[], CentreCase]] = {
    **{name: case for name, case in CENTRE_CASES.items() if name != "old_readings"},
    "readings_late": _readings_late,
}


def _in_march() -> CentreCase:
    return _with_centres(BaseCase(invented_plant((date(2026, 3, 21),), 75)))


def _beyond_every_run() -> CentreCase:
    """The day after tomorrow: no run of a centre says anything of it, and the readings end three
    days before."""
    case = _in_march()
    read = without_readings_since(case.plant.inputs, case.day - 2 * DAY)

    def until_tomorrow[T](held: Mapping[date, T]) -> dict[date, T]:
        return {day: run for day, run in held.items() if day != case.day}

    centre = CentreWeather(
        until_tomorrow(case.centre.ensemble),
        until_tomorrow(case.centre.met_office),
        until_tomorrow(case.centre.clouds),
        until_tomorrow(case.centre.weathernext),
    )
    return CentreCase(replace(case.plant, inputs=read), centre)


# Computed by the laboratory with the fit that ends in December 2025.
DECEMBER_CASES: Mapping[str, Callable[[], CentreCase]] = {
    "in_march": _in_march,
    "beyond_every_run": _beyond_every_run,
}
