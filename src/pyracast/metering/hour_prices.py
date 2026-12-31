"""What the market paid in the hours of a plant that earns the market price."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.db.models import Exists, OuterRef

from pyracast.epias import TIMEZONE, kgup_day_bounds
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.plants.models import Plant
from pyracast.plants.performance import HourPrices
from pyracast.plants.regime import paid_market_price, plant_regime
from pyracast.solar import daylight_window

HOUR = timedelta(hours=1)


def market_prices(
    plant: Plant, first: date, last: date, *, at_most: Decimal | None = None
) -> HourPrices:
    """The final day-ahead prices of the days on which the plant is paid the market price.

    Only whole days of final prices are stored, so a day without them has no hour here.
    """
    regime = plant_regime(plant)
    days = (first + timedelta(days=offset) for offset in range((last - first).days + 1))
    paid = {day for day in days if regime is not None and paid_market_price(regime[1], day)}
    if not paid:
        return {}
    corrected = MarketPrice.objects.filter(
        series=OuterRef("series"),
        starts_at=OuterRef("starts_at"),
        publication__gt=OuterRef("publication"),
    )
    rows = MarketPrice.objects.filter(
        ~Exists(corrected),
        series=PriceSeries.DAY_AHEAD,
        starts_at__gte=kgup_day_bounds(min(paid))[0],
        starts_at__lt=kgup_day_bounds(max(paid))[1],
    )
    if at_most is not None:
        rows = rows.filter(price__lte=at_most)
    return {
        start.astimezone(UTC): price
        for start, price in rows.values_list("starts_at", "price")
        if start.astimezone(TIMEZONE).date() in paid
    }


def zero_prices(plant: Plant, first: date, last: date) -> HourPrices:
    """The hours in which the plant earned nothing: their price was zero or less."""
    return market_prices(plant, first, last, at_most=Decimal(0))


def zero_price_hours(plant: Plant, day: date) -> list[datetime]:
    """The hours of the day in daylight whose price was zero or less."""
    starts = sorted(zero_prices(plant, day, day))
    if not starts:
        return []
    site = plant.current_configuration or plant.region
    windows = daylight_window(day, site.timezone, site.latitude, site.longitude).windows
    return [
        start
        for start in starts
        if any(start < end and start + HOUR > dawn for dawn, end in windows)
    ]
