from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from functools import cache

from pyracast.epias import TIMEZONE
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.price_calls import price_calls_of
from pyracast.market_rules.grid_fees import fee_at, grid_fees
from pyracast.plants.capacity import in_force, plant_capacity
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import Plant
from pyracast.plants.regime import RegimeRow, paid_market_price, plant_regime
from pyracast.plants.standing import produced

from .price_stop_inputs import DAY, HOUR, Register

COUNTED = 365 * DAY
# Its last so many days with called hours, each run through, put the pay of a plant in doubt.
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


@dataclass(frozen=True, slots=True)
class _Hour:
    day: date
    price: Decimal
    mwh: Decimal
    ran: bool


def runs_at_low_prices(plant: Plant, now: datetime) -> RunsAtLowPrices:
    regime = plant_regime(plant)
    pay = regime[1] if regime else ()
    register = Register(now)
    tomorrow = now.astimezone(TIMEZONE).date() + DAY

    @cache
    def fee_on(day: date) -> Decimal:
        """With all that is known today: a late or corrected fee was owed all the same."""
        return fee_at(grid_fees(register.entries, day), _grid_level(pay, day)) or Decimal(0)

    hours = [hour for hour in _called_hours(plant, now) if paid_market_price(pay, hour.day) is True]
    lost = [hour for hour in hours if hour.ran and hour.price < fee_on(hour.day)]
    tl = sum((hour.mwh * (fee_on(hour.day) - hour.price) for hour in lost), Decimal(0))
    whole_tl = int(tl.quantize(Decimal(1), ROUND_HALF_UP))
    ran = defaultdict[date, list[bool]](list)
    for hour in hours:
        ran[hour.day].append(hour.ran)
    last = sorted(ran)[-DOUBTFUL_DAYS:]
    return RunsAtLowPrices(
        fee_at(register.fees(tomorrow), _grid_level(pay, tomorrow)),
        Loss(len(lost), float(sum(hour.mwh for hour in lost)), whole_tl) if whole_tl else None,
        len(last) == DOUBTFUL_DAYS and all(all(ran[day]) for day in last),
    )


def _grid_level(pay: Sequence[RegimeRow], day: date) -> str | None:
    row = in_force(pay, day)
    return row.grid_level if row else None


def _called_hours(plant: Plant, now: datetime) -> Iterator[_Hour]:
    """The measured hours of the last year in which the system expected the plant to stand."""
    stops = PlantIncident.objects.filter(
        plant=plant,
        automatic=True,
        planned=True,
        cancelled_at__isnull=True,
        starts_at__gte=now - COUNTED,
        starts_at__lt=now,
    )
    prices = dict(price for call in price_calls_of(stops).values() for price in call.prices)
    if not prices:
        return
    capacity = plant_capacity(plant)[1]
    # Whatever the outages say: what the meter counted was fed in.
    measured, _ = select_plant_meter(
        plant, min(prices), max(prices) + HOUR, now, incident_revision_ids=[]
    )
    for row in measured:
        if (price := prices.get(row.starts_at)) is not None:
            day = row.starts_at.astimezone(TIMEZONE).date()
            mwh = Decimal(str(row.energy_mwh))
            yield _Hour(day, price, mwh, produced(row.energy_mwh, in_force(capacity, day)))
