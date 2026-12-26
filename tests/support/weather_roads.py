from collections.abc import Callable, Sequence
from datetime import datetime

import httpx
import numpy as np

from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.method_forecasts import morning_store
from pyracast.openmeteo import fetch
from pyracast.openmeteo.client import FORECAST_PATH, OpenMeteoError
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import Source
from pyracast.weather_centres.values import digest, packed
from tests.support.hosted_weather import POINT
from tests.support.morning import DAY, HOUR, Morning, weather
from tests.support.weather_accounts import key_refusal

STORE = "openmeteo.s3.amazonaws.com"
KEYLESS = "single-runs-api.open-meteo.com"
CENTRE = "opendata.dwd.de"
_KEPT = (
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "temperature_2m",
    "wind_speed_10m",
)

type Answer = Callable[[httpx.Request], httpx.Response]
type BatchReader = Callable[[Model, Sequence[Point], datetime, int, float], list[dict[str, object]]]


def refused(_: httpx.Request) -> httpx.Response:
    return key_refusal(401)


def weather_roads(
    morning: Morning, store: Answer, *, paid: Answer = refused, free: Answer
) -> BatchReader:
    """Every road writes into morning.received; the store refuses with 404 what it lacks."""

    def by_host(request: httpx.Request) -> httpx.Response:
        return (paid if request.url.host.startswith("customer-") else free)(request)

    morning.transport(by_host)
    received = morning.received

    def read(
        model: Model, point: Point, run: datetime, hours: int, seconds: float
    ) -> dict[str, object]:
        _, params = fetch.weather_parameters(
            model, point, HourWindow(run, run + (hours - 1) * HOUR), suffix="", run=run
        )
        request = httpx.Request("GET", f"https://{STORE}{FORECAST_PATH}", params=params)
        received.append(request)
        answer = store(request)
        if answer.status_code == 200:
            payload: dict[str, object] = answer.json()
            return payload
        code = "run_not_ready" if answer.status_code == 404 else "request_failed"
        raise OpenMeteoError(f"provider_{code}", retryable=True)

    morning.monkeypatch.setattr(fetch, "read_run_apart", read)

    def read_batch(
        model: Model, points: Sequence[Point], run: datetime, hours: int, seconds: float
    ) -> list[dict[str, object]]:
        def answer(point: Point) -> dict[str, object]:
            try:
                return read(model, point, run, hours, seconds)
            except OpenMeteoError as error:
                return {"failure": error.code}

        return [answer(point) for point in points]

    morning.monkeypatch.setattr(morning_store, "read_runs_apart", read_batch)
    return read_batch


def asked(morning: Morning) -> list[tuple[str, str]]:
    names = {STORE: "store", KEYLESS: "free"}
    return [
        (names.get(request.url.host, "paid"), str(request.url.params["models"]))
        for request in morning.received
    ]


def centre_keeps(run: datetime, point: Point = POINT, *, damaged: bool = False) -> None:
    """The run is read from the weather service's own files: the figures of `weather`, by day."""
    window = HourWindow(run, run + 3 * DAY)
    _, params = fetch.weather_parameters(Model.ICON_GLOBAL, point, window, suffix="", run=run)
    answer = weather(httpx.Request("GET", f"https://{KEYLESS}{FORECAST_PATH}", params=params))
    finished = answer.json()
    fields = [(name, 10 if name == "wind_speed_10m" else 1, 100) for name in _KEPT]
    starts = tuple(run + at * HOUR for at in range(72))
    lit = daylight_starts(Site(point.latitude, point.longitude, 1000), starts)
    stamps = [at + 1 for at, start in enumerate(starts) if start in lit]
    values = np.array(
        [
            [[finished["hourly"][name][at] * times + plus for at in stamps]]
            for name, times, plus in fields
        ]
    ).reshape(1, len(fields), len(stamps))
    held = packed(values, 10)
    CentreRun.objects.create(
        source=Source.ICON,
        starts_at=run,
        day=(run + DAY).date(),
        road="dwd",
        published_at=run + 3 * HOUR,
        first_seen_at=run + 3 * HOUR,
        read_at=run + 3 * HOUR,
        seconds=60,
        downloaded_bytes=1_000_000,
        layout={
            "points": [[point.latitude, point.longitude]],
            "cells": [[finished[name] for name in ("latitude", "longitude", "elevation")]],
            "fields": fields,
            "stamps": stamps,
            "shape": list(values.shape),
            "per_unit": 10,
        },
        content=b"damaged" if damaged else held,
        sha256=digest(held),
    )
