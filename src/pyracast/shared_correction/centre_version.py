"""The versions with the runs of the weather centres in the base, corrected by trees and a net."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from functools import cache, cached_property
from types import MappingProxyType
from typing import cast

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import BoolArray, DayForecast, FloatArray

from .base_record import BaseRecord
from .centre_base import CentreBase
from .centre_light import DAY_HOURS, CentreWeather
from .correction_file import SharedCorrection, packaged_correction
from .day_net import DayNet, packaged_net
from .hourly_inputs import WEATHER_MODELS
from .last_days import LastDays
from .old_readings import OldReadings
from .repaired_base import RepairedBase, YearBase
from .version import NewBaseDiagnostics, base_forecast, plant_inputs, with_misses

type Hours = npt.NDArray[np.intp]

OPEN_BLEND_V6 = "open-blend-v6"
OPEN_BLEND_V7 = "open-blend-v7"
CENTRE_MODEL = "centres"
LAST_DAYS_MODEL = "centres_and_last_days"
CLOUD_LAYERS = ("low", "mid", "high")


@dataclass(frozen=True)
class Fit:
    trees: str
    trees_sha256: str
    net: str
    net_sha256: str
    # Of the target days it answers for, until the next fit's.
    first_day: date = date.min

    @property
    def digests(self) -> dict[str, str]:
        return {"trees": self.trees_sha256, "net": self.net_sha256}


@dataclass(frozen=True)
class CentreVersion:
    # From the oldest first day on. A new fit is one more line whose first day is still to come, so
    # that no earlier day changes; the files of the others stay for good.
    fits: tuple[Fit, ...]
    # Reads WeatherNext 3 too and, in trees of their own, what the base missed over the last days.
    reads_last_days: bool

    def fit_on(self, day: date) -> Fit:
        return next(fit for fit in reversed(self.fits) if fit.first_day <= day)

    def fit_with(self, digests: Mapping[str, str]) -> Fit | None:
        """None for one that only a later release holds."""
        return next((fit for fit in self.fits if fit.digests == digests), None)


CENTRE_VERSIONS: Mapping[str, CentreVersion] = MappingProxyType(
    {
        OPEN_BLEND_V6: CentreVersion(
            (
                Fit(
                    "open_blend_v6_trees.npz",
                    "5f5e08a65be54edd65a91efba2f58e0378b22d29a2881dd05872f278ca954d86",
                    "open_blend_v6_net.npz",
                    "f2593e3558495f7b24bd98a6e156c44223d4a1cbae9bcf162204ced1906571a5",
                ),
            ),
            reads_last_days=False,
        ),
        OPEN_BLEND_V7: CentreVersion(
            (
                # Learnt from readings until 30 December 2025.
                Fit(
                    "open_blend_v7_trees_2025.npz",
                    "894ae33bc89e1e250631e3f0d565dae28ace960d4142ec01ea9e3e165dc6bfd4",
                    "open_blend_v7_net_2025.npz",
                    "d564121a90d9c3c54a2f23eda4cb11c203244ce52e66c9c8950be4d9529d5518",
                ),
                # Learnt from readings until 19 December 2026.
                Fit(
                    "open_blend_v7_trees.npz",
                    "28a01ed93241edb726b014ad02287c5e1ae1674969534749792ec35e7590d9f7",
                    "open_blend_v7_net.npz",
                    "140a634ac9cb366a6ec04db2d10f77af166c5baba85fe6655aeb9c02f10de548",
                    first_day=date(2026, 12, 22),
                ),
            ),
            reads_last_days=True,
        ),
    }
)
# Of the trees by the start of their names in the file; the rest is the net's.
_HALF_TREES = MappingProxyType({"seed": 0.5})
_WITH_LAST_DAYS = MappingProxyType({"F": 0.5, "T": 0.25})
_WITHOUT_LAST_DAYS = MappingProxyType({"T": 0.5})


class WithheldError(ValueError):
    """The version does not answer for the day; the reason goes into the log."""


class NotLearntError(WithheldError):
    """Nor would it if the day were computed again: the fits never saw such a plant or day."""


@cache
def centre_trees(fit: Fit) -> SharedCorrection:
    return packaged_correction(fit.trees, fit.trees_sha256)


@cache
def centre_net(fit: Fit) -> DayNet:
    return packaged_net(fit.net, fit.net_sha256)


def _net_only_inputs(
    record: BaseRecord, own: RepairedBase, centre: CentreWeather, day: int
) -> dict[str, FloatArray]:
    """Power and light of each weather model and the clouds, at the hours of the day."""
    world = record.world
    target = world.day_index == day
    count, cap_mw = int(target.sum()), world.cap_mw[target]
    out: dict[str, FloatArray] = {}
    for name, member in WEATHER_MODELS.items():
        run, level = record.weather.get(member), own.level(member, day)
        absent = np.full(count, np.nan)
        out[f"{name}_dni"] = absent if run is None else run.dni[target]
        out[f"{name}_dhi"] = absent if run is None else run.dhi[target]
        if run is None or level is None:
            out[f"{name}_power"] = absent
        else:
            power = record.chains[member].power_mw[target] * level[day]
            out[f"{name}_power"] = np.minimum(power, cap_mw[:, None]).mean(axis=1) / cap_mw
    clouds = centre.clouds.get(world.days[day], np.full((len(CLOUD_LAYERS), DAY_HOURS), np.nan))
    hours = record.utc_hours(day)
    return out | {
        f"cloud_{layer}": cover[hours] for layer, cover in zip(CLOUD_LAYERS, clouds, strict=True)
    }


def _misses(
    fit: Fit,
    base: FloatArray,
    inputs: Mapping[str, FloatArray],
    hours: Hours,
    light: BoolArray,
    shares: Mapping[str, float],
) -> FloatArray:
    """What trees and net expect the base to miss, as a share of the cap, weighed by `shares`; NaN
    where the base stays. Each is held between zero and the cap by itself."""
    trees, net = centre_trees(fit), centre_net(fit)
    sun = next(rule for rule in trees.inputs if rule.name == "sun")
    asked = light & (inputs["sun"].astype(np.float32) >= sun.low) & np.isfinite(inputs["kb"])
    if not asked.any():
        raise NotLearntError("no_hour_to_answer_for")
    by_light = {name: values[light] for name, values in inputs.items()}
    # The net is asked for everything that every tree is but the last days, whose limits hold
    # whatever a plant can have.
    if outside := net.outside(by_light, asked[light]):
        raise NotLearntError(f"outside_what_was_learnt:{'+'.join(outside)}")
    at_asked = {name: values[asked] for name, values in inputs.items()}
    known = base[asked]

    def held(miss: FloatArray) -> FloatArray:
        within_cap: FloatArray = np.clip(known + miss, 0, 1) - known
        return within_cap

    by_net = net.share(by_light, hours[light], asked[light])[asked[light]]
    total = (1 - sum(shares.values())) * held(by_net)
    for group, share in shares.items():
        fitted = [name for name in trees.models if name.startswith(group)]
        by_trees = np.mean([trees.share(name, at_asked) for name in fitted], axis=0)
        total += share * held(by_trees)
    misses = np.full(len(base), np.nan)
    misses[asked] = total
    return misses


class _AskedDay:
    """What a version reads of a day, for any level of the weather models on it."""

    def __init__(
        self,
        version: CentreVersion,
        fit: Fit,
        record: BaseRecord,
        centre: CentreWeather,
        day: date,
    ) -> None:
        self._version = version
        self._fit = fit
        self._record = record
        self._centre = centre
        self._day = day
        self._index = record.world.days.index(day)
        self.centres = CentreBase(record, centre, centre_net(fit).direct_share, self._index)

    @cached_property
    def _past_mw(self) -> FloatArray:
        return self.centres.base.past_mw(self._index, self._index)

    @cached_property
    def _last_days(self) -> LastDays:
        return LastDays.before(self._record, self._index, self._past_mw)

    def forecast(self) -> DayForecast:
        return self._corrected(self._record.base, self.centres.base)

    def at_the_level_of_the_year(self, last_read: date) -> DayForecast:
        until = self._record.world.days.index(last_read)
        own, base = (
            YearBase(held, self._index, until) for held in (self._record.base, self.centres.base)
        )
        of_the_year = self._corrected(own, base)
        if cast(NewBaseDiagnostics, of_the_year.diagnostics).is_above_level:
            raise WithheldError("above_level")
        return of_the_year

    def _corrected(self, own: RepairedBase, with_centres: RepairedBase) -> DayForecast:
        """`own` is the base of the four weather models alone."""
        record, world, index = self._record, self._record.world, self._index
        base = base_forecast(record, self._day, with_centres)
        if base.status != "issued":
            raise WithheldError(base.status)

        target = world.day_index == index
        cap_mw = world.cap_mw[target]
        base_mw = np.array([hour.power_mw for hour in base.hours], np.float64)
        inputs = {
            **plant_inputs(
                record, record.weather_inputs, index, base_mw, self._past_mw, own.clear_mw(index)
            ),
            **_net_only_inputs(record, own, self._centre, index),
            "ens_spread": self.centres.spread[target],
        }
        light, hours = world.daylight[target], record.utc_hours(index)
        model, shares = CENTRE_MODEL, _HALF_TREES
        if self._version.reads_last_days:
            inputs |= self._last_days.inputs(hours, inputs["base"], inputs["clear"])
            weathernext = self.centres.clear_share_of_weathernext[target]
            inputs["d_weathernext"] = weathernext - inputs["kb"]
            shares = _WITHOUT_LAST_DAYS
            if self._last_days.fresh:
                model, shares = LAST_DAYS_MODEL, _WITH_LAST_DAYS
        misses = _misses(self._fit, base_mw / cap_mw, inputs, hours, light, shares)
        named = replace(
            base, diagnostics=replace(cast(NewBaseDiagnostics, base.diagnostics), model=model)
        )
        return with_misses(named, misses * cap_mw, record)


def leaning(day: DayForecast, to: DayForecast, share: float) -> DayForecast:
    """Both have a figure for every hour."""
    power, other = (
        np.array([hour.power_mw for hour in one.hours], np.float64) for one in (day, to)
    )
    mixed = power + share * (other - power)
    return replace(
        day,
        hours=tuple(
            replace(hour, power_mw=float(mw)) for hour, mw in zip(day.hours, mixed, strict=True)
        ),
    )


def centre_forecast(
    version: str,
    record: BaseRecord,
    centre: CentreWeather,
    day: date,
    *,
    fit: Fit | None = None,
    needs_a_run: bool = True,
    old_readings: OldReadings | None = None,
) -> DayForecast:
    """The base of `open-blend-v5` with the weather centres' runs beside the weather models, and
    the mean of what decision trees and a net, learnt from other solar plants, make of it. The day
    chooses the fit by default. With old readings it leans to the same forecast at the level of
    the year, unless that one is withheld."""
    known = CENTRE_VERSIONS[version]
    asked = _AskedDay(known, fit or known.fit_on(day), record, centre, day)
    if needs_a_run and not asked.centres.rests_on_a_run:
        raise WithheldError("no_run_of_a_weather_centre")
    present = asked.forecast()
    if old_readings is None:
        return present
    try:
        of_the_year = asked.at_the_level_of_the_year(old_readings.last_read)
    except WithheldError:
        return present
    return leaning(present, of_the_year, old_readings.share)
