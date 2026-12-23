from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from django.utils import timezone

from pyracast.method_forecasts.outage_sources import satellite_request
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.satellite import (
    ARCHIVE_START,
    SATELLITE_MODEL,
    SatelliteRequest,
    fetch_satellite,
    fetch_satellite_light,
)
from pyracast.plants.models import PlantConfiguration
from tests.support.satellite import satellite_provider, steady

HOUR = timedelta(hours=1)
START = datetime(2026, 11, 16, 8, tzinfo=UTC)


def response() -> dict[str, Any]:
    return {
        "latitude": 39.0,
        "longitude": 35.0,
        "utc_offset_seconds": 0,
        "hourly_units": {"shortwave_radiation": "W/m²"},
        "hourly": {
            "time": ["2026-11-16T09:00", "2026-11-16T10:00", "2026-11-16T11:00"],
            "shortwave_radiation": [500, 0, None],
        },
    }


def test_customer_satellite_is_independent_and_backwards_averaged() -> None:
    def send(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "customer-satellite-api.open-meteo.com"
        assert request.url.path == "/v1/archive"
        assert request.url.params["models"] == SATELLITE_MODEL
        assert request.url.params["start_hour"] == "2026-11-16T09:00"
        assert request.url.params["end_hour"] == "2026-11-16T11:00"
        assert request.url.params["apikey"] == "fake-paid-key"
        return httpx.Response(200, json=response())

    series = fetch_satellite(
        SatelliteRequest(39, 35, START, START + 3 * HOUR),
        access_for("fake-paid-key", production=True),
        now=lambda: START + 5 * HOUR,
        transport=httpx.MockTransport(send),
    )
    assert (series.latitude, series.longitude) == (39, 35)
    assert series.fetched_at == START + 5 * HOUR
    assert series.ghi_wm2 == {START: 500, START + HOUR: 0}


@pytest.mark.parametrize(
    "damaged",
    [
        None,
        {"utc_offset_seconds": 18000},
        {"latitude": 49},
        {"longitude": 60},
        {"hourly_units": {"shortwave_radiation": "J/cm2"}},
        {"hourly": []},
        {"hourly": {"time": ["2026-11-16T09:00"]}},
        {
            "hourly": {
                "time": ["2026-11-16T08:00"] * 3,
                "shortwave_radiation": [500] * 3,
            }
        },
    ],
)
def test_customer_satellite_rejects_incompatible_source_data(
    damaged: dict[str, Any] | None,
) -> None:
    with pytest.raises(OpenMeteoError, match="invalid_provider_schema"):
        fetch_satellite(
            SatelliteRequest(39, 35, START, START + 3 * HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + 5 * HOUR,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, json=None if damaged is None else response() | damaged
                )
            ),
        )


def test_only_hours_that_have_passed_are_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    now = START.replace(hour=23, minute=20)
    monkeypatch.setattr(timezone, "now", lambda: now)
    requests: list[httpx.Request] = []
    midnight = START.replace(hour=0)
    light = fetch_satellite_light(
        SatelliteRequest(39, 35, midnight, midnight + 24 * HOUR),
        access_for("fake-paid-key", production=True),
        now=lambda: now,
        transport=satellite_provider(steady(500, 600), requests),
    )
    [sent] = requests
    assert sent.url.params["end_hour"] == "2026-11-16T23:00"
    assert dict(light.record.params)["end_hour"] == "2026-11-16T23:00"
    assert {len(hours) for hours in light.ghi_wm2.values()} == {24}
    assert {hours[22:] for hours in light.ghi_wm2.values()} == {(600, None)}


def test_the_service_refuses_a_label_after_the_present_day_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: START)
    with pytest.raises(OpenMeteoError) as refused:
        fetch_satellite(
            SatelliteRequest(39, 35, START, START + 24 * HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + 24 * HOUR,
            transport=satellite_provider(steady(500, 600)),
        )
    assert refused.value.log_fields == {
        "code": "provider_refused",
        "status": 400,
        "reason": "Parameter 'end_hour' is out of allowed range from 1983-01-01 to 2026-11-16",
    }


def test_satellite_requires_paid_access_and_bounded_range() -> None:
    with pytest.raises(OpenMeteoError, match="paid_mode_required"):
        fetch_satellite(
            SatelliteRequest(39, 35, START, START + HOUR),
            access_for("", production=False),
            now=lambda: START + HOUR,
        )
    with pytest.raises(ValueError, match="within the archive"):
        fetch_satellite(
            SatelliteRequest(39, 35, ARCHIVE_START - HOUR, ARCHIVE_START + HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + HOUR,
        )
    with pytest.raises(ValueError, match="complete UTC hours"):
        fetch_satellite(
            SatelliteRequest(39, 35, START, START + 40 * 24 * HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + HOUR,
        )
    with pytest.raises(ValueError, match="before the last full hour"):
        fetch_satellite(
            SatelliteRequest(39, 35, START, START + HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + HOUR / 2,
        )


def test_the_outage_reference_asks_for_horizontal_radiation_only() -> None:
    requests: list[httpx.Request] = []
    tracker = PlantConfiguration(latitude=39, longitude=35, timezone="Europe/Istanbul")
    request = satellite_request(tracker, START, START + 3 * HOUR)
    assert request is not None

    fetch_satellite(
        request,
        access_for("fake-paid-key", production=True),
        now=lambda: START + 5 * HOUR,
        transport=satellite_provider(steady(500, 600), requests),
    )

    [sent] = requests
    assert (sent.url.host, sent.url.path) == (
        "customer-satellite-api.open-meteo.com",
        "/v1/archive",
    )
    params = sent.url.params
    assert params["hourly"] == "shortwave_radiation"
    assert "tilt" not in params
    assert "azimuth" not in params
    assert (params["models"], params["timezone"]) == (SATELLITE_MODEL, "GMT")
    assert (params["start_hour"], params["end_hour"]) == ("2026-11-16T09:00", "2026-11-16T11:00")
