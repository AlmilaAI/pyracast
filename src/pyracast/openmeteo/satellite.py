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
    RequestRecord,
    get_json,
    open_client,
)

SATELLITE_SOURCE = "dwd_mtg_open_meteo"
SATELLITE_MODEL = "dwd_sis_europe_africa_v4"
HOUR = timedelta(hours=1)
MAX_HOURS = 12 * 24
ARCHIVE_START = datetime(2026, 2, 14, tzinfo=UTC)
# Independent views of the same sky that all arrive within about two hours of an hour's end.
LIGHT_MODELS = ("eumetsat_lsa_saf_msg", "eumetsat_lsa_saf_iodc", SATELLITE_MODEL)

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


@dataclass(frozen=True, slots=True)
class SatelliteLight:
    """Mean global horizontal irradiance in W/m2 of each hour from `start`, by satellite product;
    None where the product gave no possible value."""

    start: datetime
    ghi_wm2: dict[str, tuple[float | None, ...]]
    latitude: float
    longitude: float
    record: RequestRecord


def fetch_satellite(
    request: SatelliteRequest,
    access: Access,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    meter: ExchangeMeter | None = None,
) -> SatelliteSeries:
    if request.start < ARCHIVE_START:
        raise ValueError("Satellite window must start within the archive")
    payload, record = _get(request, access, (SATELLITE_MODEL,), now, transport, meter)
    latitude, longitude, hours = _decode(payload, request, (GHI_VARIABLE,))
    ghi_wm2 = {
        request.start + index * HOUR: value
        for index, value in enumerate(hours[GHI_VARIABLE])
        if value is not None
    }
    return SatelliteSeries(ghi_wm2, latitude, longitude, record.fetched_at)


def fetch_satellite_light(
    request: SatelliteRequest,
    access: Access,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    meter: ExchangeMeter | None = None,
) -> SatelliteLight:
    payload, record = _get(request, access, LIGHT_MODELS, now, transport, meter)
    names = {model: f"{GHI_VARIABLE}_{model}" for model in LIGHT_MODELS}
    latitude, longitude, hours = _decode(payload, request, tuple(names.values()))
    ghi_wm2 = {model: tuple(hours[name]) for model, name in names.items()}
    return SatelliteLight(request.start, ghi_wm2, latitude, longitude, record)


def _get(
    request: SatelliteRequest,
    access: Access,
    models: tuple[str, ...],
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None,
    meter: ExchangeMeter | None,
) -> tuple[object, RequestRecord]:
    if access.mode != Mode.PAID:
        raise OpenMeteoError("paid_mode_required", retryable=False)
    if not (
        HOUR <= request.end - request.start <= MAX_HOURS * HOUR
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
        ("models", ",".join(models)),
        ("hourly", GHI_VARIABLE),
    )
    with open_client(transport, meter=meter) as client:
        return get_json(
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
                model_count=len(models),
            ),
        )


def _number(value: object) -> float | None:
    return (
        float(value)
        if not isinstance(value, bool) and isinstance(value, int | float) and isfinite(value)
        else None
    )


def _bad_response() -> OpenMeteoError:
    return OpenMeteoError("invalid_provider_schema", retryable=False)


def _decode(
    payload: object, request: SatelliteRequest, variables: tuple[str, ...]
) -> tuple[float, float, dict[str, list[float | None]]]:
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
    if not isinstance(hourly, dict) or not isinstance(units, dict):
        raise _bad_response()
    count = (request.end - request.start) // HOUR
    expected = [
        (request.start + (index + 1) * HOUR).isoformat(timespec="minutes")[:-6]
        for index in range(count)
    ]
    if hourly.get("time") != expected:
        raise _bad_response()
    hours = {}
    for variable in variables:
        values = hourly.get(variable)
        if (
            units.get(variable) != "W/m²"
            or not isinstance(values, list)
            or len(values) != len(expected)
        ):
            raise _bad_response()
        hours[variable] = [_possible(value) for value in values]
    return latitude, longitude, hours


def _possible(value: object) -> float | None:
    ghi = _number(value)
    return ghi if ghi is not None and 0 <= ghi <= MAX_IRRADIANCE_WM2 else None
