# ruff: noqa: RUF001
"""Confidentiality, validation, readiness, and honesty tests for customer proof projection."""

from __future__ import annotations

import html as html_lib
import json
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.forecast_method.contract import Member
from pyracast.openmeteo.series import Model
from pyracast.outage_engine.stops import ENGINE_VERSION as STOP_ENGINE
from pyracast.outreach.customer_proof_payload import (
    CustomerProofPayload,
    customer_pack_payload,
)
from pyracast.outreach.customer_proof_render import render_customer_proof_html
from pyracast.outreach.pack_copy import (
    ALL_LIVE_FORECASTS_NOTE,
    COST_BASIS_TEXT,
    COST_UNAVAILABLE_NOTE,
    CUSTOMER_PROOF_SUMMARY,
    CUSTOMER_PROOF_TITLE,
    CUTOFF_CAVEAT,
    ERROR_COST_CAVEAT,
    EVIDENCE_VERDICT_TEXTS,
    FIRST_KGUP_PLAN_SOURCE,
    FIXED_SUPPORT_COST_NOTE,
    INSUFFICIENT_HISTORY_MESSAGE,
    LEFT_OUT_LABELS,
    PROOF_REFUSED_MESSAGE,
    RECHECKED_NOT_CONFIRMED_NOTE,
    SETTLEMENT_CALENDAR_NOTE,
    SETTLEMENT_METER_SOURCE,
    SOLO_SETTLEMENT_COST_TITLE,
    TIMEZONE_LABEL,
    VERIFIED_SETTLEMENT_ONLY_NOTE,
    breakeven_sentence,
    forecast_origin_notes,
    format_customer_refusal_message,
    format_refusal_message,
    format_tr_date,
    format_tr_datetime,
    format_tr_decimal,
    format_tr_int,
    format_tr_period,
    late_forecasts_note,
    missed_days_note,
    non_final_rate_note,
    partial_cost_note,
    recalculated_note,
    seasonality_warning,
    settlement_review_sentence,
    trial_delivery_sentence,
    vat_note,
    verified_meter_notes,
)
from pyracast.outreach.pack_guardrails import (
    evaluate_evidence_guardrails,
    settlement_calendar,
    validate_period,
)
from pyracast.outreach.pack_metrics import (
    compute_coverage,
    compute_paired_mae,
    evidence_verdict,
    rank_days_and_hours,
)
from pyracast.outreach.pack_payload import (
    evidence_pack_payload,
    refusal_payload,
    trial_pack_payload,
)
from pyracast.outreach.pack_render import render_evidence_html, render_trial_html
from pyracast.outreach.pack_types import (
    AnnualEnergySource,
    BreakevenSummary,
    CostScenarioTotals,
    CostSummary,
    DayRankingRow,
    EvidencePack,
    ForecastOrigin,
    HourRankingRow,
    MeterStatus,
    PackHour,
    PackKind,
    PackRefusal,
    PackRefusalCode,
    PackRefused,
    PackScope,
    ProvenanceSummary,
    SettlementCalendar,
    TrialPack,
    TrialRunSummary,
)
from pyracast.outreach.proof_preview import Mapping, Preview, Selection
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS

FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "tenant_id",
        "workspace_name",
        "region_id",
        "plant_id",
        "is_internal",
        "scope",
        "final_confirmation_ref",
        "power_out_mwp",
        "power_out_unknown",
        "false_zero",
        "clock_shifted",
        "forecast_available_at",
        "delta_tl",
        "operator_id",
        "recorded_by_id",
        "reviewed_by_id",
        "notes",
        "available_at",
        "content_sha256",
        "retrieved_at",
        "snapshot_id",
        "algorithm_version",
        "api_key",
        "authorization_reference",
        "authorized_by_id",
        "encrypted_api_key",
        "external_account_id",
        "file_metadata",
        "provider_account_id",
        "raw_payload",
        "raw_payload_capacity_kw",
        "site_id",
        "source_binding_id",
        "source_name",
        "source_reference",
        "stages",
        "today_issue",
        "today_issue_id",
    }
)

CANARY_TOKENS: tuple[str, ...] = (
    "987651",
    "987652",
    "987653",
    "99.888",
    "ST1-INTERNAL",
    "ST1_CANARY",
    "st1_secret",
    "operator-zerrin",
    "zq-handle",
    "OP-42",
    "/mnt/",
    "/srv/",
    "pys-check.pdf",
    "CANARY-CUTOFF",
    "CANARY-DEADLINE",
    "INTERNAL-REFUSAL-NOTE",
)


class _PoisonInt(int):
    def __format__(self, format_spec: str) -> str:
        return "Solcast 987651"

    def __str__(self) -> str:
        return "Solcast 987651"


class _PoisonDate(date):
    def isoformat(self) -> str:
        return "ST1-INTERNAL 987651"


class _PoisonStr(str):
    pass


def _normalize_tokens(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    unmarked = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"[\W_]+", " ", unmarked.replace("\N{LATIN SMALL LETTER DOTLESS I}", "i")).strip()


WEATHER_PROVIDER_TOKENS: tuple[str, ...] = tuple(
    sorted(
        {
            _normalize_tokens(name)
            for name in (
                "Open-Meteo",
                "openmeteo",
                "Solcast",
                "DWD",
                "MTG",
                "ICON",
                "GFS",
                "IFS",
                "AIFS",
                "ECMWF",
                "NOAA",
                "NCEP",
                "Met Office",
                "WeatherNext",
                "open blend",
                "Open Blend v6",
                "Open Blend v7",
                "dwd_mtg_open_meteo",
                "DWD satellite radiation",
                "frozen-reference-derating-v1",
                STOP_ENGINE,
                *[member.value for member in Member],
                *[model.value for model in Model],
                *[domain for model in Model for domain in model.domains],
                *[domain for model in Model for domain in model.run_refusal_domains],
                *CENTRE_VERSIONS,
            )
        }
    )
)


