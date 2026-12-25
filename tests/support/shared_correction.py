from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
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
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.shared_correction.base_record import InverterAcInService
from tests.support.open_blend import tracker_layouts

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
SITE = Site(39, 35, 1000)
AC_MW, DC_MW = 70.0, 91.0
TARGETS = (date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 24))
SUMMER = date(2026, 6, 22)  # clear noons reach the power cap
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


def local_day(inputs: MethodInput, start: datetime) -> date:
    return start.astimezone(ZoneInfo(inputs.plant.timezone)).date()


def midnight(inputs: MethodInput, day: date) -> datetime:
    return datetime.combine(day, time.min, ZoneInfo(inputs.plant.timezone))


def with_facts(inputs: MethodInput, *facts: DatedFacts) -> MethodInput:
    return replace(inputs, plant=replace(inputs.plant, facts_by_date=facts))


def with_meter(inputs: MethodInput, read: Callable[[MeterHour], float | None]) -> MethodInput:
    """`read` gives the energy of an hour, None where the plant has no reading."""
    energies = [(hour, read(hour)) for hour in inputs.meter]
    return replace(inputs, meter=tuple(MeterHour(h.start, e) for h, e in energies if e is not None))


def without_meter_days(inputs: MethodInput, left_out: Callable[[date], bool]) -> MethodInput:
    return with_meter(
        inputs, lambda h: None if left_out(local_day(inputs, h.start)) else h.energy_mwh
    )


def without_runs(inputs: MethodInput, left_out: Callable[[MemberRun], bool]) -> MethodInput:
    return replace(
        inputs,
        runs=tuple(run for run in inputs.runs if not left_out(run)),
        history=tuple(run for run in inputs.history if not left_out(run)),
    )


def with_german_run_by_day(inputs: MethodInput) -> MethodInput:
    """The German run as its own centre's files give it: without the hours of night."""

    def by_day(run: MemberRun) -> MemberRun:
        if run.member != Member.ICON_GLOBAL:
            return run
        lit = daylight_starts(inputs.plant.site, tuple(hour.start for hour in run.hours))
        return replace(
            run,
            hours=tuple(
                hour if hour.start in lit else WeatherHour(hour.start, None, None, None, None, None)
                for hour in run.hours
            ),
        )

    return replace(
        inputs, runs=tuple(map(by_day, inputs.runs)), history=tuple(map(by_day, inputs.history))
    )


@dataclass(frozen=True)
class BaseCase:
    inputs: MethodInput
    inverter_ac: tuple[InverterAcInService, ...] = ()


def with_stations_out(inputs: MethodInput, first: date, until: date, out: float) -> BaseCase:
    """The share `out` of the stations stands from `first` to the day before `until`; the
    inverters hold as much AC as the export limit."""
    kept = 1 - out
    (sound,) = inputs.plant.facts_by_date
    reduced = replace(sound, first_day=first, dc_mw=kept * sound.dc_mw)
    facts = [
        sound,
        reduced,
        *([replace(sound, first_day=until)] if until <= inputs.target_days[-1] else []),
    ]

    def read(hour: MeterHour) -> float:
        share = kept if first <= local_day(inputs, hour.start) < until else 1.0
        return share * hour.energy_mwh

    return BaseCase(
        with_facts(with_meter(inputs, read), *facts),
        (
            InverterAcInService(midnight(inputs, first), kept * sound.export_limit_mw),
            InverterAcInService(midnight(inputs, until), None),
        ),
    )


def _counted_days(count: int) -> Callable[[], BaseCase]:
    return lambda: BaseCase(invented_plant(TARGETS[:1], count))


def _forty_hours() -> BaseCase:
    """Eight days of five noon hours."""
    inputs = invented_plant((date(2026, 11, 10),), 8)
    zone = ZoneInfo(inputs.plant.timezone)
    return BaseCase(
        with_meter(
            inputs,
            lambda h: h.energy_mwh if 10 <= h.start.astimezone(zone).hour <= 14 else None,
        )
    )


def _thirty_nine_hours() -> BaseCase:
    """One of the forty is missing and two at sunset are read: enough for a level, but their sun
    is too low for a comparison."""
    inputs = invented_plant((date(2026, 11, 10),), 8)
    zone = ZoneInfo(inputs.plant.timezone)
    first, second = date(2026, 11, 2), date(2026, 11, 3)

    def read(hour: MeterHour) -> float | None:
        local = hour.start.astimezone(zone)
        noon = 10 <= local.hour <= 14 and (local.date(), local.hour) != (first, 10)
        sunset = local.date() in (first, second) and local.hour == 17
        return hour.energy_mwh if noon or sunset else None

    return BaseCase(with_meter(inputs, read))


