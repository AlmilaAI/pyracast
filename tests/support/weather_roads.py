from collections.abc import Callable
from datetime import datetime

import httpx

from pyracast.openmeteo import fetch
from pyracast.openmeteo.client import FORECAST_PATH, OpenMeteoError
from pyracast.openmeteo.series import HourWindow, Model, Point
from tests.support.morning import HOUR, Morning
from tests.support.weather_accounts import key_refusal

STORE = "openmeteo.s3.amazonaws.com"
KEYLESS = "single-runs-api.open-meteo.com"

type Answer = Callable[[httpx.Request], httpx.Response]


def refused(_: httpx.Request) -> httpx.Response:
    return key_refusal(401)


def weather_roads(morning: Morning, store: Answer, *, paid: Answer = refused, free: Answer) -> None:
    """Every road writes into morning.received; the store refuses with 404 what it lacks."""

    def by_host(request: httpx.Request) -> httpx.Response:
        return (paid if request.url.host.startswith("customer-") else free)(request)

    morning.transport(by_host)
    received = morning.received

    def read(model: Model, point: Point, run: datetime, hours: int, seconds: float) -> object:
        _, params = fetch.weather_parameters(
            model, point, HourWindow(run, run + (hours - 1) * HOUR), suffix="", run=run
        )
        request = httpx.Request("GET", f"https://{STORE}{FORECAST_PATH}", params=params)
        received.append(request)
        answer = store(request)
        if answer.status_code == 200:
            return answer.json()
        code = "run_not_ready" if answer.status_code == 404 else "request_failed"
        raise OpenMeteoError(f"provider_{code}", retryable=True)

    morning.monkeypatch.setattr(fetch, "read_run_apart", read)


def asked(morning: Morning) -> list[tuple[str, str]]:
    names = {STORE: "store", KEYLESS: "free"}
    return [
        (names.get(request.url.host, "paid"), str(request.url.params["models"]))
        for request in morning.received
    ]