def _walk_keys(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _walk_keys(value)
    elif isinstance(node, list | tuple):
        for item in node:
            yield from _walk_keys(item)


def _walk_values(node: Any) -> Iterator[Any]:
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk_values(value)
    elif isinstance(node, list | tuple):
        for item in node:
            yield from _walk_values(item)
    else:
        yield node


def _assert_customer_safe(payload: CustomerProofPayload) -> None:
    assert "hours" not in payload
    keys = set(_walk_keys(payload))
    assert keys.isdisjoint(FORBIDDEN_KEYS), keys & FORBIDDEN_KEYS

    encoded = json.dumps(payload, ensure_ascii=False)
    for canary in CANARY_TOKENS:
        assert canary not in encoded, canary

    for value in _walk_values(payload):
        assert value not in (987651, 987652, 987653)
        if isinstance(value, str):
            padded = f" {_normalize_tokens(value)} "
            leaked_providers = [
                provider for provider in WEATHER_PROVIDER_TOKENS if f" {provider} " in padded
            ]
            assert leaked_providers == [], (value, leaked_providers)


def _make_hour(
    day: date,
    hour_local: int,
    *,
    actual: str | None = "10.000",
    plan: str | None = "11.200",
    forecast: str | None = "10.300",
    origin: ForecastOrigin = ForecastOrigin.LIVE_ON_TIME,
    meter_status: MeterStatus | None = MeterStatus.SETTLEMENT_RECHECKED,
    declared_stop: bool = False,
    power_out_mwp: str | None = None,
    clock_shifted: bool = False,
    left_out_reason: str | None = None,
) -> PackHour:
    start = datetime.combine(day, time(hour_local), MARKET_ZONE).astimezone(UTC)
    return PackHour(
        day=day,
        start=start,
        end=start + timedelta(hours=1),
        actual_mwh=Decimal(actual) if actual is not None else None,
        plan_mwh=Decimal(plan) if plan is not None else None,
        forecast_mwh=Decimal(forecast) if forecast is not None else None,
        forecast_available_at=start - timedelta(hours=24) if forecast is not None else None,
        forecast_origin=origin,
        meter_status=meter_status,
        declared_stop=declared_stop,
        power_out_mwp=Decimal(power_out_mwp) if power_out_mwp is not None else None,
        power_out_unknown=False,
        curtailed=False,
        dispatch=False,
        false_zero=False,
        clock_shifted=clock_shifted,
        left_out_reason=left_out_reason,
    )


def _january_2027_hours(*, plan_closer: bool = False) -> tuple[PackHour, ...]:
    hours: list[PackHour] = []
    for day_num in range(1, 32):
        day = date(2027, 1, day_num)
        for hour_local in range(8, 17):
            # Leave out 4 hours on Jan 10 (no_plan) so expected_hours - paired_hours == 4.
            if day_num == 10 and hour_local in (8, 9, 10, 11):
                hours.append(
                    _make_hour(
                        day,
                        hour_local,
                        plan=None,
                        left_out_reason="no_plan",
                        power_out_mwp="99.888",
                    )
                )
                continue
            if plan_closer:
                plan_val = "10.100"
                fc_val = "12.400" if day_num in (4, 12, 23) else "10.900"
            else:
                plan_val = "12.500" if day_num in (3, 11, 19) else "11.200"
                fc_val = "11.800" if day_num == 15 and hour_local == 12 else "10.250"
            hours.append(
                _make_hour(
                    day,
                    hour_local,
                    actual="10.000",
                    plan=plan_val,
                    forecast=fc_val,
                    power_out_mwp="99.888",
                )
            )
    return tuple(hours)


def _settled_january_2027_pack(
    *,
    plan_closer: bool = False,
    meter_status: MeterStatus = MeterStatus.SETTLEMENT_RECHECKED,
) -> EvidencePack:
    first_day = date(2027, 1, 1)
    last_day = date(2027, 1, 31)
    cal = settlement_calendar(last_day)
    assert isinstance(cal, SettlementCalendar)
    assert cal.review_on == date(2027, 2, 16)

    hours = _january_2027_hours(plan_closer=plan_closer)
    coverage = compute_coverage(hours, period_days=31)
    polluted_coverage = replace(
        coverage,
        left_out_counts={
            **coverage.left_out_counts,
            "late_forecast": 0,
            "tenant_id": 987651,
            "st1_secret_reason": 9,
        },
    )
    fc_mae, kgup_mae, lead_mae = compute_paired_mae(hours)
    strongest, worst_days, worst_hours = rank_days_and_hours(hours)
    verdict = evidence_verdict(hours)

    generated_at = datetime(2027, 2, 16, 10, 30, tzinfo=MARKET_ZONE).astimezone(UTC)
    last_read = datetime(2027, 2, 16, 8, 15, tzinfo=MARKET_ZONE).astimezone(UTC)

    if plan_closer:
        fc_cost = CostScenarioTotals(Decimal("84200.50"), Decimal("12300.25"), Decimal("96500.75"))
        plan_cost = CostScenarioTotals(Decimal("69000.00"), Decimal("9050.00"), Decimal("78050.00"))
        delta_tl = Decimal("18450.75")
    else:
        fc_cost = CostScenarioTotals(Decimal("61200.00"), Decimal("8100.00"), Decimal("69300.00"))
        plan_cost = CostScenarioTotals(
            Decimal("79500.00"), Decimal("11200.00"), Decimal("90700.00")
        )
        delta_tl = Decimal("-21400.00")

    return EvidencePack(
        tenant_id=987651,
        workspace_name="ST1-INTERNAL-WORKSPACE-CANARY",
        region_id=987652,
        plant_id=987653,
        plant_name="ST1-INTERNAL-PLANT-CANARY [operator-zerrin]",
        is_internal=True,
        first_day=first_day,
        last_day=last_day,
        generated_at=generated_at,
        settlement=cal,
        provenance=ProvenanceSummary(
            meter_status=meter_status,
            meter_last_read_at=last_read,
            rechecked_after_review=True,
            final_confirmation_ref="OP-42 /mnt/ssd/secrets/pys-check.pdf zq-handle",
            live_on_time_days=31,
            live_late_days=0,
            recalculated_days=0,
            missing_forecast_days=0,
            cutoff_local="CANARY-CUTOFF",
            kgup_deadline_local="CANARY-DEADLINE",
        ),
        coverage=polluted_coverage,
        forecast_mae_mwh=fc_mae,
        kgup_mae_mwh=kgup_mae,
        mae_lead_mwh=lead_mae,
        verdict_code=verdict,
        costs=CostSummary(
            eligible=True,
            priced_hours=coverage.paired_hours - 3,
            total_paired_hours=coverage.paired_hours,
            unpriced_by_reason={
                "missing_price": 2,
                "quarter_hour": 1,
                "curtailed": 0,
                "workspace_name": 7,
                "st1_secret_unpriced": 5,
            },
            forecast=fc_cost,
            plan=plan_cost,
            delta_tl=delta_tl,
            any_rate_not_final=True,
            non_final_year=2027,
            quarter_hour_unsupported=False,
            has_fixed_support=True,
        ),
        strongest_days=strongest,
        worst_days=worst_days,
        worst_hours=worst_hours,
        hours=hours,
    )


def test_ready_customer_pack_payload_projects_strict_allowlist_and_single_copy_texts() -> None:
    pack = _settled_january_2027_pack()

    payload = customer_pack_payload(pack, plant_name="  Güneş   GES  ")
    _assert_customer_safe(payload)

    assert payload["status"] == "ready"
    assert set(payload) == {
        "schema_version",
        "kind",
        "status",
        "generated_at",
        "plant_name",
        "title",
        "summary",
        "period",
        "source_basis",
        "coverage",
        "metrics",
        "costs",
        "settlement",
        "disclaimers",
        "refusals",
    }
    assert payload["plant_name"] == "Güneş GES"
    assert payload["title"] == CUSTOMER_PROOF_TITLE == "Tahminimiz ve ilk KGÜP'ünüz"
    assert payload["summary"] == CUSTOMER_PROOF_SUMMARY
    assert payload["period"] == {
        "first_day": "2027-01-01",
        "last_day": "2027-01-31",
        "label": format_tr_period(date(2027, 1, 1), date(2027, 1, 31)),
        "timezone": "Europe/Istanbul",
        "timezone_label": TIMEZONE_LABEL,
    }
    assert payload["source_basis"] == {
        "meter_status": "SETTLEMENT_RECHECKED",
        "meter_status_label": "Nihai bildirim tarihinden sonra okunan UEVM",
        "meter_last_read_at": pack.provenance.meter_last_read_at.isoformat()
        if pack.provenance.meter_last_read_at
        else "",
        "meter_source": SETTLEMENT_METER_SOURCE,
        "plan_source": FIRST_KGUP_PLAN_SOURCE,
        "cutoff_local": "09.00",
        "kgup_deadline_local": "15.30",
        "live_on_time_days": 31,
        "live_late_days": 0,
        "recalculated_days": 0,
        "missing_forecast_days": 0,
    }
    assert payload["coverage"]["left_out_reasons"] == [
        {"code": "no_plan", "label": "KGÜP yok", "count": 4}
    ]
    assert payload["metrics"]["verdict"] == "closer"
    assert payload["metrics"]["verdict_text"] == EVIDENCE_VERDICT_TEXTS["closer"]
    assert len(payload["metrics"]["strongest_days"]) == 3

    priced_count = pack.coverage.paired_hours - 3
    assert payload["costs"] == {
        "title": SOLO_SETTLEMENT_COST_TITLE,
        "eligible": True,
        "priced_hours": priced_count,
        "total_paired_hours": pack.coverage.paired_hours,
        "is_partial": True,
        "unpriced_reasons": [
            {"code": "missing_price", "label": "Piyasa fiyatı yok", "count": 2},
            {"code": "quarter_hour", "label": "15 dakikalık uzlaştırma dönemi", "count": 1},
        ],
        "forecast": {"imbalance_tl": "61200.00", "kupst_tl": "8100.00", "total_tl": "69300.00"},
        "plan": {"imbalance_tl": "79500.00", "kupst_tl": "11200.00", "total_tl": "90700.00"},
        "forecast_minus_plan_tl": "-21400.00",
        "any_rate_not_final": True,
        "non_final_year": 2027,
        "quarter_hour_unsupported": False,
        "has_fixed_support": True,
        "basis": COST_BASIS_TEXT,
        "caveat": ERROR_COST_CAVEAT,
        "partial_note": partial_cost_note(priced_count),
        "unavailable_note": None,
        "fixed_support_note": FIXED_SUPPORT_COST_NOTE,
        "non_final_note": non_final_rate_note(2027),
    }
    assert payload["costs"]["title"] == "Santraliniz tek başına uzlaştırılsaydı"
    assert payload["settlement"]["review_on"] == "2027-02-16"
    assert payload["disclaimers"] == {
        "cutoff_caveat": CUTOFF_CAVEAT,
        "settlement_calendar_note": SETTLEMENT_CALENDAR_NOTE,
        "meter_notes": [
            VERIFIED_SETTLEMENT_ONLY_NOTE,
            RECHECKED_NOT_CONFIRMED_NOTE,
        ],
        "forecast_notes": [ALL_LIVE_FORECASTS_NOTE],
    }
    assert payload["refusals"] == []

    # Cost title, basis, caveat, and rate note each appear exactly once in the entire payload.
    all_strings = [val for val in _walk_values(payload) if isinstance(val, str)]
    for unique_copy in (
        SOLO_SETTLEMENT_COST_TITLE,
        COST_BASIS_TEXT,
        ERROR_COST_CAVEAT,
        non_final_rate_note(2027),
    ):
        assert all_strings.count(unique_copy) == 1

    # Reworded exclusion labels match Opus specifications.
    assert LEFT_OUT_LABELS["clock"] == "Üretim kayıtlarında saat kayması"
    assert LEFT_OUT_LABELS["wrong_reading"] == "Hatalı sıfır okuması"
    assert LEFT_OUT_LABELS["late_forecast"] == "09.00'a yetişmeyen tahmin"
    assert LEFT_OUT_LABELS["quarter_hour"] == "15 dakikalık uzlaştırma dönemi"

    # Without explicit plant_name (or blank whitespace), internal pack.plant_name is never copied.
    assert customer_pack_payload(pack)["plant_name"] is None
    assert customer_pack_payload(pack, plant_name="   ")["plant_name"] is None


def test_final_confirmed_with_valid_read_and_unavailable_costs_omit_cost_caveat() -> None:
    base = _settled_january_2027_pack(meter_status=MeterStatus.FINAL_CONFIRMED)
    override_now = datetime(2027, 2, 20, 12, 0, tzinfo=MARKET_ZONE).astimezone(UTC)
    pack = replace(
        base,
        provenance=replace(
            base.provenance,
            live_on_time_days=28,
            live_late_days=2,
            recalculated_days=1,
            missing_forecast_days=1,
        ),
        coverage=replace(base.coverage, paired_days=28),
        costs=CostSummary(
            eligible=False,
            priced_hours=0,
            total_paired_hours=base.coverage.paired_hours,
            unpriced_by_reason={},
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            non_final_year=None,
            quarter_hour_unsupported=True,
            has_fixed_support=False,
        ),
    )

    payload = customer_pack_payload(pack, generated_at=override_now)
    _assert_customer_safe(payload)
    assert payload["status"] == "ready"
    assert payload["generated_at"] == override_now.isoformat()
    assert payload["source_basis"]["meter_status"] == "FINAL_CONFIRMED"
    assert payload["costs"]["forecast"] is None
    assert payload["costs"]["plan"] is None
    assert payload["costs"]["forecast_minus_plan_tl"] is None
    assert payload["costs"]["unavailable_note"] == COST_UNAVAILABLE_NOTE
    assert payload["costs"]["basis"] is None
    assert payload["costs"]["caveat"] is None
    assert payload["costs"]["partial_note"] is None
    assert payload["costs"]["fixed_support_note"] is None
    assert payload["costs"]["non_final_note"] is None
    assert payload["disclaimers"]["meter_notes"] == [VERIFIED_SETTLEMENT_ONLY_NOTE]
    assert payload["disclaimers"]["forecast_notes"] == [
        recalculated_note(1),
        late_forecasts_note(2),
        missed_days_note(1),
    ]

    # Missing meter_last_read_at on FINAL_CONFIRMED is NEVER accepted as ready (Astra B3).
    no_read_pack = replace(pack, provenance=replace(pack.provenance, meter_last_read_at=None))
    downgraded = customer_pack_payload(no_read_pack)
    _assert_customer_safe(downgraded)
    assert downgraded["status"] == "insufficient_history"
    assert [item["code"] for item in downgraded["refusals"]] == ["SETTLEMENT_UNVERIFIED"]
    assert (
        downgraded["refusals"][0]["message"]
        == "Bu dönemin nihai uzlaştırma verisini henüz almadık."
    )


def test_losing_month_omits_negative_strongest_days_and_keeps_worst_days_and_verdict_text() -> None:
    losing_pack = _settled_january_2027_pack(plan_closer=True)
    assert losing_pack.verdict_code == "plan_closer"
    assert losing_pack.forecast_mae_mwh > losing_pack.kgup_mae_mwh
    assert losing_pack.mae_lead_mwh < Decimal(0)
    assert losing_pack.costs.delta_tl is not None
    assert losing_pack.costs.delta_tl > Decimal(0)

    payload = customer_pack_payload(losing_pack, plant_name="Kaybeden Dönem GES")
    _assert_customer_safe(payload)
    assert payload["status"] == "ready"
    metrics = payload["metrics"]
    assert metrics["verdict"] == "plan_closer"
    assert metrics["verdict_text"] == EVIDENCE_VERDICT_TEXTS["plan_closer"]
    assert Decimal(metrics["forecast_mae_mwh"]) > Decimal(metrics["kgup_mae_mwh"])
    assert Decimal(metrics["mae_lead_mwh"]) < Decimal(0)
    assert payload["costs"]["forecast_minus_plan_tl"] == "18450.75"

    # Negative-lead days are never mislabelled as strongest_days; worst_days/hours remain intact.
    assert metrics["strongest_days"] == []
    assert [row["day"] for row in metrics["worst_days"]] == [
        "2027-01-04",
        "2027-01-12",
        "2027-01-23",
    ]
    assert len(metrics["worst_hours"]) == 3


def test_real_guardrails_clock_shift_and_no_kgup_classify_as_refused_and_drop_cascades() -> None:
    # 1) Real 31-day settled period with clock_shifted=True marks all hours left_out_reason="clock".
    clock_hours = tuple(
        _make_hour(date(2027, 1, d), h, clock_shifted=True, left_out_reason="clock")
        for d in range(1, 32)
        for h in range(8, 17)
    )
    clock_refusals = evaluate_evidence_guardrails(
        period_days=31,
        hours=clock_hours,
        meter_status=MeterStatus.SETTLEMENT_RECHECKED,
        allow_provisional=False,
        has_settlement_readings=True,
        has_provisional_readings=True,
        rechecked_after_review=True,
        review_reached=True,
        has_any_plan=True,
        has_any_live_on_time=True,
        clock_shifted=True,
        clock_verified=False,
        undeclared_proven_stops=0,
        unverified_zero_runs=(),
    )
    assert {r.code for r in clock_refusals} == {
        PackRefusalCode.CLOCK_SHIFT,
        PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
        PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
    }
    clock_refused = PackRefused(
        kind=PackKind.EVIDENCE,
        tenant_id=987651,
        plant_id=987653,
        plant_name="ST1-INTERNAL",
        first_day=date(2027, 1, 1),
        last_day=date(2027, 1, 31),
        generated_at=datetime(2027, 2, 17, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
        refusals=clock_refusals,
    )
    clock_payload = customer_pack_payload(clock_refused)
    _assert_customer_safe(clock_payload)
    assert clock_payload["status"] == "refused"
    assert clock_payload["message"] == PROOF_REFUSED_MESSAGE
    assert clock_payload["refusals"] == [
        {"code": "CLOCK_SHIFT", "message": format_refusal_message(PackRefusalCode.CLOCK_SHIFT)}
    ]

    # 2) Real 31-day settled period with no first KGÜP -> refused, cascading shortfalls dropped.
    no_plan_hours = tuple(
        _make_hour(date(2027, 1, d), h, plan=None, left_out_reason="no_plan")
        for d in range(1, 32)
        for h in range(8, 17)
    )
    no_plan_refusals = evaluate_evidence_guardrails(
        period_days=31,
        hours=no_plan_hours,
        meter_status=MeterStatus.SETTLEMENT_RECHECKED,
        allow_provisional=False,
        has_settlement_readings=True,
        has_provisional_readings=True,
        rechecked_after_review=True,
        review_reached=True,
        has_any_plan=False,
        has_any_live_on_time=True,
        clock_shifted=False,
        clock_verified=True,
        undeclared_proven_stops=0,
        unverified_zero_runs=(),
    )
    assert {r.code for r in no_plan_refusals} == {
        PackRefusalCode.NO_FIRST_KGUP,
        PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
        PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
    }
    no_plan_payload = customer_pack_payload(replace(clock_refused, refusals=no_plan_refusals))
    _assert_customer_safe(no_plan_payload)
    assert no_plan_payload["status"] == "refused"
    assert no_plan_payload["refusals"] == [
        {"code": "NO_FIRST_KGUP", "message": format_refusal_message(PackRefusalCode.NO_FIRST_KGUP)}
    ]

    # 3) Provisional-only short history with CLOCK_UNVERIFIED stays insufficient_history.
    short_unverified = evaluate_evidence_guardrails(
        period_days=31,
        hours=(),
        meter_status=MeterStatus.REALTIME_PROVISIONAL,
        allow_provisional=False,
        has_settlement_readings=False,
        has_provisional_readings=True,
        rechecked_after_review=False,
        review_reached=False,
        has_any_plan=True,
        has_any_live_on_time=False,
        clock_shifted=False,
        clock_verified=False,
        undeclared_proven_stops=0,
        unverified_zero_runs=(),
    )
    assert PackRefusalCode.CLOCK_UNVERIFIED in {r.code for r in short_unverified}
    unverified_payload = customer_pack_payload(replace(clock_refused, refusals=short_unverified))
    _assert_customer_safe(unverified_payload)
    assert unverified_payload["status"] == "insufficient_history"
    assert unverified_payload["message"] == INSUFFICIENT_HISTORY_MESSAGE


def test_december_2026_st1_partial_history_and_period_boundaries() -> None:
    dec_hours = [
        _make_hour(
            date(2026, 12, day_num),
            hour_local,
            origin=ForecastOrigin.LIVE_ON_TIME if day_num >= 27 else ForecastOrigin.RECALCULATED,
            forecast="10.200" if day_num >= 27 else None,
            left_out_reason=None if day_num >= 27 else "recalculated_forecast",
        )
        for day_num in range(1, 32)
        for hour_local in range(8, 17)
    ]
    guardrail_refusals = evaluate_evidence_guardrails(
        period_days=31,
        hours=dec_hours,
        meter_status=MeterStatus.SETTLEMENT_RECHECKED,
        allow_provisional=False,
        has_settlement_readings=True,
        has_provisional_readings=True,
        rechecked_after_review=True,
        review_reached=True,
        has_any_plan=True,
        has_any_live_on_time=True,
        clock_shifted=False,
        clock_verified=True,
        undeclared_proven_stops=0,
        unverified_zero_runs=(),
    )
    poisoned_refusals = tuple(
        PackRefusal(
            item.code,
            "INTERNAL-REFUSAL-NOTE /srv/pyracast/st1.csv Solcast Open-Meteo",
            {**(item.details or {}), "tenant_id": 987651, "workspace_name": "ST1_CANARY"},
        )
        for item in guardrail_refusals
    )
    refused = PackRefused(
        kind=PackKind.EVIDENCE,
        tenant_id=987651,
        plant_id=987653,
        plant_name="ST1-INTERNAL-PLANT-CANARY",
        first_day=date(2026, 12, 1),
        last_day=date(2026, 12, 31),
        generated_at=datetime(2027, 1, 20, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
        refusals=poisoned_refusals,
    )
    payload = customer_pack_payload(refused)
    _assert_customer_safe(payload)
    assert payload["status"] == "insufficient_history"
    assert payload["title"] == CUSTOMER_PROOF_TITLE
    assert payload["message"] == INSUFFICIENT_HISTORY_MESSAGE
    assert any("25 gün" in r["message"] and "5 gün" in r["message"] for r in payload["refusals"])
    assert any("Karşılaştırılabilen 45 saat var" in r["message"] for r in payload["refusals"])

    # In-progress month (< today) is insufficient_history; > 92 days or inverted is refused.
    in_month = validate_period(date(2026, 12, 1), date(2026, 12, 31), date(2026, 12, 29))
    assert in_month is not None
    in_month_payload = customer_pack_payload(
        replace(refused, first_day=None, last_day=None, refusals=(in_month,)),
        first_day=date(2026, 12, 1),
        last_day=date(2026, 12, 31),
    )
    assert in_month_payload["status"] == "insufficient_history"
    assert in_month_payload["refusals"] == [
        {
            "code": "INVALID_PERIOD",
            "message": format_customer_refusal_message(PackRefusalCode.INVALID_PERIOD),
        }
    ]

    over_92 = validate_period(date(2026, 7, 1), date(2026, 10, 31), date(2026, 12, 29))
    assert over_92 is not None
    over_92_with_dates = customer_pack_payload(
        replace(
            refused,
            first_day=date(2026, 7, 1),
            last_day=date(2026, 10, 31),
            refusals=(over_92,),
        )
    )
    assert over_92_with_dates["status"] == "refused"
    over_92_from_details = customer_pack_payload(
        replace(refused, first_day=None, last_day=None, refusals=(over_92,))
    )
    assert over_92_from_details["status"] == "refused"

    inverted_period = customer_pack_payload(
        replace(
            refused,
            first_day=date(2026, 10, 31),
            last_day=date(2026, 10, 1),
            refusals=(in_month,),
        )
    )
    assert inverted_period["status"] == "refused"
    assert inverted_period["period"]["label"] is None


def test_refusal_detail_bounds_block_id_smuggling_and_int_subclasses() -> None:
    moment = datetime(2027, 1, 20, 10, 0, tzinfo=UTC)
    smuggled = PackRefused(
        kind=PackKind.EVIDENCE,
        tenant_id=987651,
        plant_id=987653,
        plant_name="ST1-INTERNAL",
        first_day=None,
        last_day=None,
        generated_at=moment,
        refusals=(
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                "internal",
                {"days": 987651, "required_days": 25},
            ),
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                "internal",
                {"days": _PoisonInt(5), "required_days": 25},
            ),
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                "internal",
                {"days": 5, "required_days": 987651},
            ),
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                "internal",
                {"hours": 987651, "required_hours": 200},
            ),
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                "internal",
                {"hours": _PoisonInt(40), "required_hours": 200},
            ),
            PackRefusal(PackRefusalCode.INSUFFICIENT_PAIRED_HOURS, "internal", None),
        ),
    )
    payload = customer_pack_payload(smuggled)
    _assert_customer_safe(payload)
    assert payload["status"] == "insufficient_history"
    assert all(item["message"] == INSUFFICIENT_HISTORY_MESSAGE for item in payload["refusals"])

    # Valid bounded details without period dates still format cleanly within 25..92 / 200..2208.
    valid_unscoped = replace(
        smuggled,
        refusals=(
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                "ok",
                {"days": 10, "required_days": 25},
            ),
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                "ok",
                {"hours": 120, "required_hours": 250},
            ),
        ),
    )
    valid_payload = customer_pack_payload(valid_unscoped)
    _assert_customer_safe(valid_payload)
    assert "10 gün" in valid_payload["refusals"][0]["message"]
    assert "120 saat" in valid_payload["refusals"][1]["message"]


