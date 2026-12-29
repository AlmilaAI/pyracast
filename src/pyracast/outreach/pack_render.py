# ruff: noqa: RUF001
"""Server-side printable A4 HTML rendering for Evidence Pack and CFO Trial Approval Pack."""

from typing import Any

from django.template.loader import render_to_string

from pyracast.outreach.departure import local
from pyracast.outreach.pack_copy import (
    ALL_LIVE_FORECASTS_NOTE,
    ANNUAL_ENERGY_LABELS,
    ANNUAL_ENERGY_UNKNOWN_NOTE,
    COST_BASIS_TEXT,
    CUTOFF_CAVEAT,
    ERROR_COST_CAVEAT,
    EVIDENCE_TITLE,
    LATE_FORECASTS_EXCLUDED_NOTE,
    METER_STATUS_DESCRIPTIONS,
    METER_STATUS_LABELS,
    NO_DECLARED_STOPS_NOTE,
    NO_FALLBACK_FILL_NOTE,
    NO_PAIRED_HOURS_NOTE,
    NON_BINDING_PRICE_NOTE,
    PROVISIONAL_VS_SETTLED_NOTE,
    RECHECKED_NOT_CONFIRMED_NOTE,
    REVIEW_REACHED_UNCONFIRMED_NOTE,
    SETTLEMENT_CALENDAR_NOTE,
    SETTLEMENT_ONLY_NOTE,
    TIMEZONE_LABEL,
    TRIAL_INTERIM_TITLE,
    TRIAL_REVIEW_TITLE,
    breakeven_sentence,
    format_tr_date,
    format_tr_datetime,
    format_tr_decimal,
    format_tr_int,
    format_tr_period,
    missed_days_note,
    non_final_rate_note,
    recalculated_note,
    seasonality_warning,
    settlement_review_sentence,
    trial_delivery_sentence,
    vat_note,
)
from pyracast.outreach.pack_types import (
    AnnualEnergySource,
    CostSummary,
    EvidencePack,
    MeterStatus,
    TrialPack,
)


def _cost_context(costs: CostSummary) -> dict[str, Any]:
    if not costs.eligible or costs.forecast is None or costs.plan is None:
        return {
            "available": False,
            "unavailable_note": "Bu dönem için tahmini hata maliyetini hesaplayamadık.",
            "non_final_note": non_final_rate_note(costs.non_final_year)
            if costs.any_rate_not_final
            else "",
        }
    is_partial = costs.priced_hours < costs.total_paired_hours
    return {
        "available": True,
        "basis": COST_BASIS_TEXT,
        "is_partial": is_partial,
        "total_column": "Ara toplam (TL)" if is_partial else "Toplam (TL)",
        "partial_note": (
            "Ara toplam yalnızca hesaplayabildiğimiz "
            f"{format_tr_int(costs.priced_hours)} saati kapsıyor."
            if is_partial
            else ""
        ),
        "priced_ratio": (
            f"{format_tr_int(costs.priced_hours)} / {format_tr_int(costs.total_paired_hours)}"
        ),
        "forecast_imbalance": format_tr_decimal(costs.forecast.imbalance_tl, 2),
        "forecast_kupst": format_tr_decimal(costs.forecast.kupst_tl, 2),
        "forecast_total": format_tr_decimal(costs.forecast.total_tl, 2),
        "plan_imbalance": format_tr_decimal(costs.plan.imbalance_tl, 2),
        "plan_kupst": format_tr_decimal(costs.plan.kupst_tl, 2),
        "plan_total": format_tr_decimal(costs.plan.total_tl, 2),
        "delta": format_tr_decimal(costs.delta_tl, 2) if costs.delta_tl is not None else "",
        "caveat": ERROR_COST_CAVEAT,
        "non_final_note": non_final_rate_note(costs.non_final_year)
        if costs.any_rate_not_final
        else "",
    }


def _forecast_notes(*, live_late_days: int, recalculated_days: int, missing_days: int) -> list[str]:
    notes: list[str] = []
    if recalculated_days > 0:
        notes.append(recalculated_note(recalculated_days))
    if live_late_days > 0:
        notes.append(LATE_FORECASTS_EXCLUDED_NOTE)
    if missing_days > 0:
        notes.append(missed_days_note(missing_days))
    if not notes:
        notes.append(ALL_LIVE_FORECASTS_NOTE)
    return notes


def _meter_notes(status: MeterStatus) -> list[str]:
    notes = [PROVISIONAL_VS_SETTLED_NOTE]
    if status != MeterStatus.REALTIME_PROVISIONAL:
        notes.append(SETTLEMENT_ONLY_NOTE)
        notes.append(NO_FALLBACK_FILL_NOTE)
    if status == MeterStatus.SETTLEMENT_RECHECKED:
        notes.append(RECHECKED_NOT_CONFIRMED_NOTE)
    return notes


