from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import fsum
from typing import Any

from pyracast.change_requests.queries import price_stop_proposed
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import IncidentKind
from pyracast.local_time import local_day_bounds
from pyracast.metering.market_calendar import newest_priced_day
from pyracast.metering.market_prices import day_ahead_prices
from pyracast.plants.capacity import Row, in_force, plant_capacity
from pyracast.plants.forecast_selection import day_total
from pyracast.plants.forecasting import stored_instant
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.issue_choice import current_forward_days
from pyracast.plants.method_outlook import overlay_method_figure, provisional_record_days
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import MARKET_ZONE, plan_submission_deadline
from pyracast.plants.regime import paid_market_price, plant_regime
from pyracast.plants.standing import produced
from pyracast.regions.delivery import delivery_is_on
from pyracast.stored_data import DamagedStoredDataError, log_fault

# Below this the live licensed plant never stopped for the price in 13 months.
HOURS_WORTH_ASKING = 7
_HOUR = timedelta(hours=1)

type Period = tuple[datetime, datetime]


@dataclass(frozen=True, slots=True)
class ZeroPriceHours:
    """Tomorrow's hours at price zero in which the plant is forecast to produce."""

    periods: tuple[Period, ...]
    energy_mwh: float
    total_mwh: float

    @property
    def day(self) -> date:
        return self.periods[0][0].astimezone(MARKET_ZONE).date()

    @property
    def hours(self) -> int:
        return sum((end - start) // _HOUR for start, end in self.periods)

    def as_dict(self) -> dict[str, object]:
        return {
            "periods": [
                {"starts_at": start.isoformat(), "ends_at": end.isoformat()}
                for start, end in self.periods
            ],
            "energy_mwh": self.energy_mwh,
            "total_mwh": self.total_mwh,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ZeroPriceHours:
        return cls(
            tuple(
                (stored_instant(period["starts_at"]), stored_instant(period["ends_at"]))
                for period in data["periods"]
            ),
            data["energy_mwh"],
            data["total_mwh"],
        )


def market_tomorrow(now: datetime) -> date:
    return now.astimezone(MARKET_ZONE).date() + timedelta(days=1)


def tomorrows_zero_prices(now: datetime) -> frozenset[datetime]:
    """The starts of tomorrow's hours at price zero, while its plan can still be filed."""
    day = market_tomorrow(now)
    if newest_priced_day(now) != day or now >= plan_submission_deadline(day):
        return frozenset()
    prices = day_ahead_prices(day)
    start, end = local_day_bounds(day, MARKET_ZONE.key)
    if len(prices) * _HOUR != end - start:
        return frozenset()
    return frozenset(row.starts_at for row in prices if row.price == 0)


def zero_price_hours(
    plant: Plant, now: datetime, *, by_mail: bool = False
) -> ZeroPriceHours | None:
    """What a plant paid the market price is asked about: nothing once a price stop is planned or
    proposed, nor while its forecasts are off. An email asks nothing by a provisional forecast."""
    if not delivery_is_on(plant.region, now):
        return None
    zero_priced = tomorrows_zero_prices(now)
    if len(zero_priced) < HOURS_WORTH_ASKING or plant.region.timezone != MARKET_ZONE.key:
        return None
    day = market_tomorrow(now)
    if not _paid_market_price(plant, day):
        return None
    try:
        return _forecast_in(zero_priced, plant, day, now, by_mail=by_mail)
    except DamagedStoredDataError as damage:
        log_fault("plant", plant.pk, day, "zero_price_hours", damage)
        return None


def _paid_market_price(plant: Plant, day: date) -> bool:
    regime = plant_regime(plant)
    row = in_force(regime[1], day) if regime else None
    return row is not None and paid_market_price(row, day)


def _forecast_in(
    zero_priced: frozenset[datetime], plant: Plant, day: date, now: datetime, *, by_mail: bool
) -> ZeroPriceHours | None:
    chosen = current_forward_days(plant.pk, day, day, known_by=now, slot_until=now).get(day)
    installed = in_force(plant_capacity(plant)[1], day)
    if chosen is None or chosen.issue is None or installed is None:
        return None
    if by_mail and provisional_record_days(chosen.issue, chosen.version) is not None:
        return None
    records = overlay_records(plant.pk, *local_day_bounds(day, MARKET_ZONE.key), now)
    normal, _issue, scenario = overlay_method_figure(
        plant, chosen.issue, 60, now, records, version=chosen.version
    )
    asked = _joined([start for start, _ in _producing(normal["intervals"], zero_priced, installed)])
    if _answered(plant, asked, records):
        return None
    result = scenario["result"] if scenario else normal
    total = day_total(result)
    producing = tuple(_producing(result["intervals"], zero_priced, installed))
    if total is None or len(producing) < HOURS_WORTH_ASKING:
        return None
    return ZeroPriceHours(
        _joined([start for start, _energy in producing]),
        fsum(energy for _start, energy in producing),
        total,
    )


def _answered(plant: Plant, asked: Sequence[Period], records: Sequence[IncidentEvidence]) -> bool:
    planned = [row for row in records if row.planned and row.kind == IncidentKind.PRICE]
    return any(
        any(row.overlaps(start, end) for row in planned)
        or price_stop_proposed(plant.pk, start, end)
        for start, end in asked
    )


def _producing(
    hours: Sequence[Mapping[str, Any]], zero_priced: frozenset[datetime], installed: Row
) -> Iterator[tuple[datetime, float]]:
    for hour in hours:
        start, energy = stored_instant(hour["start"]), hour["energy_mwh"]
        if start in zero_priced and energy is not None and produced(energy, installed):
            yield start, energy


def _joined(starts: Sequence[datetime]) -> tuple[Period, ...]:
    periods: list[Period] = []
    for start in starts:
        if periods and periods[-1][1] == start:
            periods[-1] = (periods[-1][0], start + _HOUR)
        else:
            periods.append((start, start + _HOUR))
    return tuple(periods)
