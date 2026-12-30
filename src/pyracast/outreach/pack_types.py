from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pyracast.settlement_calendar import SettlementCalendar as SettlementCalendar

SCHEMA_VERSION = 2

type PackFormat = Literal["html", "json", "xlsx"]
type YieldBasis = Literal["ac", "dc"]


class PackKind(StrEnum):
    EVIDENCE = "evidence"
    TRIAL = "trial"


class PackRefusalCode(StrEnum):
    INVALID_PERIOD = "INVALID_PERIOD"
    UNSUPPORTED_PLANT = "UNSUPPORTED_PLANT"
    CAPACITY_UNKNOWN = "CAPACITY_UNKNOWN"
    PROVISIONAL_ONLY = "PROVISIONAL_ONLY"
    SETTLEMENT_UNVERIFIED = "SETTLEMENT_UNVERIFIED"
    NO_FIRST_KGUP = "NO_FIRST_KGUP"
    INSUFFICIENT_PAIRED_DAYS = "INSUFFICIENT_PAIRED_DAYS"
    INSUFFICIENT_PAIRED_HOURS = "INSUFFICIENT_PAIRED_HOURS"
    CLOCK_SHIFT = "CLOCK_SHIFT"
    CLOCK_UNVERIFIED = "CLOCK_UNVERIFIED"
    DECLARED_STOPS = "DECLARED_STOPS"
    UNDECLARED_STOP = "UNDECLARED_STOP"
    ZERO_RUN_UNVERIFIED = "ZERO_RUN_UNVERIFIED"
    NO_LIVE_FORECAST = "NO_LIVE_FORECAST"
    HOLIDAY_CALENDAR_UNKNOWN = "HOLIDAY_CALENDAR_UNKNOWN"
    DELETED_DAYS = "DELETED_DAYS"


class MeterStatus(StrEnum):
    REALTIME_PROVISIONAL = "REALTIME_PROVISIONAL"
    SETTLEMENT_PRELIMINARY = "SETTLEMENT_PRELIMINARY"
    SETTLEMENT_RECHECKED = "SETTLEMENT_RECHECKED"
    FINAL_CONFIRMED = "FINAL_CONFIRMED"


class ForecastOrigin(StrEnum):
    LIVE_ON_TIME = "LIVE_ON_TIME"
    INVALID = "INVALID"
    PROVISIONAL = "PROVISIONAL"
    LIVE_LATE = "LIVE_LATE"
    RECALCULATED = "RECALCULATED"
    MISSING = "MISSING"


class AnnualEnergySource(StrEnum):
    LAST_12_SETTLED_MONTHS = "LAST_12_SETTLED_MONTHS"
    ANNUALIZED_MEASURED_PERIOD = "ANNUALIZED_MEASURED_PERIOD"
    CAPACITY_YIELD = "CAPACITY_YIELD"
    ANNUAL_ENERGY_UNKNOWN = "ANNUAL_ENERGY_UNKNOWN"


@dataclass(frozen=True, slots=True)
class PackScope:
    tenant_id: int
    plant_id: int
    region_id: int | None = None


@dataclass(frozen=True, slots=True)
class EvidenceRequest:
    first_day: date | None = None
    last_day: date | None = None
    month: str | None = None
    allow_provisional: bool = False
    final_confirmation_ref: str | None = None


@dataclass(frozen=True, slots=True)
class TrialRequest:
    annual_price_tl: Decimal
    first_day: date | None = None
    last_day: date | None = None
    month: str | None = None
    vat_included: bool = False
    allow_annualized_period: bool = False
    capacity_ac_mw_override: Decimal | None = None
    capacity_dc_mw_override: Decimal | None = None
    capacity_source_note: str | None = None
    annual_yield_mwh_per_mw: Decimal | None = None
    annual_yield_basis: YieldBasis | None = None
    annual_yield_source: str | None = None
    final_confirmation_ref: str | None = None


@dataclass(frozen=True, slots=True)
class PackRefusal:
    code: PackRefusalCode
    message: str
    details: dict[str, str | int] | None = None


@dataclass(frozen=True, slots=True)
class PackRefused:
    kind: PackKind
    tenant_id: int
    plant_id: int
    plant_name: str
    first_day: date | None
    last_day: date | None
    generated_at: datetime
    refusals: tuple[PackRefusal, ...]


