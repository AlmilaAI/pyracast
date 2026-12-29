# ruff: noqa: RUF001
"""Confidentiality, readiness, and honesty tests for customer-safe proof projection."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.forecast_method.contract import Member
from pyracast.openmeteo.series import Model
from pyracast.outage_engine.stops import ENGINE_VERSION as STOP_ENGINE
from pyracast.outreach.pack_copy import (
    ALL_LIVE_FORECASTS_NOTE,
    COST_BASIS_TEXT,
    CUSTOMER_PROOF_SUMMARY,
    CUSTOMER_PROOF_TITLE,
    CUTOFF_CAVEAT,
    ERROR_COST_CAVEAT,
    FIRST_KGUP_PLAN_SOURCE,
    INSUFFICIENT_HISTORY_MESSAGE,
    LATE_FORECASTS_EXCLUDED_NOTE,
    NO_FALLBACK_FILL_NOTE,
    PROOF_REFUSED_MESSAGE,
    PROVISIONAL_VS_SETTLED_NOTE,
    RECHECKED_NOT_CONFIRMED_NOTE,
    SETTLEMENT_CALENDAR_NOTE,
    SETTLEMENT_METER_SOURCE,
    SETTLEMENT_ONLY_NOTE,
    TIMEZONE_LABEL,
    breakeven_sentence,
    forecast_origin_notes,
    format_refusal_message,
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
    CustomerProofPayload,
    customer_pack_payload,
    evidence_pack_payload,
    refusal_payload,
    trial_pack_payload,
)
from pyracast.outreach.pack_types import (
    AnnualEnergySource,
    BreakevenSummary,
    CostScenarioTotals,
    CostSummary,
    EvidencePack,
    ForecastOrigin,
    MeterStatus,
    PackHour,
    PackKind,
    PackRefusal,
    PackRefusalCode,
    PackRefused,
    ProvenanceSummary,
    SettlementCalendar,
    TrialPack,
    TrialRunSummary,
)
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
        clock_shifted=False,
        left_out_reason=left_out_reason,
    )


def _january_2027_hours(*, plan_closer: bool = False) -> tuple[PackHour, ...]:
    hours: list[PackHour] = []
    for day_num in range(1, 32):
        day = date(2027, 1, day_num)
        for hour_local in range(8, 17):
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
            "no_plan": 4,
            "late_forecast": 0,
            "negative_bad": -2,
            "bool_bad": cast(int, True),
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
                "missing_price": 3,
                "zero_bad": 0,
                "bool_bad": cast(int, True),
                "workspace_name": 7,
                "st1_secret_unpriced": 5,
            },
            forecast=fc_cost,
            plan=plan_cost,
            delta_tl=delta_tl,
            any_rate_not_final=True,
            non_final_year=2027,
            quarter_hour_unsupported=False,
            has_fixed_support=False,
        ),
        strongest_days=strongest,
        worst_days=worst_days,
        worst_hours=worst_hours,
        hours=hours,
    )


def test_ready_customer_pack_payload_projects_strict_allowlist_and_strips_all_canaries() -> None:
    pack = _settled_january_2027_pack()

    payload = customer_pack_payload(pack, plant_name="  Güneş GES  ")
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
    assert payload["title"] == CUSTOMER_PROOF_TITLE == "Santraliniz tek başına uzlaşsaydı"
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
        "meter_status_label": "UEVM yeniden okundu",
        "meter_last_read_at": pack.provenance.meter_last_read_at.isoformat()
        if pack.provenance.meter_last_read_at
        else None,
        "meter_source": SETTLEMENT_METER_SOURCE,
        "plan_source": FIRST_KGUP_PLAN_SOURCE,
        "cutoff_local": "09.00",
        "kgup_deadline_local": "15.30",
        "live_on_time_days": 31,
        "live_late_days": 0,
        "recalculated_days": 0,
        "missing_forecast_days": 0,
    }
    assert payload["coverage"]["left_out_counts"] == {"no_plan": 4}
    assert payload["costs"]["assumption_title"] == "Santraliniz tek başına uzlaşsaydı"
    assert payload["costs"]["basis"] == COST_BASIS_TEXT
    assert payload["costs"]["caveat"] == ERROR_COST_CAVEAT
    assert payload["costs"]["is_partial"] is True
    assert payload["costs"]["unpriced_by_reason"] == {"missing_price": 3}
    assert payload["costs"]["non_final_year"] == 2027
    assert payload["costs"]["non_final_note"] == non_final_rate_note(2027)
    assert payload["settlement"]["review_on"] == "2027-02-16"
    assert payload["disclaimers"] == {
        "solo_settlement_title": CUSTOMER_PROOF_TITLE,
        "solo_settlement_basis": COST_BASIS_TEXT,
        "error_cost_caveat": ERROR_COST_CAVEAT,
        "cutoff_caveat": CUTOFF_CAVEAT,
        "settlement_calendar_note": SETTLEMENT_CALENDAR_NOTE,
        "meter_notes": [
            PROVISIONAL_VS_SETTLED_NOTE,
            SETTLEMENT_ONLY_NOTE,
            NO_FALLBACK_FILL_NOTE,
            RECHECKED_NOT_CONFIRMED_NOTE,
        ],
        "forecast_notes": [ALL_LIVE_FORECASTS_NOTE],
        "non_final_rate_note": non_final_rate_note(2027),
    }
    assert payload["refusals"] == []

    # Without explicit plant_name (or blank whitespace), internal pack.plant_name is never copied.
    default_name_payload = customer_pack_payload(pack, plant_name="   ")
    _assert_customer_safe(default_name_payload)
    assert default_name_payload["plant_name"] is None


def test_final_confirmed_and_ineligible_costs_and_forecast_notes_variants() -> None:
    base = _settled_january_2027_pack(meter_status=MeterStatus.FINAL_CONFIRMED)
    override_now = datetime(2027, 2, 20, 12, 0, tzinfo=MARKET_ZONE).astimezone(UTC)
    pack = replace(
        base,
        provenance=replace(
            base.provenance,
            meter_last_read_at=None,
            live_late_days=2,
            recalculated_days=1,
            missing_forecast_days=1,
        ),
        costs=CostSummary(
            eligible=False,
            priced_hours=0,
            total_paired_hours=base.coverage.paired_hours,
            unpriced_by_reason={},
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            non_final_year=cast(int, True),
            quarter_hour_unsupported=True,
            has_fixed_support=True,
        ),
    )

    payload = customer_pack_payload(pack, generated_at=override_now)
    _assert_customer_safe(payload)
    assert payload["status"] == "ready"
    assert payload["generated_at"] == override_now.isoformat()
    assert payload["source_basis"]["meter_status"] == "FINAL_CONFIRMED"
    assert payload["source_basis"]["meter_last_read_at"] is None
    assert payload["costs"]["forecast"] is None
    assert payload["costs"]["plan"] is None
    assert payload["costs"]["delta_tl"] is None
    assert payload["costs"]["non_final_year"] is None
    assert payload["costs"]["non_final_note"] is None
    assert payload["disclaimers"]["meter_notes"] == [
        PROVISIONAL_VS_SETTLED_NOTE,
        SETTLEMENT_ONLY_NOTE,
        NO_FALLBACK_FILL_NOTE,
    ]
    assert payload["disclaimers"]["forecast_notes"] == [
        recalculated_note(1),
        LATE_FORECASTS_EXCLUDED_NOTE,
        missed_days_note(1),
    ]


def test_losing_month_and_bad_days_are_preserved_honestly_without_hiding_worst_days() -> None:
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
    assert Decimal(metrics["forecast_mae_mwh"]) > Decimal(metrics["kgup_mae_mwh"])
    assert Decimal(metrics["mae_lead_mwh"]) < Decimal(0)
    assert payload["costs"]["delta_tl"] == "18450.75"

    assert len(metrics["worst_days"]) == 3
    assert [row["day"] for row in metrics["worst_days"]] == [
        "2027-01-04",
        "2027-01-12",
        "2027-01-23",
    ]
    assert all(
        Decimal(row["forecast_mae_mwh"]) > Decimal(row["plan_mae_mwh"] or "0")
        for row in metrics["worst_days"]
    )
    assert all(Decimal(row["lead_mwh"] or "0") < Decimal(0) for row in metrics["strongest_days"])
    assert len(metrics["worst_hours"]) == 3
    assert all(
        Decimal(row["forecast_error_mwh"]) > Decimal(row["plan_error_mwh"] or "0")
        for row in metrics["worst_hours"]
    )


def test_december_2026_st1_partial_live_history_and_replays_report_insufficient_history() -> None:
    # ST1 live forecasts began 27 Dec 2026: 1..26 are replays, 27..31 are live (5 days).
    dec_hours: list[PackHour] = []
    for day_num in range(1, 32):
        day = date(2026, 12, day_num)
        is_live = day_num >= 27
        for hour_local in range(8, 17):
            dec_hours.append(
                _make_hour(
                    day,
                    hour_local,
                    origin=ForecastOrigin.LIVE_ON_TIME if is_live else ForecastOrigin.RECALCULATED,
                    forecast="10.200" if is_live else None,
                    left_out_reason=None if is_live else "recalculated_forecast",
                )
            )

    cal = settlement_calendar(date(2026, 12, 31))
    assert isinstance(cal, SettlementCalendar)
    check_moment = datetime(2027, 1, 20, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC)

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
    codes = {item.code for item in guardrail_refusals}
    assert PackRefusalCode.INSUFFICIENT_PAIRED_DAYS in codes
    assert PackRefusalCode.INSUFFICIENT_PAIRED_HOURS in codes

    poisoned_refusals = tuple(
        PackRefusal(
            item.code,
            "INTERNAL-REFUSAL-NOTE /srv/pyracast/st1.csv Solcast Open-Meteo",
            {
                **(item.details or {}),
                "tenant_id": 987651,
                "workspace_name": "ST1_CANARY",
                "operator_id": "zq-handle",
                "path": "/mnt/internal/st1",
            },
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
        generated_at=check_moment,
        refusals=poisoned_refusals,
    )

    payload = customer_pack_payload(refused)
    _assert_customer_safe(payload)
    assert payload["status"] == "insufficient_history"
    assert (
        payload["message"]
        == INSUFFICIENT_HISTORY_MESSAGE
        == "Karşılaştırma için yeterli doğrulanmış geçmiş henüz oluşmadı."
    )
    assert {item["code"] for item in payload["refusals"]} == {
        "INSUFFICIENT_PAIRED_DAYS",
        "INSUFFICIENT_PAIRED_HOURS",
    }
    assert any(
        "25 gün" in item["message"] and "5 gün" in item["message"] for item in payload["refusals"]
    )

    # On 29 Dec 2026 itself, validate_period rejects Dec 2026 before month-end.
    in_month = validate_period(date(2026, 12, 1), date(2026, 12, 31), date(2026, 12, 29))
    assert in_month is not None
    assert in_month.code == PackRefusalCode.INVALID_PERIOD
    in_month_payload = customer_pack_payload(
        PackRefused(
            kind=PackKind.EVIDENCE,
            tenant_id=987651,
            plant_id=987653,
            plant_name="ST1-INTERNAL",
            first_day=None,
            last_day=None,
            generated_at=datetime(2026, 12, 29, 12, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
            refusals=(in_month,),
        ),
        first_day=date(2026, 12, 1),
        last_day=date(2026, 12, 31),
    )
    _assert_customer_safe(in_month_payload)
    assert in_month_payload["status"] == "insufficient_history"
    assert in_month_payload["period"]["first_day"] == "2026-12-01"
    assert in_month_payload["period"]["last_day"] == "2026-12-31"


def test_defense_in_depth_downgrades_unverified_or_short_packs_to_insufficient_history() -> None:
    settled = _settled_january_2027_pack()

    # 1) Provisional pack built before Feb 16, 2027 review day (allow_provisional=True on Feb 2).
    feb_2 = datetime(2027, 2, 2, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC)
    provisional_pack = replace(
        settled,
        generated_at=feb_2,
        provenance=replace(
            settled.provenance,
            meter_status=MeterStatus.REALTIME_PROVISIONAL,
            rechecked_after_review=False,
        ),
    )
    prov_payload = customer_pack_payload(provisional_pack)
    _assert_customer_safe(prov_payload)
    assert prov_payload["status"] == "insufficient_history"
    assert prov_payload["message"] == INSUFFICIENT_HISTORY_MESSAGE
    assert [item["code"] for item in prov_payload["refusals"]] == ["PROVISIONAL_ONLY"]

    # 2) Preliminary settlement or pre-review snapshot on Feb 15, 2027 (before Feb 16 review_on).
    feb_15 = datetime(2027, 2, 15, 18, 0, tzinfo=MARKET_ZONE).astimezone(UTC)
    pre_review_pack = replace(settled, generated_at=feb_15)
    pre_payload = customer_pack_payload(
        pre_review_pack,
        generated_at=datetime(2027, 2, 17, 9, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
    )
    _assert_customer_safe(pre_payload)
    assert pre_payload["status"] == "insufficient_history"
    assert [item["code"] for item in pre_payload["refusals"]] == ["SETTLEMENT_UNVERIFIED"]

    # 3) Short period (<25 days), zero live forecasts, <25 paired days, and <200 paired hours.
    short_pack = replace(
        settled,
        first_day=date(2026, 12, 27),
        last_day=date(2026, 12, 31),
        provenance=replace(settled.provenance, live_on_time_days=0),
        coverage=replace(
            settled.coverage, period_days=5, expected_hours=45, paired_days=0, paired_hours=0
        ),
    )
    short_payload = customer_pack_payload(short_pack)
    _assert_customer_safe(short_payload)
    assert short_payload["status"] == "insufficient_history"
    assert {item["code"] for item in short_payload["refusals"]} == {
        "INVALID_PERIOD",
        "NO_LIVE_FORECAST",
        "INSUFFICIENT_PAIRED_DAYS",
        "INSUFFICIENT_PAIRED_HOURS",
    }


def test_none_input_and_data_quality_refusals_and_validation_errors() -> None:
    # None input (no matched ST1 history yet) -> insufficient_history.
    none_default = customer_pack_payload(None)
    _assert_customer_safe(none_default)
    assert none_default["status"] == "insufficient_history"
    assert none_default["message"] == INSUFFICIENT_HISTORY_MESSAGE
    assert none_default["period"]["label"] is None
    assert none_default["refusals"] == []

    # Unordered period bounds produce None label cleanly.
    unordered = customer_pack_payload(
        None,
        generated_at=datetime(2026, 12, 29, 10, 0, tzinfo=UTC),
        first_day=date(2026, 12, 31),
        last_day=date(2026, 12, 1),
    )
    assert unordered["period"]["label"] is None

    # Non-history data-quality refusal -> status == "refused", message == PROOF_REFUSED_MESSAGE.
    quality_refused = PackRefused(
        kind=PackKind.EVIDENCE,
        tenant_id=987651,
        plant_id=987653,
        plant_name="ST1-INTERNAL",
        first_day=date(2027, 1, 1),
        last_day=date(2027, 1, 31),
        generated_at=datetime(2027, 2, 18, 10, 0, tzinfo=UTC),
        refusals=(
            PackRefusal(
                PackRefusalCode.CLOCK_SHIFT,
                "INTERNAL-REFUSAL-NOTE Solcast",
                {"tenant_id": 987651},
            ),
            PackRefusal(PackRefusalCode.UNDECLARED_STOP, "OP-42 /mnt/secret"),
        ),
    )
    ref_payload = customer_pack_payload(quality_refused)
    _assert_customer_safe(ref_payload)
    assert ref_payload["status"] == "refused"
    assert ref_payload["message"] == PROOF_REFUSED_MESSAGE
    assert ref_payload["refusals"] == [
        {"code": "CLOCK_SHIFT", "message": format_refusal_message(PackRefusalCode.CLOCK_SHIFT)},
        {
            "code": "UNDECLARED_STOP",
            "message": format_refusal_message(PackRefusalCode.UNDECLARED_STOP),
        },
    ]

    # Missing or non-int details on INSUFFICIENT_PAIRED_DAYS / HOURS fall back to canonical message.
    malformed_details = PackRefused(
        kind=PackKind.EVIDENCE,
        tenant_id=987651,
        plant_id=987653,
        plant_name="ST1-INTERNAL",
        first_day=date(2026, 12, 1),
        last_day=date(2026, 12, 31),
        generated_at=datetime(2027, 1, 20, 10, 0, tzinfo=UTC),
        refusals=(
            PackRefusal(PackRefusalCode.INSUFFICIENT_PAIRED_DAYS, "bad", None),
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                "bad",
                {"hours": cast(int, True), "required_hours": "ST1_CANARY"},
            ),
        ),
    )
    malformed_payload = customer_pack_payload(malformed_details)
    _assert_customer_safe(malformed_payload)
    assert malformed_payload["refusals"] == [
        {"code": "INSUFFICIENT_PAIRED_DAYS", "message": INSUFFICIENT_HISTORY_MESSAGE},
        {"code": "INSUFFICIENT_PAIRED_HOURS", "message": INSUFFICIENT_HISTORY_MESSAGE},
    ]

    # Empty refusals tuple still yields insufficient_history.
    empty_refused = replace(malformed_details, refusals=())
    assert customer_pack_payload(empty_refused)["status"] == "insufficient_history"

    # Trial refusal kind, unknown refusal code, and unknown verdict code raise ValueError.
    trial_refused = replace(quality_refused, kind=PackKind.TRIAL)
    with pytest.raises(ValueError, match="only evidence packs"):
        customer_pack_payload(trial_refused)

    bad_code_refused = replace(
        quality_refused,
        refusals=(PackRefusal(cast(PackRefusalCode, "UNKNOWN_CODE"), "bad"),),
    )
    with pytest.raises(ValueError, match="Unsupported pack refusal code"):
        customer_pack_payload(bad_code_refused)

    settled = _settled_january_2027_pack()
    for allowed_verdict in ("closer", "few_days", "no_clear_difference", "plan_closer"):
        verdict_payload = customer_pack_payload(replace(settled, verdict_code=allowed_verdict))
        assert verdict_payload["status"] == "ready"
        assert verdict_payload["metrics"]["verdict"] == allowed_verdict

    with pytest.raises(ValueError, match="Unsupported evidence verdict code"):
        customer_pack_payload(replace(settled, verdict_code="ST1_CANARY"))


def test_operator_pack_payloads_and_copy_helpers_remain_intact() -> None:
    pack = _settled_january_2027_pack()
    admin_ev = evidence_pack_payload(pack)
    assert admin_ev["scope"]["tenant_id"] == 987651
    assert admin_ev["scope"]["is_internal"] is True

    no_read_pack = replace(
        pack,
        provenance=replace(pack.provenance, meter_last_read_at=None),
        costs=replace(
            pack.costs,
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            non_final_year=None,
        ),
    )
    admin_ev_no_cost = evidence_pack_payload(no_read_pack)
    assert admin_ev_no_cost["provenance"]["meter_last_read_at"] is None
    assert admin_ev_no_cost["costs"]["forecast"] is None
    assert admin_ev_no_cost["costs"]["non_final_note"] is None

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

    breakeven = BreakevenSummary(
        annual_price_tl=Decimal("48000.00"),
        vat_included=False,
        capacity_ac_mw=Decimal("10.000"),
        capacity_dc_mw=Decimal("12.000"),
        capacity_source="Kayıt",
        energy_source=AnnualEnergySource.CAPACITY_YIELD,
        annual_energy_mwh=Decimal("18000.000"),
        breakeven_tl_per_mwh=Decimal("2.67"),
        energy_period_label=None,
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
        paired_hours=279,
        expected_hours=279,
        coverage_percent=Decimal("100.0"),
        forecast_mae_mwh=Decimal("0.400"),
        paired_plan_hours=279,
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
        breakeven=breakeven,
        trial_run=trial_run,
        costs=pack.costs,
        hours=pack.hours,
    )
    tr_out = trial_pack_payload(trial_pack)
    assert tr_out["metrics"]["worst_day"] is not None
    tr_out_none = trial_pack_payload(
        replace(trial_pack, trial_run=replace(trial_run, worst_day=None))
    )
    assert tr_out_none["metrics"]["worst_day"] is None

    # Exercise all remaining pack_copy formatting and note branches.
    assert format_tr_decimal(Decimal("18000"), 0)
    assert format_tr_decimal(Decimal("-0.0001"), 2)
    assert format_tr_int(279)
    assert format_tr_date(date(2027, 2, 16))
    assert format_tr_datetime(datetime(2027, 2, 16, 9, 0, tzinfo=UTC))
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
