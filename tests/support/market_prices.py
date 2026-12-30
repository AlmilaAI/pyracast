from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from pyracast.epias import TIMEZONE
from pyracast.metering.models import MarketPrice, PriceSeries, SystemDirection
from pyracast.orchestration import dispatcher
from tests.support.prepared_rows import prepared

DIRECTIONS: Mapping[str, tuple[str, int]] = {
    "short": ("Enerji Aç\u0131ğ\u0131", 1),
    "balanced": ("Dengede", 2),
    "surplus": ("Enerji Fazlas\u0131", 3),
}


def price_row(day: date, hour: int, price: object) -> dict[str, object]:
    return {
        "date": datetime.combine(day, time(hour), TIMEZONE).isoformat(),
        "hour": f"{hour:02}:00",
        "price": price,
        "priceUsd": 1.0,
        "priceEur": 1.0,
    }


def price_rows(
    body: Mapping[str, str],
    *,
    published_through: date = date.max,
    price: Callable[[date, int], object] = lambda _day, hour: 2500.5 + hour,
) -> list[dict[str, object]]:
    first, last = (datetime.fromisoformat(body[key]).date() for key in ("startDate", "endDate"))
    days = (first + timedelta(days=offset) for offset in range((last - first).days + 1))
    return [
        price_row(day, hour, price(day, hour))
        for day in days
        if day <= published_through
        for hour in range(24)
    ]


def marginal_price_row(day: date, hour: int, price: object) -> dict[str, object]:
    stamp = datetime.combine(day, time(hour), TIMEZONE).isoformat()
    return {
        "date": stamp,
        "hour": stamp,
        "systemMarginalPrice": price,
    }


def marginal_price_rows(
    body: Mapping[str, str],
    *,
    published_through: date = date.max,
    price: Callable[[date, int], object] = lambda _day, hour: 2800.25 + hour,
) -> list[dict[str, object]]:
    first, last = (datetime.fromisoformat(body[key]).date() for key in ("startDate", "endDate"))
    days = (first + timedelta(days=offset) for offset in range((last - first).days + 1))
    return [
        marginal_price_row(day, hour, price(day, hour))
        for day in days
        if day <= published_through
        for hour in range(24)
    ]


def direction_row(
    day: date, hour: int, direction: object, direction_id: object
) -> dict[str, object]:
    return {
        "date": datetime.combine(day, time(hour), TIMEZONE).isoformat(),
        "hour": f"{hour:02}:00",
        "systemDirection": direction,
        "smpDirectionId": direction_id,
    }


def direction_rows(
    body: Mapping[str, str],
    *,
    published_through: date = date.max,
    direction: Callable[[date, int], tuple[object, object]] = lambda _day, hour: DIRECTIONS[
        ("short", "balanced", "surplus")[hour % 3]
    ],
) -> list[dict[str, object]]:
    first, last = (datetime.fromisoformat(body[key]).date() for key in ("startDate", "endDate"))
    days = (first + timedelta(days=offset) for offset in range((last - first).days + 1))
    return [
        direction_row(day, hour, *direction(day, hour))
        for day in days
        if day <= published_through
        for hour in range(24)
    ]


def leave_out_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a dispatch test about other market work: no price waits for the shared account."""
    monkeypatch.setattr(dispatcher, "watch_market_prices", lambda _now: None)


def seed_balancing_history(last: date) -> None:
    """Complete paired backdrop for turns competing with an already caught-up feed."""

    def build() -> None:
        first = datetime(2025, 1, 1, tzinfo=TIMEZONE)
        seen = datetime.combine(last + timedelta(days=1), time(9), TIMEZONE)
        hours = [first + timedelta(hours=i) for i in range(((last - first.date()).days + 1) * 24)]
        MarketPrice.objects.bulk_create(
            MarketPrice(
                series=PriceSeries.SYSTEM_MARGINAL,
                starts_at=hour,
                publication=1,
                price=Decimal(0),
                first_seen_at=seen,
            )
            for hour in hours
        )
        SystemDirection.objects.bulk_create(
            SystemDirection(starts_at=hour, publication=1, direction="balanced", first_seen_at=seen)
            for hour in hours
        )

    prepared(f"balancing-through-{last}", build)
