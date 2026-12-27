from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from django.contrib.auth.models import User
from django.db import transaction

from pyracast.hosted_weather.coordination import (
    arm_attempt,
    expire_weather_claim,
    lock_item,
    reserve_attempt,
)
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import (
    AttemptPurpose,
    HostedRun,
    Usage,
    WeatherGridChange,
    WeatherGridDisposition,
    WeatherIncident,
    WeatherPeriod,
    WeatherPurchaseAttempt,
    WeatherService,
)
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.hosted_weather.store import store_series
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
    item: HistoryItem,
    at: datetime,
    *,
    point: Point = POINT,
    arm: bool = True,
    version: int = 1,
    bucket: str = "",
    road: str = "paid",
) -> WeatherPurchaseAttempt:
    month = at.date().replace(day=1)
    from decimal import Decimal

    from pyracast.hosted_weather.accounting import reserve_receipt
    from pyracast.hosted_weather.capacity import Admission, active_period, item_spec, lock_service

    service = lock_service(road)
    terms = service.active_terms
    assert terms
    record = lock_item(point, "paid", item)
    attempt = reserve_attempt(
        record, version, at, purpose=AttemptPurpose.INITIAL, opportunity=at, month=month
    )
    receipt = reserve_receipt(
        service,
        Admission(terms, active_period(service, at), Decimal(1)),
        item_spec(item.kind),
        Usage("history_" + bucket) if bucket else Usage.ENTRY,
        at,
        attempt=attempt,
        bucket=bucket,
    )
    if arm:
        assert arm_attempt(attempt, at, receipt=receipt, allowed=True)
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


def grid_run(
    start: datetime,
    *,
    fetched_at: datetime,
    member: str = "icon_global",
    cell_latitude: float = 39,
    elevation_m: float = 1000,
    point: tuple[float | Decimal, float | Decimal] = (39, 35),
    version: int = 1,
) -> HostedRun:
    item = HistoryItem(Model(member), "single_run", start, HourWindow(start, start + 3 * DAY))
    location = Point(float(point[0]), float(point[1]))
    reply = series(item, fetched_at, point=location)
    cell = replace(reply.cell, latitude=cell_latitude, elevation_m=elevation_m)
    assert (
        store_series(
            item, replace(reply, cell=cell), location, version=version, clock=lambda: fetched_at
        )
        == "stored"
    )
    return HostedRun.objects.get(
        first_hour=start,
        model=member,
        version=version,
        latitude=str(point[0]),
        longitude=str(point[1]),
        mode="paid",
        kind="single_run",
    )


def grid_change() -> WeatherGridChange:
    first = START + timedelta(hours=6)
    grid_run(first, fetched_at=AT)
    after = grid_run(first + DAY, fetched_at=LATER, cell_latitude=39.1, elevation_m=1050)
    return WeatherGridChange.objects.get(after_id=after.pk)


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
    WeatherService.objects.filter(mode="paid").update(rate_limited_until=LATER)
    service = WeatherService.objects.get(mode="free")
    WeatherPeriod.objects.create(service=service, starts_at=AT, ends_at=AT + DAY)
    WeatherIncident.objects.create(
        service=service,
        generation=1,
        kind="pricing_underestimated",
        scope="endpoint",
        scope_key="endpoint:single_runs:single_runs",
        endpoint="single_runs",
        exchange_kind="single_runs",
        opened_at=AT,
        last_observed_at=AT,
        observed_weight=2,
    )
    service.incident_sequence = 1
    service.save()

    actor = User.objects.create(username="grid-operator", is_staff=True, is_superuser=True)
    for offset, latitude in enumerate((point.latitude, point.latitude + 0.1, point.latitude)):
        stored = grid_run(
            START + timedelta(hours=6) + offset * DAY,
            fetched_at=AT,
            point=(point.latitude, point.longitude),
            cell_latitude=latitude,
        )
        if offset == 1:
            WeatherGridDisposition.objects.create(
                change=WeatherGridChange.objects.get(after_id=stored.pk),
                actor=actor,
                reason="history_checked",
                reviewed_at=LATER,
            )
