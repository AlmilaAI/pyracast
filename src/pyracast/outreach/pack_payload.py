"""Canonical versioned JSON payloads for Evidence Pack, Trial Pack, and Refusals."""

from decimal import Decimal
from typing import Any, TypedDict

from pyracast.outreach.pack_copy import (
    ANNUAL_ENERGY_LABELS,
    CUTOFF_CAVEAT,
    ERROR_COST_CAVEAT,
    FORECAST_ORIGIN_LABELS,
    METER_STATUS_LABELS,
    NON_BINDING_PRICE_NOTE,
    PROVISIONAL_VS_SETTLED_NOTE,
    format_tr_period,
    non_final_rate_note,
    settlement_review_sentence,
)
from pyracast.outreach.pack_metrics import THREE_DECIMALS, TWO_DECIMALS, round_decimal
from pyracast.outreach.pack_types import (
    SCHEMA_VERSION,
    CostSummary,
    DayRankingRow,
    EvidencePack,
    HourRankingRow,
    PackKind,
    PackRefused,
    ProvenanceSummary,
    SettlementCalendar,
    TrialPack,
)


class SettlementCalendarPayload(TypedDict):
    production_month: str
    preliminary_due: str
    final_due: str
    review_on: str


class DayRankingPayload(TypedDict):
    day: str
    hours: int
    actual_mwh: str
    plan_total_error_mwh: str | None
    forecast_total_error_mwh: str
    lead_mwh: str | None
    plan_mae_mwh: str | None
    forecast_mae_mwh: str


class HourRankingPayload(TypedDict):
    day: str
    start: str
    actual_mwh: str
    plan_mwh: str | None
    forecast_mwh: str
    plan_error_mwh: str | None
    forecast_error_mwh: str


def format_decimal(value: Decimal, quantum: Decimal = THREE_DECIMALS) -> str:
    return f"{round_decimal(value, quantum)}"


def format_optional_decimal(value: Decimal | None, quantum: Decimal = THREE_DECIMALS) -> str | None:
    if value is None:
        return None
    return format_decimal(value, quantum)


def settlement_calendar_dict(cal: SettlementCalendar) -> SettlementCalendarPayload:
    return {
        "production_month": f"{cal.production_month:%Y-%m}",
        "preliminary_due": cal.preliminary_due.isoformat(),
        "final_due": cal.final_due.isoformat(),
        "review_on": cal.review_on.isoformat(),
    }


def day_ranking_row_dict(row: DayRankingRow) -> DayRankingPayload:
    return {
        "day": row.day.isoformat(),
        "hours": row.hours,
        "actual_mwh": format_decimal(row.actual_mwh),
        "plan_total_error_mwh": format_optional_decimal(row.plan_total_error_mwh),
        "forecast_total_error_mwh": format_decimal(row.forecast_total_error_mwh),
        "lead_mwh": format_optional_decimal(row.lead_mwh),
        "plan_mae_mwh": format_optional_decimal(row.plan_mae_mwh),
        "forecast_mae_mwh": format_decimal(row.forecast_mae_mwh),
    }


def hour_ranking_row_dict(row: HourRankingRow) -> HourRankingPayload:
    return {
        "day": row.day.isoformat(),
        "start": row.start.isoformat(),
        "actual_mwh": format_decimal(row.actual_mwh),
        "plan_mwh": format_optional_decimal(row.plan_mwh),
        "forecast_mwh": format_decimal(row.forecast_mwh),
        "plan_error_mwh": format_optional_decimal(row.plan_error_mwh),
        "forecast_error_mwh": format_decimal(row.forecast_error_mwh),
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
                "imbalance_tl": format_optional_decimal(costs.forecast.imbalance_tl, TWO_DECIMALS),
                "kupst_tl": format_optional_decimal(costs.forecast.kupst_tl, TWO_DECIMALS),
                "total_tl": format_optional_decimal(costs.forecast.total_tl, TWO_DECIMALS),
            }
            if costs.forecast is not None
            else None
        ),
        "plan": (
            {
                "imbalance_tl": format_optional_decimal(costs.plan.imbalance_tl, TWO_DECIMALS),
                "kupst_tl": format_optional_decimal(costs.plan.kupst_tl, TWO_DECIMALS),
                "total_tl": format_optional_decimal(costs.plan.total_tl, TWO_DECIMALS),
            }
            if costs.plan is not None
            else None
        ),
        "delta_tl": format_optional_decimal(costs.delta_tl, TWO_DECIMALS),
        "any_rate_not_final": costs.any_rate_not_final,
        "non_final_year": costs.non_final_year,
        "quarter_hour_unsupported": costs.quarter_hour_unsupported,
        "has_fixed_support": costs.has_fixed_support,
        "caveat": ERROR_COST_CAVEAT,
        "non_final_note": non_final_rate_note(costs.non_final_year)
        if costs.any_rate_not_final
        else None,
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
            "forecast_mae_mwh": format_optional_decimal(pack.forecast_mae_mwh),
            "kgup_mae_mwh": format_optional_decimal(pack.kgup_mae_mwh),
            "mae_lead_mwh": format_optional_decimal(pack.mae_lead_mwh),
            "verdict": pack.verdict_code,
            "strongest_days": [day_ranking_row_dict(row) for row in pack.strongest_days],
            "worst_days": [day_ranking_row_dict(row) for row in pack.worst_days],
            "worst_hours": [hour_ranking_row_dict(row) for row in pack.worst_hours],
        },
        "costs": _costs_dict(pack.costs),
        "review": {
            **settlement_calendar_dict(pack.settlement),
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
            "forecast_mae_mwh": format_optional_decimal(tr.forecast_mae_mwh),
            "paired_plan_hours": tr.paired_plan_hours,
            "paired_forecast_mae_mwh": format_optional_decimal(tr.paired_forecast_mae_mwh),
            "kgup_mae_mwh": format_optional_decimal(tr.kgup_mae_mwh),
            "worst_day": day_ranking_row_dict(tr.worst_day) if tr.worst_day is not None else None,
            "breakeven": {
                "annual_price_tl": format_optional_decimal(be.annual_price_tl, TWO_DECIMALS),
                "vat_included": be.vat_included,
                "capacity_ac_mw": format_optional_decimal(be.capacity_ac_mw),
                "capacity_dc_mw": format_optional_decimal(be.capacity_dc_mw),
                "capacity_source": be.capacity_source,
                "energy_source": be.energy_source.value,
                "energy_source_label": ANNUAL_ENERGY_LABELS[be.energy_source],
                "annual_energy_mwh": format_optional_decimal(be.annual_energy_mwh),
                "breakeven_tl_per_mwh": format_optional_decimal(
                    be.breakeven_tl_per_mwh, TWO_DECIMALS
                ),
                "energy_period_label": be.energy_period_label,
                "measured_days": be.measured_days,
                "yield_mwh_per_mw": format_optional_decimal(be.yield_mwh_per_mw, TWO_DECIMALS),
                "yield_basis": be.yield_basis,
                "yield_source": be.yield_source,
                "non_binding_note": NON_BINDING_PRICE_NOTE,
            },
        },
        "costs": _costs_dict(pack.costs),
        "review": {
            **settlement_calendar_dict(pack.settlement),
            "is_review_day_reached": pack.is_review_day_reached,
            "protocol_note": settlement_review_sentence(pack.settlement.review_on),
            "cutoff_caveat": CUTOFF_CAVEAT,
        },
        "refusals": [],
    }
