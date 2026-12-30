"""Strict allow-listed customer-safe proof projection for own-plant proof releases."""

import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Literal, TypedDict

from django.utils import timezone

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.outreach.pack_copy import (
    COST_BASIS_TEXT,
    COST_UNAVAILABLE_NOTE,
    CUSTOMER_PROOF_SUMMARY,
    CUSTOMER_PROOF_TITLE,
    CUTOFF_CAVEAT,
    CUTOFF_LOCAL,
    ERROR_COST_CAVEAT,
    EVIDENCE_VERDICT_TEXTS,
    FIRST_KGUP_PLAN_SOURCE,
    FIXED_SUPPORT_COST_NOTE,
    INSUFFICIENT_HISTORY_MESSAGE,
    KGUP_DEADLINE_LOCAL,
    LEFT_OUT_LABELS,
    METER_STATUS_LABELS,
    PROOF_REFUSED_MESSAGE,
    SETTLEMENT_CALENDAR_NOTE,
    SETTLEMENT_METER_SOURCE,
    SOLO_SETTLEMENT_COST_TITLE,
    TIMEZONE_LABEL,
    EvidenceVerdictCode,
    forecast_origin_notes,
    format_customer_refusal_message,
    format_tr_period,
    non_final_rate_note,
    partial_cost_note,
    verified_meter_notes,
)
from pyracast.outreach.pack_guardrails import (
    MAX_PERIOD_DAYS,
    MIN_PAIRED_HOURS,
    MIN_PERIOD_DAYS,
    required_paired_days,
    required_paired_hours,
    settlement_calendar,
)
from pyracast.outreach.pack_metrics import RANK_LIMIT, TWO_DECIMALS
from pyracast.outreach.pack_payload import (
    DayRankingPayload,
    HourRankingPayload,
    SettlementCalendarPayload,
    day_ranking_row_dict,
    format_decimal,
    format_optional_decimal,
    hour_ranking_row_dict,
    settlement_calendar_dict,
)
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
    SettlementCalendar,
)

type CustomerProofStatus = Literal["ready", "insufficient_history", "refused"]

_MAX_HOURS_PER_DAY = 24
_MAX_PLANT_NAME_LENGTH = 200
_ONE_DECIMAL = Decimal("0.1")
_ZERO = Decimal(0)
_HUNDRED = Decimal(100)

DATA_QUALITY_REFUSAL_CODES: frozenset[PackRefusalCode] = frozenset(
    {
        PackRefusalCode.UNSUPPORTED_PLANT,
        PackRefusalCode.CAPACITY_UNKNOWN,
        PackRefusalCode.NO_FIRST_KGUP,
        PackRefusalCode.CLOCK_SHIFT,
        PackRefusalCode.DECLARED_STOPS,
        PackRefusalCode.UNDECLARED_STOP,
        PackRefusalCode.ZERO_RUN_UNVERIFIED,
    }
)

_CASCADING_SHORTFALL_ROOTS: frozenset[PackRefusalCode] = frozenset(
    {
        PackRefusalCode.CLOCK_SHIFT,
        PackRefusalCode.NO_FIRST_KGUP,
    }
)

