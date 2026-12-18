from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite

import httpx

from pyracast.openmeteo.access import Access, Mode
from pyracast.openmeteo.client import (
    Endpoint,
    ExchangeKind,
    ExchangeMeter,
    ExchangeSpec,
    OpenMeteoError,
    get_json,
    open_client,
)

SATELLITE_SOURCE = "dwd_mtg_open_meteo"
SATELLITE_MODEL = "dwd_sis_europe_africa_v4"
HOUR = timedelta(hours=1)
MAX_HOURS = 12 * 24
ARCHIVE_START = datetime(2026, 2, 14, tzinfo=UTC)


GHI_VARIABLE = "shortwave_radiation"
MAX_IRRADIANCE_WM2 = 1600


@dataclass(frozen=True, slots=True)
class SatelliteRequest:
    latitude: float
    longitude: float
    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class SatelliteSeries:
    # Start of each UTC hour to its mean global horizontal irradiance in W/m2.
    ghi_wm2: dict[datetime, float]
    latitude: float
    longitude: float
    fetched_at: datetime


def fetch_satellite(
    request: SatelliteRequest,
    access: Access,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    meter: ExchangeMeter | None = None,
) -> SatelliteSeries:
    if access.mode != Mode.PAID:
        raise OpenMeteoError("paid_mode_required", retryable=False)
    if not (
        HOUR <= request.end - request.start <= MAX_HOURS * HOUR
        and request.start >= ARCHIVE_START
        and all(
            bound.tzinfo == UTC and bound == bound.replace(minute=0, second=0, microsecond=0)
            for bound in (request.start, request.end)
        )
    ):
        raise ValueError("Satellite window must contain up to 288 complete UTC hours")
    params = (
        ("latitude", str(request.latitude)),
        ("longitude", str(request.longitude)),
        ("start_hour", (request.start + HOUR).isoformat(timespec="minutes")[:-6]),
        ("end_hour", request.end.isoformat(timespec="minutes")[:-6]),
        ("timezone", "GMT"),
        ("models", SATELLITE_MODEL),
        ("hourly", GHI_VARIABLE),
    )
    with open_client(transport, meter=meter) as client:
        payload, record = get_json(
            client,
            access,
            Endpoint.SATELLITE,
            "/v1/archive",
            params,
            now,
            meter=meter,
            spec=ExchangeSpec(
                access.mode,
                Endpoint.SATELLITE,
                ExchangeKind.SATELLITE,
                "/v1/archive",
                1,
                (request.end - request.start) // HOUR,
            ),
        )
    return _decode(payload, request, record.fetched_at)


def _number(value: object) -> float | None:
    return (
        float(value)
        if not isinstance(value, bool) and isinstance(value, int | float) and isfinite(value)
        else None
    )


def _bad_response() -> OpenMeteoError:
    return OpenMeteoError("invalid_provider_schema", retryable=False)


def _decode(payload: object, request: SatelliteRequest, fetched_at: datetime) -> SatelliteSeries:
    if not isinstance(payload, dict) or payload.get("utc_offset_seconds") != 0:
        raise _bad_response()
    latitude, longitude = (_number(payload.get(name)) for name in ("latitude", "longitude"))
    if (
        latitude is None
        or longitude is None
        or abs(latitude - request.latitude) > 0.25
        or abs((longitude - request.longitude + 180) % 360 - 180) > 0.25
    ):
        raise _bad_response()
    hourly, units = payload.get("hourly"), payload.get("hourly_units")
    if (
        not isinstance(hourly, dict)
        or not isinstance(units, dict)
        or units.get(GHI_VARIABLE) != "W/m²"
    ):
        raise _bad_response()
    stamps, values = hourly.get("time"), hourly.get(GHI_VARIABLE)
    count = (request.end - request.start) // HOUR
    if not (
        isinstance(stamps, list)
        and isinstance(values, list)
        and len(stamps) == len(values) == count
    ):
        raise _bad_response()
    ghi_wm2: dict[datetime, float] = {}
    for index, (stamp, value) in enumerate(zip(stamps, values, strict=True)):
        start = request.start + index * HOUR
        if stamp != (start + HOUR).isoformat(timespec="minutes")[:-6]:
            raise _bad_response()
        ghi = _number(value)
        if ghi is not None and 0 <= ghi <= MAX_IRRADIANCE_WM2:
            ghi_wm2[start] = ghi
    return SatelliteSeries(ghi_wm2, latitude, longitude, fetched_at)