def render_evidence_html(pack: EvidencePack) -> str:
    context = {
        "title": EVIDENCE_TITLE,
        "plant_name": pack.plant_name,
        "period_label": format_tr_period(pack.first_day, pack.last_day),
        "generated_at": format_tr_datetime(pack.generated_at),
        "timezone_label": TIMEZONE_LABEL,
        "meter_badge": METER_STATUS_LABELS[pack.provenance.meter_status],
        "meter_source": (
            "EPİAŞ Şeffaflık Platformu, gerçek zamanlı üretim"
            if pack.provenance.meter_status == MeterStatus.REALTIME_PROVISIONAL
            else "EPİAŞ Şeffaflık Platformu, uzlaştırmaya esas veriş miktarı (UEVM)"
        ),
        "forecast_mae": format_tr_decimal(pack.forecast_mae_mwh, 3),
        "kgup_mae": format_tr_decimal(pack.kgup_mae_mwh, 3),
        "paired_days": format_tr_int(pack.coverage.paired_days),
        "paired_hours": format_tr_int(pack.coverage.paired_hours),
        "expected_hours": format_tr_int(pack.coverage.expected_hours),
        "coverage_percent": format_tr_decimal(pack.coverage.coverage_percent, 1),
        "costs": _cost_context(pack.costs),
        "strongest_days": [
            {
                "day": format_tr_date(row.day),
                "hours": row.hours,
                "actual": format_tr_decimal(row.actual_mwh, 3),
                "plan_error": (
                    format_tr_decimal(row.plan_total_error_mwh, 3)
                    if row.plan_total_error_mwh is not None
                    else ""
                ),
                "forecast_error": format_tr_decimal(row.forecast_total_error_mwh, 3),
                "lead": format_tr_decimal(row.lead_mwh, 3) if row.lead_mwh is not None else "",
            }
            for row in pack.strongest_days
        ],
        "worst_days": [
            {
                "day": format_tr_date(row.day),
                "hours": row.hours,
                "actual": format_tr_decimal(row.actual_mwh, 3),
                "plan_mae": (
                    format_tr_decimal(row.plan_mae_mwh, 3) if row.plan_mae_mwh is not None else ""
                ),
                "forecast_mae": format_tr_decimal(row.forecast_mae_mwh, 3),
            }
            for row in pack.worst_days
        ],
        "worst_hours": [
            {
                "day": format_tr_date(row.day),
                "hour": f"{local(row.start):%H.%M}",
                "actual": format_tr_decimal(row.actual_mwh, 3),
                "plan_error": (
                    format_tr_decimal(row.plan_error_mwh, 3)
                    if row.plan_error_mwh is not None
                    else ""
                ),
                "forecast_error": format_tr_decimal(row.forecast_error_mwh, 3),
            }
            for row in pack.worst_hours
        ],
        "cutoff_caveat": CUTOFF_CAVEAT,
        "forecast_notes": _forecast_notes(
            live_late_days=pack.provenance.live_late_days,
            recalculated_days=pack.provenance.recalculated_days,
            missing_days=pack.provenance.missing_forecast_days,
        ),
        "meter_notes": _meter_notes(pack.provenance.meter_status),
    }
    return render_to_string("sales_packs/evidence_pack.html", context)


