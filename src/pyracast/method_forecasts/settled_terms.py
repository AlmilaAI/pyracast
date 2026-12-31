"""The hourly readings of the days not yet settled, said in the terms of the settled ones.

Rows are consecutive local days of 24 hours, columns the hours that begin at 0 to 23. Energies are
MWh of the hour, NaN where there is no reading. Every limit was frozen before it was measured on
days it had not seen (`docs/flows/settled-terms.md`).
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from math import log

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import FloatArray

type Mask = npt.NDArray[np.bool_]

RULE = "settled-terms-v1"
# The settled days that both the proof and the mapping look at.
WINDOW_DAYS = 59
# A settled hour is a mix of the live hours up to this many hours before and after it.
REACH = 3
LEAST_PAIRS = 25
LARGE_GAP_HOURS = 0.5
LARGE_RATIO = 1.15
# Smaller improvements, shares of the settled energy, are the noise of two honest meters.
_WORTH = 0.02
_FITS = 0.15
_LEAST_DAYS_TO_FIT = 7
_LEAST_HOURS_TO_FIT = 60
_PASSES = 3
_READS_AT_ALL = 0.05
_DARK_SHARE = 0.1
# Beyond these a day no longer reads as the days did that the mapping was learnt from.
_CLOCK_OFF_HOURS = 0.4
_SCALE_OFF = log(1.25)
_CHANGES_SCALE = log(1.15)
_LIGHT_ENOUGH = 500.0  # W m-2 h
_TINY = np.finfo(np.float64).tiny
_HOURS = np.arange(24)
_MIDDLES = _HOURS + 0.5


@dataclass(frozen=True, slots=True)
class Days:
    live: FloatArray
    settled: FloatArray
    # Sunrise and sunset in hours after midnight; NaN for a day that is not judged.
    daylight: FloatArray
    # Hours of a recorded outage or stop, by the clock of either meter.
    stopped: Mask
    # MW of the panels in force on each day.
    installed: FloatArray
    # The row after the newest settled day.
    first_open: int

    @property
    def learnt(self) -> npt.NDArray[np.intp]:
        """The rows that the proof and the mapping may use."""
        return np.arange(max(0, self.first_open - WINDOW_DAYS), self.first_open)

    @property
    def undisturbed(self) -> Mask:
        """Days whose daylight no outage or stop comes near, whichever clock it was seen by."""
        sunrise, sunset = self.daylight[:, :1], self.daylight[:, 1:]
        near = (sunrise < _HOURS + 1 + REACH) & (sunset > _HOURS - REACH)
        return ~(self.stopped & near).any(axis=1)


@dataclass(frozen=True, slots=True)
class Fault:
    """How far apart the two meters read the same days, as medians over `pairs` days."""

    pairs: int
    gap_hours: float
    ratio: float

    @property
    def proven(self) -> bool:
        return self.pairs >= LEAST_PAIRS and (
            abs(self.gap_hours) >= LARGE_GAP_HOURS or abs(log(self.ratio)) > log(LARGE_RATIO)
        )


@dataclass(frozen=True, slots=True)
class Mapping:
    # Of the live hours from REACH hours after the settled one to REACH hours before it.
    weights: tuple[float, ...]
    # Shares of the settled energy of the days it was learnt from, without and with it.
    error_before: float
    error_after: float
    days: int

    @property
    def helps(self) -> bool:
        return self.error_before - self.error_after >= _WORTH

    @property
    def scale(self) -> float:
        return sum(self.weights)

    @property
    def changes_scale(self) -> bool:
        return abs(log(self.scale)) > _CHANGES_SCALE


class Treatment(StrEnum):
    AS_READ = "as_read"
    SETTLED_TERMS = "settled_terms"
    CLOCK_ONLY = "clock_only"
    LEFT_OUT = "left_out"


READ_IN_SETTLED_TERMS = frozenset({Treatment.SETTLED_TERMS, Treatment.CLOCK_ONLY})


def in_the_dark(energy: FloatArray, daylight: FloatArray) -> Mask:
    """Days with more than a tenth of their energy in hours wholly outside daylight."""
    sunrise, sunset = daylight[:, :1], daylight[:, 1:]
    outside = (sunrise >= _HOURS + 1) | (sunset <= _HOURS)
    total = np.nansum(energy, axis=1)
    dark = np.nansum(np.where(outside, energy, 0.0), axis=1)
    return np.asarray((total > 0) & (dark > _DARK_SHARE * total))


def _later(energy: FloatArray, hours: int) -> FloatArray:
    """What stood `hours` earlier, across midnight."""
    flat = energy.ravel()
    moved = np.full_like(flat, np.nan)
    if hours >= 0:
        moved[hours:] = flat[: flat.size - hours]
    else:
        moved[:hours] = flat[-hours:]
    return moved.reshape(energy.shape)


def _lit(energy: FloatArray, daylight: FloatArray) -> FloatArray:
    """Without the gaps of the night, which are nothing. A day with another one sums to NaN."""
    outside = (daylight[:, :1] > _MIDDLES) | (daylight[:, 1:] < _MIDDLES)
    return np.where(np.isnan(energy) & outside, 0.0, energy)


def _midpoint(energy: FloatArray, daylight: FloatArray) -> FloatArray:
    """Hours between the middle of daylight and that of the day's energy."""
    known = _lit(energy, daylight)
    total = known.sum(axis=1)
    judged = np.isfinite(total) & ((known > 0).sum(axis=1) >= 4) & (total > 0)
    moment = (np.nan_to_num(known) * _MIDDLES).sum(axis=1)
    middle = moment / np.where(judged, total, 1.0)
    return np.asarray(np.where(judged, middle - daylight.mean(axis=1), np.nan))


