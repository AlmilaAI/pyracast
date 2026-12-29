"""Canonical versioned JSON payloads for Evidence Pack, Trial Pack, Refusals, and Customer Proof."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict

from django.utils import timezone

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.outreach.pack_copy import (
    ANNUAL_ENERGY_LABELS,
    COST_BASIS_TEXT,
    CUSTOMER_PROOF_SUMMARY,
    CUSTOMER_PROOF_TITLE,
    CUTOFF_CAVEAT,
    CUTOFF_LOCAL,
    ERROR_COST_CAVEAT,
    FIRST_KGUP_PLAN_SOURCE,
    FORECAST_ORIGIN_LABELS,
    INSUFFICIENT_HISTORY_MESSAGE,
    KGUP_DEADLINE_LOCAL,
    LEFT_OUT_LABELS,
    METER_STATUS_LABELS,
    NON_BINDING_PRICE_NOTE,
    PROOF_REFUSED_MESSAGE,
    PROVISIONAL_VS_SETTLED_NOTE,
    SETTLEMENT_CALENDAR_NOTE,
    SETTLEMENT_METER_SOURCE,
    TIMEZONE_LABEL,
    forecast_origin_notes,
    format_refusal_message,
    format_tr_period,
    non_final_rate_note,
    settlement_review_sentence,
    verified_meter_notes,
)
from pyracast.outreach.pack_guardrails import (
    MAX_PERIOD_DAYS,
    MIN_PERIOD_DAYS,
    required_paired_days,
    required_paired_hours,
)
from pyracast.outreach.pack_metrics import THREE_DECIMALS, TWO_DECIMALS, round_decimal
from pyracast.outreach.pack_types import (
    SCHEMA_VERSION,
    CostScenarioTotals,
    CostSummary,
    DayRankingRow,
    EvidencePack,
    HourRankingRow,
    MeterStatus,
    PackKind,
    PackRefusal,
    PackRefusalCode,
    PackRefused,
    ProvenanceSummary,
    SettlementCalendar,
    TrialPack,
)

type EvidenceVerdictCode = Literal["closer", "few_days", "no_clear_difference", "plan_closer"]
type CustomerProofStatus = Literal["ready", "insufficient_history", "refused"]

INSUFFICIENT_HISTORY_REFUSAL_CODES: frozenset[PackRefusalCode] = frozenset(
    {
        PackRefusalCode.INVALID_PERIOD,
        PackRefusalCode.PROVISIONAL_ONLY,
        PackRefusalCode.SETTLEMENT_UNVERIFIED,
        PackRefusalCode.NO_LIVE_FORECAST,
        PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
        PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
        PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN,
    }
)

_VERIFIED_CUSTOMER_METER_STATUSES: frozenset[MeterStatus] = frozenset(
    {
        MeterStatus.SETTLEMENT_RECHECKED,
        MeterStatus.FINAL_CONFIRMED,
    }
)

_ALLOWED_LEFT_OUT_REASONS: tuple[str, ...] = tuple(sorted(LEFT_OUT_LABELS))

_ALLOWED_UNPRICED_REASONS: tuple[str, ...] = (
    "curtailed",
    "grid_outage",
    "missing_direction",
    "missing_price",
    "quarter_hour",
    "rate_missing",
)


class CustomerProofPeriodPayload(TypedDict):
    first_day: str | None
    last_day: str | None
    label: str | None
    timezone: str
    timezone_label: str


class CustomerProofRefusalItemPayload(TypedDict):
    code: str
    message: str


class CustomerProofSourceBasisPayload(TypedDict):
    meter_status: str
    meter_status_label: str
    meter_last_read_at: str | None
    meter_source: str
    plan_source: str
    cutoff_local: str
    kgup_deadline_local: str
    live_on_time_days: int
    live_late_days: int
    recalculated_days: int
    missing_forecast_days: int


class CustomerProofCoveragePayload(TypedDict):
    period_days: int
    expected_hours: int
    paired_days: int
    paired_hours: int
    coverage_percent: str
    declared_stop_hours: int
    declared_stop_percent: str
    left_out_counts: dict[str, int]


class CustomerDayRankingPayload(TypedDict):
    day: str
    hours: int
    actual_mwh: str
    plan_total_error_mwh: str | None
    forecast_total_error_mwh: str
    lead_mwh: str | None
    plan_mae_mwh: str | None
    forecast_mae_mwh: str


class CustomerHourRankingPayload(TypedDict):
    day: str
    start: str
    actual_mwh: str
    plan_mwh: str | None
    forecast_mwh: str
    plan_error_mwh: str | None
    forecast_error_mwh: str


class CustomerProofMetricsPayload(TypedDict):
    forecast_mae_mwh: str
    kgup_mae_mwh: str
    mae_lead_mwh: str
    verdict: EvidenceVerdictCode
    strongest_days: list[CustomerDayRankingPayload]
    worst_days: list[CustomerDayRankingPayload]
    worst_hours: list[CustomerHourRankingPayload]


class CustomerCostScenarioPayload(TypedDict):
    imbalance_tl: str
    kupst_tl: str
    total_tl: str


class CustomerProofCostsPayload(TypedDict):
    assumption_title: str
    basis: str
    eligible: bool
    priced_hours: int
    total_paired_hours: int
    is_partial: bool
    unpriced_by_reason: dict[str, int]
    forecast: CustomerCostScenarioPayload | None
    plan: CustomerCostScenarioPayload | None
    delta_tl: str | None
    any_rate_not_final: bool
    non_final_year: int | None
    quarter_hour_unsupported: bool
    has_fixed_support: bool
    caveat: str
    non_final_note: str | None


class CustomerSettlementCalendarPayload(TypedDict):
    production_month: str
    preliminary_due: str
    final_due: str
    review_on: str


class CustomerProofDisclaimersPayload(TypedDict):
    solo_settlement_title: str
    solo_settlement_basis: str
    error_cost_caveat: str
    cutoff_caveat: str
    settlement_calendar_note: str
    meter_notes: list[str]
    forecast_notes: list[str]
    non_final_rate_note: str | None


class CustomerProofReadyPayload(TypedDict):
    schema_version: int
    kind: Literal["evidence"]
    status: Literal["ready"]
    generated_at: str
    plant_name: str | None
    title: str
    summary: str
    period: CustomerProofPeriodPayload
    source_basis: CustomerProofSourceBasisPayload
    coverage: CustomerProofCoveragePayload
    metrics: CustomerProofMetricsPayload
    costs: CustomerProofCostsPayload
    settlement: CustomerSettlementCalendarPayload
    disclaimers: CustomerProofDisclaimersPayload
    refusals: list[CustomerProofRefusalItemPayload]


class CustomerProofUnavailablePayload(TypedDict):
    schema_version: int
    kind: Literal["evidence"]
    status: Literal["insufficient_history", "refused"]
    generated_at: str
    plant_name: str | None
    title: str
    message: str
    period: CustomerProofPeriodPayload
    refusals: list[CustomerProofRefusalItemPayload]


type CustomerProofPayload = CustomerProofReadyPayload | CustomerProofUnavailablePayload


def _dec_str(value: Decimal, quantum: Decimal = THREE_DECIMALS) -> str:
    return f"{round_decimal(value, quantum)}"


def _dec(value: Decimal | None, quantum: Decimal = THREE_DECIMALS) -> str | None:
    if value is None:
        return None
    return _dec_str(value, quantum)


def _settlement_dict(cal: SettlementCalendar) -> CustomerSettlementCalendarPayload:
    return {
        "production_month": f"{cal.production_month:%Y-%m}",
        "preliminary_due": cal.preliminary_due.isoformat(),
        "final_due": cal.final_due.isoformat(),
        "review_on": cal.review_on.isoformat(),
    }


def _provenance_dict(prov: ProvenanceSummary) -> dict[str, Any]:
    return {
        "meter_status": prov.meter_status.value,
        "meter_status_label": METER_STATUS_LABELS[prov.meter_status],
        "meter_last_read_at": prov.meter_last_read_at.isoformat()
        if prov.meter_last_read_at is not None
        else None,
        "rechecked_after_review": prov.rechecked_after_review,
        "final_confirmation_ref": prov.final_confirmation_ref,
        "live_on_time_days": prov.live_on_time_days,
        "live_late_days": prov.live_late_days,
        "recalculated_days": prov.recalculated_days,
        "missing_forecast_days": prov.missing_forecast_days,
        "cutoff_local": prov.cutoff_local,
        "kgup_deadline_local": prov.kgup_deadline_local,
        "forecast_origin_labels": {k.value: v for k, v in FORECAST_ORIGIN_LABELS.items()},
    }


def _costs_dict(costs: CostSummary) -> dict[str, Any]:
    return {
        "eligible": costs.eligible,
        "priced_hours": costs.priced_hours,
        "total_paired_hours": costs.total_paired_hours,
        "is_partial": 0 < costs.priced_hours < costs.total_paired_hours,
        "unpriced_by_reason": dict(costs.unpriced_by_reason),
        "forecast": (
            {
                "imbalance_tl": _dec(costs.forecast.imbalance_tl, TWO_DECIMALS),
                "kupst_tl": _dec(costs.forecast.kupst_tl, TWO_DECIMALS),
                "total_tl": _dec(costs.forecast.total_tl, TWO_DECIMALS),
            }
            if costs.forecast is not None
            else None
        ),
        "plan": (
            {
                "imbalance_tl": _dec(costs.plan.imbalance_tl, TWO_DECIMALS),
                "kupst_tl": _dec(costs.plan.kupst_tl, TWO_DECIMALS),
                "total_tl": _dec(costs.plan.total_tl, TWO_DECIMALS),
            }
            if costs.plan is not None
            else None
        ),
        "delta_tl": _dec(costs.delta_tl, TWO_DECIMALS),
        "any_rate_not_final": costs.any_rate_not_final,
        "non_final_year": costs.non_final_year,
        "quarter_hour_unsupported": costs.quarter_hour_unsupported,
        "has_fixed_support": costs.has_fixed_support,
        "caveat": ERROR_COST_CAVEAT,
        "non_final_note": non_final_rate_note(costs.non_final_year)
        if costs.any_rate_not_final
        else None,
    }


def _day_row_dict(row: DayRankingRow) -> dict[str, Any]:
    return {
        "day": row.day.isoformat(),
        "hours": row.hours,
        "actual_mwh": _dec(row.actual_mwh),
        "plan_total_error_mwh": _dec(row.plan_total_error_mwh),
        "forecast_total_error_mwh": _dec(row.forecast_total_error_mwh),
        "lead_mwh": _dec(row.lead_mwh),
        "plan_mae_mwh": _dec(row.plan_mae_mwh),
        "forecast_mae_mwh": _dec(row.forecast_mae_mwh),
    }


def _hour_row_dict(row: HourRankingRow) -> dict[str, Any]:
    return {
        "day": row.day.isoformat(),
        "start": row.start.isoformat(),
        "actual_mwh": _dec(row.actual_mwh),
        "plan_mwh": _dec(row.plan_mwh),
        "forecast_mwh": _dec(row.forecast_mwh),
        "plan_error_mwh": _dec(row.plan_error_mwh),
        "forecast_error_mwh": _dec(row.forecast_error_mwh),
    }


def refusal_payload(refused: PackRefused) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": refused.kind.value,
        "status": "refused",
        "generated_at": refused.generated_at.isoformat(),
        "scope": {
            "tenant_id": refused.tenant_id,
            "plant_id": refused.plant_id,
            "plant_name": refused.plant_name,
        },
        "period": {
            "first_day": refused.first_day.isoformat() if refused.first_day else None,
            "last_day": refused.last_day.isoformat() if refused.last_day else None,
        },
        "refusals": [
            {
                "code": item.code.value,
                "message": item.message,
                **({"details": dict(item.details)} if item.details else {}),
            }
            for item in refused.refusals
        ],
    }


def evidence_pack_payload(pack: EvidencePack) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": PackKind.EVIDENCE.value,
        "status": "ready",
        "generated_at": pack.generated_at.isoformat(),
        "scope": {
            "tenant_id": pack.tenant_id,
            "workspace_name": pack.workspace_name,
            "region_id": pack.region_id,
            "plant_id": pack.plant_id,
            "plant_name": pack.plant_name,
            "is_internal": pack.is_internal,
        },
        "period": {
            "first_day": pack.first_day.isoformat(),
            "last_day": pack.last_day.isoformat(),
            "label": format_tr_period(pack.first_day, pack.last_day),
            "timezone": "Europe/Istanbul",
        },
        "provenance": _provenance_dict(pack.provenance),
        "coverage": {
            "period_days": pack.coverage.period_days,
            "expected_hours": pack.coverage.expected_hours,
            "paired_days": pack.coverage.paired_days,
            "paired_hours": pack.coverage.paired_hours,
            "coverage_percent": str(pack.coverage.coverage_percent),
            "declared_stop_hours": pack.coverage.declared_stop_hours,
            "declared_stop_percent": str(pack.coverage.declared_stop_percent),
            "left_out_counts": dict(pack.coverage.left_out_counts),
        },
        "metrics": {
            "forecast_mae_mwh": _dec(pack.forecast_mae_mwh),
            "kgup_mae_mwh": _dec(pack.kgup_mae_mwh),
            "mae_lead_mwh": _dec(pack.mae_lead_mwh),
            "verdict": pack.verdict_code,
            "strongest_days": [_day_row_dict(row) for row in pack.strongest_days],
            "worst_days": [_day_row_dict(row) for row in pack.worst_days],
            "worst_hours": [_hour_row_dict(row) for row in pack.worst_hours],
        },
        "costs": _costs_dict(pack.costs),
        "review": {
            **_settlement_dict(pack.settlement),
            "cutoff_caveat": CUTOFF_CAVEAT,
            "meter_caveat": PROVISIONAL_VS_SETTLED_NOTE,
        },
        "refusals": [],
    }


def trial_pack_payload(pack: TrialPack) -> dict[str, Any]:
    be = pack.breakeven
    tr = pack.trial_run
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": PackKind.TRIAL.value,
        "status": "ready",
        "generated_at": pack.generated_at.isoformat(),
        "scope": {
            "tenant_id": pack.tenant_id,
            "workspace_name": pack.workspace_name,
            "region_id": pack.region_id,
            "plant_id": pack.plant_id,
            "plant_name": pack.plant_name,
            "is_internal": pack.is_internal,
        },
        "period": {
            "first_day": pack.first_day.isoformat(),
            "last_day": pack.last_day.isoformat(),
            "label": format_tr_period(pack.first_day, pack.last_day),
            "timezone": "Europe/Istanbul",
        },
        "provenance": _provenance_dict(pack.provenance),
        "coverage": {
            "expected_days": tr.expected_days,
            "on_time_days": tr.on_time_days,
            "late_days": tr.late_days,
            "missed_days": tr.missed_days,
            "recalculated_days": tr.recalculated_days,
            "declared_stop_hours": tr.declared_stop_hours,
            "paired_days": tr.paired_days,
            "paired_hours": tr.paired_hours,
            "expected_hours": tr.expected_hours,
            "coverage_percent": str(tr.coverage_percent),
        },
        "metrics": {
            "forecast_mae_mwh": _dec(tr.forecast_mae_mwh),
            "paired_plan_hours": tr.paired_plan_hours,
            "paired_forecast_mae_mwh": _dec(tr.paired_forecast_mae_mwh),
            "kgup_mae_mwh": _dec(tr.kgup_mae_mwh),
            "worst_day": _day_row_dict(tr.worst_day) if tr.worst_day is not None else None,
            "breakeven": {
                "annual_price_tl": _dec(be.annual_price_tl, TWO_DECIMALS),
                "vat_included": be.vat_included,
                "capacity_ac_mw": _dec(be.capacity_ac_mw),
                "capacity_dc_mw": _dec(be.capacity_dc_mw),
                "capacity_source": be.capacity_source,
                "energy_source": be.energy_source.value,
                "energy_source_label": ANNUAL_ENERGY_LABELS[be.energy_source],
                "annual_energy_mwh": _dec(be.annual_energy_mwh),
                "breakeven_tl_per_mwh": _dec(be.breakeven_tl_per_mwh, TWO_DECIMALS),
                "energy_period_label": be.energy_period_label,
                "measured_days": be.measured_days,
                "yield_mwh_per_mw": _dec(be.yield_mwh_per_mw, TWO_DECIMALS),
                "yield_basis": be.yield_basis,
                "yield_source": be.yield_source,
                "non_binding_note": NON_BINDING_PRICE_NOTE,
            },
        },
        "costs": _costs_dict(pack.costs),
        "review": {
            **_settlement_dict(pack.settlement),
            "is_review_day_reached": pack.is_review_day_reached,
            "protocol_note": settlement_review_sentence(pack.settlement.review_on),
            "cutoff_caveat": CUTOFF_CAVEAT,
        },
        "refusals": [],
    }


def _allowlisted_counts(raw: Mapping[str, int], allowed_keys: tuple[str, ...]) -> dict[str, int]:
    projected: dict[str, int] = {}
    for key in allowed_keys:
        count = raw.get(key)
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            projected[key] = count
    return projected


def _non_negative_int(details: Mapping[str, str | int] | None, key: str) -> int | None:
    if details is None:
        return None
    value = details.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _customer_refusal_message(item: PackRefusal) -> str:
    if not isinstance(item.code, PackRefusalCode):
        raise ValueError(f"Unsupported pack refusal code: {item.code!r}")
    if item.code == PackRefusalCode.INSUFFICIENT_PAIRED_DAYS:
        days = _non_negative_int(item.details, "days")
        required_days = _non_negative_int(item.details, "required_days")
        if days is not None and required_days is not None:
            return format_refusal_message(
                PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                days=days,
                required_days=required_days,
            )
        return INSUFFICIENT_HISTORY_MESSAGE
    if item.code == PackRefusalCode.INSUFFICIENT_PAIRED_HOURS:
        hours = _non_negative_int(item.details, "hours")
        required_hours = _non_negative_int(item.details, "required_hours")
        if hours is not None and required_hours is not None:
            return format_refusal_message(
                PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                hours=hours,
                required_hours=required_hours,
            )
        return INSUFFICIENT_HISTORY_MESSAGE
    return format_refusal_message(item.code)


def _customer_refusal_item(item: PackRefusal) -> CustomerProofRefusalItemPayload:
    message = _customer_refusal_message(item)
    return {
        "code": item.code.value,
        "message": message,
    }


def _customer_period_dict(
    first_day: date | None, last_day: date | None
) -> CustomerProofPeriodPayload:
    label = (
        format_tr_period(first_day, last_day)
        if first_day is not None and last_day is not None and first_day <= last_day
        else None
    )
    return {
        "first_day": first_day.isoformat() if first_day is not None else None,
        "last_day": last_day.isoformat() if last_day is not None else None,
        "label": label,
        "timezone": "Europe/Istanbul",
        "timezone_label": TIMEZONE_LABEL,
    }


def _customer_day_row_dict(row: DayRankingRow) -> CustomerDayRankingPayload:
    return {
        "day": row.day.isoformat(),
        "hours": int(row.hours),
        "actual_mwh": _dec_str(row.actual_mwh),
        "plan_total_error_mwh": _dec(row.plan_total_error_mwh),
        "forecast_total_error_mwh": _dec_str(row.forecast_total_error_mwh),
        "lead_mwh": _dec(row.lead_mwh),
        "plan_mae_mwh": _dec(row.plan_mae_mwh),
        "forecast_mae_mwh": _dec_str(row.forecast_mae_mwh),
    }


def _customer_hour_row_dict(row: HourRankingRow) -> CustomerHourRankingPayload:
    return {
        "day": row.day.isoformat(),
        "start": row.start.isoformat(),
        "actual_mwh": _dec_str(row.actual_mwh),
        "plan_mwh": _dec(row.plan_mwh),
        "forecast_mwh": _dec_str(row.forecast_mwh),
        "plan_error_mwh": _dec(row.plan_error_mwh),
        "forecast_error_mwh": _dec_str(row.forecast_error_mwh),
    }


def _customer_cost_scenario(
    totals: CostScenarioTotals | None,
) -> CustomerCostScenarioPayload | None:
    if totals is None:
        return None
    return {
        "imbalance_tl": _dec_str(totals.imbalance_tl, TWO_DECIMALS),
        "kupst_tl": _dec_str(totals.kupst_tl, TWO_DECIMALS),
        "total_tl": _dec_str(totals.total_tl, TWO_DECIMALS),
    }


def _validated_year(year: int | None) -> int | None:
    if isinstance(year, int) and not isinstance(year, bool) and 1900 <= year <= 9999:
        return year
    return None


def _customer_costs_dict(costs: CostSummary) -> CustomerProofCostsPayload:
    year = _validated_year(costs.non_final_year)
    rate_note = non_final_rate_note(year) if costs.any_rate_not_final else None
    return {
        "assumption_title": CUSTOMER_PROOF_TITLE,
        "basis": COST_BASIS_TEXT,
        "eligible": bool(costs.eligible),
        "priced_hours": int(costs.priced_hours),
        "total_paired_hours": int(costs.total_paired_hours),
        "is_partial": 0 < costs.priced_hours < costs.total_paired_hours,
        "unpriced_by_reason": _allowlisted_counts(
            costs.unpriced_by_reason, _ALLOWED_UNPRICED_REASONS
        ),
        "forecast": _customer_cost_scenario(costs.forecast),
        "plan": _customer_cost_scenario(costs.plan),
        "delta_tl": _dec(costs.delta_tl, TWO_DECIMALS),
        "any_rate_not_final": bool(costs.any_rate_not_final),
        "non_final_year": year,
        "quarter_hour_unsupported": bool(costs.quarter_hour_unsupported),
        "has_fixed_support": bool(costs.has_fixed_support),
        "caveat": ERROR_COST_CAVEAT,
        "non_final_note": rate_note,
    }


def _validate_verdict(verdict_code: str) -> EvidenceVerdictCode:
    if verdict_code == "closer":
        return "closer"
    if verdict_code == "few_days":
        return "few_days"
    if verdict_code == "no_clear_difference":
        return "no_clear_difference"
    if verdict_code == "plan_closer":
        return "plan_closer"
    raise ValueError(f"Unsupported evidence verdict code: {verdict_code!r}")


def _verified_history_shortfalls(pack: EvidencePack) -> tuple[PackRefusal, ...]:
    shortfalls: list[PackRefusal] = []
    span_days = (pack.last_day - pack.first_day).days + 1
    if (
        span_days < MIN_PERIOD_DAYS
        or span_days > MAX_PERIOD_DAYS
        or pack.coverage.period_days != span_days
    ):
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.INVALID_PERIOD,
                format_refusal_message(PackRefusalCode.INVALID_PERIOD),
            )
        )

    snapshot_day = pack.generated_at.astimezone(MARKET_ZONE).date()
    if pack.provenance.meter_status == MeterStatus.REALTIME_PROVISIONAL:
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.PROVISIONAL_ONLY,
                format_refusal_message(PackRefusalCode.PROVISIONAL_ONLY),
            )
        )
    elif (
        pack.provenance.meter_status not in _VERIFIED_CUSTOMER_METER_STATUSES
        or not pack.provenance.rechecked_after_review
        or snapshot_day < pack.settlement.review_on
    ):
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.SETTLEMENT_UNVERIFIED,
                format_refusal_message(PackRefusalCode.SETTLEMENT_UNVERIFIED),
            )
        )

    if pack.provenance.live_on_time_days <= 0:
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.NO_LIVE_FORECAST,
                format_refusal_message(PackRefusalCode.NO_LIVE_FORECAST),
            )
        )

    req_days = required_paired_days(max(span_days, MIN_PERIOD_DAYS))
    qualified_live_days = max(0, min(pack.coverage.paired_days, pack.provenance.live_on_time_days))
    if qualified_live_days < req_days:
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                format_refusal_message(
                    PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                    days=qualified_live_days,
                    required_days=req_days,
                ),
                {"days": qualified_live_days, "required_days": req_days},
            )
        )

    req_hours = required_paired_hours(max(0, pack.coverage.expected_hours))
    paired_hours = max(0, pack.coverage.paired_hours)
    if paired_hours < req_hours:
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                format_refusal_message(
                    PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                    hours=paired_hours,
                    required_hours=req_hours,
                ),
                {"hours": paired_hours, "required_hours": req_hours},
            )
        )

    return tuple(shortfalls)


def _unavailable_customer_payload(
    *,
    status: Literal["insufficient_history", "refused"],
    generated_at: datetime,
    plant_name: str | None,
    first_day: date | None,
    last_day: date | None,
    refusals: Sequence[PackRefusal],
) -> CustomerProofUnavailablePayload:
    message = (
        INSUFFICIENT_HISTORY_MESSAGE if status == "insufficient_history" else PROOF_REFUSED_MESSAGE
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "evidence",
        "status": status,
        "generated_at": generated_at.isoformat(),
        "plant_name": plant_name,
        "title": CUSTOMER_PROOF_TITLE,
        "message": message,
        "period": _customer_period_dict(first_day, last_day),
        "refusals": [_customer_refusal_item(item) for item in refusals],
    }


def customer_pack_payload(
    result: EvidencePack | PackRefused | None,
    *,
    generated_at: datetime | None = None,
    plant_name: str | None = None,
    first_day: date | None = None,
    last_day: date | None = None,
) -> CustomerProofPayload:
    """Project an EvidencePack or PackRefused into an allow-listed customer proof DTO.

    Internal workspace fields (tenant_id, workspace_name, region_id, plant_id, is_internal,
    internal Plant.name, operator confirmation references, and raw hourly rows) are never read.
    """
    clean_plant_name = (
        plant_name.strip() if isinstance(plant_name, str) and plant_name.strip() else None
    )
    if result is None:
        moment = generated_at if generated_at is not None else timezone.now()
        return _unavailable_customer_payload(
            status="insufficient_history",
            generated_at=moment,
            plant_name=clean_plant_name,
            first_day=first_day,
            last_day=last_day,
            refusals=(),
        )

    if isinstance(result, PackRefused):
        if result.kind != PackKind.EVIDENCE:
            raise ValueError("Customer proof projection accepts only evidence packs.")
        moment = generated_at if generated_at is not None else result.generated_at
        period_first = result.first_day if result.first_day is not None else first_day
        period_last = result.last_day if result.last_day is not None else last_day
        is_insufficient = not result.refusals or any(
            item.code in INSUFFICIENT_HISTORY_REFUSAL_CODES for item in result.refusals
        )
        return _unavailable_customer_payload(
            status="insufficient_history" if is_insufficient else "refused",
            generated_at=moment,
            plant_name=clean_plant_name,
            first_day=period_first,
            last_day=period_last,
            refusals=result.refusals,
        )

    moment = generated_at if generated_at is not None else result.generated_at
    shortfalls = _verified_history_shortfalls(result)
    if shortfalls:
        return _unavailable_customer_payload(
            status="insufficient_history",
            generated_at=moment,
            plant_name=clean_plant_name,
            first_day=result.first_day,
            last_day=result.last_day,
            refusals=shortfalls,
        )

    prov = result.provenance
    costs_payload = _customer_costs_dict(result.costs)
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "evidence",
        "status": "ready",
        "generated_at": moment.isoformat(),
        "plant_name": clean_plant_name,
        "title": CUSTOMER_PROOF_TITLE,
        "summary": CUSTOMER_PROOF_SUMMARY,
        "period": _customer_period_dict(result.first_day, result.last_day),
        "source_basis": {
            "meter_status": prov.meter_status.value,
            "meter_status_label": METER_STATUS_LABELS[prov.meter_status],
            "meter_last_read_at": (
                prov.meter_last_read_at.isoformat() if prov.meter_last_read_at is not None else None
            ),
            "meter_source": SETTLEMENT_METER_SOURCE,
            "plan_source": FIRST_KGUP_PLAN_SOURCE,
            "cutoff_local": CUTOFF_LOCAL,
            "kgup_deadline_local": KGUP_DEADLINE_LOCAL,
            "live_on_time_days": int(prov.live_on_time_days),
            "live_late_days": int(prov.live_late_days),
            "recalculated_days": int(prov.recalculated_days),
            "missing_forecast_days": int(prov.missing_forecast_days),
        },
        "coverage": {
            "period_days": int(result.coverage.period_days),
            "expected_hours": int(result.coverage.expected_hours),
            "paired_days": int(result.coverage.paired_days),
            "paired_hours": int(result.coverage.paired_hours),
            "coverage_percent": _dec_str(result.coverage.coverage_percent, Decimal("0.1")),
            "declared_stop_hours": int(result.coverage.declared_stop_hours),
            "declared_stop_percent": _dec_str(
                result.coverage.declared_stop_percent, Decimal("0.1")
            ),
            "left_out_counts": _allowlisted_counts(
                result.coverage.left_out_counts, _ALLOWED_LEFT_OUT_REASONS
            ),
        },
        "metrics": {
            "forecast_mae_mwh": _dec_str(result.forecast_mae_mwh),
            "kgup_mae_mwh": _dec_str(result.kgup_mae_mwh),
            "mae_lead_mwh": _dec_str(result.mae_lead_mwh),
            "verdict": _validate_verdict(result.verdict_code),
            "strongest_days": [_customer_day_row_dict(row) for row in result.strongest_days],
            "worst_days": [_customer_day_row_dict(row) for row in result.worst_days],
            "worst_hours": [_customer_hour_row_dict(row) for row in result.worst_hours],
        },
        "costs": costs_payload,
        "settlement": _settlement_dict(result.settlement),
        "disclaimers": {
            "solo_settlement_title": CUSTOMER_PROOF_TITLE,
            "solo_settlement_basis": COST_BASIS_TEXT,
            "error_cost_caveat": ERROR_COST_CAVEAT,
            "cutoff_caveat": CUTOFF_CAVEAT,
            "settlement_calendar_note": SETTLEMENT_CALENDAR_NOTE,
            "meter_notes": verified_meter_notes(prov.meter_status),
            "forecast_notes": forecast_origin_notes(
                live_late_days=prov.live_late_days,
                recalculated_days=prov.recalculated_days,
                missing_days=prov.missing_forecast_days,
            ),
            "non_final_rate_note": costs_payload["non_final_note"],
        },
        "refusals": [],
    }
