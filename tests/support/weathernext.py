"""The paid address of WeatherNext 3 as it answered in December 2026, at neutral places."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from pyracast.openmeteo.client import open_client
from pyracast.weather_centres.reading import weathernext
from pyracast.weather_centres.runs import Run

HOST = "customer-ensemble-api.open-meteo.com"
FREE_HOST = "ensemble-api.open-meteo.com"
MODEL = "google_weathernext3_ensemble_mean"
# The first of five places of a real answer: W/m², the mean of the hour that ends at 01 to 24 UTC.
LIGHT = (0, 0, 0, 0, 1, 40, 154, 278, 374, 416, 393, 309, 193, 71, 2, *[0] * 9)
ARRIVES_AFTER = timedelta(hours=9, minutes=52, seconds=38)

type Answer = dict[str, Any]


def _on_the_answers_grid(degrees: str) -> float:
    return round(round(float(degrees) / 0.05) * 0.05 + 3e-6, 6)


def note_of(run: Run, *, there_at: datetime | None = None) -> Answer:
    there_at = there_at or run.starts_at + ARRIVES_AFTER
    return {
        "chunk_time_length": 384,
        "last_run_availability_time": int(there_at.timestamp()),
        "last_run_initialisation_time": int(run.starts_at.timestamp()),
        "temporal_resolution_seconds": 3600,
        "update_interval_seconds": 21600,
    }


@dataclass
class WeatherNextService:
    """Answers with the first note until one is left, and with the light of each place."""

    notes: list[Answer]
    light: dict[str, tuple[object, ...]] = field(default_factory=dict)
    # Put over the last place's answer.
    damage: Answer = field(default_factory=dict)
    lost_answers: int = 0
    refusal: httpx.Response | None = None
    requests: list[httpx.Request] = field(default_factory=list)
    before_answer: Callable[[], None] = lambda: None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host in (HOST, FREE_HOST)
        self.requests.append(request)
        self.before_answer()
        if self.refusal:
            return self.refusal
        if request.url.path == f"/data/{MODEL}/static/meta.json":
            return httpx.Response(
                200, json=self.notes.pop(0) if len(self.notes) > 1 else self.notes[0]
            )
        assert request.url.path == "/v1/ensemble"
        params = request.url.params
        places = list(
            zip(params["latitude"].split(","), params["longitude"].split(","), strict=True)
        )
        first, last = (
            datetime.fromisoformat(params[name]).replace(tzinfo=UTC)
            for name in ("start_hour", "end_hour")
        )
        hours = (last - first) // timedelta(hours=1) + 1
        answers: list[Answer] = [
            {
                "latitude": _on_the_answers_grid(latitude),
                "longitude": _on_the_answers_grid(longitude),
                "utc_offset_seconds": 0,
                "timezone": "GMT",
                "hourly_units": {"time": "iso8601", "shortwave_radiation": "W/m²"},
                "hourly": {
                    "time": [
                        f"{first + hour * timedelta(hours=1):%Y-%m-%dT%H:%M}"
                        for hour in range(hours)
                    ],
                    "shortwave_radiation": list(self.light.get(latitude, LIGHT)),
                },
            }
            for latitude, longitude in places
        ]
        answers[-1] |= self.damage
        held = answers[: len(answers) - self.lost_answers]
        return httpx.Response(
            200,
            json=held if len(places) > 1 else held[0],
            headers={"X-RateLimit-Cost": f"{len(places)}.0"},
        )


def serve(monkeypatch: pytest.MonkeyPatch, service: WeatherNextService) -> WeatherNextService:
    monkeypatch.setattr(
        weathernext,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(service), **hooks),
    )
    return service