def render_trial_html(pack: TrialPack) -> str:
    be = pack.breakeven
    tr = pack.trial_run
    title = TRIAL_REVIEW_TITLE if pack.is_review_day_reached else TRIAL_INTERIM_TITLE
    yield_detail = ""
    if be.energy_source == AnnualEnergySource.CAPACITY_YIELD and be.yield_mwh_per_mw is not None:
        if be.yield_basis == "ac" and be.capacity_ac_mw is not None:
            yield_detail = (
                f"{format_tr_decimal(be.capacity_ac_mw, 3)} MWe santral gücü için yılda "
                f"MWe başına {format_tr_decimal(be.yield_mwh_per_mw, 2)} MWh üretim varsaydık."
            )
        else:
            assert be.capacity_dc_mw is not None  # noqa: S101 -- validated by compute_breakeven.
            yield_detail = (
                f"{format_tr_decimal(be.capacity_dc_mw, 3)} MWp panel gücü için yılda "
                f"MWp başına {format_tr_decimal(be.yield_mwh_per_mw, 2)} MWh üretim varsaydık."
            )

    has_breakeven = be.annual_energy_mwh is not None and be.breakeven_tl_per_mwh is not None
    context = {
        "title": title,
        "plant_name": pack.plant_name,
        "period_label": format_tr_period(pack.first_day, pack.last_day),
        "generated_at": format_tr_datetime(pack.generated_at),
        "timezone_label": TIMEZONE_LABEL,
        "meter_badge": METER_STATUS_LABELS[pack.provenance.meter_status],
        "meter_description": METER_STATUS_DESCRIPTIONS[pack.provenance.meter_status],
        "review_unconfirmed_note": (
            REVIEW_REACHED_UNCONFIRMED_NOTE
            if pack.is_review_day_reached
            and pack.provenance.meter_status != MeterStatus.FINAL_CONFIRMED
            else ""
        ),
        "annual_price": format_tr_decimal(be.annual_price_tl, 2),
        "vat_note": vat_note(be.vat_included),
        "capacity_ac": format_tr_decimal(be.capacity_ac_mw, 3) if be.capacity_ac_mw else "",
        "capacity_dc": format_tr_decimal(be.capacity_dc_mw, 3) if be.capacity_dc_mw else "",
        "capacity_source": be.capacity_source,
        "has_breakeven": has_breakeven,
        "annual_mwh": (
            format_tr_decimal(be.annual_energy_mwh, 0) if be.annual_energy_mwh is not None else ""
        ),
        "breakeven_tl_mwh": (
            format_tr_decimal(be.breakeven_tl_per_mwh, 2)
            if be.breakeven_tl_per_mwh is not None
            else ""
        ),
        "breakeven_summary": (
            breakeven_sentence(
                be.annual_price_tl,
                be.vat_included,
                be.annual_energy_mwh,
                be.breakeven_tl_per_mwh,
            )
            if be.annual_energy_mwh is not None and be.breakeven_tl_per_mwh is not None
            else ANNUAL_ENERGY_UNKNOWN_NOTE
        ),
        "energy_source_label": ANNUAL_ENERGY_LABELS[be.energy_source],
        "energy_period_label": be.energy_period_label or "",
        "seasonality_warning": (
            seasonality_warning(be.measured_days)
            if be.energy_source == AnnualEnergySource.ANNUALIZED_MEASURED_PERIOD
            and be.measured_days
            else ""
        ),
        "yield_detail": yield_detail,
        "yield_source": be.yield_source or "",
        "non_binding_note": NON_BINDING_PRICE_NOTE,
        "delivery_sentence": trial_delivery_sentence(
            tr.expected_days, tr.on_time_days, tr.late_days, tr.missed_days
        ),
        "expected_days": format_tr_int(tr.expected_days),
        "on_time_days": format_tr_int(tr.on_time_days),
        "late_days": format_tr_int(tr.late_days),
        "missed_days": format_tr_int(tr.missed_days),
        "recalculated_days": format_tr_int(tr.recalculated_days),
        "declared_stop_hours": format_tr_int(tr.declared_stop_hours),
        "no_stops_note": NO_DECLARED_STOPS_NOTE if tr.declared_stop_hours == 0 else "",
        "paired_days": format_tr_int(tr.paired_days),
        "paired_hours": format_tr_int(tr.paired_hours),
        "expected_hours": format_tr_int(tr.expected_hours),
        "coverage_percent": format_tr_decimal(tr.coverage_percent, 1),
        "has_paired_hours": tr.paired_hours > 0,
        "no_paired_hours_note": NO_PAIRED_HOURS_NOTE,
        "forecast_mae": (
            format_tr_decimal(tr.forecast_mae_mwh, 3) if tr.forecast_mae_mwh is not None else ""
        ),
        "paired_plan_hours": format_tr_int(tr.paired_plan_hours),
        "paired_forecast_mae": (
            format_tr_decimal(tr.paired_forecast_mae_mwh, 3)
            if tr.paired_forecast_mae_mwh is not None
            else ""
        ),
        "kgup_mae": format_tr_decimal(tr.kgup_mae_mwh, 3) if tr.kgup_mae_mwh is not None else "",
        "worst_day_date": format_tr_date(tr.worst_day.day) if tr.worst_day is not None else "",
        "worst_day_mae": (
            format_tr_decimal(tr.worst_day.forecast_mae_mwh, 3) if tr.worst_day is not None else ""
        ),
        "costs": _cost_context(pack.costs),
        "preliminary_date": format_tr_date(pack.settlement.preliminary_due),
        "final_date": format_tr_date(pack.settlement.final_due),
        "review_date": format_tr_date(pack.settlement.review_on),
        "meter_last_read": (
            format_tr_datetime(pack.provenance.meter_last_read_at)
            if pack.provenance.meter_last_read_at is not None
            else ""
        ),
        "settlement_calendar_note": SETTLEMENT_CALENDAR_NOTE,
        "settlement_review_sentence": settlement_review_sentence(pack.settlement.review_on),
        "cutoff_caveat": CUTOFF_CAVEAT,
        "forecast_notes": _forecast_notes(
            live_late_days=pack.provenance.live_late_days,
            recalculated_days=pack.provenance.recalculated_days,
            missing_days=pack.provenance.missing_forecast_days,
        ),
        "meter_notes": _meter_notes(pack.provenance.meter_status),
    }
    return render_to_string("sales_packs/trial_pack.html", context)
