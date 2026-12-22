from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta

import pytest

from pyracast.epias import TIMEZONE
from pyracast.orchestration import dispatcher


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


def leave_out_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a dispatch test about other market work: no price waits for the shared account."""
    monkeypatch.setattr(dispatcher, "watch_market_prices", lambda _now: None)
