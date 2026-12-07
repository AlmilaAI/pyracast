import json
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import httpx

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "openmeteo"
DEMO_KEY = "test-openmeteo-key-not-real"
MALFORMED_KEY_CHARACTERS = (
    "+",
    "/",
    "=",
    " ",
    "'",
    '"',
    "%",
    "\u00e9",
    "\udcff",
)
KEY_SETTING = "PYRACAST_OPENMETEO_API_KEY"
VARIABLE_NAMES = (
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "direct_radiation",
    "temperature_2m",
    "wind_speed_10m",
    "cloud_cover",
    "cloud_cover_low",
    "cloud_cover_mid",
    "cloud_cover_high",
)
FORECAST_START = datetime(2026, 11, 30, 12, tzinfo=UTC)
FORECAST_END = datetime(2026, 12, 2, 12, tzinfo=UTC)
HISTORY_START = datetime(2026, 11, 29, tzinfo=UTC)
HISTORY_END = datetime(2026, 11, 30, tzinfo=UTC)
FETCHED_AT = datetime(2026, 11, 30, 12, 30, tzinfo=UTC)


def body(name: str) -> bytes:
    return (FIXTURES / f"{name}.json").read_bytes()


def payload(name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads(body(name)))


def sample() -> dict[str, Any]:
    answer = payload("newest-icon_global")
    hourly = answer["hourly"]
    for name, values in hourly.items():
        hourly[name] = values[:3]
    hourly.update(
        time=["2026-11-30T01:00", "2026-11-30T02:00", "2026-11-30T03:00"],
        shortwave_radiation=[0, 23, 46],
        temperature_2m=[-8, -6, -4],
        wind_speed_10m=[1.5, 3, 4.5],
        cloud_cover=[100, 75, 50],
    )
    return answer


def empty_run(
    data: dict[str, Any], *, columns: Literal["null", "absent"] = "null"
) -> dict[str, Any]:
    answer = deepcopy(data)
    hourly, units = answer["hourly"], answer["hourly_units"]
    for name in units.keys() - {"time"}:
        units[name] = "undefined"
        if columns == "absent":
            hourly.pop(name)
        else:
            hourly[name] = [None] * len(hourly["time"])
    return answer


def clock() -> datetime:
    return FETCHED_AT


def recorded(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.startswith("/data/"):
        return httpx.Response(200, content=body(f"meta-{path.split('/')[2]}"))
    model = request.url.params["models"]
    host = request.url.host or ""
    prefix = "lead" if "previous-runs" in host else "run" if "single-runs" in host else "newest"
    return httpx.Response(200, content=body(f"{prefix}-{model}"))


def recorder(
    requests: list[httpx.Request],
    respond: Callable[[httpx.Request], httpx.Response] = recorded,
) -> httpx.MockTransport:
    def send(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return respond(request)

    return httpx.MockTransport(send)