_CASCADING_SHORTFALL_CODES: frozenset[PackRefusalCode] = frozenset(
    {
        PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
        PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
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
    "ambiguous_ceiling",
    "price_out_of_range",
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


class CustomerReasonCountPayload(TypedDict):
    code: str
    label: str
    count: int


class CustomerProofSourceBasisPayload(TypedDict):
    meter_status: str
    meter_status_label: str
    meter_last_read_at: str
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
    left_out_reasons: list[CustomerReasonCountPayload]


class CustomerProofMetricsPayload(TypedDict):
    forecast_mae_mwh: str
    kgup_mae_mwh: str
    mae_lead_mwh: str
    verdict: EvidenceVerdictCode
    verdict_text: str
    strongest_days: list[DayRankingPayload]
    worst_days: list[DayRankingPayload]
    worst_hours: list[HourRankingPayload]


class CustomerCostScenarioPayload(TypedDict):
    imbalance_tl: str
    kupst_tl: str
    total_tl: str


class CustomerProofCostsPayload(TypedDict):
    title: str
    eligible: bool
    priced_hours: int
    total_paired_hours: int
    is_partial: bool
    unpriced_reasons: list[CustomerReasonCountPayload]
    forecast: CustomerCostScenarioPayload | None
    plan: CustomerCostScenarioPayload | None
    forecast_minus_plan_tl: str | None
    any_rate_not_final: bool
    non_final_year: int | None
    quarter_hour_unsupported: bool
    has_fixed_support: bool
    basis: str | None
    caveat: str | None
    partial_note: str | None
    unavailable_note: str | None
    fixed_support_note: str | None
    non_final_note: str | None


class CustomerProofDisclaimersPayload(TypedDict):
    cutoff_caveat: str
    settlement_calendar_note: str
    meter_notes: list[str]
    forecast_notes: list[str]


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
    settlement: SettlementCalendarPayload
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


def _require_exact_int(
    value: object, field: str, *, minimum: int = 0, maximum: int | None = None
) -> int:
    if type(value) is not int:
        raise ValueError(f"{field} must be an exact int.")
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{field} is out of bounds.")
    return value


def _require_exact_bool(value: object, field: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field} must be an exact bool.")
    return value


def _require_exact_date(value: object, field: str) -> date:
    if type(value) is not date:
        raise ValueError(f"{field} must be an exact date.")
    return value


def _optional_exact_date(value: object, field: str) -> date | None:
    if value is None:
        return None
    return _require_exact_date(value, field)


def _require_aware_datetime(value: object, field: str) -> datetime:
    if type(value) is not datetime:
        raise ValueError(f"{field} must be an exact datetime.")
    if value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware.")
    return value


def _require_finite_decimal(
    value: object,
    field: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
) -> Decimal:
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError(f"{field} must be a finite Decimal.")
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise ValueError(f"{field} is out of bounds.")
    return value


def _optional_finite_decimal(
    value: object, field: str, *, minimum: Decimal | None = None
) -> Decimal | None:
    if value is None:
        return None
    return _require_finite_decimal(value, field, minimum=minimum)


def _sanitize_plant_name(plant_name: object) -> str | None:
    if plant_name is None:
        return None
    if type(plant_name) is not str:
        raise ValueError("plant_name must be an exact str or None.")
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in plant_name):
        raise ValueError("plant_name cannot contain control or format characters.")
    cleaned = " ".join(plant_name.split())
    if not cleaned:
        return None
    if len(cleaned) > _MAX_PLANT_NAME_LENGTH:
        raise ValueError("plant_name exceeds maximum length.")
    return cleaned


def _resolve_moment(
    source_generated_at: datetime, override_generated_at: datetime | None
) -> datetime:
    base = _require_aware_datetime(source_generated_at, "result.generated_at")
    if override_generated_at is None:
        return base
    override = _require_aware_datetime(override_generated_at, "generated_at")
    if override < base:
        raise ValueError("generated_at override cannot precede result.generated_at.")
    return override


def _bounded_detail_int(
    details: Mapping[str, str | int] | None,
    key: str,
    *,
    minimum: int,
    maximum: int,
) -> int | None:
    if not isinstance(details, Mapping):
        return None
    value = details.get(key)
    if type(value) is int and minimum <= value <= maximum:
        return value
    return None


def _period_span_days(first_day: date | None, last_day: date | None) -> int | None:
    if first_day is None or last_day is None or first_day > last_day:
        return None
    return (last_day - first_day).days + 1


def _customer_refusal_message(item: PackRefusal, *, span_days: int | None) -> str:
    valid_span = (
        span_days
        if span_days is not None and MIN_PERIOD_DAYS <= span_days <= MAX_PERIOD_DAYS
        else None
    )
    if item.code == PackRefusalCode.INSUFFICIENT_PAIRED_DAYS:
        min_req_days = required_paired_days(valid_span) if valid_span else MIN_PERIOD_DAYS
        max_req_days = min_req_days if valid_span else MAX_PERIOD_DAYS
        req_days = _bounded_detail_int(
            item.details, "required_days", minimum=min_req_days, maximum=max_req_days
        )
        if req_days is not None:
            days = _bounded_detail_int(item.details, "days", minimum=0, maximum=req_days - 1)
            if days is not None:
                return format_customer_refusal_message(
                    PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                    days=days,
                    required_days=req_days,
                )
        return INSUFFICIENT_HISTORY_MESSAGE

    if item.code == PackRefusalCode.INSUFFICIENT_PAIRED_HOURS:
        max_hours = (valid_span or MAX_PERIOD_DAYS) * _MAX_HOURS_PER_DAY
        req_hours = _bounded_detail_int(
            item.details,
            "required_hours",
            minimum=MIN_PAIRED_HOURS,
            maximum=max_hours,
        )
        if req_hours is not None:
            hours = _bounded_detail_int(item.details, "hours", minimum=0, maximum=req_hours - 1)
            if hours is not None:
                return format_customer_refusal_message(
                    PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                    hours=hours,
                    required_hours=req_hours,
                )
        return INSUFFICIENT_HISTORY_MESSAGE

    return format_customer_refusal_message(item.code)


def _is_permanent_invalid_period(
    refusals: Sequence[PackRefusal],
    *,
    first_day: date | None,
    last_day: date | None,
) -> bool:
    if (
        first_day is not None
        and last_day is not None
        and (first_day > last_day or (last_day - first_day).days + 1 > MAX_PERIOD_DAYS)
    ):
        return True
    return any(
        item.code == PackRefusalCode.INVALID_PERIOD
        and isinstance(item.details, Mapping)
        and type(raw_days := item.details.get("days")) is int
        and raw_days > MAX_PERIOD_DAYS
        for item in refusals
    )


def _classify_and_filter_refusals(
    refusals: Sequence[PackRefusal],
    *,
    first_day: date | None,
    last_day: date | None,
) -> tuple[Literal["insufficient_history", "refused"], list[CustomerProofRefusalItemPayload]]:
    for item in refusals:
        if not isinstance(item, PackRefusal) or type(item.code) is not PackRefusalCode:
            raise ValueError(f"Unsupported pack refusal item: {item!r}")

    codes = {item.code for item in refusals}
    has_permanent_refusal = bool(codes & DATA_QUALITY_REFUSAL_CODES) or (
        PackRefusalCode.INVALID_PERIOD in codes
        and _is_permanent_invalid_period(refusals, first_day=first_day, last_day=last_day)
    )
    status: Literal["insufficient_history", "refused"] = (
        "refused" if has_permanent_refusal else "insufficient_history"
    )

    drop_cascading = bool(codes & _CASCADING_SHORTFALL_ROOTS)
    span_days = _period_span_days(first_day, last_day)
    projected: list[CustomerProofRefusalItemPayload] = [
        {
            "code": item.code.value,
            "message": _customer_refusal_message(item, span_days=span_days),
        }
        for item in refusals
        if not (drop_cascading and item.code in _CASCADING_SHORTFALL_CODES)
    ]
    return status, projected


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


def _allowlisted_reasons(
    raw: object,
    allowed_keys: tuple[str, ...],
    *,
    max_total: int,
    field: str,
) -> list[CustomerReasonCountPayload]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{field} must be a mapping.")
    items: list[CustomerReasonCountPayload] = []
    running_total = 0
    for key in allowed_keys:
        if key not in raw:
            continue
        count = _require_exact_int(raw[key], f"{field}[{key!r}]", minimum=0, maximum=max_total)
        running_total += count
        if running_total > max_total:
            raise ValueError(f"{field} sum exceeds available excluded hours.")
        if count > 0:
            items.append({"code": key, "label": LEFT_OUT_LABELS[key], "count": count})
    return items


def _validate_day_row(row: DayRankingRow, *, first_day: date, last_day: date) -> None:
    day = _require_exact_date(row.day, "day_row.day")
    if day < first_day or day > last_day:
        raise ValueError("day_row.day is outside pack period.")
    _require_exact_int(row.hours, "day_row.hours", minimum=1, maximum=_MAX_HOURS_PER_DAY)
    _require_finite_decimal(row.actual_mwh, "day_row.actual_mwh", minimum=_ZERO)
    _optional_finite_decimal(
        row.plan_total_error_mwh, "day_row.plan_total_error_mwh", minimum=_ZERO
    )
    _require_finite_decimal(
        row.forecast_total_error_mwh, "day_row.forecast_total_error_mwh", minimum=_ZERO
    )
    _optional_finite_decimal(row.lead_mwh, "day_row.lead_mwh")
    _optional_finite_decimal(row.plan_mae_mwh, "day_row.plan_mae_mwh", minimum=_ZERO)
    _require_finite_decimal(row.forecast_mae_mwh, "day_row.forecast_mae_mwh", minimum=_ZERO)


def _validate_hour_row(row: HourRankingRow, *, first_day: date, last_day: date) -> None:
    day = _require_exact_date(row.day, "hour_row.day")
    if day < first_day or day > last_day:
        raise ValueError("hour_row.day is outside pack period.")
    _require_aware_datetime(row.start, "hour_row.start")
    _require_finite_decimal(row.actual_mwh, "hour_row.actual_mwh", minimum=_ZERO)
    _optional_finite_decimal(row.plan_mwh, "hour_row.plan_mwh", minimum=_ZERO)
    _require_finite_decimal(row.forecast_mwh, "hour_row.forecast_mwh", minimum=_ZERO)
    _optional_finite_decimal(row.plan_error_mwh, "hour_row.plan_error_mwh", minimum=_ZERO)
    _require_finite_decimal(row.forecast_error_mwh, "hour_row.forecast_error_mwh", minimum=_ZERO)


def _validate_verdict(verdict_code: object) -> EvidenceVerdictCode:
    if type(verdict_code) is str:
        if verdict_code == "closer":
            return "closer"
        if verdict_code == "few_days":
            return "few_days"
        if verdict_code == "no_clear_difference":
            return "no_clear_difference"
        if verdict_code == "plan_closer":
            return "plan_closer"
    raise ValueError(f"Unsupported evidence verdict code: {verdict_code!r}")


def _validate_settlement_struct(cal: SettlementCalendar) -> None:
    _require_exact_date(cal.production_month, "settlement.production_month")
    _require_exact_date(cal.preliminary_due, "settlement.preliminary_due")
    _require_exact_date(cal.final_due, "settlement.final_due")
    _require_exact_date(cal.review_on, "settlement.review_on")


def _validate_cost_scenario(
    totals: CostScenarioTotals | None, field: str
) -> CustomerCostScenarioPayload | None:
    if totals is None:
        return None
    imb = _require_finite_decimal(totals.imbalance_tl, f"{field}.imbalance_tl")
    kupst = _require_finite_decimal(totals.kupst_tl, f"{field}.kupst_tl")
    total = _require_finite_decimal(totals.total_tl, f"{field}.total_tl")
    return {
        "imbalance_tl": format_decimal(imb, TWO_DECIMALS),
        "kupst_tl": format_decimal(kupst, TWO_DECIMALS),
        "total_tl": format_decimal(total, TWO_DECIMALS),
    }


def _customer_costs_dict(
    costs: CostSummary,
    *,
    paired_hours: int,
    first_day: date,
    last_day: date,
) -> CustomerProofCostsPayload:
    eligible = _require_exact_bool(costs.eligible, "costs.eligible")
    any_rate_not_final = _require_exact_bool(costs.any_rate_not_final, "costs.any_rate_not_final")
    quarter_hour = _require_exact_bool(
        costs.quarter_hour_unsupported, "costs.quarter_hour_unsupported"
    )
    has_fixed_support = _require_exact_bool(costs.has_fixed_support, "costs.has_fixed_support")

    total_paired = _require_exact_int(
        costs.total_paired_hours, "costs.total_paired_hours", minimum=0, maximum=paired_hours
    )
    if total_paired != paired_hours:
        raise ValueError("costs.total_paired_hours must match coverage.paired_hours.")
    priced_hours = _require_exact_int(
        costs.priced_hours,
        "costs.priced_hours",
        minimum=0,
        maximum=total_paired if eligible else 0,
    )

    has_scenarios = priced_hours > 0
    if (
        (costs.forecast is not None) != has_scenarios
        or (costs.plan is not None) != has_scenarios
        or (costs.delta_tl is not None) != has_scenarios
    ):
        raise ValueError("costs scenario totals must be present iff priced_hours > 0.")

    forecast_payload = _validate_cost_scenario(costs.forecast, "costs.forecast")
    plan_payload = _validate_cost_scenario(costs.plan, "costs.plan")
    diff_tl = _optional_finite_decimal(costs.delta_tl, "costs.delta_tl")

    year: int | None = None
    if costs.non_final_year is not None:
        year = _require_exact_int(
            costs.non_final_year,
            "costs.non_final_year",
            minimum=first_day.year,
            maximum=last_day.year,
        )

    is_partial = 0 < priced_hours < total_paired
    unpriced_reasons = _allowlisted_reasons(
        costs.unpriced_by_reason,
        _ALLOWED_UNPRICED_REASONS,
        max_total=total_paired - priced_hours,
        field="costs.unpriced_by_reason",
    )

    return {
        "title": SOLO_SETTLEMENT_COST_TITLE,
        "eligible": eligible,
        "priced_hours": priced_hours,
        "total_paired_hours": total_paired,
        "is_partial": is_partial,
        "unpriced_reasons": unpriced_reasons,
        "forecast": forecast_payload,
        "plan": plan_payload,
        "forecast_minus_plan_tl": format_optional_decimal(diff_tl, TWO_DECIMALS),
        "any_rate_not_final": any_rate_not_final,
        "non_final_year": year,
        "quarter_hour_unsupported": quarter_hour,
        "has_fixed_support": has_fixed_support,
        "basis": COST_BASIS_TEXT if has_scenarios else None,
        "caveat": ERROR_COST_CAVEAT if has_scenarios else None,
        "partial_note": partial_cost_note(priced_hours) if is_partial else None,
        "unavailable_note": None if has_scenarios else COST_UNAVAILABLE_NOTE,
        "fixed_support_note": FIXED_SUPPORT_COST_NOTE if has_fixed_support else None,
        "non_final_note": non_final_rate_note(year) if any_rate_not_final else None,
    }


def _validate_pack_invariants(
    pack: EvidencePack,
) -> tuple[int, SettlementCalendar | PackRefusal]:
    first_day = _require_exact_date(pack.first_day, "pack.first_day")
    last_day = _require_exact_date(pack.last_day, "pack.last_day")
    if first_day > last_day:
        raise ValueError("pack.first_day cannot exceed pack.last_day.")
    span_days = (last_day - first_day).days + 1

    pack_generated_at = _require_aware_datetime(pack.generated_at, "pack.generated_at")
    _validate_settlement_struct(pack.settlement)
    expected_cal = settlement_calendar(last_day)
    if isinstance(expected_cal, SettlementCalendar) and pack.settlement != expected_cal:
        raise ValueError("pack.settlement does not match canonical settlement calendar.")

    prov = pack.provenance
    if type(prov.meter_status) is not MeterStatus:
        raise ValueError("provenance.meter_status must be a MeterStatus enum.")
    _require_exact_bool(prov.rechecked_after_review, "provenance.rechecked_after_review")
    if prov.meter_last_read_at is not None:
        last_read = _require_aware_datetime(
            prov.meter_last_read_at, "provenance.meter_last_read_at"
        )
        if last_read > pack_generated_at:
            raise ValueError("provenance.meter_last_read_at cannot exceed pack.generated_at.")

    live_on_time = _require_exact_int(
        prov.live_on_time_days, "provenance.live_on_time_days", minimum=0, maximum=span_days
    )
    live_late = _require_exact_int(
        prov.live_late_days, "provenance.live_late_days", minimum=0, maximum=span_days
    )
    _require_exact_int(
        prov.recalculated_days, "provenance.recalculated_days", minimum=0, maximum=span_days
    )
    missing_days = _require_exact_int(
        prov.missing_forecast_days,
        "provenance.missing_forecast_days",
        minimum=0,
        maximum=span_days,
    )
    if live_on_time + live_late + missing_days > span_days:
        raise ValueError("provenance forecast day counts exceed period span.")

    cov = pack.coverage
    period_days = _require_exact_int(cov.period_days, "coverage.period_days", minimum=1)
    if period_days != span_days:
        raise ValueError("coverage.period_days must equal period span.")
    expected_hours = _require_exact_int(
        cov.expected_hours,
        "coverage.expected_hours",
        minimum=0,
        maximum=span_days * _MAX_HOURS_PER_DAY,
    )
    if not isinstance(pack.hours, tuple) or len(pack.hours) != expected_hours:
        raise ValueError("coverage.expected_hours must match len(pack.hours).")
    paired_hours = _require_exact_int(
        cov.paired_hours, "coverage.paired_hours", minimum=0, maximum=expected_hours
    )
    paired_days = _require_exact_int(
        cov.paired_days, "coverage.paired_days", minimum=0, maximum=live_on_time
    )
    if (paired_days > 0 and paired_hours == 0) or (paired_hours > 0 and live_on_time == 0):
        raise ValueError("coverage paired_days/paired_hours contradict live_on_time_days.")
    _require_exact_int(
        cov.declared_stop_hours,
        "coverage.declared_stop_hours",
        minimum=0,
        maximum=expected_hours,
    )
    _require_finite_decimal(
        cov.coverage_percent, "coverage.coverage_percent", minimum=_ZERO, maximum=_HUNDRED
    )
    _require_finite_decimal(
        cov.declared_stop_percent,
        "coverage.declared_stop_percent",
        minimum=_ZERO,
        maximum=_HUNDRED,
    )

    _require_finite_decimal(pack.forecast_mae_mwh, "pack.forecast_mae_mwh", minimum=_ZERO)
    _require_finite_decimal(pack.kgup_mae_mwh, "pack.kgup_mae_mwh", minimum=_ZERO)
    _require_finite_decimal(pack.mae_lead_mwh, "pack.mae_lead_mwh")

    if (
        not isinstance(pack.strongest_days, tuple)
        or len(pack.strongest_days) > RANK_LIMIT
        or not isinstance(pack.worst_days, tuple)
        or len(pack.worst_days) > RANK_LIMIT
        or not isinstance(pack.worst_hours, tuple)
        or len(pack.worst_hours) > RANK_LIMIT
    ):
        raise ValueError("Ranking collections must be tuples bounded by RANK_LIMIT.")
    for day_row in (*pack.strongest_days, *pack.worst_days):
        _validate_day_row(day_row, first_day=first_day, last_day=last_day)
    for hour_row in pack.worst_hours:
        _validate_hour_row(hour_row, first_day=first_day, last_day=last_day)

    return span_days, expected_cal


def _verified_history_shortfalls(
    pack: EvidencePack,
    *,
    span_days: int,
    expected_cal: SettlementCalendar | PackRefusal,
) -> tuple[PackRefusal, ...]:
    shortfalls: list[PackRefusal] = []
    if span_days < MIN_PERIOD_DAYS or span_days > MAX_PERIOD_DAYS:
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.INVALID_PERIOD,
                format_customer_refusal_message(PackRefusalCode.INVALID_PERIOD),
                {"days": span_days},
            )
        )

    prov = pack.provenance
    if isinstance(expected_cal, PackRefusal):
        shortfalls.append(expected_cal)
    else:
        review_start = datetime.combine(expected_cal.review_on, time(), MARKET_ZONE).astimezone(UTC)
        if prov.meter_status == MeterStatus.REALTIME_PROVISIONAL:
            shortfalls.append(
                PackRefusal(
                    PackRefusalCode.PROVISIONAL_ONLY,
                    format_customer_refusal_message(PackRefusalCode.PROVISIONAL_ONLY),
                )
            )
        elif (
            prov.meter_status not in _VERIFIED_CUSTOMER_METER_STATUSES
            or prov.rechecked_after_review is not True
            or pack.generated_at < review_start
            or prov.meter_last_read_at is None
            or prov.meter_last_read_at < review_start
        ):
            shortfalls.append(
                PackRefusal(
                    PackRefusalCode.SETTLEMENT_UNVERIFIED,
                    format_customer_refusal_message(PackRefusalCode.SETTLEMENT_UNVERIFIED),
                )
            )

    if prov.live_on_time_days <= 0:
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.NO_LIVE_FORECAST,
                format_customer_refusal_message(PackRefusalCode.NO_LIVE_FORECAST),
            )
        )

    if MIN_PERIOD_DAYS <= span_days <= MAX_PERIOD_DAYS:
        req_days = required_paired_days(span_days)
        if pack.coverage.paired_days < req_days:
            shortfalls.append(
                PackRefusal(
                    PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                    format_customer_refusal_message(
                        PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                        days=pack.coverage.paired_days,
                        required_days=req_days,
                    ),
                    {"days": pack.coverage.paired_days, "required_days": req_days},
                )
            )

    req_hours = required_paired_hours(pack.coverage.expected_hours)
    if pack.coverage.paired_hours < req_hours:
        shortfalls.append(
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                format_customer_refusal_message(
                    PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                    hours=pack.coverage.paired_hours,
                    required_hours=req_hours,
                ),
                {"hours": pack.coverage.paired_hours, "required_hours": req_hours},
            )
        )

    return tuple(shortfalls)


