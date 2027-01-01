"""The versions with the runs of the weather centres in the base, corrected by trees and a net."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cache, cached_property
from types import MappingProxyType
from typing import cast

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import (
    BoolArray,
    DayForecast,
    FloatArray,
    Member,
    MemberRun,
    MethodInput,
    PlantFacts,
    Site,
    TimeArray,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS

from .base_record import BaseRecord, InverterAcInService, PanelDcInService
from .centre_base import CentreBase
from .centre_light import DAY_HOURS, CentreWeather
from .correction_file import (
    CorrectionInput,
    DamagedCorrectionFileError,
    SharedCorrection,
    packaged_correction,
)
from .day_net import DayNet, packaged_net
from .hourly_inputs import WEATHER_MODELS
from .last_days import LastDays
from .old_readings import OldReadings
from .repaired_base import BasePast, RepairedBase, YearBase
from .second_learner import SECOND, SECOND_SHARE, OwnWeeks, second_forecast
from .version import BaseDiagnostics, day_inputs, forecast_from_base, own_misses, with_misses

type Hours = npt.NDArray[np.intp]

OPEN_BLEND_V6 = "open-blend-v6"
OPEN_BLEND_V7 = "open-blend-v7"
CENTRE_MODEL = "centres"
LAST_DAYS_MODEL = "centres_and_last_days"
SECOND_MODEL = "centres_last_days_and_second"
CLOUD_LAYERS = ("low", "mid", "high")


@dataclass(frozen=True)
class Fit:
    trees: str
    trees_sha256: str
    net: str
    net_sha256: str
    # The last day whose readings taught it: it may answer for no day until then.
    learnt_until: date
    # Of the target days it answers for, until the next fit's.
    first_day: date = date.min
    # Trees that learn from the weather models' own misses. Issues from before them name no such
    # file and are made again without it.
    second: str | None = None
    second_sha256: str | None = None

    @property
    def digests(self) -> dict[str, str]:
        digests = {"trees": self.trees_sha256, "net": self.net_sha256}
        return digests if self.second_sha256 is None else digests | {"second": self.second_sha256}


@dataclass(frozen=True)
class CentreVersion:
    # The last one whose first day has come answers. A new fit is one more line whose first day is
    # still to come, so that no earlier day changes; the files of the others stay for good.
    fits: tuple[Fit, ...]
    # Reads WeatherNext 3 too and, in trees of their own, what the base missed over the last days.
    reads_last_days: bool
    # From this much panel power per cap on, a plant with less than the net learnt is asked for as
    # the least it learnt.
    least_dcac: float | None = None

    def fit_on(self, day: date) -> Fit:
        return next(fit for fit in reversed(self.fits) if fit.first_day <= day)

    def fit_with(self, digests: Mapping[str, str]) -> Fit | None:
        """None for one that only a later release holds."""
        return next((fit for fit in self.fits if fit.digests == digests), None)

    def asked_dcac(self, fit: Fit, dcac: FloatArray) -> FloatArray:
        """For the question to the fit alone: base, cap and every figure keep the true ratio."""
        if self.least_dcac is None:
            return dcac
        fewest, exact = _learnt_dcac(fit).low, dcac.astype(np.float32)
        few = (exact >= np.float32(self.least_dcac)) & (exact < np.float32(fewest))
        return np.where(few, fewest, dcac)

    def answers_for_dcac(self, fit: Fit, dcac: float) -> bool:
        learnt, asked = _learnt_dcac(fit), np.float32(self.asked_dcac(fit, np.array(dcac)))
        return bool(np.float32(learnt.low) <= asked <= np.float32(learnt.high))


_V7_2025 = Fit(
    "open_blend_v7_trees_2025.npz",
    "894ae33bc89e1e250631e3f0d565dae28ace960d4142ec01ea9e3e165dc6bfd4",
    "open_blend_v7_net_2025.npz",
    "d564121a90d9c3c54a2f23eda4cb11c203244ce52e66c9c8950be4d9529d5518",
    learnt_until=date(2025, 12, 30),
)
_V7_2026 = Fit(
    "open_blend_v7_trees.npz",
    "28a01ed93241edb726b014ad02287c5e1ae1674969534749792ec35e7590d9f7",
    "open_blend_v7_net.npz",
    "140a634ac9cb366a6ec04db2d10f77af166c5baba85fe6655aeb9c02f10de548",
    learnt_until=date(2026, 12, 19),
    first_day=date(2026, 12, 22),
)
CENTRE_VERSIONS: Mapping[str, CentreVersion] = MappingProxyType(
    {
        OPEN_BLEND_V6: CentreVersion(
            (
                Fit(
                    "open_blend_v6_trees.npz",
                    "5f5e08a65be54edd65a91efba2f58e0378b22d29a2881dd05872f278ca954d86",
                    "open_blend_v6_net.npz",
                    "f2593e3558495f7b24bd98a6e156c44223d4a1cbae9bcf162204ced1906571a5",
                    learnt_until=date(2025, 12, 30),
                ),
            ),
            reads_last_days=False,
        ),
        OPEN_BLEND_V7: CentreVersion(
            (
                _V7_2025,
                _V7_2026,
                replace(
                    _V7_2025,
                    second="open_blend_v7_second_2025.npz",
                    second_sha256="c3c7029e50f9eb65e44c64c67477cb66bb987c1af975494044b36a76e3ec9ee8",
                ),
                replace(
                    _V7_2026,
                    second="open_blend_v7_second.npz",
                    second_sha256="50a6a5f230a2ed473f6c6cc7ff100d88c3c2f135d2867dd1fae3dd2b515c5367",
                ),
            ),
            reads_last_days=True,
            # Our decision: a plant with 1.00 to 1.13 MW of panels per MW of cap is asked for as
            # 1.13, the fewest learnt. So asked, both plants we have there came nearer than their
            # base in 9 of 9 months. Below 1.00 nothing was tried, so the base stays.
            least_dcac=1.0,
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


def _learnt_dcac(fit: Fit) -> CorrectionInput:
    return next(rule for rule in centre_net(fit).inputs if rule.name == "dcac")


@cache
def centre_second(fit: Fit) -> SharedCorrection | None:
    if fit.second is None and fit.second_sha256 is None:
        return None
    if fit.second is None or fit.second_sha256 is None:
        raise DamagedCorrectionFileError("a name or a digest alone")
    trees = packaged_correction(fit.second, fit.second_sha256)
    if SECOND not in trees.models:
        raise DamagedCorrectionFileError("no second learner")
    if trees.learnt_until != fit.learnt_until:
        raise DamagedCorrectionFileError("another end of teaching")
    return trees


def _net_only_inputs(
    record: BaseRecord, levels: Mapping[Member, float], centre: CentreWeather, day: int
) -> dict[str, FloatArray]:
    """Power and light of each weather model and the clouds, at the hours of the day."""
    world = record.world
    target = world.day_index == day
    count = int(target.sum())
    out: dict[str, FloatArray] = {}
    for name, member in WEATHER_MODELS.items():
        run, level = record.weather.get(member), levels.get(member)
        absent = np.full(count, np.nan)
        out[f"{name}_dni"] = absent if run is None else run.dni[target]
        out[f"{name}_dhi"] = absent if run is None else run.dhi[target]
        out[f"{name}_power"] = (
            absent if run is None or level is None else record.power_share(member, day, level)
        )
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


def _with_second(misses: FloatArray, second: FloatArray) -> FloatArray:
    """Both as shares of the cap; where only the second speaks, the base stands for the others."""
    mixed = (1 - SECOND_SHARE) * np.nan_to_num(misses) + SECOND_SHARE * second
    return np.where(np.isfinite(second), mixed, misses)


@dataclass(frozen=True)
class DayMembers:
    ordinary: tuple[Member, ...]
    with_centres: tuple[Member, ...]


@dataclass(frozen=True)
class DayAtIssue:
    """What an issue adds to the plant's past. The readings grow older from one issue to the next
    although no row changes, so their age belongs here."""

    slot: datetime
    runs: tuple[MemberRun, ...]
    centre: CentreWeather
    old_readings: OldReadings | None
    # Not the day after tomorrow, for which the second trees were not tried either.
    needs_a_run: bool = True


@dataclass(frozen=True)
class _BaseLevels:
    ordinary: Mapping[Member, float]
    # From the readings until two days before, however new the others are: the fits learnt the clear
    # sky and the light of the centres' runs at these.
    of_the_light: Mapping[Member, float]
    with_centres: BasePast | None


@dataclass(frozen=True)
class DayPast:
    day: date
    site: Site
    starts: TimeArray
    version: CentreVersion
    fit: Fit
    members: DayMembers
    meter_days: int
    record_days: int
    misses: tuple[FloatArray, FloatArray]
    last_days: LastDays | None
    latest: _BaseLevels
    year: tuple[date, _BaseLevels] | None  # before that last reading

    def levels_of_the_year(self, last_read: date) -> _BaseLevels | None:
        if self.year is None or self.year[0] != last_read:
            return None
        return self.year[1]


class _AskedDay:
    """What a version reads of a day, for any level of the weather models on it."""

    def __init__(
        self,
        version: CentreVersion,
        fit: Fit,
        record: BaseRecord,
        centre: CentreWeather,
        day: date,
        *,
        day_levels: Mapping[Member, float] | None = None,
        lag: int = METER_LAG_DAYS,
        asks_second: bool = True,
    ) -> None:
        if day <= fit.learnt_until:
            raise WithheldError("learnt_that_day")
        self._asks_second = asks_second
        self._version = version
        self._fit = fit
        self._record = record
        self._centre = centre
        self._day = day
        self._index = record.world.days.index(day)
        self._lag = lag
        self.centres = CentreBase(
            record, centre, centre_net(fit).direct_share, self._index, day_levels=day_levels
        )

    @property
    def members(self) -> DayMembers:
        return DayMembers(
            self._record.base.in_hand(self._index), self.centres.base.in_hand(self._index)
        )

    @cached_property
    def _own(self) -> RepairedBase:
        return self._record.base.at_lag(self._lag)

    @cached_property
    def _combined(self) -> RepairedBase:
        return self.centres.base.at_lag(self._lag)

    def require_run(self, levelled: tuple[Member, ...] | None = None) -> None:
        if levelled is None and self._lag != METER_LAG_DAYS:
            levelled = self._combined.levelled(self._index)
        if not self.centres.rests_on_a_run(levelled):
            raise WithheldError("no_run_of_a_weather_centre")

    def _levels(self, members: DayMembers, last_read: date | None = None) -> _BaseLevels:
        def asked(base: RepairedBase) -> RepairedBase:
            if last_read is None:
                return base
            return YearBase(base, self._index, self._record.world.days.index(last_read))

        def levels(base: RepairedBase) -> dict[Member, float]:
            return asked(base).levels_for(self._index, tuple(Member))

        ordinary = levels(self._own)
        return _BaseLevels(
            ordinary,
            ordinary if self._lag == METER_LAG_DAYS else levels(self._record.base),
            asked(self._combined).prepare(self._index, members.with_centres),
        )

    def prepare(self, members: DayMembers, last_read: date | None = None) -> DayPast:
        record, index, lag = self._record, self._index, self._lag
        power = self.centres.base.past_mw(index, lag)
        return DayPast(
            self._day,
            record.site,
            record.world.starts[record.world.day_index == index],
            self._version,
            self._fit,
            members,
            record.meter_days(index, lag),
            self._own.counted_for(index, members.ordinary),
            own_misses(record, index, record.weather_inputs["noon"], power, lag),
            LastDays.before(record, index, power, lag) if self._version.reads_last_days else None,
            self._levels(members),
            (last_read, self._levels(members, last_read)) if last_read is not None else None,
        )

    def forecast(
        self, past: DayPast | None = None, old_readings: OldReadings | None = None
    ) -> DayForecast:
        past = past or self.prepare(self.members)
        present = self._corrected(past, past.latest)
        if old_readings is None:
            return present
        try:
            of_the_year = self.at_the_level_of_the_year(old_readings.last_read, past)
        except WithheldError:
            return present
        return leaning(present, of_the_year, old_readings.share)

    def at_the_level_of_the_year(self, last_read: date, past: DayPast | None = None) -> DayForecast:
        past = past or self.prepare(self.members)
        levels = past.levels_of_the_year(last_read) or self._levels(past.members, last_read)
        of_the_year = self._corrected(past, levels)
        if cast(BaseDiagnostics, of_the_year.diagnostics).is_above_level:
            raise WithheldError("above_level")
        return of_the_year

    def _corrected(self, past: DayPast, levels: _BaseLevels) -> DayForecast:
        record, world, index = self._record, self._record.world, self._index
        prepared = levels.with_centres
        result = self.centres.base.apply(prepared, index) if prepared else None
        base = forecast_from_base(record, self._day, result, past.record_days, past.meter_days)
        if base.status != "issued":
            raise WithheldError(base.status)

        target = world.day_index == index
        cap_mw = world.cap_mw[target]
        base_mw = np.array([hour.power_mw for hour in base.hours], np.float64)
        of_the_light = levels.of_the_light
        own = {m: of_the_light[m] for m in past.members.ordinary if m in of_the_light}
        clear = record.base.clear_at_levels(index, own)
        inputs = {
            **day_inputs(record, record.weather_inputs, index, base_mw, past.misses, clear),
            **_net_only_inputs(record, levels.ordinary, self._centre, index),
            "ens_spread": self.centres.spread[target],
        }
        inputs["dcac"] = self._version.asked_dcac(self._fit, inputs["dcac"])
        light, hours = world.daylight[target], record.utc_hours(index)
        model, shares = CENTRE_MODEL, _HALF_TREES
        if past.last_days is not None:
            inputs |= past.last_days.inputs(hours, inputs["base"], inputs["clear"])
            weathernext = self.centres.clear_share_of_weathernext[target]
            inputs["d_weathernext"] = weathernext - inputs["kb"]
            shares = _WITHOUT_LAST_DAYS
            if past.last_days.fresh:
                model, shares = LAST_DAYS_MODEL, _WITH_LAST_DAYS
        misses = _misses(self._fit, inputs["base"], inputs, hours, light, shares)
        second = self._second(past.last_days, inputs, hours, light, cap_mw)
        if second is not None and np.isfinite(second).any():
            model, misses = SECOND_MODEL, _with_second(misses, second - inputs["base"])
        named = replace(
            base, diagnostics=replace(cast(BaseDiagnostics, base.diagnostics), model=model)
        )
        return with_misses(named, misses * cap_mw, record)

    def _second(
        self,
        last_days: LastDays | None,
        inputs: Mapping[str, FloatArray],
        hours: Hours,
        light: BoolArray,
        cap_mw: FloatArray,
    ) -> FloatArray | None:
        """None where the second trees are not asked at all."""
        trees = centre_second(self._fit) if self._asks_second else None
        if trees is None or last_days is None or not last_days.fresh:
            return None
        weeks = OwnWeeks.of(last_days)
        if weeks is None:
            return None
        return second_forecast(trees, weeks, inputs, hours, light, cap_mw)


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


def past_maker(
    version: str,
    record: BaseRecord,
    centre: CentreWeather,
    day: date,
    *,
    fit: Fit | None = None,
    last_read: date | None = None,
    lag: int = METER_LAG_DAYS,
) -> Callable[[DayMembers], DayPast]:
    """Prepares each member set of `day` from one shared base of the weather centres."""
    known = CENTRE_VERSIONS[version]
    asked = _AskedDay(known, fit or known.fit_on(day), record, centre, day, lag=lag)
    return lambda members: asked.prepare(members, last_read)


def prepare_day_past(
    version: str,
    record: BaseRecord,
    centre: CentreWeather,
    day: date,
    members: DayMembers,
    *,
    fit: Fit | None = None,
    last_read: date | None = None,
    lag: int = METER_LAG_DAYS,
) -> DayPast:
    """With the last reading, also at the level of the year before it."""
    return past_maker(version, record, centre, day, fit=fit, last_read=last_read, lag=lag)(members)


def apply_day(
    past: DayPast,
    at_issue: DayAtIssue,
    plant: PlantFacts,
    inverter_ac: tuple[InverterAcInService, ...] = (),
    panel_dc: tuple[PanelDcInService, ...] = (),
) -> DayForecast:
    inputs = MethodInput(plant, at_issue.slot, (past.day,), at_issue.runs, (), ())
    record = BaseRecord(inputs, inverter_ac, panel_dc=panel_dc)
    if record.site != past.site or not np.array_equal(record.world.starts, past.starts):
        raise ValueError("Expected the same site and target hours")
    asked = _AskedDay(
        past.version,
        past.fit,
        record,
        at_issue.centre,
        past.day,
        day_levels=past.latest.of_the_light,
        asks_second=at_issue.needs_a_run,
    )
    if asked.members != past.members:
        raise WithheldError("different_weather_models")
    combined, old = past.latest.with_centres, at_issue.old_readings
    of_the_year = past.latest if old is None else past.levels_of_the_year(old.last_read)
    if combined is None or of_the_year is None or of_the_year.with_centres is None:
        raise WithheldError("full_record_required")
    if at_issue.needs_a_run:
        asked.require_run(tuple(combined.whole.levels))
    return asked.forecast(past, old)


def centre_forecast(
    version: str,
    record: BaseRecord,
    centre: CentreWeather,
    day: date,
    *,
    fit: Fit | None = None,
    needs_a_run: bool = True,
    old_readings: OldReadings | None = None,
    lag: int = METER_LAG_DAYS,
    accept: Callable[[DayPast], None] | None = None,
    keep: dict[date, DayPast] | None = None,
) -> DayForecast:
    """The base with the weather centres' runs beside the weather models, and
    the mean of what decision trees and a net, learnt from other solar plants, make of it. The day
    chooses the fit by default. With old readings it leans to the same forecast at the level of
    the year, unless that one is withheld. It knows the readings until `lag` days before the day;
    `accept` may withhold it for what they say."""
    known = CENTRE_VERSIONS[version]
    asked = _AskedDay(
        known, fit or known.fit_on(day), record, centre, day, lag=lag, asks_second=needs_a_run
    )
    if needs_a_run:
        asked.require_run()
    past = asked.prepare(asked.members, old_readings.last_read if old_readings else None)
    if accept is not None:
        accept(past)
    forecast = asked.forecast(past, old_readings)
    if keep is not None:
        keep[day] = past
    return forecast