@dataclass(frozen=True, slots=True)
class PackHour:
    day: date
    start: datetime
    end: datetime
    actual_mwh: Decimal | None
    plan_mwh: Decimal | None
    forecast_mwh: Decimal | None
    forecast_available_at: datetime | None
    forecast_origin: ForecastOrigin
    meter_status: MeterStatus | None
    declared_stop: bool
    power_out_mwp: Decimal | None
    power_out_unknown: bool
    curtailed: bool
    dispatch: bool
    false_zero: bool
    clock_shifted: bool
    left_out_reason: str | None
    # Standing for a low price as the system forecast; nobody reported it.
    called_stop: bool = False

    @property
    def paired_with_plan(self) -> bool:
        return (
            self.left_out_reason is None
            and self.actual_mwh is not None
            and self.plan_mwh is not None
            and self.forecast_mwh is not None
            and self.forecast_origin == ForecastOrigin.LIVE_ON_TIME
        )

    @property
    def paired_forecast_only(self) -> bool:
        return (
            self.left_out_reason is None
            and self.actual_mwh is not None
            and self.forecast_mwh is not None
            and self.forecast_origin == ForecastOrigin.LIVE_ON_TIME
        )


@dataclass(frozen=True, slots=True)
class CoverageSummary:
    period_days: int
    expected_hours: int
    paired_days: int
    paired_hours: int
    coverage_percent: Decimal
    declared_stop_hours: int
    declared_stop_percent: Decimal
    left_out_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class DayRankingRow:
    day: date
    hours: int
    actual_mwh: Decimal
    plan_total_error_mwh: Decimal | None
    forecast_total_error_mwh: Decimal
    lead_mwh: Decimal | None
    plan_mae_mwh: Decimal | None
    forecast_mae_mwh: Decimal


@dataclass(frozen=True, slots=True)
class HourRankingRow:
    day: date
    start: datetime
    actual_mwh: Decimal
    plan_mwh: Decimal | None
    forecast_mwh: Decimal
    plan_error_mwh: Decimal | None
    forecast_error_mwh: Decimal


@dataclass(frozen=True, slots=True)
class CostScenarioTotals:
    imbalance_tl: Decimal
    kupst_tl: Decimal
    total_tl: Decimal
    imbalance_open: bool = False
    """An hour in the imbalance amount, and so in the total, is left open by the official texts."""


@dataclass(frozen=True, slots=True)
class CostSummary:
    eligible: bool
    priced_hours: int
    total_paired_hours: int
    unpriced_by_reason: dict[str, int]
    forecast: CostScenarioTotals | None
    plan: CostScenarioTotals | None
    delta_tl: Decimal | None
    any_rate_not_final: bool
    quarter_hour_unsupported: bool
    has_fixed_support: bool


@dataclass(frozen=True, slots=True)
class BreakevenSummary:
    annual_price_tl: Decimal
    vat_included: bool
    capacity_ac_mw: Decimal | None
    capacity_dc_mw: Decimal | None
    capacity_source: str
    energy_source: AnnualEnergySource
    annual_energy_mwh: Decimal | None
    breakeven_tl_per_mwh: Decimal | None
    energy_period_label: str | None
    measured_days: int | None
    yield_mwh_per_mw: Decimal | None
    yield_basis: YieldBasis | None
    yield_source: str | None


@dataclass(frozen=True, slots=True)
class TrialRunSummary:
    expected_days: int
    on_time_days: int
    late_days: int
    missed_days: int
    recalculated_days: int
    declared_stop_hours: int
    paired_days: int
    paired_hours: int
    expected_hours: int
    coverage_percent: Decimal
    forecast_mae_mwh: Decimal | None
    paired_plan_hours: int
    paired_forecast_mae_mwh: Decimal | None
    kgup_mae_mwh: Decimal | None
    worst_day: DayRankingRow | None


@dataclass(frozen=True, slots=True)
class ProvenanceSummary:
    meter_status: MeterStatus
    meter_last_read_at: datetime | None
    rechecked_after_review: bool
    final_confirmation_ref: str | None
    live_on_time_days: int
    live_late_days: int
    recalculated_days: int
    missing_forecast_days: int


@dataclass(frozen=True, slots=True)
class EvidencePack:
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_id: int
    plant_name: str
    is_internal: bool
    first_day: date
    last_day: date
    generated_at: datetime
    settlement: SettlementCalendar
    provenance: ProvenanceSummary
    coverage: CoverageSummary
    forecast_mae_mwh: Decimal
    kgup_mae_mwh: Decimal
    mae_lead_mwh: Decimal
    verdict_code: str
    costs: CostSummary
    strongest_days: tuple[DayRankingRow, ...]
    worst_days: tuple[DayRankingRow, ...]
    worst_hours: tuple[HourRankingRow, ...]
    hours: tuple[PackHour, ...]


@dataclass(frozen=True, slots=True)
class TrialPack:
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_id: int
    plant_name: str
    is_internal: bool
    first_day: date
    last_day: date
    generated_at: datetime
    settlement: SettlementCalendar
    is_review_day_reached: bool
    provenance: ProvenanceSummary
    breakeven: BreakevenSummary
    trial_run: TrialRunSummary
    costs: CostSummary
    hours: tuple[PackHour, ...]