def _unavailable_customer_payload(
    *,
    generated_at: datetime,
    plant_name: str | None,
    first_day: date | None,
    last_day: date | None,
    refusals: Sequence[PackRefusal],
) -> CustomerProofUnavailablePayload:
    status, projected_refusals = _classify_and_filter_refusals(
        refusals, first_day=first_day, last_day=last_day
    )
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
        "refusals": projected_refusals,
    }


def customer_pack_payload(
    result: EvidencePack | PackRefused | None,
    *,
    generated_at: datetime | None = None,
    plant_name: str | None = None,
    first_day: date | None = None,
    last_day: date | None = None,
) -> CustomerProofPayload:
    """Project an EvidencePack or PackRefused into a strict allow-listed customer proof DTO.

    Internal workspace fields (tenant_id, workspace_name, region_id, plant_id, is_internal,
    internal Plant.name, operator confirmation references, and raw hourly rows) are never read.
    Callers providing `plant_name` must source it from the public EIC directory or the
    requester's own workspace plant — never from an internal workspace Plant record.
    """
    clean_plant_name = _sanitize_plant_name(plant_name)
    opt_first = _optional_exact_date(first_day, "first_day")
    opt_last = _optional_exact_date(last_day, "last_day")

    if result is None:
        moment = (
            _require_aware_datetime(generated_at, "generated_at")
            if generated_at is not None
            else timezone.now()
        )
        return _unavailable_customer_payload(
            generated_at=moment,
            plant_name=clean_plant_name,
            first_day=opt_first,
            last_day=opt_last,
            refusals=(),
        )

    if isinstance(result, PackRefused):
        if type(result.kind) is not PackKind or result.kind != PackKind.EVIDENCE:
            raise ValueError("Customer proof projection accepts only evidence packs.")
        moment = _resolve_moment(result.generated_at, generated_at)
        ref_first = _optional_exact_date(result.first_day, "result.first_day")
        ref_last = _optional_exact_date(result.last_day, "result.last_day")
        period_first = ref_first if ref_first is not None else opt_first
        period_last = ref_last if ref_last is not None else opt_last
        if not isinstance(result.refusals, tuple):
            raise ValueError("result.refusals must be a tuple.")
        return _unavailable_customer_payload(
            generated_at=moment,
            plant_name=clean_plant_name,
            first_day=period_first,
            last_day=period_last,
            refusals=result.refusals,
        )

    if not isinstance(result, EvidencePack):
        raise ValueError("Unsupported result type for customer proof projection.")

    moment = _resolve_moment(result.generated_at, generated_at)
    span_days, expected_cal = _validate_pack_invariants(result)
    verdict = _validate_verdict(result.verdict_code)
    left_out_reasons = _allowlisted_reasons(
        result.coverage.left_out_counts,
        _ALLOWED_LEFT_OUT_REASONS,
        max_total=result.coverage.expected_hours - result.coverage.paired_hours,
        field="coverage.left_out_counts",
    )
    costs_payload = _customer_costs_dict(
        result.costs,
        paired_hours=result.coverage.paired_hours,
        first_day=result.first_day,
        last_day=result.last_day,
    )

    shortfalls = _verified_history_shortfalls(
        result, span_days=span_days, expected_cal=expected_cal
    )
    if shortfalls:
        return _unavailable_customer_payload(
            generated_at=moment,
            plant_name=clean_plant_name,
            first_day=result.first_day,
            last_day=result.last_day,
            refusals=shortfalls,
        )

    prov = result.provenance
    assert prov.meter_last_read_at is not None  # noqa: S101 -- verified by _verified_history_shortfalls.
    positive_strongest = [
        day_ranking_row_dict(row)
        for row in result.strongest_days
        if row.lead_mwh is not None and row.lead_mwh > _ZERO
    ]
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
            "meter_last_read_at": prov.meter_last_read_at.isoformat(),
            "meter_source": SETTLEMENT_METER_SOURCE,
            "plan_source": FIRST_KGUP_PLAN_SOURCE,
            "cutoff_local": CUTOFF_LOCAL,
            "kgup_deadline_local": KGUP_DEADLINE_LOCAL,
            "live_on_time_days": prov.live_on_time_days,
            "live_late_days": prov.live_late_days,
            "recalculated_days": prov.recalculated_days,
            "missing_forecast_days": prov.missing_forecast_days,
        },
        "coverage": {
            "period_days": result.coverage.period_days,
            "expected_hours": result.coverage.expected_hours,
            "paired_days": result.coverage.paired_days,
            "paired_hours": result.coverage.paired_hours,
            "coverage_percent": format_decimal(result.coverage.coverage_percent, _ONE_DECIMAL),
            "declared_stop_hours": result.coverage.declared_stop_hours,
            "declared_stop_percent": format_decimal(
                result.coverage.declared_stop_percent, _ONE_DECIMAL
            ),
            "left_out_reasons": left_out_reasons,
        },
        "metrics": {
            "forecast_mae_mwh": format_decimal(result.forecast_mae_mwh),
            "kgup_mae_mwh": format_decimal(result.kgup_mae_mwh),
            "mae_lead_mwh": format_decimal(result.mae_lead_mwh),
            "verdict": verdict,
            "verdict_text": EVIDENCE_VERDICT_TEXTS[verdict],
            "strongest_days": positive_strongest,
            "worst_days": [day_ranking_row_dict(row) for row in result.worst_days],
            "worst_hours": [hour_ranking_row_dict(row) for row in result.worst_hours],
        },
        "costs": costs_payload,
        "settlement": settlement_calendar_dict(result.settlement),
        "disclaimers": {
            "cutoff_caveat": CUTOFF_CAVEAT,
            "settlement_calendar_note": SETTLEMENT_CALENDAR_NOTE,
            "meter_notes": verified_meter_notes(prov.meter_status),
            "forecast_notes": forecast_origin_notes(
                live_late_days=prov.live_late_days,
                recalculated_days=prov.recalculated_days,
                missing_days=prov.missing_forecast_days,
            ),
        },
        "refusals": [],
    }
