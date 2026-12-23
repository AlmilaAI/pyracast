import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal

from .access import Mode
from .client import OpenMeteoError, RequestRecord, call_weight

HOUR = timedelta(hours=1)
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Model(StrEnum):
    ICON_GLOBAL = "icon_global"
    ECMWF_IFS025 = "ecmwf_ifs025"
    ECMWF_AIFS025_SINGLE = "ecmwf_aifs025_single"
    GFS_GLOBAL = "gfs_global"

    @property
    def domains(self) -> tuple[str, ...]:
        return _DOMAINS[self]

    @property
    def run_refusal_domains(self) -> tuple[str, ...]:
        return _RUN_REFUSAL_DOMAINS[self]


_DOMAINS = {
    Model.ICON_GLOBAL: ("dwd_icon",),
    Model.ECMWF_IFS025: ("ecmwf_ifs025",),
    Model.ECMWF_AIFS025_SINGLE: ("ecmwf_aifs025_single",),
    Model.GFS_GLOBAL: ("ncep_gfs013", "ncep_gfs025"),
}

# Single Runs can name a native grid that is absent from the metadata contract.
_RUN_REFUSAL_DOMAINS = {
    **_DOMAINS,
    Model.ICON_GLOBAL: ("dwd_icon_global_native_model_level", *_DOMAINS[Model.ICON_GLOBAL]),
}

type VariableKind = Literal["mean_of_hour", "instant_at_end"]


class Variable(StrEnum):
    SHORTWAVE_RADIATION = "shortwave_radiation"
    DIRECT_NORMAL_IRRADIANCE = "direct_normal_irradiance"
    DIFFUSE_RADIATION = "diffuse_radiation"
    DIRECT_RADIATION = "direct_radiation"
    TEMPERATURE_2M = "temperature_2m"
    WIND_SPEED_10M = "wind_speed_10m"
    CLOUD_COVER = "cloud_cover"
    CLOUD_COVER_LOW = "cloud_cover_low"
    CLOUD_COVER_MID = "cloud_cover_mid"
    CLOUD_COVER_HIGH = "cloud_cover_high"

    @property
    def unit(self) -> str:
        return _VARIABLE_METADATA[self][0]

    @property
    def kind(self) -> VariableKind:
        return _VARIABLE_METADATA[self][1]


_VARIABLE_METADATA: dict[Variable, tuple[str, VariableKind]] = {
    Variable.SHORTWAVE_RADIATION: ("W/m²", "mean_of_hour"),
    Variable.DIRECT_NORMAL_IRRADIANCE: ("W/m²", "mean_of_hour"),
    Variable.DIFFUSE_RADIATION: ("W/m²", "mean_of_hour"),
    Variable.DIRECT_RADIATION: ("W/m²", "mean_of_hour"),
    Variable.TEMPERATURE_2M: ("°C", "instant_at_end"),
    Variable.WIND_SPEED_10M: ("m/s", "instant_at_end"),
    Variable.CLOUD_COVER: ("%", "instant_at_end"),
    Variable.CLOUD_COVER_LOW: ("%", "instant_at_end"),
    Variable.CLOUD_COVER_MID: ("%", "instant_at_end"),
    Variable.CLOUD_COVER_HIGH: ("%", "instant_at_end"),
}


VARIABLES = tuple(Variable)
# The forecast method and the outage check read these and the wind, whose absence they allow.
REQUIRED_VARIABLES = (
    Variable.SHORTWAVE_RADIATION,
    Variable.DIRECT_NORMAL_IRRADIANCE,
    Variable.DIFFUSE_RADIATION,
    Variable.TEMPERATURE_2M,
)


def _coordinates_in_range(latitude: float, longitude: float) -> bool:
    return -90 <= latitude <= 90 and -180 <= longitude <= 180


@dataclass(frozen=True)
class Point:
    latitude: float
    longitude: float

    def __post_init__(self) -> None:
        if not _coordinates_in_range(self.latitude, self.longitude):
            raise ValueError("The point must have finite coordinates in range.")


def validate_utc_hour(value: datetime) -> None:
    if value.tzinfo != UTC or value.minute or value.second or value.microsecond:
        raise ValueError("Use a whole UTC hour.")


def validate_hour_count(hours: int) -> None:
    if call_weight(len(VARIABLES), hours) > 1.0:
        raise OpenMeteoError("request_too_heavy", retryable=False)