def test_defense_in_depth_shortfalls_and_holiday_calendar_unknown_on_evidence_pack() -> None:
    settled = _settled_january_2027_pack()

    # 1) Provisional pack built before review day -> insufficient_history (PROVISIONAL_ONLY).
    feb_2 = datetime(2027, 2, 2, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC)
    provisional_pack = replace(
        settled,
        generated_at=feb_2,
        provenance=replace(
            settled.provenance,
            meter_status=MeterStatus.REALTIME_PROVISIONAL,
            meter_last_read_at=feb_2,
            rechecked_after_review=False,
        ),
    )
    prov_payload = customer_pack_payload(provisional_pack)
    _assert_customer_safe(prov_payload)
    assert prov_payload["status"] == "insufficient_history"
    assert [r["code"] for r in prov_payload["refusals"]] == ["PROVISIONAL_ONLY"]

    # 2) meter_last_read_at before review_on start -> insufficient_history (SETTLEMENT_UNVERIFIED).
    early_read = datetime(2027, 2, 15, 23, 59, tzinfo=MARKET_ZONE).astimezone(UTC)
    early_read_pack = replace(
        settled,
        provenance=replace(settled.provenance, meter_last_read_at=early_read),
    )
    early_payload = customer_pack_payload(early_read_pack)
    assert early_payload["status"] == "insufficient_history"
    assert [r["code"] for r in early_payload["refusals"]] == ["SETTLEMENT_UNVERIFIED"]

    # 3) Short 5-day period with zero live forecasts -> insufficient_history.
    short_hours = tuple(
        _make_hour(
            date(2026, 12, d),
            h,
            origin=ForecastOrigin.RECALCULATED,
            forecast=None,
            left_out_reason="recalculated_forecast",
        )
        for d in range(27, 32)
        for h in range(8, 17)
    )
    short_cal = settlement_calendar(date(2026, 12, 31))
    assert isinstance(short_cal, SettlementCalendar)
    short_cov = compute_coverage(short_hours, period_days=5)
    short_pack = replace(
        settled,
        first_day=date(2026, 12, 27),
        last_day=date(2026, 12, 31),
        settlement=short_cal,
        provenance=replace(settled.provenance, live_on_time_days=0),
        coverage=short_cov,
        costs=replace(
            settled.costs,
            eligible=False,
            priced_hours=0,
            total_paired_hours=0,
            unpriced_by_reason={},
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            non_final_year=None,
        ),
        strongest_days=(),
        worst_days=(),
        worst_hours=(),
        hours=short_hours,
    )
    short_payload = customer_pack_payload(short_pack)
    _assert_customer_safe(short_payload)
    assert short_payload["status"] == "insufficient_history"
    assert {r["code"] for r in short_payload["refusals"]} == {
        "INVALID_PERIOD",
        "NO_LIVE_FORECAST",
        "INSUFFICIENT_PAIRED_HOURS",
    }

    # 4) Unknown holiday calendar year (e.g. Jan 2028) -> insufficient_history.
    unknown_hours = tuple(_make_hour(date(2028, 1, d), 12) for d in range(1, 32))
    unknown_cov = compute_coverage(unknown_hours, period_days=31)
    unknown_pack = replace(
        settled,
        first_day=date(2028, 1, 1),
        last_day=date(2028, 1, 31),
        generated_at=datetime(2028, 3, 1, 10, 0, tzinfo=UTC),
        settlement=SettlementCalendar(
            date(2028, 1, 1), date(2028, 2, 11), date(2028, 2, 15), date(2028, 2, 16)
        ),
        provenance=replace(
            settled.provenance,
            meter_last_read_at=datetime(2028, 2, 20, 10, 0, tzinfo=UTC),
        ),
        coverage=unknown_cov,
        costs=replace(
            settled.costs,
            priced_hours=0,
            total_paired_hours=unknown_cov.paired_hours,
            unpriced_by_reason={},
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            non_final_year=None,
        ),
        strongest_days=(),
        worst_days=(),
        worst_hours=(),
        hours=unknown_hours,
    )
    unknown_payload = customer_pack_payload(unknown_pack)
    _assert_customer_safe(unknown_payload)
    assert unknown_payload["status"] == "insufficient_history"
    assert any(r["code"] == "HOLIDAY_CALENDAR_UNKNOWN" for r in unknown_payload["refusals"])

    # 5) > 92-day EvidencePack -> classified as refused (permanent invalid period).
    long_hours = tuple(
        _make_hour(date(2026, 7, 1) + timedelta(days=offset), 12) for offset in range(95)
    )
    long_last = date(2026, 7, 1) + timedelta(days=94)
    long_cal = settlement_calendar(long_last)
    assert isinstance(long_cal, SettlementCalendar)
    long_cov = compute_coverage(long_hours, period_days=95)
    long_pack = replace(
        settled,
        first_day=date(2026, 7, 1),
        last_day=long_last,
        settlement=long_cal,
        provenance=replace(settled.provenance, live_on_time_days=95),
        coverage=long_cov,
        costs=replace(
            settled.costs,
            priced_hours=0,
            total_paired_hours=long_cov.paired_hours,
            unpriced_by_reason={},
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            non_final_year=None,
        ),
        strongest_days=(),
        worst_days=(),
        worst_hours=(),
        hours=long_hours,
    )
    long_payload = customer_pack_payload(long_pack)
    assert long_payload["status"] == "refused"

    # 6) 25..92-day EvidencePack with < 25 paired days -> INSUFFICIENT_PAIRED_DAYS shortfall.
    sparse_hours = tuple(
        _make_hour(
            date(2027, 1, d),
            12,
            origin=ForecastOrigin.LIVE_ON_TIME if d <= 10 else ForecastOrigin.RECALCULATED,
            forecast="10.200" if d <= 10 else None,
            left_out_reason=None if d <= 10 else "recalculated_forecast",
        )
        for d in range(1, 32)
    )
    sparse_cov = compute_coverage(sparse_hours, period_days=31)
    sparse_pack = replace(
        settled,
        provenance=replace(settled.provenance, live_on_time_days=10, missing_forecast_days=21),
        coverage=sparse_cov,
        costs=replace(
            settled.costs,
            priced_hours=0,
            total_paired_hours=sparse_cov.paired_hours,
            unpriced_by_reason={},
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            non_final_year=None,
        ),
        strongest_days=(),
        worst_days=(),
        worst_hours=(),
        hours=sparse_hours,
    )
    sparse_payload = customer_pack_payload(sparse_pack)
    assert sparse_payload["status"] == "insufficient_history"
    assert any(r["code"] == "INSUFFICIENT_PAIRED_DAYS" for r in sparse_payload["refusals"])


