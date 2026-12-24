from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.satellite import (
    LIGHT_MODELS,
    SatelliteRequest,
    fetch_satellite_light,
)
from tests.support.satellite import satellite_provider, steady

HOUR = timedelta(hours=1)
START = datetime(2026, 11, 16, 8, tzinfo=UTC)


GHI = tuple(f"shortwave_radiation_{model}" for model in LIGHT_MODELS)


def response() -> dict[str, Any]:
    return {
        "latitude": 39.0,
        "longitude": 35.0,
        "utc_offset_seconds": 0,
        "hourly_units": dict.fromkeys(GHI, "W/m²"),
        "hourly": {
            "time": ["2026-11-16T09:00", "2026-11-16T10:00", "2026-11-16T11:00"],
            **{key: [500, 0, None] for key in GHI},
        },
    }


def test_each_hour_holds_the_mean_that_the_service_stamps_at_its_end() -> None:
    def send(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "customer-satellite-api.open-meteo.com"
        assert request.url.path == "/v1/archive"
        params = dict(request.url.params)
        assert params["models"] == ",".join(LIGHT_MODELS)
        assert (params["hourly"], params["timezone"]) == ("shortwave_radiation", "GMT")
        assert (params["start_hour"], params["end_hour"]) == (
            "2026-11-16T09:00",
            "2026-11-16T11:00",
        )
        assert params["apikey"] == "fake-paid-key"
        assert not params.keys() & {"tilt", "azimuth"}
        return httpx.Response(200, json=response())

    light = fetch_satellite_light(
        SatelliteRequest(39, 35, START, START + 3 * HOUR),
        access_for("fake-paid-key", production=True),
        now=lambda: START + 5 * HOUR,
        transport=httpx.MockTransport(send),
    )
    assert (light.latitude, light.longitude) == (39, 35)
    assert light.record.fetched_at == START + 5 * HOUR
    assert light.start == START
    assert light.ghi_wm2 == dict.fromkeys(LIGHT_MODELS, (500, 0, None))


@pytest.mark.parametrize(
    "damaged",
    [
        None,
        {"utc_offset_seconds": 18000},
        {"latitude": 49},
        {"longitude": 60},
        {"hourly_units": dict.fromkeys(GHI, "J/cm2")},
        {"hourly": []},
        {"hourly": {"time": ["2026-11-16T09:00"]}},
        {
            "hourly": {
                "time": ["2026-11-16T08:00"] * 3,
                **dict.fromkeys(GHI, [500] * 3),
            }
        },
    ],
)
def test_the_light_request_rejects_incompatible_source_data(
    damaged: dict[str, Any] | None,
) -> None:
    with pytest.raises(OpenMeteoError, match="invalid_provider_schema"):
        fetch_satellite_light(
            SatelliteRequest(39, 35, START, START + 3 * HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + 5 * HOUR,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, json=None if damaged is None else response() | damaged
                )
            ),
        )


def test_only_hours_that_have_passed_are_asked_for() -> None:
    now = START.replace(hour=23, minute=20)
    requests: list[httpx.Request] = []
    midnight = START.replace(hour=0)
    light = fetch_satellite_light(
        SatelliteRequest(39, 35, midnight, midnight + 24 * HOUR),
        access_for("fake-paid-key", production=True),
        now=lambda: now,
        transport=satellite_provider(steady(500, 600), requests, lambda: now),
    )
    [sent] = requests
    assert sent.url.params["end_hour"] == "2026-11-16T23:00"
    assert dict(light.record.params)["end_hour"] == "2026-11-16T23:00"
    assert {len(hours) for hours in light.ghi_wm2.values()} == {24}
    assert {hours[22:] for hours in light.ghi_wm2.values()} == {(600, None)}


def test_the_service_refuses_a_label_after_the_present_day_and_says_why() -> None:
    with pytest.raises(OpenMeteoError) as refused:
        fetch_satellite_light(
            SatelliteRequest(39, 35, START, START + 24 * HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + 24 * HOUR,
            transport=satellite_provider(steady(500, 600), now=lambda: START),
        )
    assert refused.value.log_fields == {
        "code": "provider_refused",
        "status": 400,
        "reason": "Parameter 'end_hour' is out of allowed range from 1983-01-01 to 2026-11-16",
    }


def test_satellite_requires_paid_access_and_bounded_range() -> None:
    with pytest.raises(OpenMeteoError, match="paid_mode_required"):
        fetch_satellite_light(
            SatelliteRequest(39, 35, START, START + HOUR),
            access_for("", production=False),
            now=lambda: START + HOUR,
        )
    with pytest.raises(ValueError, match="complete UTC hours"):
        fetch_satellite_light(
            SatelliteRequest(39, 35, START, START + 40 * 24 * HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + HOUR,
        )
    with pytest.raises(ValueError, match="before the last full hour"):
        fetch_satellite_light(
            SatelliteRequest(39, 35, START, START + HOUR),
            access_for("fake-paid-key", production=True),
            now=lambda: START + HOUR / 2,
        )