def _median(values: FloatArray) -> float:
    known = values[np.isfinite(values)]
    return float(np.median(known)) if known.size else float("nan")


def fault(days: Days) -> Fault:
    rows = days.learnt
    live, settled, daylight = days.live[rows], days.settled[rows], days.daylight[rows]
    live_mwh, settled_mwh = live.sum(axis=1), settled.sum(axis=1)
    gap = _midpoint(live, daylight) - _midpoint(settled, daylight)
    # A sum over a missing hour is NaN, which compares as false.
    paired = (live_mwh > 0) & (settled_mwh > 0) & np.isfinite(gap) & ~in_the_dark(settled, daylight)
    paired &= days.undisturbed[rows]
    pairs = int(paired.sum())
    if not pairs:
        return Fault(0, float("nan"), float("nan"))
    ratio = live_mwh[paired] / settled_mwh[paired]
    return Fault(pairs, float(np.median(gap[paired])), float(np.median(ratio)))


def non_negative_fit(columns: FloatArray, wanted: FloatArray) -> FloatArray:
    """The weights, none below zero, that bring `columns` nearest to `wanted` in least squares.

    Lawson and Hanson, Solving Least Squares Problems (1974), chapter 23. A column that brings the
    whole no nearer, because the others nearly say the same, waits until another one has.
    """
    # Of each slope below, what rounding alone may leave.
    size = np.abs(columns).sum(axis=0) * np.abs(wanted).max(initial=0.0)
    rounding = 10 * np.finfo(float).eps * max(columns.shape) * size

    def missed(weights: FloatArray) -> FloatArray:
        return np.asarray(wanted - columns @ weights)

    def best_of(free: Mask) -> FloatArray:
        best = np.zeros(free.size)
        best[free] = np.linalg.lstsq(columns[:, free], wanted, rcond=None)[0]
        return best

    weights = np.zeros(columns.shape[1])
    refused = np.zeros(weights.size, bool)
    while True:
        slope = columns.T @ missed(weights)
        slope[(weights > 0) | refused | (slope <= rounding)] = 0.0
        if not slope.any():
            return weights
        entering = slope.argmax()
        free = weights > 0
        free[entering] = True
        reached, best = weights, best_of(free)
        while (below := free & (best <= 0)).any():
            # As far towards the best as every weight stays above zero.
            steps = np.full(weights.size, np.inf)
            steps[below] = reached[below] / np.maximum(reached[below] - best[below], _TINY)
            reached = np.where(free, reached + steps.min() * (best - reached), 0.0)
            reached[steps.argmin()] = 0.0
            free &= reached > 0
            best = best_of(free)
        if np.square(missed(best)).sum() < np.square(missed(weights)).sum():
            weights, refused = best, np.zeros_like(refused)
        else:
            refused[entering] = True


def learn(days: Days) -> Mapping | None:
    """None where too few settled days hold both readings."""
    rows = days.learnt
    totals = np.nansum(days.settled[rows], axis=1)
    rows = rows[(totals > 0) & ~in_the_dark(days.settled[rows], days.daylight[rows])]
    if rows.size < _LEAST_DAYS_TO_FIT:
        return None
    near = np.stack([_later(days.live, shift)[rows] for shift in range(-REACH, REACH + 1)], axis=-1)
    live, settled, daylight = days.live[rows], days.settled[rows], days.daylight[rows]
    known = (
        np.isfinite(near).all(axis=-1)
        & np.isfinite(settled)
        & (daylight[:, :1] - 1 < _MIDDLES)
        & (daylight[:, 1:] + 1 > _MIDDLES)
    )
    # A day on which the live meter stood still teaches nothing about its clock.
    known &= (np.nansum(live, axis=1) > _READS_AT_ALL * np.nansum(settled, axis=1))[:, None]
    near, wanted = np.where(known[..., None], near, 0.0), np.where(known, settled, 0.0)
    used = known
    weights = np.zeros(2 * REACH + 1)
    for _ in range(_PASSES):
        if used.sum() < _LEAST_HOURS_TO_FIT:
            return None
        weights = non_negative_fit(near[used], wanted[used])
        missed = np.abs(near @ weights - wanted).sum(axis=1)
        missed /= np.maximum(wanted.sum(axis=1), 1e-9)
        usual = np.median(missed[known.any(axis=1)])
        used = known & (missed <= max(3 * usual, _WORTH))[:, None]
    if used.sum() < _LEAST_HOURS_TO_FIT or not weights.any():
        return None
    energy = wanted[used].sum()
    return Mapping(
        tuple(float(weight) for weight in weights),
        float(np.abs(live[used] - wanted[used]).sum() / energy),
        float(np.abs((near @ weights)[used] - wanted[used]).sum() / energy),
        int(used.any(axis=1).sum()),
    )