@dataclass(frozen=True)
class HourWindow:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        validate_utc_hour(self.start)
        validate_utc_hour(self.end)
        if self.end <= self.start:
            raise ValueError("The end hour must follow the start hour.")
        validate_hour_count((self.end - self.start) // HOUR)


@dataclass(frozen=True)
class HourValues:
    start: datetime
    end: datetime
    values: Mapping[Variable, float | None]


@dataclass(frozen=True)
class GridCell:
    latitude: float
    longitude: float
    elevation_m: float


type RunStatus = Literal["known", "changed", "unknown"]


@dataclass(frozen=True)
class ModelRun:
    domain: str
    initialised_at: datetime | None
    available_at: datetime | None
    status: RunStatus
    previous_initialised_at: datetime | None = None
    previous_available_at: datetime | None = None


@dataclass(frozen=True)
class Missing:
    variable: Variable
    hour_start: datetime


@dataclass(frozen=True)
class ModelSeries:
    model: Model
    mode: Mode
    window: HourWindow
    hours: tuple[HourValues, ...]
    cell: GridCell
    missing: tuple[Missing, ...]
    requests: tuple[RequestRecord, ...]
    runs: tuple[ModelRun, ...] | None
    lead_days: int | None
    run: datetime | None


def _invalid_schema() -> OpenMeteoError:
    return OpenMeteoError("invalid_provider_schema", retryable=False)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _invalid_schema()
    return value


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid_schema()
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise _invalid_schema()
    return number


def _absent(unit: object, values: object, count: int) -> bool:
    return values is None or (
        unit in (None, "undefined")
        and isinstance(values, list)
        and len(values) == count
        and all(value is None for value in values)
    )


def _column(
    hourly: dict[str, object],
    units: dict[str, object],
    variable: Variable,
    suffix: str,
    count: int,
) -> tuple[float | None, ...]:
    name = f"{variable}{suffix}"
    values = hourly.get(name)
    if variable not in REQUIRED_VARIABLES and _absent(units.get(name), values, count):
        return (None,) * count
    if units.get(name) != variable.unit or not isinstance(values, list) or len(values) != count:
        raise _invalid_schema()
    return tuple(None if value is None else _number(value) for value in values)


def stamp(value: datetime) -> str:
    return value.replace(tzinfo=None).isoformat(timespec="minutes")


def _empty_run(
    hourly: dict[str, object], units: dict[str, object], suffix: str, count: int
) -> bool:
    for variable in VARIABLES:
        name = f"{variable}{suffix}"
        if units.get(name) != "undefined":
            return False
        if name in hourly:
            values = hourly[name]
            if (
                not isinstance(values, list)
                or len(values) != count
                or any(value is not None for value in values)
            ):
                return False
    return True


def decode_forecast(
    payload: object, window: HourWindow, first_stamp: datetime, suffix: str
) -> tuple[GridCell, tuple[HourValues, ...], tuple[Missing, ...]]:
    document = _object(payload)
    offset = document.get("utc_offset_seconds")
    if type(offset) is not int or offset != 0:
        raise _invalid_schema()
    latitude = _number(document.get("latitude"))
    longitude = _number(document.get("longitude"))
    if not _coordinates_in_range(latitude, longitude):
        raise _invalid_schema()
    cell = GridCell(latitude, longitude, _number(document.get("elevation")))

    hourly = _object(document.get("hourly"))
    units = _object(document.get("hourly_units"))
    count = (window.end - first_stamp) // HOUR + 1
    stamps = tuple(first_stamp + index * HOUR for index in range(count))
    if units.get("time") != "iso8601" or hourly.get("time") != [stamp(end) for end in stamps]:
        raise _invalid_schema()

    # The provider can announce a run before populating its weather columns.
    if _empty_run(hourly, units, suffix, count):
        raise OpenMeteoError("provider_run_empty", retryable=False)
    columns = {variable: _column(hourly, units, variable, suffix, count) for variable in VARIABLES}
    hours = []
    missing: list[Missing] = []
    for index in range((window.start + HOUR - first_stamp) // HOUR, count):
        end = stamps[index]
        start = end - HOUR
        values = {variable: column[index] for variable, column in columns.items()}
        hours.append(HourValues(start, end, values))
        missing.extend(
            Missing(variable, start) for variable, value in values.items() if value is None
        )
    return cell, tuple(hours), tuple(missing)


def _timestamp(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            return UNIX_EPOCH + timedelta(seconds=value)
        except OverflowError:
            pass
    raise _invalid_schema()


def decode_metadata(payload: object) -> tuple[datetime | None, datetime | None]:
    document = _object(payload)
    return (
        _timestamp(document.get("last_run_initialisation_time")),
        _timestamp(document.get("last_run_availability_time")),
    )


def compare_runs(
    domain: str,
    before: tuple[datetime | None, datetime | None],
    after: tuple[datetime | None, datetime | None],
) -> ModelRun:
    previous_run, previous_availability = before
    current_run, current_availability = after
    status: RunStatus
    if previous_run is None or current_run is None:
        status = "unknown"
    elif previous_run != current_run:
        status = "changed"
    else:
        status = "known"
    return ModelRun(
        domain, current_run, current_availability, status, previous_run, previous_availability
    )
