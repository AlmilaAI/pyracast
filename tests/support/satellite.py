from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from django.utils import timezone

from pyracast.hosted_weather.models import Usage
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.weather_requests import fetch_outage_satellite
from pyracast.openmeteo import satellite
from pyracast.openmeteo.client import open_client
from pyracast.openmeteo.satellite import SatelliteRequest, SatelliteSeries

HOUR = timedelta(hours=1)
GHI = "shortwave_radiation"
ARCHIVE_FIRST_DAY = "1983-01-01"

# Receives the requested hourly variable and the provider stamp T of the hour [T - 1 h, T).
type Answer = Callable[[str, datetime], float | None]


def steady(ghi_wm2: float, gti_wm2: float) -> Answer:
    return lambda variable, _stamp: ghi_wm2 if variable == GHI else gti_wm2


def satellite_provider(
    answer: Answer,
    requests: list[httpx.Request] | None = None,
    now: Callable[[], datetime] | None = None,
) -> httpx.MockTransport:
    """The provider's archive answering every hourly variable a request names, by model when it
    names several. Like the real one it refuses a request with a label after the present UTC day
    of `now`, the clock of the request; by default Django's."""

    def send(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        params = request.url.params
        first, last = (
            datetime.fromisoformat(params[name]).replace(tzinfo=UTC)
            for name in ("start_hour", "end_hour")
        )
        today = (now or timezone.now)().astimezone(UTC).date()
        for name, label in (("start_hour", first), ("end_hour", last)):
            if label.date() > today:
                allowed = f"from {ARCHIVE_FIRST_DAY} to {today}"
                reason = f"Parameter '{name}' is out of allowed range {allowed}"
                return httpx.Response(400, json={"error": True, "reason": reason})
        stamps = [first + index * HOUR for index in range((last - first) // HOUR + 1)]
        models = params["models"].split(",")
        variables = [
            variable if len(models) == 1 else f"{variable}_{model}"
            for variable in params["hourly"].split(",")
            for model in models
        ]
        return httpx.Response(
            200,
            json={
                "latitude": float(params["latitude"]),
                "longitude": float(params["longitude"]),
                "utc_offset_seconds": 0,
                "hourly_units": dict.fromkeys(variables, "W/m²"),
                "hourly": {
                    "time": [stamp.strftime("%Y-%m-%dT%H:%M") for stamp in stamps],
                    **{
                        variable: [answer(variable, stamp) for stamp in stamps]
                        for variable in variables
                    },
                },
            },
        )

    return httpx.MockTransport(send)


def answer_satellite_requests(
    monkeypatch: pytest.MonkeyPatch, transport: httpx.BaseTransport
) -> None:
    """Answer every satellite request that brings no transport of its own."""
    monkeypatch.setattr(
        satellite,
        "open_client",
        lambda own, **hooks: open_client(own if own is not None else transport, **hooks),
    )


def serve_satellite(
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    answer: Answer,
    requests: list[httpx.Request] | None = None,
) -> None:
    """Let the outage scan fetch through the real client from a simulated provider."""
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"

    def fetch(request: SatelliteRequest, access: Any, **options: Any) -> SatelliteSeries:
        return fetch_outage_satellite(
            request,
            access,
            now=options["now"],
            transport=satellite_provider(answer, requests, options["now"]),
            usage=options.get("usage", Usage.SATELLITE),
            debit_day=options.get("debit_day"),
        )

    monkeypatch.setattr(outage_runtime, "fetch_satellite", fetch)
