from datetime import datetime, timedelta

import httpx
import pytest
from django.db import connection

from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.selection import evaluate_held_weather
from pyracast.hosted_weather.store import store_series
from pyracast.openmeteo.access import Mode, access_for
from pyracast.openmeteo.series import HourWindow, Model, Point
from tests.support.hosted_weather import FIXED_DAY, POINT, RUN, recorded_history
from tests.support.openmeteo import DEMO_KEY

pytestmark = pytest.mark.django_db(transaction=True)


def pending_items(
    plan: tuple[HistoryItem, ...], point: Point, mode: Mode, before: datetime
) -> list[tuple[HistoryItem, int]]:
    required = {
        item: tuple(
            item.window.start.date() + i * timedelta(days=1)
            for i in range((item.window.end - item.window.start) // timedelta(days=1))
        )
        for item in plan
    }
    held = evaluate_held_weather(point, mode, required, cutoff=before, zone="UTC")
    return [(item, state.next_version) for item, state in held.items() if state.buyable(before)]


def test_paid_history_preserves_values_and_omits_credentials_from_its_archive() -> None:
    key = HistoryItem(
        Model.GFS_GLOBAL, "fixed_24h", None, HourWindow(FIXED_DAY, FIXED_DAY + timedelta(days=1))
    )
    sent = []

    def reply(request: httpx.Request) -> httpx.Response:
        assert not connection.in_atomic_block
        sent.append(request)
        payload = recorded_history(request).json()
        hourly = payload["hourly"]
        hourly["cloud_cover_previous_day1"][0] = -1
        hourly["shortwave_radiation_previous_day1"][0] = -0.5
        hourly["diffuse_radiation_previous_day1"][0] = -111
        return httpx.Response(200, json=payload)

    series = fetch_history_item(
        key,
        access_for(DEMO_KEY, production=True),
        POINT,
        now=lambda: RUN,
        transport=httpx.MockTransport(reply),
    )
    assert store_series(key, series, POINT) == "stored"
    (request,) = sent
    assert request.url.host == "customer-previous-runs-api.open-meteo.com"
    assert request.url.params["apikey"] == DEMO_KEY
    row = HostedRun.objects.get()
    assert (row.ghi[0], row.dhi[0], row.mode, row.version) == (-0.5, -111.0, "paid", 1)
    assert DEMO_KEY not in str(row.request)
    assert "apikey" not in row.request


@pytest.mark.parametrize(
    ("age", "in_plan", "missing", "next_version"),
    [(6, True, True, 2), (24, True, True, None), (6, True, False, None), (6, False, True, 1)],
)
def test_history_selects_only_unsettled_daylight_gaps_at_the_requested_point_and_mode(
    age: int, in_plan: bool, missing: bool, next_version: int | None
) -> None:
    run = RUN if in_plan else RUN - timedelta(days=3)
    source = HistoryItem(
        Model.ICON_GLOBAL, "single_run", run, HourWindow(run, run + timedelta(days=3))
    )
    target = HistoryItem(
        Model.ICON_GLOBAL, "single_run", RUN, HourWindow(RUN, RUN + timedelta(days=3))
    )
    fetched_at = run + timedelta(hours=age)

    def reply(request: httpx.Request) -> httpx.Response:
        payload = recorded_history(request).json()
        if missing:
            payload["hourly"]["direct_normal_irradiance"][12] = None
        return httpx.Response(200, json=payload)

    series = fetch_history_item(
        source,
        access_for(DEMO_KEY, production=True),
        POINT,
        now=lambda: fetched_at,
        transport=httpx.MockTransport(reply),
    )
    assert store_series(source, series, POINT, clock=lambda: fetched_at) == "stored"
    after = RUN + timedelta(days=4)
    assert pending_items((target,), POINT, Mode.PAID, after) == (
        [] if next_version is None else [(target, next_version)]
    )
    assert pending_items((target,), POINT, Mode.FREE, after) == [(target, 1)]
    other = Point(POINT.latitude, POINT.longitude + 1)
    assert pending_items((target,), other, Mode.PAID, after) == [(target, 1)]
    assert pending_items((), POINT, Mode.PAID, after) == []
