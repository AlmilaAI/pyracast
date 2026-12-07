from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Literal

import numpy as np
import numpy.typing as npt

type FloatArray = npt.NDArray[np.float64]
type BoolArray = npt.NDArray[np.bool_]
type TimeArray = npt.NDArray[
    np.datetime64
]  # UTC as datetime64[s] without zone; hour starts on the hour
SUB_STEPS = 6  # sub-step k of an hour covers [start + 10k min, start + 10(k + 1) min)


@dataclass(frozen=True)
class Site:
    latitude: float
    longitude: float
    altitude_m: float  # degrees north, degrees east, metres above sea level


@dataclass(frozen=True)
class TrackerParams:  # horizontal single axis, backtracking on; degrees, azimuth from north
    gcr: float = 0.45
    max_angle: float = 55.0
    axis_azimuth: float = 180.0
    albedo: float = 0.20
    linke_turbidity: float = 3.0
    diffuse_iam: float = 0.96
    iam_n: float = 1.526
    gamma_pdc: float = -0.0035  # per kelvin
    u_c: float = 29.0
    u_v: float = 0.0  # W m-2 K-1 and W m-2 K-1 per m s-1


@dataclass(frozen=True)
class HourlyWeather:  # equal lengths; starts strictly increasing, gaps allowed
    starts: TimeArray
    ghi: FloatArray
    dni: FloatArray
    dhi: FloatArray  # W m-2, mean over [start, start + 1 h)
    temperature_c: FloatArray
    wind_ms: FloatArray  # 2 m and 10 m instants at start + 1 h, kept in this row


@dataclass(frozen=True)
class ChainMatrices:  # (hours, SUB_STEPS), MW at the DC in service, before any export cap
    power_mw: FloatArray
    clear_mw: FloatArray  # the same chain on clear-sky irradiance


class Member(StrEnum):
    ICON_GLOBAL = "icon_global"
    IFS025 = "ecmwf_ifs025"
    AIFS025 = "ecmwf_aifs025_single"
    GFS = "gfs_global"


@dataclass(frozen=True)
class WeatherHour:  # labelled as HourlyWeather; start is an aware UTC hour start
    start: datetime
    ghi_wm2: float | None
    dni_wm2: float | None
    dhi_wm2: float | None
    temperature_c: float | None
    wind_speed_ms: float | None


@dataclass(frozen=True)
class MemberRun:
    member: Member
    day: date  # plant-local; hours hold every hour start of that day once, in order
    initialised_at: datetime | None  # aware UTC; None for a fixed-lead series
    kind: Literal["single_run", "fixed_24h", "fixed_48h"]
    hours: tuple[WeatherHour, ...]


@dataclass(frozen=True)
class DatedFacts:
    first_day: date  # plant-local; in force until the next entry
    dc_mw: float
    export_limit_mw: float


@dataclass(frozen=True)
class PlantFacts:
    site: Site
    timezone: str  # IANA name
    facts_by_date: tuple[DatedFacts, ...]


@dataclass(frozen=True)
class MeterHour:  # usable hours only: outages, curtailment and stops are left out by the caller
    start: datetime  # aware UTC hour start
    energy_mwh: float


@dataclass(frozen=True)
class MethodInput:
    plant: PlantFacts
    slot_at: datetime  # aware; the plant's update time
    target_days: tuple[date, ...]  # plant-local
    runs: tuple[MemberRun, ...]  # target days
    history: tuple[MemberRun, ...]  # days before the first target day
    meter: tuple[MeterHour, ...]  # held at slot_at


type DayStatus = Literal[
    "issued", "too_few_members", "short_meter_history", "short_analog_history", "missing_hours"
]
type HourSource = Literal["analog", "low_sun", "blend", "missing"]


@dataclass(frozen=True)
class HourForecast:
    start: datetime  # aware UTC hour start
    power_mw: float | None  # hour mean (equals MWh), capped at the export limit
    source: HourSource


@dataclass(frozen=True)
class DayDiagnostics:
    levels: Mapping[Member, float]  # members used
    runs: Mapping[Member, datetime | None]  # members used
    blend_mwh: float | None  # sum of the finite hard-capped blend hours of the day
    analog_history_hours: int
    meter_days: int  # plant-local days up to D-2 with at least one meter hour


@dataclass(frozen=True)
class DayStages:  # Hourly mean MW in the same order as DayForecast.hours.
    daylight: tuple[bool, ...]
    unity_mw: tuple[float | None, ...]
    blend_mw: tuple[float | None, ...]
    pooled_mw: tuple[float | None, ...]
    uncapped_mw: tuple[float | None, ...]
    corrected_mw: tuple[float | None, ...]
    floored_mw: tuple[float | None, ...]


@dataclass(frozen=True)
class DayForecast:
    day: date
    status: DayStatus
    members_used: tuple[Member, ...]  # in Member order
    hours: tuple[
        HourForecast, ...
    ]  # every hour of the day for issued and missing_hours, else empty
    diagnostics: DayDiagnostics
    stages: DayStages | None
    stages_error: Exception | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class MethodOutput:
    version: str
    days: tuple[DayForecast, ...]  # in target_days order
