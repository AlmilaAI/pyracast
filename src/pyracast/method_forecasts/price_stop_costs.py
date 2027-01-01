from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import producing_line, select_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.price_calls import price_calls_of
from pyracast.market_rules.grid_fees import fee_at, grid_fees
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import MeasurementBasis, Plant

from .price_stop_inputs import (
    DAY,
    Payment,
    StaleSiteError,
    inputs,
    is_market_paid,
    midnight,
    prices,
)
from .price_stop_limits import term_on
from .price_stop_runtime import plants_to_decide

COUNTED = 365 * DAY
# So many days on end with called hours, each run through, put the pay of a plant in doubt.
DOUBTFUL_DAYS = 10


@dataclass(frozen=True, slots=True)
class Loss:
    """Of the hours in which the price did not cover the grid fee."""

    hours: int
    mwh: float
    tl: int


@dataclass(frozen=True, slots=True)
class RunsAtLowPrices:
    """What a plant paid by the market did in the hours in which it was expected to stand."""

    # Tomorrow's, in TL/MWh, below which it is expected to stand.
    grid_fee: Decimal | None
    loss: Loss | None
    always_ran: bool


def runs_at_low_prices(plant: Plant, now: datetime) -> RunsAtLowPrices | None:
    """None for a plant that the rule would not call tomorrow, whatever its prices are."""
    try:
        data = inputs(plant, now)
    except StaleSiteError:
        return None

    def paid(day: date) -> Payment | None:
        term = term_on(data, day)
        return term if term and is_market_paid(term) else None

    tomorrow = now.astimezone(TIMEZONE).date() + DAY
    if (
        not (ahead := paid(tomorrow))
        or not data.ac(tomorrow)
        or not plants_to_decide(tomorrow).filter(pk=plant.pk).exists()
    ):
        return None
    called = {day: hours for day, hours in _called_hours(plant, now).items() if paid(day)}
    # With all that is known today: a late or corrected fee was owed all the same.
    fees = {
        day: fee_at(grid_fees(data.register.entries, day), term.grid_level)
        for day in called
        if (term := paid(day))
    }
    fed_in = _read(plant, called, now, MeasurementBasis.NET_EXPORT)
    # What the inverters made may have been used on the site: it tells that the plant ran, but no
    # fee is owed for it.
    made = _read(plant, called, now, MeasurementBasis.AC_GENERATION) | fed_in
    recorded = select_incidents(plant.pk, now - COUNTED, now, now)
    line = producing_line(data.rows, recorded, TIMEZONE.key)
    ran = {start: line.produced(mwh, start) for start, mwh in made.items()}
    lost = {start: Decimal(str(mwh)) for start, mwh in fed_in.items() if ran[start]}
    return RunsAtLowPrices(
        fee_at(data.register.fees(tomorrow), ahead.grid_level),
        _loss(lost, fees, now),
        _always_ran(called, ran),
    )


def _day(start: datetime) -> date:
    return start.astimezone(TIMEZONE).date()


def _called_hours(plant: Plant, now: datetime) -> dict[date, set[datetime]]:
    """The hours of the last year in which the system expected the plant to stand."""
    stops = PlantIncident.objects.filter(
        plant=plant,
        automatic=True,
        planned=True,
        cancelled_at__isnull=True,
        starts_at__gte=now - COUNTED,
        starts_at__lt=now,
    )
    called = defaultdict[date, set[datetime]](set)
    for call in price_calls_of(stops).values():
        for start, _ in call.prices:
            called[_day(start)].add(start)
    return called


def _read(
    plant: Plant, called: Mapping[date, set[datetime]], now: datetime, basis: MeasurementBasis
) -> dict[datetime, float]:
    """The MWh of the called hours by one kind of reading, whatever the outages say."""
    if not called:
        return {}
    measured, _ = select_plant_meter(
        plant,
        midnight(min(called)),
        midnight(max(called) + DAY),
        now,
        measurement_basis=basis,
        incident_revision_ids=[],
    )
    return {
        row.starts_at: row.energy_mwh
        for row in measured
        if row.starts_at in called.get(_day(row.starts_at), ())
    }


def _loss(
    ran: Mapping[datetime, Decimal], fees: Mapping[date, Decimal | None], now: datetime
) -> Loss | None:
    """By the prices that stand now: a corrected one was paid, whatever the stop was told by."""
    if not ran:
        return None
    days = {_day(start) for start in ran}
    lost = [
        (ran[price.start], fee - price.value)
        for day, known in prices(min(days), days, now).items()
        if (fee := fees.get(day))
        for price in known.hours
        if price.start in ran and price.value < fee
    ]
    tl = sum((mwh * short for mwh, short in lost), Decimal(0)).quantize(Decimal(1), ROUND_HALF_UP)
    return Loss(len(lost), float(sum(mwh for mwh, _ in lost)), int(tl)) if tl else None


def _always_ran(called: Mapping[date, set[datetime]], ran: Mapping[datetime, bool]) -> bool:
    """A day says nothing where a reading is missing and no other one tells that it stood."""
    days = [[ran.get(start) for start in called[day]] for day in sorted(called)]
    told = [day for day in days if False in day or None not in day][-DOUBTFUL_DAYS:]
    return len(told) == DOUBTFUL_DAYS and all(all(day) for day in told)
