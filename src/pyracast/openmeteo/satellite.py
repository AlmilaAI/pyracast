from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from math import isfinite

import httpx
from django.db.models import Q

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

SATELLITE_MODEL = "dwd_sis_europe_africa_v4"
HOUR = timedelta(hours=1)
MAX_HOURS = 12 * 24
# Independent views of the same sky.
LIGHT_MODELS = ("eumetsat_lsa_saf_msg", "eumetsat_lsa_saf_iodc", SATELLITE_MODEL)
# They have all delivered an hour about this long after it ended.
LIGHT_DELAY = timedelta(hours=2)

# The part of the earth that the satellites behind the light see.
SOUTH, NORTH = -38, 65
WEST, EAST = -20, 60

GHI_VARIABLE = "shortwave_radiation"
MAX_IRRADIANCE_WM2 = 1600
CELL_WITHIN_DEGREES = 0.25


@dataclass(frozen=True, slots=True)
class SatelliteRequest:
    latitude: float
    longitude: float
    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class SatelliteLight:
    """Mean global horizontal irradiance in W/m2 of each hour from `start`, by satellite product;
    None where the product gave no possible value."""

    start: datetime
    ghi_wm2: dict[str, tuple[float | None, ...]]
    latitude: float
    longitude: float
    record: RequestRecord


def satellite_area_supported(latitude: float, longitude: float) -> bool:
    return SOUTH <= latitude <= NORTH and WEST <= longitude < EAST


def in_satellite_area(configuration: str) -> Q:
    """The same area for rows that reach a plant configuration through `configuration`."""
    return Q(
        **{
            f"{configuration}__latitude__range": (SOUTH, NORTH),
            f"{configuration}__longitude__gte": WEST,
            f"{configuration}__longitude__lt": EAST,
        }
    )


def fetch_satellite_light(
    request: SatelliteRequest,
    access: Access,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    meter: ExchangeMeter | None = None,
) -> SatelliteLight:
    return _get(request, access, LIGHT_MODELS, now, transport, meter)


def _passed_hours(request: SatelliteRequest, now: datetime) -> SatelliteRequest:
    """The service refuses a whole request that names an hour after the present UTC day."""
    last_full_hour = now.replace(minute=0, second=0, microsecond=0)
    return replace(request, end=min(request.end, last_full_hour))


def _get(
    request: SatelliteRequest,
    access: Access,
    models: tuple[str, ...],
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None,
    meter: ExchangeMeter | None,
) -> SatelliteLight:
    """Every hour of the request; one that has not passed is not asked for and stays None."""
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
    asked = _passed_hours(request, now())
    if asked.end <= asked.start:
        raise ValueError("Satellite window must start before the last full hour")
    params = (
        ("latitude", str(asked.latitude)),
        ("longitude", str(asked.longitude)),
        ("start_hour", (asked.start + HOUR).isoformat(timespec="minutes")[:-6]),
        ("end_hour", asked.end.isoformat(timespec="minutes")[:-6]),
        ("timezone", "GMT"),
        ("models", ",".join(models)),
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
                (asked.end - asked.start) // HOUR,
                model_count=len(models),
            ),
        )
    names = {
        model: GHI_VARIABLE if len(models) == 1 else f"{GHI_VARIABLE}_{model}" for model in models
    }
    ends = [asked.start + (index + 1) * HOUR for index in range((asked.end - asked.start) // HOUR)]
    latitude, longitude, hours = decode_light(
        payload,
        (asked.latitude, asked.longitude),
        ends,
        tuple(names.values()),
        within_degrees=CELL_WITHIN_DEGREES,
    )
    not_passed = (None,) * ((request.end - asked.end) // HOUR)
    ghi_wm2 = {model: (*hours[name], *not_passed) for model, name in names.items()}
    return SatelliteLight(request.start, ghi_wm2, latitude, longitude, record)


def _number(value: object) -> float | None:
    return (
        float(value)
        if not isinstance(value, bool) and isinstance(value, int | float) and isfinite(value)
        else None
    )


def _bad_response() -> OpenMeteoError:
    return OpenMeteoError("invalid_provider_schema", retryable=False)


def decode_light(
    payload: object,
    place: tuple[float, float],
    hour_ends: Sequence[datetime],
    variables: tuple[str, ...],
    *,
    within_degrees: float,
) -> tuple[float, float, dict[str, list[float | None]]]:
    """The answer's place and each variable's light in W/m², None for an impossible value."""
    if not isinstance(payload, dict) or payload.get("utc_offset_seconds") != 0:
        raise _bad_response()
    latitude, longitude = (_number(payload.get(name)) for name in ("latitude", "longitude"))
    if (
        latitude is None
        or longitude is None
        or abs(latitude - place[0]) > within_degrees
        or abs((longitude - place[1] + 180) % 360 - 180) > within_degrees
    ):
        raise _bad_response()
    hourly, units = payload.get("hourly"), payload.get("hourly_units")
    if not isinstance(hourly, dict) or not isinstance(units, dict):
        raise _bad_response()
    expected = [end.isoformat(timespec="minutes")[:-6] for end in hour_ends]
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
