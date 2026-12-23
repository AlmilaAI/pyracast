import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import TypedDict

from pyracast.openmeteo.access import ROADS, Mode
from pyracast.openmeteo.client import FORECAST_PATH, HOSTS, Endpoint
from pyracast.openmeteo.fetch import weather_parameters
from pyracast.openmeteo.series import HOUR, Model, ModelSeries, Point, Variable

from .plan import LEAD_DAYS, HistoryItem, Kind
from .points import coordinate_decimal

type HourArray = list[float | None]


class SeriesMismatchError(ValueError):
    pass


class RequestValues(TypedDict):
    endpoint: Endpoint
    host: str
    path: str
    params: list[list[str]]
    call_weight: float


class RowValues(TypedDict):
    model: Model
    kind: Kind
    run_time: datetime | None
    first_hour: datetime
    hour_count: int
    latitude: Decimal
    longitude: Decimal
    mode: Mode
    cell_latitude: float
    cell_longitude: float
    elevation_m: float
    ghi: HourArray
    dni: HourArray
    dhi: HourArray
    temperature_2m: HourArray
    wind_speed_10m: HourArray
    request: RequestValues
    fetched_at: datetime


def _request_point(item: HistoryItem, series: ModelSeries) -> tuple[Decimal, Decimal]:
    (record,) = series.requests
    endpoint = Endpoint.SINGLE_RUNS if item.kind == "single_run" else Endpoint.PREVIOUS_RUNS
    params = dict(record.params)
    if (
        record.mode != series.mode
        or record.endpoint != endpoint
        or record.host not in [HOSTS.get((road, endpoint)) for road in ROADS[series.mode]]
        or params.get("models") != item.model
        or record.path != FORECAST_PATH
        or len(params) != len(record.params)
        or any(key.casefold() == "apikey" for key in params)
    ):
        raise SeriesMismatchError("The request record does not match the hourly series.")

    try:
        requested = Point(float(params["latitude"]), float(params["longitude"]))
    except KeyError, ValueError:
        raise SeriesMismatchError("The request record has no valid point.") from None
    latitude = coordinate_decimal(requested.latitude)
    longitude = coordinate_decimal(requested.longitude)
    if any(
        raw != rounded or (not raw and raw.is_signed())
        for raw, rounded in (
            (Decimal(params["latitude"]), latitude),
            (Decimal(params["longitude"]), longitude),
        )
    ):
        raise SeriesMismatchError("The request point must be rounded to a hundredth of a degree.")
    _, expected = weather_parameters(
        item.model,
        requested,
        item.window,
        run=item.run_time,
        suffix=f"_previous_day{series.lead_days}" if series.lead_days else "",
    )
    if params != dict(expected):
        raise SeriesMismatchError("The parameters do not match the acquisition contract.")
    return latitude, longitude


def row_values(item: HistoryItem, series: ModelSeries) -> RowValues:
    if (
        series.model != item.model
        or series.window != item.window
        or series.run != item.run_time
        or series.lead_days != LEAD_DAYS.get(item.kind)
        or len(series.requests) != 1
    ):
        raise SeriesMismatchError("The hourly series does not match the planned request.")

    latitude, longitude = _request_point(item, series)
    (record,) = series.requests
    hour_count = (item.window.end - item.window.start) // HOUR
    return {
        "model": item.model,
        "kind": item.kind,
        "run_time": item.run_time,
        "first_hour": item.window.start,
        "hour_count": hour_count,
        "latitude": latitude,
        "longitude": longitude,
        "mode": series.mode,
        "cell_latitude": series.cell.latitude,
        "cell_longitude": series.cell.longitude,
        "elevation_m": series.cell.elevation_m,
        "ghi": _values(series, Variable.SHORTWAVE_RADIATION),
        "dni": _values(series, Variable.DIRECT_NORMAL_IRRADIANCE),
        "dhi": _values(series, Variable.DIFFUSE_RADIATION),
        "temperature_2m": _values(series, Variable.TEMPERATURE_2M),
        "wind_speed_10m": _values(series, Variable.WIND_SPEED_10M),
        "request": {
            "endpoint": record.endpoint,
            "host": record.host,
            "path": record.path,
            "params": [list(pair) for pair in record.params],
            "call_weight": record.call_weight,
        },
        "fetched_at": record.fetched_at,
    }


def _values(series: ModelSeries, variable: Variable) -> HourArray:
    return [hour.values[variable] for hour in series.hours]


def _utc_isoformat(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("The row digest requires timezone-aware timestamps.")
    return value.astimezone(UTC).isoformat()


def row_sha256(values: RowValues) -> str:
    run = values["run_time"]
    canonical = {
        "model": values["model"],
        "kind": values["kind"],
        "run_time": _utc_isoformat(run) if run is not None else None,
        "first_hour": _utc_isoformat(values["first_hour"]),
        "latitude": str(values["latitude"]),
        "longitude": str(values["longitude"]),
        "mode": values["mode"],
        "ghi": values["ghi"],
        "dni": values["dni"],
        "dhi": values["dhi"],
        "temperature_2m": values["temperature_2m"],
        "wind_speed_10m": values["wind_speed_10m"],
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