def _gap() -> BaseCase:
    inputs = invented_plant(TARGETS[:1], 100)
    gap = (TARGETS[0] - 27 * DAY, TARGETS[0] - 7 * DAY)
    return BaseCase(without_meter_days(inputs, lambda day: gap[0] <= day < gap[1]))


def _standstills() -> BaseCase:
    inputs = invented_plant(TARGETS[:1], 45)
    first = inputs.plant.facts_by_date[0].first_day

    def read(hour: MeterHour) -> float:
        age = (local_day(inputs, hour.start) - first).days
        return 0.0 if 2 <= age < 10 or 12 <= age < 20 else hour.energy_mwh

    return BaseCase(with_meter(inputs, read))


def _model_missing_today() -> BaseCase:
    return BaseCase(
        without_runs(
            invented_plant(TARGETS[:1], 60),
            lambda run: run.member is Member.ICON_GLOBAL and run.day == TARGETS[0],
        )
    )


def _model_missing_in_the_window() -> BaseCase:
    last = TARGETS[0] - DAY
    return BaseCase(
        without_runs(
            invented_plant(TARGETS[:1], 90),
            lambda run: run.member is Member.GFS and last - 45 * DAY < run.day <= last,
        )
    )


def _window_without_levels() -> BaseCase:
    """Three hours a day, one model always and the others in turn: too few hours for a level."""
    inputs = invented_plant(TARGETS[:1], 90)
    first = TARGETS[0] - 31 * DAY
    in_turn = (Member.GFS, Member.IFS025, Member.AIFS025)

    def read(hour: MeterHour) -> float | None:
        local = hour.start.astimezone(ZoneInfo(inputs.plant.timezone))
        return hour.energy_mwh if local.date() < first or local.hour in (11, 12, 13) else None

    def left_out(run: MemberRun) -> bool:
        turn = in_turn[(run.day - first).days % 3]
        return first <= run.day < TARGETS[0] and run.member not in (Member.ICON_GLOBAL, turn)

    return BaseCase(without_runs(with_meter(inputs, read), left_out))


def _larger_plant_in_the_window() -> BaseCase:
    inputs = invented_plant(TARGETS[:1], 60)
    (first,) = inputs.plant.facts_by_date
    changed = DatedFacts(TARGETS[0] - 15 * DAY, 1.2 * DC_MW, 1.1 * AC_MW)
    return BaseCase(with_facts(inputs, first, changed))


def _out_from_noon() -> BaseCase:
    inputs = invented_plant((SUMMER,), 69)
    noon = midnight(inputs, SUMMER) + 12 * HOUR
    return BaseCase(inputs, (InverterAcInService(noon, 0.5 * AC_MW),))


def _summer_outage(first: int, days: int, out: float) -> BaseCase:
    start = SUMMER + first * DAY
    return with_stations_out(invented_plant((SUMMER,), 69), start, start + days * DAY, out)


def _clock_change(target: date) -> Callable[[], BaseCase]:
    return lambda: BaseCase(
        invented_plant((target,), 75, site=Site(48, 11, 500), timezone="Europe/Berlin")
    )


# The laboratory computed `<name>_mw` of its fixture from the same cases.
BASE_CASES: Mapping[str, Callable[[], BaseCase]] = {
    **{f"counted_{count}": _counted_days(count) for count in (7, 8, 14, 30, 31, 59, 60, 300)},
    "three_days": lambda: BaseCase(invented_plant(TARGETS, 130)),
    "hours_40": _forty_hours,
    "hours_39": _thirty_nine_hours,
    "gap": _gap,
    "standstills": _standstills,
    "model_missing_today": _model_missing_today,
    "model_missing_in_window": _model_missing_in_the_window,
    "window_without_levels": _window_without_levels,
    "larger_plant": _larger_plant_in_the_window,
    "out_today": lambda: _summer_outage(0, 1, 0.3),
    "out_in_window": lambda: _summer_outage(-20, 10, 0.5),
    "out_from_noon": _out_from_noon,
    "hours_23": _clock_change(date(2026, 3, 29)),
    "hours_25": _clock_change(date(2026, 10, 25)),
}
CORRECTED_CASES: Mapping[str, Callable[[], BaseCase]] = {
    "three_days": BASE_CASES["three_days"],
    "out_since_ten_days": lambda: _summer_outage(-10, 11, 0.3),
}
