"""Which of the provider's readings a forecast learns from, and in whose terms."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any

import numpy as np

from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import FloatArray, Site
from pyracast.metering.meter_periods import MeterIdentity
from pyracast.metering.models import EpiasSourceKind
from pyracast.plants import present_version
from pyracast.plants.capacity import Row, in_force
from pyracast.plants.measurements import PairedReadings

from . import settled_terms
from .clock_evidence import (
    ClockMask,
    Hours,
    Sun,
    clock_mask,
    daylight_of,
    encoded,
    intervals_of,
    panels_alone,
)
from .settled_terms import Treatment
from .settled_terms_score import switched_off
from .stored_light import stored_light_of_days

DAY = timedelta(days=1)
_LIVE, _SETTLED = EpiasSourceKind.REALTIME_GENERATION, EpiasSourceKind.SETTLEMENT_INJECTION
# 0.1 kWh, finer than either meter reads.
_ENERGY_DIGITS = 4
_EVIDENCE_DIGITS = 4


class LiveReadings(StrEnum):
    """How the days that are not yet settled are learnt."""

    BY_RULE = "by_rule"
    AS_READ = "as_read"
    SETTLED_TERMS = "settled_terms"


@dataclass(frozen=True, slots=True)
class MeterAtPlant:
    plant_id: int
    paired: PairedReadings
    installations: Sequence[Row]
    site: Site
    # Hours of the stops that no forecast learns from, by the clock of the meter that shows them.
    standing: frozenset[datetime]
    # Hours of the recorded outages and of the stops at low prices, also where these are learnt.
    outages: frozenset[datetime]
    # Sunrise and sunset by day, kept for the other days of the job.
    sun: Sun

    @property
    def identity(self) -> MeterIdentity | None:
        """None where the sun over the plant or its meter is not known."""
        placed = -90 <= self.site.latitude <= 90 and -180 <= self.site.longitude <= 180
        return self.paired.identity if placed else None

    @property
    def is_read_twice(self) -> bool:
        """Whether there are both live and settled readings to compare."""
        return bool(self.paired.hours.get(_LIVE) and self.paired.hours.get(_SETTLED))

    def panels_alone(self, day: date) -> bool:
        return panels_alone(in_force(self.installations, day))

    def table(self, kind: str, days: Sequence[date]) -> FloatArray:
        """MWh by consecutive day and hour, blank where another plant than panels fed the meter."""
        energies = np.full((len(days), 24), np.nan)
        for start, (energy, _) in self.paired.hours[kind].items():
            local = start.astimezone(TIMEZONE)
            row = (local.date() - days[0]).days
            if 0 <= row < len(days) and not (kind == _LIVE and start in self.standing):
                energies[row, local.hour] = energy
        for row, day in enumerate(days):
            if (kind, day) in self.paired.invalid or not self.panels_alone(day):
                energies[row] = np.nan
        return energies

    def stopped(self, days: Sequence[date]) -> settled_terms.Mask:
        starts = (start.astimezone(TIMEZONE) for start in self.standing | self.outages)
        hours = {(start.date(), start.hour) for start in starts}
        return np.array([[(day, hour) in hours for hour in range(24)] for day in days], bool)

    def installed(self, days: Sequence[date]) -> FloatArray:
        rows = [in_force(self.installations, day) for day in days]
        return np.array([row.dc_capacity_mw if row else np.nan for row in rows], np.float64)

    def daylight(self, days: Sequence[date]) -> FloatArray:
        place = self.site.latitude, self.site.longitude
        found = [daylight_of(day, *place, self.sun) for day in days]
        return np.array([sun or (np.nan, np.nan) for sun in found], dtype=np.float64)

    def days_of(self, kind: str) -> set[date]:
        return {start.astimezone(TIMEZONE).date() for start in self.paired.hours.get(kind, ())}


def _days_between(first: date, last: date) -> tuple[date, ...]:
    return tuple(first + n * DAY for n in range((last - first).days + 1))


def _settled_in_the_dark(meter: MeterAtPlant, through: date) -> frozenset[date]:
    """Days whose settled hours cannot be those of the sun."""
    settled = [day for day in meter.days_of(_SETTLED) if day <= through]
    if not settled:
        return frozenset()
    days = _days_between(min(settled), max(settled))
    dark = settled_terms.in_the_dark(meter.table(_SETTLED, days), meter.daylight(days))
    return frozenset(day for day, is_dark in zip(days, dark, strict=True) if is_dark)


def _settled_terms_mask(
    meter: MeterAtPlant,
    identity: MeterIdentity,
    through: date,
    cutoff: datetime,
    *,
    asked: LiveReadings,
) -> ClockMask | None:
    """None where the readings stay as the clock rule leaves them."""
    settled_through = max((d for d in meter.days_of(_SETTLED) if d <= through), default=through)
    opened = _days_between(settled_through + DAY, through)
    if not opened or not all(map(meter.panels_alone, opened)):
        return None
    # One day more than is learnt: its last hours reach into the first one.
    days = _days_between(opened[0] - (settled_terms.WINDOW_DAYS + 1) * DAY, through)
    tables = settled_terms.Days(
        meter.table(_LIVE, days),
        meter.table(_SETTLED, days),
        meter.daylight(days),
        meter.stopped(days),
        meter.installed(days),
        len(days) - len(opened),
    )
    fault = settled_terms.fault(tables)
    by_rule = asked == LiveReadings.BY_RULE
    if by_rule and (not fault.proven or switched_off(meter.plant_id, cutoff)):
        return None
    terms = settled_terms.learn(tables)
    if terms is None or terms.days < settled_terms.LEAST_PAIRS or not terms.helps:
        return None

    def light() -> FloatArray:
        seen = stored_light_of_days(
            meter.site.latitude, meter.site.longitude, TIMEZONE.key, days[0], through, cutoff
        )
        return np.array([seen.get(day, 0.0) for day in days], dtype=np.float64)

    values, treatments = settled_terms.translate(tables, terms, light)
    energies: dict[tuple[datetime, int], float] = {}
    left_out: set[tuple[datetime, int]] = set()
    for start, (_, pk) in meter.paired.hours[_LIVE].items():
        local = start.astimezone(TIMEZONE)
        row = (local.date() - opened[0]).days
        if not 0 <= row < len(opened) or treatments[row] == Treatment.AS_READ:
            continue
        energy = values[row, local.hour]
        if np.isfinite(energy):
            energies[start, pk] = round(float(energy), _ENERGY_DIGITS)
        elif start not in meter.standing:
            left_out.add((start, pk))
    pin: dict[str, Any] = {
        "rule": settled_terms.RULE,
        **_evidence(identity, through, cutoff),
        "settled_through": settled_through.isoformat(),
        "fault": {
            "pairs": fault.pairs,
            "gap_hours": _shown(fault.gap_hours),
            "ratio": _shown(fault.ratio),
        },
        "mapping": {
            "weights": [round(weight, _EVIDENCE_DIGITS) for weight in terms.weights],
            "error_before": round(terms.error_before, _EVIDENCE_DIGITS),
            "error_after": round(terms.error_after, _EVIDENCE_DIGITS),
            "days": terms.days,
        },
        "days": {
            day.isoformat(): treatment.value
            for day, treatment in zip(opened, treatments, strict=True)
        },
        "readings": encoded(energies),
        "episode": None,
        "suspect": intervals_of(frozenset(left_out)),
        "fallback": False,
    }
    return ClockMask(pin, frozenset(left_out), energies)


def _shown(value: float) -> float | None:
    return round(value, _EVIDENCE_DIGITS) if np.isfinite(value) else None


def _evidence(identity: MeterIdentity, through: date, cutoff: datetime) -> dict[str, object]:
    return {
        "cutoff": cutoff.isoformat(),
        "through": through.isoformat(),
        "connection": identity.connection_id,
        "period": identity.period_start,
        "rt": identity.realtime_id,
        "settlement": identity.settlement_id,
    }


def _without_dark_days(
    mask: ClockMask | None,
    meter: MeterAtPlant,
    identity: MeterIdentity,
    through: date,
    cutoff: datetime,
) -> ClockMask | None:
    dark = _settled_in_the_dark(meter, through)
    if not dark:
        return mask
    hours: Hours = frozenset(
        (start, pk)
        for start, (_, pk) in meter.paired.hours[_SETTLED].items()
        if start.astimezone(TIMEZONE).date() in dark
    )
    held = mask or ClockMask(
        {
            "rule": settled_terms.RULE,
            **_evidence(identity, through, cutoff),
            "episode": None,
            "fallback": False,
        },
        frozenset(),
    )
    suspect = held.suspect | hours
    pin = {
        **held.pin,
        "suspect": intervals_of(suspect),
        "settled_in_the_dark": [day.isoformat() for day in sorted(dark)],
    }
    return replace(held, pin=pin, suspect=suspect)


def learning_mask(
    meter: MeterAtPlant, through: date, cutoff: datetime, asked: LiveReadings
) -> ClockMask | None:
    """What a forecast that reads the meter to `through` leaves out or learns in settled terms.
    The clock rule alone stands while the switch is off."""
    identity = meter.identity
    if identity is None:
        return None
    is_on = present_version.SETTLED_TERMS or asked != LiveReadings.BY_RULE
    mask = None
    # Business rule: live readings teach as the settled meter would have read them, wherever that
    # can be told. At some plants they run early, late or at another scale and bend the forecast.
    if is_on and asked != LiveReadings.AS_READ and meter.is_read_twice:
        mask = _settled_terms_mask(meter, identity, through, cutoff, asked=asked)
    if mask is None:
        mask = clock_mask(
            meter.paired,
            meter.installations,
            meter.site.latitude,
            meter.site.longitude,
            through,
            cutoff,
            meter.sun,
        )
    return _without_dark_days(mask, meter, identity, through, cutoff) if is_on else mask