def test_corrupt_types_subclasses_non_finite_decimals_and_forged_summaries_raise_value_error() -> (
    None
):
    settled = _settled_january_2027_pack()
    valid_refused = PackRefused(
        kind=PackKind.EVIDENCE,
        tenant_id=1,
        plant_id=1,
        plant_name="P",
        first_day=date(2027, 1, 1),
        last_day=date(2027, 1, 31),
        generated_at=settled.generated_at,
        refusals=(PackRefusal(PackRefusalCode.CLOCK_SHIFT, "x"),),
    )

    # None input with default and explicit aware clock succeeds; naive clock fails.
    assert customer_pack_payload(None)["status"] == "insufficient_history"
    assert (
        customer_pack_payload(None, generated_at=datetime(2027, 1, 1, 9, 0, tzinfo=UTC))["status"]
        == "insufficient_history"
    )

    for allowed_verdict in ("closer", "few_days", "no_clear_difference", "plan_closer"):
        verdict_out = customer_pack_payload(replace(settled, verdict_code=allowed_verdict))
        assert verdict_out["status"] == "ready"
        assert verdict_out["metrics"]["verdict_text"] == EVIDENCE_VERDICT_TEXTS[allowed_verdict]

    bad_calls: list[tuple[Any, dict[str, Any], str]] = [
        # Unsupported top-level object
        (cast(Any, "not-a-pack"), {}, "Unsupported result type"),
        # plant_name boundary checks
        (None, {"plant_name": cast(Any, 123)}, "plant_name must be an exact str"),
        (None, {"plant_name": _PoisonStr("Güneş")}, "plant_name must be an exact str"),
        (None, {"plant_name": "Güneş\nGES"}, "control or format characters"),
        (None, {"plant_name": "A" * 201}, "exceeds maximum length"),
        # Date & datetime boundary checks
        (None, {"first_day": cast(Any, "ST1")}, "must be an exact date"),
        (None, {"first_day": _PoisonDate(2027, 1, 1)}, "must be an exact date"),
        (None, {"generated_at": cast(Any, "2027-02-16")}, "must be an exact datetime"),
        (None, {"generated_at": datetime(2027, 2, 16, 10, 0)}, "must be timezone-aware"),
        (settled, {"generated_at": settled.generated_at - timedelta(minutes=1)}, "cannot precede"),
        # Refused boundary checks
        (replace(valid_refused, kind=PackKind.TRIAL), {}, "only evidence packs"),
        (replace(valid_refused, kind=cast(Any, "evidence")), {}, "only evidence packs"),
        (replace(valid_refused, refusals=cast(Any, [])), {}, "must be a tuple"),
        (
            replace(
                valid_refused,
                refusals=(PackRefusal(cast(PackRefusalCode, "UNKNOWN"), "bad"),),
            ),
            {},
            "Unsupported pack refusal item",
        ),
        # EvidencePack date, calendar, and provenance tampering (Astra B2, B3, M2, M3)
        (
            replace(settled, first_day=date(2027, 2, 1), last_day=date(2027, 1, 1)),
            {},
            "cannot exceed",
        ),
        (
            replace(
                settled,
                settlement=replace(settled.settlement, review_on=date(2027, 2, 1)),
            ),
            {},
            "canonical settlement calendar",
        ),
        (
            replace(
                settled,
                provenance=replace(
                    settled.provenance, meter_status=cast(Any, "SETTLEMENT_RECHECKED")
                ),
            ),
            {},
            "MeterStatus enum",
        ),
        (
            replace(
                settled,
                provenance=replace(settled.provenance, rechecked_after_review=cast(Any, "False")),
            ),
            {},
            "must be an exact bool",
        ),
        (
            replace(
                settled,
                provenance=replace(
                    settled.provenance,
                    meter_last_read_at=settled.generated_at + timedelta(minutes=1),
                ),
            ),
            {},
            "cannot exceed pack.generated_at",
        ),
        (
            replace(
                settled,
                provenance=replace(
                    settled.provenance,
                    live_on_time_days=20,
                    live_late_days=10,
                    missing_forecast_days=5,
                ),
            ),
            {},
            "exceed period span",
        ),
        # Impossible coverage summaries & count smuggling (Astra B1, B2)
        (
            replace(settled, coverage=replace(settled.coverage, period_days=30)),
            {},
            "must equal period span",
        ),
        (
            replace(
                settled,
                coverage=replace(settled.coverage, expected_hours=0, paired_hours=200),
            ),
            {},
            "must match len",
        ),
        (replace(settled, hours=()), {}, "must match len"),
        (
            replace(
                settled,
                provenance=replace(settled.provenance, live_on_time_days=10),
            ),
            {},
            "is out of bounds",
        ),
        (
            replace(
                settled,
                coverage=replace(settled.coverage, paired_days=1, paired_hours=0),
            ),
            {},
            "contradict live_on_time_days",
        ),
        (
            replace(
                settled,
                coverage=replace(settled.coverage, left_out_counts=cast(Any, [])),
            ),
            {},
            "must be a mapping",
        ),
        (
            replace(
                settled,
                coverage=replace(settled.coverage, left_out_counts={"no_plan": 987651}),
            ),
            {},
            "is out of bounds",
        ),
        (
            replace(
                settled,
                coverage=replace(
                    settled.coverage, left_out_counts={"no_plan": 3, "no_forecast": 2}
                ),
            ),
            {},
            "sum exceeds available excluded hours",
        ),
        (
            replace(
                settled,
                coverage=replace(settled.coverage, left_out_counts={"no_plan": _PoisonInt(1)}),
            ),
            {},
            "must be an exact int",
        ),
        (
            replace(
                settled,
                coverage=replace(settled.coverage, left_out_counts={"no_plan": cast(int, True)}),
            ),
            {},
            "must be an exact int",
        ),
        # Non-finite Decimals & invalid verdict / ranking / cost summaries (Astra M3)
        (replace(settled, mae_lead_mwh=Decimal("NaN987651")), {}, "finite Decimal"),
        (replace(settled, forecast_mae_mwh=Decimal("Infinity")), {}, "finite Decimal"),
        (replace(settled, forecast_mae_mwh=Decimal("-0.001")), {}, "is out of bounds"),
        (replace(settled, verdict_code="ST1_CANARY"), {}, "Unsupported evidence verdict code"),
        (
            replace(settled, verdict_code=_PoisonStr("closer")),
            {},
            "Unsupported evidence verdict code",
        ),
        (replace(settled, strongest_days=cast(Any, [])), {}, "bounded by RANK_LIMIT"),
        (
            replace(
                settled,
                worst_days=(replace(settled.worst_days[0], day=date(2026, 12, 31)),),
            ),
            {},
            "outside pack period",
        ),
        (
            replace(
                settled,
                worst_hours=(replace(settled.worst_hours[0], day=date(2027, 2, 1)),),
            ),
            {},
            "outside pack period",
        ),
        (
            replace(
                settled,
                costs=replace(settled.costs, total_paired_hours=settled.coverage.paired_hours - 1),
            ),
            {},
            "must match coverage.paired_hours",
        ),
        (
            replace(
                settled,
                costs=replace(settled.costs, priced_hours=0),
            ),
            {},
            "iff priced_hours > 0",
        ),
        (
            replace(
                settled,
                costs=replace(settled.costs, non_final_year=987651),
            ),
            {},
            "is out of bounds",
        ),
        (
            replace(
                settled,
                costs=replace(settled.costs, non_final_year=cast(int, True)),
            ),
            {},
            "must be an exact int",
        ),
    ]
    for target, kwargs, expected_match in bad_calls:
        with pytest.raises(ValueError, match=expected_match):
            customer_pack_payload(target, **kwargs)