def _around(values: FloatArray, row: int, count: int) -> float:
    """The median of the `count` days around one, near the end that of the last `count`."""
    half = count // 2
    if row + half < values.size:
        return _median(values[max(0, row - half) : row + half + 1])
    return _median(values[max(0, values.size - count) :])


def _yield(energy: FloatArray, light: FloatArray, days: Days) -> FloatArray:
    """The logarithm of each day's energy for its light; NaN on days without enough of it, and
    on those whose panels are not the ones of the newest settled day."""
    total = _lit(energy, days.daylight).sum(axis=1)
    same = days.installed == days.installed[days.first_open - 1]
    judged = same & (total > 0) & (light > _LIGHT_ENOUGH)
    return np.asarray(
        np.where(judged, np.log(np.where(judged, total, 1) / np.where(judged, light, 1)), np.nan)
    )


def _beyond(difference: float, limit: float) -> float:
    """An unknown difference speaks against nothing."""
    return abs(difference) / limit if np.isfinite(difference) else 0.0


def translate(
    days: Days, mapping: Mapping, light: Callable[[], FloatArray]
) -> tuple[FloatArray, tuple[Treatment, ...]]:
    """The readings of the days from `first_open`, with what was done to each.

    `light` is the satellites' light of every row's day in W m-2 h, zero where unknown. It is asked
    for only where the mapping changes the scale, which the sun alone can check.
    """
    opened = days.live[days.first_open :]
    if mapping.error_after > _FITS:
        return np.full_like(opened, np.nan), (Treatment.LEFT_OUT,) * len(opened)
    moved = np.zeros_like(days.live)
    for weight, shift in zip(mapping.weights, range(-REACH, REACH + 1), strict=True):
        if weight > 0:
            moved = moved + weight * _later(days.live, shift)
    choices = [(Treatment.SETTLED_TERMS, moved)]
    if mapping.changes_scale:
        choices.append((Treatment.CLOCK_ONLY, moved / mapping.scale))
    choices.append((Treatment.AS_READ, days.live))

    off = _distances(
        days, [energy for _, energy in choices], light if mapping.changes_scale else None
    )
    values = np.empty_like(opened)
    treatments = []
    for row, distances in enumerate(off):
        chosen = min(range(len(distances)), key=distances.__getitem__)
        if distances[0] <= 1 or distances[0] - distances[chosen] < 1:
            chosen = 0
        treatment, energy = choices[chosen]
        if distances[chosen] > 2:
            treatment = Treatment.LEFT_OUT
            values[row] = np.nan
        else:
            values[row] = energy[days.first_open + row]
        treatments.append(treatment)
    return values, tuple(treatments)


def _distances(
    days: Days, choices: list[FloatArray], light: Callable[[], FloatArray] | None
) -> list[list[float]]:
    """Per open day and choice, how far it reads from the learnt days, in limits."""
    rows, first = days.learnt, days.first_open
    settled = days.settled[rows]
    rows = rows[
        np.isfinite(settled).all(axis=1)
        & ~in_the_dark(settled, days.daylight[rows])
        & (np.nansum(days.live[rows], axis=1) > _READS_AT_ALL * np.nansum(settled, axis=1))
        & days.undisturbed[rows]
    ]

    def opened(values: FloatArray) -> FloatArray:
        return np.where(days.undisturbed, values, np.nan)[first:]

    usual_middle = _median(_midpoint(days.settled, days.daylight)[rows])
    middles = [opened(_midpoint(energy, days.daylight)) for energy in choices]
    if light is not None:
        received = light()
        usual_yield = _median(_yield(days.settled, received, days)[rows])
        yields = [opened(_yield(energy, received, days)) for energy in choices]
    result = []
    for row in range(len(days.live) - first):
        distances = []
        for choice in range(len(choices)):
            off = _beyond(_around(middles[choice], row, 5) - usual_middle, _CLOCK_OFF_HOURS)
            if light is not None:
                off = max(off, _beyond(_around(yields[choice], row, 7) - usual_yield, _SCALE_OFF))
            distances.append(off)
        result.append(distances)
    return result
