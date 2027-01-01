"""What a supported plant is paid for the energy of an hour."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from pyracast.epias import TIMEZONE
from pyracast.market_rules.dollar_rates import rates_between
from pyracast.plants.capacity import in_force
from pyracast.plants.models import Plant, SupportPriceUnit
from pyracast.plants.regime import (
    FIXED_PRICE_SCHEMES,
    RegimeRow,
    paid_market_price,
    plant_regime,
)

# 100 cents to the dollar, 1,000 kWh to the MWh.
DOLLARS_PER_MWH = 10


class NoSupportPrice(StrEnum):
    # The plant earns the market price that day, or has no licence.
    NOT_SUPPORTED = "not_supported"
    # A licensed plant whose pay is not known, which is not the market price.
    PAY_NOT_KNOWN = "pay_not_known"
    NOT_ENTERED = "not_entered"
    RATE_NOT_THERE = "rate_not_there"


@dataclass(frozen=True, slots=True)
class SupportPrices:
    """Ask it instead of keeping its answers: a price, a scheme or a rate may change later."""

    rows: tuple[RegimeRow, ...]
    rates: Mapping[date, Decimal]

    def at(self, hour: datetime) -> Decimal | NoSupportPrice:
        """TL per MWh, unrounded, domestic parts included."""
        return self.on(hour.astimezone(TIMEZONE).date())

    def on(self, day: date) -> Decimal | NoSupportPrice:
        row = in_force(self.rows, day)
        market = paid_market_price(self.rows, day)
        if row is None or market is None:
            return NoSupportPrice.PAY_NOT_KNOWN
        if market or row.scheme not in FIXED_PRICE_SCHEMES:
            return NoSupportPrice.NOT_SUPPORTED
        if row.support_price is None:
            return NoSupportPrice.NOT_ENTERED
        if row.support_price_unit == SupportPriceUnit.TL_MWH:
            return row.support_price
        rate = self.rates.get(day)
        if rate is None:
            return NoSupportPrice.RATE_NOT_THERE
        return DOLLARS_PER_MWH * row.support_price * rate


def support_prices(plant: Plant, first: date, last: date) -> SupportPrices:
    regime = plant_regime(plant)
    return SupportPrices(regime[1] if regime else (), rates_between(first, last))