def test_operator_pack_payloads_render_and_copy_helpers_remain_intact() -> None:
    pack = _settled_january_2027_pack()
    admin_ev = evidence_pack_payload(pack)
    assert admin_ev["scope"]["tenant_id"] == 987651
    assert admin_ev["scope"]["is_internal"] is True

    no_read_pack = replace(
        pack,
        provenance=replace(
            pack.provenance,
            meter_status=MeterStatus.REALTIME_PROVISIONAL,
            meter_last_read_at=None,
        ),
        strongest_days=(
            DayRankingRow(
                pack.first_day,
                8,
                Decimal("10"),
                None,
                Decimal("1"),
                None,
                None,
                Decimal("0.125"),
            ),
        ),
        worst_days=(
            DayRankingRow(
                pack.first_day,
                8,
                Decimal("10"),
                None,
                Decimal("1"),
                None,
                None,
                Decimal("0.125"),
            ),
        ),
        worst_hours=(
            HourRankingRow(
                pack.first_day,
                pack.hours[0].start,
                Decimal("10"),
                None,
                Decimal("11"),
                None,
                Decimal("1"),
            ),
        ),
        costs=replace(
            pack.costs,
            eligible=False,
            priced_hours=0,
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=True,
            non_final_year=None,
        ),
    )
    admin_ev_no_cost = evidence_pack_payload(no_read_pack)
    assert admin_ev_no_cost["provenance"]["meter_last_read_at"] is None
    assert admin_ev_no_cost["costs"]["forecast"] is None
    assert admin_ev_no_cost["costs"]["non_final_note"] == non_final_rate_note(None)
    assert COST_UNAVAILABLE_NOTE in html_lib.unescape(render_evidence_html(no_read_pack))
    assert CUTOFF_CAVEAT in html_lib.unescape(render_evidence_html(pack))
    full_cost_pack = replace(
        pack,
        provenance=replace(pack.provenance, meter_status=MeterStatus.FINAL_CONFIRMED),
        costs=replace(
            pack.costs,
            priced_hours=pack.coverage.paired_hours,
            unpriced_by_reason={},
            delta_tl=None,
            any_rate_not_final=False,
        ),
    )
    assert "Toplam (TL)" in render_evidence_html(full_cost_pack)

    refused_with_details = PackRefused(
        kind=PackKind.EVIDENCE,
        tenant_id=12,
        plant_id=34,
        plant_name="Santral A",
        first_day=date(2026, 10, 1),
        last_day=date(2026, 10, 31),
        generated_at=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
        refusals=(
            PackRefusal(PackRefusalCode.DECLARED_STOPS, "msg1", {"stop_hours": 10}),
            PackRefusal(PackRefusalCode.NO_FIRST_KGUP, "msg2", None),
        ),
    )
    ref_out = refusal_payload(refused_with_details)
    assert ref_out["scope"] == {"tenant_id": 12, "plant_id": 34, "plant_name": "Santral A"}
    assert "details" in ref_out["refusals"][0]
    assert "details" not in ref_out["refusals"][1]

    ref_no_dates = refusal_payload(replace(refused_with_details, first_day=None, last_day=None))
    assert ref_no_dates["period"] == {"first_day": None, "last_day": None}

    breakeven_ac = BreakevenSummary(
        annual_price_tl=Decimal("48000.00"),
        vat_included=False,
        capacity_ac_mw=Decimal("10.000"),
        capacity_dc_mw=Decimal("12.000"),
        capacity_source="Kayıt",
        energy_source=AnnualEnergySource.CAPACITY_YIELD,
        annual_energy_mwh=Decimal("18000.000"),
        breakeven_tl_per_mwh=Decimal("2.67"),
        energy_period_label="2026",
        measured_days=31,
        yield_mwh_per_mw=Decimal("1800.00"),
        yield_basis="ac",
        yield_source="Varsayım",
    )
    trial_run = TrialRunSummary(
        expected_days=31,
        on_time_days=31,
        late_days=0,
        missed_days=0,
        recalculated_days=0,
        declared_stop_hours=0,
        paired_days=31,
        paired_hours=275,
        expected_hours=279,
        coverage_percent=Decimal("98.6"),
        forecast_mae_mwh=Decimal("0.400"),
        paired_plan_hours=275,
        paired_forecast_mae_mwh=Decimal("0.400"),
        kgup_mae_mwh=Decimal("0.750"),
        worst_day=pack.worst_days[0],
    )
    trial_pack = TrialPack(
        tenant_id=12,
        workspace_name="W",
        region_id=5,
        plant_id=34,
        plant_name="Santral A",
        is_internal=False,
        first_day=pack.first_day,
        last_day=pack.last_day,
        generated_at=pack.generated_at,
        settlement=pack.settlement,
        is_review_day_reached=True,
        provenance=pack.provenance,
        breakeven=breakeven_ac,
        trial_run=trial_run,
        costs=pack.costs,
        hours=pack.hours,
    )
    tr_out = trial_pack_payload(trial_pack)
    assert tr_out["metrics"]["worst_day"] is not None
    assert "MWe santral gücü" in render_trial_html(trial_pack)

    trial_dc_interim = replace(
        trial_pack,
        is_review_day_reached=False,
        provenance=replace(
            pack.provenance,
            meter_status=MeterStatus.FINAL_CONFIRMED,
            meter_last_read_at=None,
        ),
        breakeven=replace(
            breakeven_ac,
            capacity_ac_mw=None,
            yield_basis="dc",
        ),
        trial_run=replace(
            trial_run,
            declared_stop_hours=2,
            paired_hours=0,
            forecast_mae_mwh=None,
            paired_forecast_mae_mwh=None,
            kgup_mae_mwh=None,
            worst_day=None,
        ),
        costs=no_read_pack.costs,
    )
    assert trial_pack_payload(trial_dc_interim)["metrics"]["worst_day"] is None
    assert "MWp panel gücü" in render_trial_html(trial_dc_interim)

    trial_annualized_unknown = replace(
        trial_pack,
        breakeven=BreakevenSummary(
            annual_price_tl=Decimal("48000.00"),
            vat_included=True,
            capacity_ac_mw=None,
            capacity_dc_mw=None,
            capacity_source="Kayıt",
            energy_source=AnnualEnergySource.ANNUALIZED_MEASURED_PERIOD,
            annual_energy_mwh=None,
            breakeven_tl_per_mwh=None,
            energy_period_label=None,
            measured_days=31,
            yield_mwh_per_mw=None,
            yield_basis=None,
            yield_source=None,
        ),
    )
    assert "31 günlük ortalama" in render_trial_html(trial_annualized_unknown)

    # Exercise all remaining pack_copy formatting and note branches.
    assert format_tr_decimal(Decimal("18000"), 0)
    assert format_tr_decimal(Decimal("-0.0001"), 2)
    assert format_tr_int(279)
    assert format_tr_date(date(2027, 2, 16))
    assert format_tr_datetime(datetime(2027, 2, 16, 9, 0, tzinfo=UTC))
    assert format_refusal_message(
        PackRefusalCode.INSUFFICIENT_PAIRED_HOURS, hours=50, required_hours=200
    )
    assert vat_note(True) == "KDV dahil"
    assert vat_note(False) == "KDV hariç"
    assert "2027" in non_final_rate_note(2027)
    assert "Hesapta kullandığımız" in non_final_rate_note(None)
    assert breakeven_sentence(Decimal("48000"), False, Decimal("18000"), Decimal("2.67"))
    assert "31" in seasonality_warning(31)
    assert settlement_review_sentence(date(2027, 2, 16))
    assert "tamamında" in trial_delivery_sentence(31, 31, 0, 0)
    assert "geç kaldı" in trial_delivery_sentence(31, 29, 1, 1)
    assert forecast_origin_notes(live_late_days=0, recalculated_days=0, missing_days=0) == [
        ALL_LIVE_FORECASTS_NOTE
    ]
    assert RECHECKED_NOT_CONFIRMED_NOTE in verified_meter_notes(MeterStatus.SETTLEMENT_RECHECKED)
    assert RECHECKED_NOT_CONFIRMED_NOTE not in verified_meter_notes(MeterStatus.FINAL_CONFIRMED)


