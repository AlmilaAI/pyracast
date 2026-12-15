from datetime import UTC, datetime, timedelta

import httpx
from django.db import transaction

from pyracast.hosted_weather.coordination import (
    arm_attempt,
    expire_weather_claim,
    lock_allowance,
    lock_item,
    reserve_attempt,
)
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import (
    AttemptPurpose,
    WeatherAcquisitionAttempt,
    WeatherLiveFeedback,
)
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries, Point
from tests.support.weather_loads import weather_answer

POINT = Point(39, 35)
START = datetime(2026, 4, 2, tzinfo=UTC)
NAMED = HistoryItem(Model.ICON_GLOBAL, "single_run", START, HourWindow(START, START + 3 * DAY))
FIXED = HistoryItem(Model.ICON_GLOBAL, "fixed_24h", None, HourWindow(START - DAY, START))
AT = START + 5 * DAY
LATER = AT + timedelta(minutes=2)


@transaction.atomic
def purchase(
    item: HistoryItem, at: datetime, *, point: Point = POINT, arm: bool = True, version: int = 1
) -> WeatherAcquisitionAttempt:
    month = at.date().replace(day=1)
    allowance = lock_allowance(month)
    allowance.calls += 1
    allowance.save()
    record = lock_item(point, "paid", item)
    attempt = reserve_attempt(
        record, version, at, purpose=AttemptPurpose.INITIAL, opportunity=at, month=month
    )
    if arm:
        assert arm_attempt(attempt, at, allowed=True)
    return attempt


def series(
    item: HistoryItem, at: datetime, variant: str = "", *, point: Point = POINT
) -> ModelSeries:
    def answer(request: httpx.Request) -> httpx.Response:
        data = weather_answer(request).json()
        if variant in ("latitude", "elevation"):
            data[variant] += 0.1
        elif variant:
            column = next(k for k in data["hourly"] if k.startswith("direct_normal_irradiance"))
            if variant == "unusable":
                data["hourly"][column] = [None] * len(data["hourly"][column])
            else:
                data["hourly"][column][10] = None if variant == "gap" else 16
        return httpx.Response(200, json=data)

    return fetch_history_item(
        item,
        access_for("synthetic", production=False),
        point,
        now=lambda: at,
        transport=httpx.MockTransport(answer),
    )


def platform_observations(point: Point) -> None:
    first = purchase(NAMED, AT, point=point)
    assert expire_weather_claim(first.pk, clock=lambda: LATER)
    second = purchase(NAMED, LATER, point=point)
    settle_acquisition_attempt(second.token, series(NAMED, LATER, point=point), clock=lambda: LATER)
    settle_acquisition_attempt(
        first.token, series(NAMED, AT, "different", point=point), clock=lambda: LATER
    )
    for item in (FIXED, HistoryItem(Model.GFS_GLOBAL, "single_run", START, NAMED.window)):
        claim = purchase(item, LATER, point=point)
        settle_acquisition_attempt(
            claim.token, OpenMeteoError("provider_run_empty", retryable=False), clock=lambda: LATER
        )
    lost = purchase(
        HistoryItem(Model.ECMWF_IFS025, "single_run", START, NAMED.window),
        AT,
        point=point,
        arm=False,
    )
    assert expire_weather_claim(lost.pk, clock=lambda: LATER)
    WeatherLiveFeedback.objects.create(slot_at=AT, mode="paid", blocked_until=LATER)
