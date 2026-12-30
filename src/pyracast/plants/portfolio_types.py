from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from pyracast.forecast_credits import archived_weather
from pyracast.plants.models import MeasurementBasis


class PortfolioForecastStatus(StrEnum):
    READY = "ready"
    MISSING = "missing"
    INCOMPLETE = "incomplete"
    STALE = "stale"
    UPDATING = "updating"
    UPDATE_FAILED = "update_failed"


class PortfolioOutageStatus(StrEnum):
    NONE = "none"
    STOPPED = "stopped"
    LIMITED = "limited"
    UNKNOWN_IMPACT = "unknown_impact"


@dataclass(frozen=True, slots=True)
class PortfolioOutageDetail:
    plant_id: int
    plant_label: str
    starts_at: datetime
    ends_at: datetime | None
    effect: str
    grid_limit_mw: float | None
    available_dc_mw: float | None


@dataclass(frozen=True, slots=True)
class PortfolioHourValue:
    start_utc: datetime
    end_utc: datetime
    forecast_mwh: float | None
    without_outage_mwh: float | None
    outage_impact_mwh: float | None
    outage_status: PortfolioOutageStatus = PortfolioOutageStatus.NONE


@dataclass(frozen=True, slots=True)
class PortfolioPlantForecast:
    plant_id: int
    region_id: int
    name: str
    display_name: str
    eic: str
    measurement_basis: MeasurementBasis
    status: PortfolioForecastStatus
    outage_status: PortfolioOutageStatus
    provisional: bool
    issued_at: datetime | None
    daylight_hours: tuple[datetime, ...]
    hours: Mapping[datetime, PortfolioHourValue]
    daily_forecast_mwh: float | None
    daily_outage_impact_mwh: float | None
    active_outages: tuple[PortfolioOutageDetail, ...]
    known_outage_impact_mwh: float | None = None
    issue_id: int | None = None
    version_id: int | None = None


@dataclass(frozen=True, slots=True)
class PortfolioFlatRow:
    delivery_date: date
    start_utc: datetime
    plant_id: int
    plant_name: str
    eic: str
    measurement_basis: MeasurementBasis
    forecast_mwh: float | None
    status: PortfolioForecastStatus
    provisional: bool
    outage_status: PortfolioOutageStatus
    outage_impact_mwh: float | None


@dataclass(frozen=True, slots=True)
class PortfolioDay:
    tenant_id: int
    workspace_name: str
    delivery_date: date
    timezone: str
    prepared_at: datetime
    plants: tuple[PortfolioPlantForecast, ...]
    daylight_hours: tuple[datetime, ...]
    latest_issued_at: datetime | None
    etag: str

    @property
    def archived_weather(self) -> bool:
        return archived_weather(self.delivery_date, self.timezone, self.prepared_at)

    def has_mixed_measurement_bases(self) -> bool:
        return len({plant.measurement_basis for plant in self.plants}) > 1