@pytest.mark.parametrize("plan_closer", [True, False])
def test_the_browser_opens_the_page_that_is_rendered_here(plan_closer: bool) -> None:
    name = "plan" if plan_closer else "forecast"
    sheet = Path(__file__).parent / f"fixtures/customer_proof_{name}_closer.html"
    pack = _settled_january_2027_pack(plan_closer=plan_closer)
    page = render_customer_proof_html(customer_pack_payload(pack, plant_name="Örnek Ova GES"))
    assert sheet.read_text(encoding="utf-8") == page


def test_customer_page_shows_only_projected_figures_and_escapes_plant_name() -> None:
    plant_name = "Örnek <script>x</script> & GES"
    pack = _settled_january_2027_pack(plan_closer=True)
    ready = customer_pack_payload(pack, plant_name=plant_name)
    assert ready["status"] == "ready"
    page = render_customer_proof_html(ready)
    assert '<main class="proof-sheet" lang="tr">' in page
    assert ".proof-sheet" in page
    assert html_lib.escape(plant_name) in page
    assert EVIDENCE_VERDICT_TEXTS["plan_closer"] in html_lib.unescape(page)
    for figure in (
        "275",
        "279",
        "98,6",
        "1,047",
        "0,100",
        "96.500,75",
        "78.050,00",
        "+18.450,75 TL",
    ):
        assert figure in page
    win_page = render_customer_proof_html(
        customer_pack_payload(_settled_january_2027_pack(plan_closer=False), plant_name=plant_name)
    )
    assert "-21.400,00 TL" in win_page
    zero_payload = customer_pack_payload(
        _settled_january_2027_pack(plan_closer=False), plant_name=plant_name
    )
    assert zero_payload["status"] == "ready"
    zero_payload["costs"]["forecast_minus_plan_tl"] = "0.00"
    zero_page = render_customer_proof_html(zero_payload)
    assert "<strong>0,00 TL</strong>" in zero_page
    assert SOLO_SETTLEMENT_COST_TITLE in page
    assert pack.plant_name not in page
    assert pack.workspace_name not in page
    assert not any(word in page for word in ("<script", "<link", " src=", *CANARY_TOKENS))
    assert ERROR_COST_CAVEAT in html_lib.unescape(page)
    waiting = render_customer_proof_html(customer_pack_payload(None, plant_name=plant_name))
    assert INSUFFICIENT_HISTORY_MESSAGE in waiting
    assert SOLO_SETTLEMENT_COST_TITLE not in waiting


def test_preview_digest_tracks_the_plant_and_figures_across_clock_changes() -> None:
    pack = _settled_january_2027_pack()
    selection = Selection(pack.plant_id, pack.first_day, pack.last_day)
    mapping = Mapping(PackScope(pack.tenant_id, pack.plant_id), "99W000000000001B", None, True)
    original = customer_pack_payload(pack)
    later = customer_pack_payload(pack, generated_at=pack.generated_at + timedelta(minutes=5))
    changed = customer_pack_payload(_settled_january_2027_pack(plan_closer=True))
    expected = Preview(mapping, selection, original).digest
    assert original["generated_at"] != later["generated_at"]
    assert Preview(mapping, selection, later).digest == expected
    assert Preview(mapping, selection, changed).digest != expected
    other = replace(mapping, eic="99W0000000000029")
    assert Preview(other, selection, original).digest != expected
