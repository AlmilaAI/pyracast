import json
import re
import unicodedata
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from email.message import Message
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.db import transaction
from django.test import Client
from django.urls import URLPattern, URLResolver, get_resolver
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.invitations import compose_invitation, invitation_digest
from pyracast.accounts.models import Membership, SupportVisit, WorkspaceInvitation
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.operations import reject_request, submit_production
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.connections.secrets import encrypt_secret
from pyracast.epias import EpiasPlant
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import (
    CollectionJob,
    ForecastResult,
    ForecastSnapshot,
    RequestAttempt,
)
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.detection_state import OutageReferenceSource
from pyracast.incidents.models import OutageCandidate
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.openmeteo.series import Model
from pyracast.plants.models import (
    CalibrationRun,
    ForecastSeries,
    MeasurementBasis,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.plants.outage_signals import DERATING_ALGORITHM, STOP_ALGORITHM, OutageSignal
from pyracast.plants.production_changes import ProductionChange, change_production
from pyracast.plants.production_import_runtime import deliver_production_import
from tests.support.change_request_boundaries import (
    RequestCase,
    incident_request,
    make_request_case,
    production_request,
    review_fingerprint,
)
from tests.support.domain import NOW, System, make_system
from tests.support.metering import FixtureClient, connect
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.method_email import method_email as method_email
from tests.support.notifications import LOCAL_MAIL, SLOT, attached_workbook
from tests.support.production_changes import provider
from tests.support.provisional_measurements import DAY, acquisition, hourly_readings
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.step_up import with_proof
from tests.support.support_visits import editing_on, support_headers

CUSTOMER_FIELDS = {
    "workspace_name",
    "forecast_basis",
    "panel_capacity_mwp",
    "limit_kind",
    "history_from",
    "history_through",
    "simulated",
    "configuration_assumed",
    "actor",
    "after_approval",
    "basis",
    "daylight_hours",
    "forecast_reasons",
    "meter_days",
    "meter_hours",
    "missing_field",
    "mount_kind",
    "other_generation_present",
    "progress",
    "remedy",
    "required_daylight_hours",
    "required_meter_days",
    "required_meter_hours",
    "storage_present",
    "support",
    "visit_id",
    "editing",
    "support_changed_at",
    "actual_energy_mwh",
    "actual_mwh",
    "action",
    "acceptance_date",
    "ac_capacity_mw",
    "ac_power",
    "dc_power",
    "display_units",
    "forecast_interval_minutes",
    "hourly_decimals",
    "hourly_step",
    "power",
    "scale",
    "summary_decimals",
    "summary_step",
    "added",
    "address",
    "address_roles",
    "addresses",
    "affected",
    "affected_mwh",
    "aggregated",
    "aggregator_code",
    "aggregator_name",
    "applied_observation_id",
    "applied_revision_id",
    "arrays",
    "array_overrides",
    "as_issued",
    "as_issued_available",
    "as_of",
    "assumed_state",
    "attention",
    "automatic",
    "availability",
    "availability_limit_at",
    "available_count",
    "counted_forecasts",
    "gate",
    "gate_at",
    "plan",
    "sale",
    "available_dc_mw",
    "available_end_date",
    "available_start_date",
    "awaits_approval",
    "axis_azimuth",
    "azimuth",
    "backtrack",
    "balance_groups",
    "base_revision",
    "baseline_energy_mwh",
    "baseline_source_kind",
    "before",
    "bifacial",
    "bifaciality",
    "call_letter_date",
    "call_letter_reference",
    "can_admin",
    "can_edit",
    "can_propose",
    "can_propose_revert",
    "restore_blocker",
    "can_revert",
    "can_review",
    "can_withdraw",
    "candidate_id",
    "capacity",
    "changed_days",
    "changes",
    "charges_from_grid",
    "closed_at",
    "code",
    "collected_at",
    "compared_hours",
    "comparison_end",
    "comparison_start",
    "complete",
    "configuration",
    "configuration_id",
    "confirm_implausible",
    "confirm_large_update",
    "conflict",
    "connected",
    "connection",
    "connection_agreement_date",
    "connection_power_mw",
    "consumption_sites",
    "contract_power_kw",
    "count",
    "coupling",
    "coverage_fraction",
    "coverage_seconds",
    "created",
    "created_at",
    "csrf_token",
    "current",
    "current_configuration",
    "currency",
    "daily_mae_mwh",
    "daily_reminder_limit",
    "damping_pct",
    "data_status",
    "date",
    "daylight",
    "daylight_only",
    "daylight_policy",
    "daylight_status",
    "daylight_windows",
    "days",
    "dc_capacity_mw",
    "dc_share",
    "decision_at",
    "decision_reason",
    "declared_configuration_id",
    "direction",
    "energy_mwh",
    "export_limit_source",
    "field_sources",
    "gamma_pdc",
    "gcr",
    "grid_level",
    "grid_level_source",
    "group_code",
    "group_name",
    "has_scheme_addition",
    "in_licence",
    "in_market_unit",
    "inverter_capacity_source",
    "inverter_make",
    "kind",
    "licence_choice",
    "max_angle",
    "measurement_basis_source",
    "mount",
    "mount_card",
    "mount_other",
    "not_known",
    "number",
    "other_description",
    "other_generation",
    "panels_mwp",
    "permitted_power_mw",
    "placement",
    "position",
    "power_mw",
    "present",
    "seller_source",
    "since",
    "site_equipment",
    "station_count",
    "stations",
    "stations_in_service",
    "storage",
    "surplus_to_grid",
    "thermal_class",
    "tilt",
    "deleted_at",
    "deliveries",
    "disclosure",
    "delivery_status",
    "duration_seconds",
    "edit_blocked_reason",
    "edit_unavailable_reason",
    "effect",
    "effective",
    "eic",
    "eligible",
    "email",
    "enabled",
    "end",
    "end_date",
    "ends_at",
    "ends_before",
    "energy",
    "entry",
    "error_mwh",
    "error_reduction_percent",
    "evaluated_at",
    "evidence_end",
    "evidence_start",
    "existing",
    "expected_lower_mwh",
    "expected_mwh",
    "expected_member_set",
    "expected_return_on",
    "expected_revision",
    "expected_revision_id",
    "expected_revert_token",
    "expected_version",
    "expires_at",
    "export_limit_mw",
    "feeds_consumer_at_connection_point",
    "fetched_at",
    "fields",
    "file_name",
    "financial_scenario",
    "first_date",
    "first_day",
    "forecast",
    "forecast_calculated_at",
    "forecast_complete",
    "forecast_configuration_assumed",
    "forecast_energy_mwh",
    "forecast_error_mwh",
    "forecast_hourly_mae_mwh",
    "forecast_id",
    "forecast_issued_at",
    "forecast_slot_at",
    "forecast_status",
    "forecast_time",
    "forecast_times",
    "forecast_update",
    "forecast_update_impact",
    "former_member",
    "freshness",
    "has_usable_password",
    "hide_recipients",
    "historical_assumed_days",
    "historical_forecast_days",
    "hours",
    "hourly_total_verdict",
    "hourly_verdict",
    "id",
    "idempotency_key",
    "idle_seconds",
    "ids",
    "imbalance_cost_share_pct",
    "incident",
    "incident_action",
    "incident_id",
    "incident_revision_ids",
    "incident_title",
    "incidents",
    "incompatible_plan_days",
    "include_workspace_members",
    "input_coverage_fraction",
    "input_coverage_seconds",
    "intervals",
    "interval_mae_mw",
    "inverter_capacity_mw",
    "inverter_station_count",
    "invitation_id",
    "invitations",
    "inviter",
    "is_platform_account",
    "is_reverted",
    "issue",
    "issued_at",
    "item_count",
    "language",
    "language_preference",
    "last_date",
    "last_delivery",
    "last_error",
    "last_usable_at",
    "late",
    "latitude",
    "licence_kind",
    "licence_power_mwe",
    "licence_power_mwm",
    "limit_mw",
    "live_forecast_days",
    "longitude",
    "marked",
    "market_code",
    "matched_days",
    "matched_hours",
    "matched_intervals",
    "margin_mwh",
    "mean_power_mw",
    "measured_energy_mwh",
    "measurement_basis",
    "measurement_basis_matches",
    "member_roles",
    "member_set",
    "members",
    "membership_id",
    "memberships",
    "message",
    "meter_code",
    "meter_sources",
    "mfa_required",
    "missing_count",
    "mode",
    "morning_update",
    "mounting_type",
    "mwh",
    "name",
    "native_intervals",
    "next",
    "notes",
    "observation",
    "observed_through",
    "open_loss_answer_id",
    "open_loss_next_ask_on",
    "open_loss_question",
    "operation",
    "options",
    "organization_id",
    "outage_scenario",
    "page",
    "parameters",
    "parameters_revision",
    "partial",
    "partial_energy_mwh",
    "pending_request_id",
    "pending_return_request_id",
    "pending_review_count",
    "period_end",
    "period_start",
    "plan_comparison",
    "comparison_cutoff_at",
    "comparison_interval_minutes",
    "closer",
    "daily_verdict",
    "plan_cost",
    "plan_hourly_mae_mwh",
    "plan_mode",
    "plan_source",
    "planned_energy_mwh",
    "planned_hours",
    "plans",
    "plans_enriched",
    "plans_recorded",
    "plans_unchanged",
    "plant",
    "plant_id",
    "plant_name",
    "plants_at_recipient_limit",
    "predicted_energy_mwh",
    "previous",
    "previous_answer_id",
    "other_basis_observations",
    "priced_hours",
    "priority",
    "processed_through",
    "production",
    "production_items",
    "production_start",
    "proposal",
    "proposal_id",
    "proposal_unavailable_reason",
    "proposed",
    "proposed_by",
    "provider_intervals",
    "provider_originals",
    "provisional",
    "provisional_hours",
    "compared_hour_days",
    "compared_plan_days",
    "equal_days",
    "forecast_closer_days",
    "forecast_daily_mae_mwh",
    "forecast_hourly_error_sum_mwh",
    "plan_closer_days",
    "plan_daily_mae_mwh",
    "plan_error_mwh",
    "plan_hourly_error_sum_mwh",
    "provisional_production",
    "purchase_start",
    "purge_after",
    "pyracast_cost",
    "quality",
    "quality_flags",
    "question",
    "reason",
    "recipient_count",
    "recipient_limit",
    "recipient_limit_exceeded",
    "recipient_roles",
    "recipients",
    "recorded_count",
    "regime",
    "region_id",
    "registered_name",
    "reminder",
    "request_id",
    "requested_days",
    "resolution_minutes",
    "result",
    "results",
    "retrospective",
    "retry_after",
    "revert_effective",
    "review_fingerprint",
    "review_reason",
    "review_status",
    "reviewed_at",
    "reviewed_by",
    "revision",
    "revision_id",
    "role",
    "rows",
    "rule",
    "same_metering_point",
    "savings",
    "scheduled_for",
    "scheme",
    "scheme_addition",
    "scheme_ends_on",
    "scheme_other",
    "scheme_version",
    "scope",
    "scored",
    "selection",
    "selection_mode",
    "seller",
    "seller_fee_currency",
    "seller_fee_per_mwh",
    "seller_other",
    "sent_at",
    "session_tag",
    "severity",
    "shortfall_cost_per_mwh",
    "showing_as_issued",
    "slot_at",
    "slot_scope",
    "source",
    "source_age_seconds",
    "source_kind",
    "source_version",
    "stale",
    "stale_reason",
    "start",
    "start_date",
    "starts_at",
    "starts_on",
    "state",
    "stations_out",
    "status",
    "subscriber_group",
    "subscriber_group_other",
    "sunrise",
    "sunset",
    "supersedes_id",
    "surplus_cost_per_mwh",
    "target_date",
    "tariff_time_structure",
    "tenant_id",
    "times",
    "timezone",
    "title",
    "today",
    "token",
    "total_mwh",
    "unavailable_reason",
    "unit",
    "unread",
    "unread_outcome_count",
    "update_failed",
    "updated_at",
    "user",
    "user_id",
    "username",
    "valid_coverage_seconds",
    "values",
    "version",
    "voltage_level",
    "warnings",
    "whole_plant",
    "windows",
    "workspace",
    "workspace_member_count",
    "workspace_recipients",
    "active",
    "column",
    "duplicate_of_existing",
    "file",
    "file_unit",
    "finished_at",
    "has_refused_csv",
    "interval_minutes",
    "job_id",
    "latest",
    "review",
    "review_version",
    "stop_reason",
    "timestamp_edge",
}
PRIVATE_VALUES = (
    "987654.321",
    "private-account-k05",
    "private-site-k05",
    "private-authorization-k05",
    "private-key-k05",
    "private-upload-k05",
    "private-file-label-k05",
    "private-reference-k05",
)
PRIVATE_KEYS = {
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
COMPARISON_EXPORT_ROUTE = (
    "api/tenants/<int:tenant_id>/regions/<int:region_id>/plants/<int:plant_id>/performance/export/"
)


def _name_tokens(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    unmarked = "".join(char for char in decomposed if unicodedata.category(char) != "Mn")
    return re.sub(r"[\W_]+", " ", unmarked.replace("\N{LATIN SMALL LETTER DOTLESS I}", "i")).strip()


PROVIDER_NAMES = sorted(
    {
        _name_tokens(name)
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
            "open blend",
            STOP_ALGORITHM,
            DERATING_ALGORITHM,
            *[member.value for member in Member],
            *[model.value for model in Model],
            *[domain for model in Model for domain in model.domains],
            *[domain for model in Model for domain in model.run_refusal_domains],
            *ForecastSeries.values,
            *ForecastSeries.labels,
            *OutageReferenceSource.values,
            *OutageReferenceSource.labels,
        )
    }
)


def provider_names(text: str) -> list[str]:
    padded = f" {_name_tokens(text)} "
    sources = [name for name in PROVIDER_NAMES if f" {name} " in padded]
    if "epias" in padded:
        sources.append("epias")
    return sources


def _json_strings(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _json_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _json_strings(value)
    elif isinstance(node, str):
        yield node


@pytest.mark.parametrize(
    ("encoded", "expected"),
    [
        (r'{"notice": "Source:\u00a0Solcast"}', ["solcast"]),
        (r'{"notice:\nDWD": true}', ["dwd"]),
        ('"İFS"', ["ifs"]),
        ('"AİFS"', ["aifs"]),
        ('"\N{LATIN SMALL LETTER DOTLESS I}con"', ["icon"]),
        ('"dwd_mtg_open_meteo"', ["dwd", "dwd mtg open meteo", "mtg", "open meteo"]),
        ('["NCEP", "ncep_gfs013"]', ["ncep", "ncep gfs013"]),
        ('"strong-sun-stop-v1"', ["strong sun stop v1"]),
        ('{"algorithm_version": "frozen-reference-derating-v1"}', ["frozen reference derating v1"]),
        ('"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"', []),
        ('"aZ7qDWD9k2sOLCASTx4kM0tG9b1Qf5U8Lx3yI9A7c6VeX8j1pH2m4rT0wN3k6s5u"', []),
        (r'{"source": "epias_first_kgup"}', ["epias"]),
        (r'{"label": "EP\u0130A\u015e", "value": "ep\u0131a\u015f"}', ["epias"]),
        ('"First plan (EPIAS)"', ["epias"]),
        ('"KGÜP"', []),
    ],
)
def test_provider_names_are_found_in_decoded_customer_text(
    encoded: str, expected: list[str]
) -> None:
    strings = _json_strings(json.loads(encoded))
    assert sorted({name for value in strings for name in provider_names(value)}) == expected


def _schema_fields(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        yield from node.get("properties", {})
        for value in node.values():
            yield from _schema_fields(value)
    elif isinstance(node, list):
        for value in node:
            yield from _schema_fields(value)


def _keys(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _keys(value)
    elif isinstance(node, list):
        for value in node:
            yield from _keys(value)


def _get_routes(patterns: list[URLPattern | URLResolver], prefix: str = "") -> Iterator[str]:
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from _get_routes(pattern.url_patterns, route)
        elif route.startswith(("api/session/", "api/tenants/")) and hasattr(
            getattr(pattern.callback, "cls", None), "get"
        ):
            yield route


def test_customer_schema_fields_are_an_allowlist() -> None:
    output = StringIO()
    call_command("spectacular", format="openapi-json", stdout=output)
    schema = json.loads(output.getvalue())
    fields = set(_schema_fields(schema["components"]))
    for operations in schema["paths"].values():
        for operation in operations.values():
            fields.update(parameter["name"] for parameter in operation.get("parameters", ()))
    assert fields == CUSTOMER_FIELDS
    assert fields.isdisjoint({"forecast_unavailable_reason", "forecast_unavailable_reasons"})
    readiness = [
        schema["components"]["schemas"][name]
        for name in (
            "ForecastReasonOutput",
            "HistoryProgressOutput",
            "ForecastWaitCodeEnum",
            "ForecastReasonActorEnum",
            "ProductionDataRemedyEnum",
            "MissingPowerFieldEnum",
            "ProgressBasisEnum",
        )
    ]
    for language in ("en", "tr"):
        messages = json.loads(
            (
                Path(__file__).parents[1] / "web" / "messages" / language / "workspace.json"
            ).read_text(encoding="utf-8")
        )
        readiness.append(messages["PlantConfiguration"]["forecastNotice"])
    for value in _json_strings(readiness):
        assert not provider_names(value)
        assert all(word not in value.lower() for word in ("analog", "level", "open-blend"))
    assert sorted({name for value in _json_strings(schema) for name in provider_names(value)}) == []
    schemas = schema["components"]["schemas"]
    original = schemas["ProductionProviderOutput"]
    assert (
        set(original["properties"])
        == set(original["required"])
        == {"starts_at", "ends_at", "energy_mwh", "quality", "source_kind", "provisional"}
    )
    assert {"retrieved_at", "source_version"}.isdisjoint(
        schemas["PlanComparisonDayOutput"]["properties"]
    )
    assert set(schemas["CountedGateForecastOutput"]["properties"]) == {
        "gate",
        "gate_at",
        "availability_limit_at",
        "forecast_slot_at",
        "energy_mwh",
        "reason",
        "hours",
    }
    assert {
        "forecast_id",
        "issue_id",
        "version_id",
        "committed_at",
        "incident_revision_ids",
        "overlay_revision_ids",
        "retrieved_at",
        "forecast_basis",
    }.isdisjoint(schemas["CountedGateForecastOutput"]["properties"])
    assert {
        name for name, fields in schemas.items() if "collected_at" in fields.get("properties", {})
    } == {"ReminderDeliveryOutput"}
    assert schemas["ProductionIntervalOutput"]["properties"]["revert_effective"] == {
        "allOf": [{"$ref": "#/components/schemas/RevertOutcomeOutput"}],
        "nullable": True,
    }
    assert schemas["ProductionItemOutput"]["properties"]["revert_effective"] == {
        "allOf": [{"$ref": "#/components/schemas/RevertOutcomeOutput"}],
        "nullable": True,
    }
    assert set(schemas["RevertOutcomeOutput"]["properties"]) == {"intervals", "token"}
    assert set(schemas["RevertIntervalOutput"]["properties"]) == {
        "ends_at",
        "energy_mwh",
        "provisional",
        "quality",
        "source_kind",
        "starts_at",
    }
    assert "source" not in schemas["RevertIntervalOutput"]["properties"]


def _stored_reference_manifest(binding_id: int, administrator_id: int) -> dict[str, Any]:
    return {
        "snapshot_id": 71,
        "binding_id": binding_id,
        "source_kind": "estimated_actuals",
        "source_product": "historical_rooftop_pv",
        "capacity_normalization": _stored_normalization(administrator_id),
        "reference_import": {
            "id": 7,
            "sha256": "b" * 64,
            "source_name": "private-upload-k05.json",
            "imported_at": NOW.isoformat(),
            "source_settings": {
                "product": "historical_rooftop_pv",
                "settings_matched": True,
                "unit": "kW",
                "timestamp_convention": "period_end",
                "period": "PT30M",
                "source_reference": "private-reference-k05",
                "upload_provenance": {
                    "transport": "json",
                    "file_metadata": {"site_label": "private-file-label-k05"},
                    "file_verified_fields": ["capacity"],
                    "operator_declared_fields": ["azimuth"],
                    "warnings": ["timezone_assumed"],
                    "binding_id": binding_id,
                },
            },
        },
    }


def _stored_normalization(administrator_id: int) -> dict[str, Any]:
    return {
        "id": 3,
        "policy": "capacity-ratio-v1",
        "source_snapshot_id": 11,
        "source_binding_id": 12,
        "source_capacity_kw": 1.0,
        "source_available_at": None,
        "target_capacity_kw": 2.0,
        "factor": 2.0,
        "authorized_by_id": administrator_id,
        "authorization_reference": "private-authorization-k05",
        "normalized_at": NOW.isoformat(),
        "raw_payload_capacity_kw": 1.0,
    }


def _store_provider_records(read: SeriesReads) -> None:
    system, plant = read.system, read.plant
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        provider="solcast",
        external_account_id="private-account-k05",
        authorization_reference="private-authorization-k05",
        encrypted_api_key=encrypt_secret("private-key-k05"),
    )
    SiteBinding.objects.filter(pk=system.binding.pk).update(site_id="private-site-k05")
    job = CollectionJob.objects.filter(binding=system.binding).earliest("pk")
    snapshot = ForecastSnapshot.objects.create(
        job=job,
        binding=system.binding,
        raw_payload={"resource_id": "private-site-k05"},
        normalized_intervals=[],
        collected_at=NOW,
        source_kind="forecast",
    )
    ForecastResult.objects.create(
        snapshot=snapshot,
        payload={
            "energy_kwh_m2": None,
            "complete": False,
            "quality_flags": ["unvalidated"],
            "reference_capacity_normalization": _stored_normalization(system.admin.pk),
        },
        published_at=NOW,
    )
    assert plant.current_configuration is not None
    CalibrationRun.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        binding=system.binding,
        requested_by=system.member,
        window_start=NOW.date(),
        window_end=NOW.date(),
        cutoff_at=NOW,
        dataset_manifest={
            "sources": {
                "2026-11-08": _stored_reference_manifest(system.binding.pk, system.admin.pk)
            }
        },
        dataset_sha256="a" * 64,
        result={"quality_flags": ["unvalidated"]},
    )


def _outage_candidates(read: SeriesReads) -> set[int]:
    signals = []
    for index, (source, algorithm_version) in enumerate(
        zip(OutageReferenceSource, (STOP_ALGORITHM, DERATING_ALGORITHM), strict=True)
    ):
        start = NOW - (4 - 2 * index) * HOUR
        end = start + HOUR
        signals.append(
            OutageSignal(
                kind="short_stop",
                starts_at=start,
                ends_at=end,
                observed_through=end,
                severity=1,
                actual_mwh=0,
                expected_mwh=2,
                status="recovered",
                evidence={
                    "comparison_intervals": [[start.isoformat(), end.isoformat()]],
                    "reference_source": source.value,
                    "reference_model": source.label,
                    "provider_account_id": read.system.account.pk,
                    "source_site_id": "private-site-k05",
                    "authorization_reference": "private-authorization-k05",
                },
                algorithm_version=algorithm_version,
            )
        )
    sync_signals(
        read.plant.pk,
        signals=signals,
        evaluated_at=NOW,
        evidence_start=NOW - 4 * HOUR,
        evidence_end=NOW,
    )
    stored = tuple(
        OutageCandidate.objects.filter(plant=read.plant).values_list(
            "pk", "evidence__reference_source", "algorithm_version"
        )
    )
    assert sorted(source for _, source, _ in stored) == sorted(OutageReferenceSource.values)
    assert {algorithm for _, _, algorithm in stored} == {STOP_ALGORITHM, DERATING_ALGORITHM}
    return {pk for pk, _, _ in stored}


def _route_queries(route: str) -> Iterator[dict[str, str]]:
    if route.endswith("/forecast/"):
        for offset in (-1, 1):
            yield {"date": local_day(offset).isoformat()}
    elif route.endswith("/production/"):
        day = local_day(-1).isoformat()
        yield {"start_date": day, "end_date": day}
    elif route == COMPARISON_EXPORT_ROUTE or route.endswith("/performance/"):
        for offset, mode, source in (
            (-1, "live", "company"),
            (-1, "automatic", "first_kgup"),
            (-2, "automatic", "first_kgup"),
            (-1, "historical", "company"),
            (-1, "historical", "first_kgup"),
        ):
            day = local_day(offset).isoformat()
            query = {"start_date": day, "end_date": day, "plan_mode": mode}
            if source:
                query["plan_source"] = source
            yield query
    else:
        yield {}


def _workbook_strings(content: bytes, disposition: str, automatic: bool) -> set[str]:
    header = Message()
    header["Content-Disposition"] = disposition
    filename = header.get_filename()
    assert filename
    strings = {filename}
    workbook = load_workbook(BytesIO(content))
    try:
        daily, hourly, *plan, basis = workbook.worksheets
        assert basis.title in ("Forecast basis", "Tahmin temeli")
        strings.add(str(workbook.properties.title))
        assert daily.max_row > 1
        assert hourly.max_row > 1
        assert len(plan) == (0 if automatic else 1)
        if automatic:
            no_comments = all(
                cell.comment is None
                for sheet in workbook.worksheets
                for row in sheet.iter_rows()
                for cell in row
            )
            assert no_comments
        else:
            assert plan[0].max_row > 1
        for sheet in workbook.worksheets:
            strings.add(sheet.title)
            for row in sheet.iter_rows():
                for cell in row:
                    if cell.value is not None:
                        strings.add(str(cell.value))
                    if cell.comment is not None:
                        strings.update((cell.comment.text, cell.comment.author))
    finally:
        workbook.close()
    return strings


def _confidentiality_hits(
    content: str, keys: set[str], strings: set[str], surface: str
) -> list[str]:
    assert not [value for value in PRIVATE_VALUES if value in content], surface
    return sorted(
        (PRIVATE_KEYS & keys) | {name for value in strings for name in provider_names(value)}
    )


def _private_stages() -> dict[str, object]:
    return {
        "daylight": [True] * 24,
        "unity_mw": [987654.321] * 24,
        "blend_mw": [1.0] * 24,
        "pooled_mw": [1.0] * 24,
        "uncapped_mw": [1.0] * 24,
        "corrected_mw": [None] * 24,
        "floored_mw": [None] * 24,
    }


@pytest.mark.django_db(transaction=True)
def test_customer_surfaces_never_name_a_provider(series_reads: SeriesReads) -> None:
    read = series_reads
    system = read.system
    proposer = User.objects.create_user(username="proposer")
    Membership.objects.create(user=proposer, tenant=system.tenant)
    request = production_request(RequestCase(system, read.plant, proposer))
    _store_provider_records(read)
    read.seed_readings()
    config = read.plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, read.plant)), day=local_day(-1))
    stages = _private_stages()
    read.issue(-1, issued_at=plan_day_start(read, -1) - 13 * HOUR, stages=stages)
    today = read.issue(0, stages=stages)
    tomorrow = read.issue(1, stages=stages)
    retrospective_plan_issue(read, -1, time(8), stages=stages)
    retrospective_plan_issue(read, -2, time(8), stages=stages)
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW - HOUR)
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=NOW,
        available_at=NOW,
        preparation_deadline=NOW + timedelta(minutes=15),
        prepared_at=NOW,
        forecast_kind="saved_complete",
        forecast_complete=True,
        sent_at=NOW,
        status="sent",
        method_issue=tomorrow,
        today_issue=today,
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-1, -2):
        official_day(read, mapping, offset)
    company_plan(read, -1, {12: 12}, priced=True)
    candidate_ids = _outage_candidates(read)
    upload = read.client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{read.plant.pk}/production/imports/",
        {
            "file": SimpleUploadedFile(
                "history.csv", b"Start,End,MW\n2026-11-01 11:00,2026-11-01 12:00,=1+1\n"
            )
        },
    )
    assert upload.status_code == 201, upload.content
    job_id = upload.json()["id"]
    deliver_production_import(job_id, admit_background=lambda *_: True, mark_served=lambda *_: None)

    values = {
        "tenant_id": system.tenant.pk,
        "region_id": system.region.pk,
        "plant_id": read.plant.pk,
        "request_id": request.pk,
        "job_id": job_id,
    }
    routes = sorted(_get_routes(get_resolver().url_patterns))
    assert len(routes) == 24
    hits: dict[str, list[str]] = {}
    for language in ("en", "tr"):
        for route in routes:
            path = "/" + route
            for name, value in values.items():
                path = path.replace(f"<int:{name}>", str(value))
            for query in _route_queries(route):
                surface = f"{language} {route} {query}"
                response = read.client.get(path, query, headers={"Accept-Language": language})
                assert response.status_code == 200, (surface, response.content)
                assert response.headers["Content-Language"] == language, surface
                if route.endswith("/refused.csv"):
                    content = b"".join(response).decode("utf-8-sig")
                    assert "formula_cell" in content
                    keys = set(content.splitlines()[0].split(","))
                    strings = {content}
                elif route == COMPARISON_EXPORT_ROUTE:
                    strings = _workbook_strings(
                        response.content,
                        response.headers["Content-Disposition"],
                        query["plan_mode"] == "automatic",
                    )
                    content, keys = "\n".join(strings), strings
                else:
                    data = response.json()
                    if route.endswith("/outage-candidates/"):
                        assert sorted(row["id"] for row in data["results"]) == sorted(candidate_ids)
                    elif route.endswith("/forecast/"):
                        assert data["date"] == query["date"]
                        assert data["result"]["intervals"]
                    elif route.endswith("/performance/"):
                        [day] = data["days"]
                        assert day["status"] == "matched"
                        assert day["plan_comparison"]["hours"]
                        assert data["plan_comparison"]["matched_hours"] > 0
                    elif route.endswith("/production/"):
                        assert any(row["provider_originals"] for row in data["intervals"])
                    elif route.endswith("/reminders/"):
                        [sent] = data["deliveries"]
                        assert sent["id"] == delivery.pk
                        assert sent["status"] == "sent"
                    elif route.endswith("/sites/"):
                        [site] = [row for row in data["results"] if row["id"] == system.region.pk]
                        assert site["reminder"]["last_delivery"]["status"] == "sent"
                    content = response.content.decode()
                    keys = set(_keys(data))
                    strings = set(_json_strings(data))
                if disclosures := _confidentiality_hits(content, keys, strings, surface):
                    hits[surface] = disclosures

        messages = Path(__file__).resolve().parents[1] / "web" / "messages" / language
        catalogs = sorted(messages.glob("*.json"))
        assert catalogs
        for catalog in catalogs:
            content = catalog.read_text(encoding="utf-8")
            surface = f"web/messages/{language}/{catalog.name}"
            data = json.loads(content)
            if disclosures := _confidentiality_hits(
                content, set(_keys(data)), set(_json_strings(data)), surface
            ):
                hits[surface] = disclosures
    assert hits == {}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_calculation_stages_and_issue_links_are_private_in_forecast_mail(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    language: str,
    settings: Any,
) -> None:
    _, _, delivery, facts = method_email
    settings.MAILERS = LOCAL_MAIL
    delivery.language = language
    delivery.save(update_fields=("language",))
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 40, stages=_private_stages())
    tomorrow = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50, stages=_private_stages())

    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.method_issue_id == tomorrow.pk
    assert delivery.today_issue_id == today.pk
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    ((html, mimetype),) = message.alternatives
    assert mimetype == "text/html"
    assert isinstance(html, str)
    surfaces = [str(message.subject), str(message.body), html]
    workbook = attached_workbook(message)
    try:
        for sheet in workbook.worksheets:
            surfaces.append(sheet.title)
            surfaces.extend(str(cell) for row in sheet.values for cell in row)
    finally:
        workbook.close()
    assert all(
        marker not in value
        for marker in ("987654.321", "today_issue", "stages")
        for value in surfaces
    )


@pytest.mark.django_db(transaction=True)
def test_production_history_returns_customer_source_text_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    system, plant = case.system, case.plant
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    assert plant.current_configuration_id is not None
    source = "Solcast sheet · EPİAŞ/EPIAS"
    change_production(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        changes=[
            ProductionChange(
                start, start + timedelta(hours=1), None, "set", Decimal(2), source=source
            )
        ],
    )
    client = Client()
    client.force_login(system.member)
    for language in ("en", "tr"):
        response = client.get(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/",
            {"start_date": DAY.isoformat(), "end_date": DAY.isoformat()},
            headers={"Accept-Language": language},
        )
        assert response.status_code == 200
        [interval] = [row for row in response.json()["intervals"] if row["effective"]]
        assert interval["effective"]["source"] == source
        assert interval["observation"]["source"] == source


@pytest.mark.django_db(transaction=True)
def test_reminder_settings_ignore_the_request_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    before = client.get(path)
    RequestAttempt.objects.create(
        provider_account=system.account,
        binding=system.binding,
        utc_day=now.astimezone(UTC).date(),
        created_at=now,
        purpose="forecast",
        outcome="succeeded",
    )
    after = client.get(path)

    assert before.status_code == after.status_code == 200
    assert before.content == after.content


OPERATOR_NAME, OPERATOR_HANDLE = "Zerrin Quorum", "zq-support-handle"
OPERATOR_ADDRESS = "zq-support-operator@example.test"
SUPPORT_INVITEE = "invited-by-support@example.test"
DECIDER_ADDRESS = "former-decider@example.test"


def _operator_in_visit(tenant_id: int) -> tuple[Client, SupportVisit]:
    first, last = OPERATOR_NAME.split()
    operator = User.objects.create_user(
        username=OPERATOR_HANDLE,
        email=OPERATOR_ADDRESS,
        first_name=first,
        last_name=last,
        is_staff=True,
        is_superuser=True,
    )
    factor = Authenticator.objects.create(user=operator, type=Authenticator.Type.TOTP, data={})
    client = Client()
    client.force_login(operator)
    with_proof(client, operator, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    opened = client.post(f"/admin/workspaces/{tenant_id}/open/", {"reason": "Ticket 12"})
    assert opened.status_code == 303
    visit = SupportVisit.objects.get(user=operator)
    editing_on(client, visit)
    return client, visit


def _actor_shapes(node: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(node, dict):
        for key, value in node.get("properties", {}).items():
            if key.endswith(("_by", "_by_id")) or key == "inviter":
                yield key, value
        for value in node.values():
            yield from _actor_shapes(value)
    elif isinstance(node, list):
        for value in node:
            yield from _actor_shapes(value)


def test_the_customer_schema_names_an_actor_only_by_the_name_shown_to_customers() -> None:
    output = StringIO()
    call_command("spectacular", format="openapi-json", stdout=output)
    schema = json.loads(output.getvalue())
    shapes = dict(_actor_shapes(schema["components"]))
    assert sorted(shapes) == ["inviter", "proposed_by", "reviewed_by"]
    assert schema["components"]["schemas"]["UserOutput"] == {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }
    assert shapes["inviter"] == {"type": "string", "nullable": True}


def _shown(answer: Any) -> str:
    return json.dumps(answer, ensure_ascii=False, default=str)


def _former_member_decides(case: RequestCase, request_id: int) -> None:
    # An ordinary account decides as the administrator, leaves, and later becomes a platform one.
    tenant = case.system.tenant
    decider = User.objects.create_user(username="former-decider", email=DECIDER_ADDRESS)
    Membership.objects.filter(tenant=tenant, user=case.system.member).update(role="viewer")
    Membership.objects.create(user=decider, tenant=tenant, role="admin")
    reject_request(WorkspaceMember(decider), tenant.pk, request_id, reason="Checked")
    Membership.objects.filter(user=decider).delete()
    Membership.objects.filter(tenant=tenant, user=case.system.member).update(role="admin")
    User.objects.filter(pk=decider.pk).update(is_staff=True, is_superuser=True)


@pytest.mark.django_db(transaction=True)
def test_what_support_did_in_a_visit_is_shown_as_pyracast_support_without_the_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    tenant = case.system.tenant
    proposal = production_request(case)
    member_decided = incident_request(case)
    _former_member_decides(case, member_decided.pk)
    client, visit = _operator_in_visit(tenant.pk)
    headers = support_headers(client, visit)
    base = f"/api/tenants/{tenant.pk}/"

    def write(path: str, body: dict[str, Any]) -> Any:
        return client.post(base + path, body, content_type="application/json", headers=headers)

    writes = [
        write(
            f"change-requests/{proposal.pk}/approve/",
            {"review_fingerprint": review_fingerprint(case, proposal)},
        ),
        write("invitations/", {"email": SUPPORT_INVITEE}),
        write("invitations/", {"email": "not-an-address"}),
    ]
    assert [response.status_code for response in writes] == [200, 201, 400]

    administrator, viewer = Client(), Client()
    administrator.force_login(case.system.member)
    viewer.force_login(case.proposer)
    plant = f"{base}regions/{case.system.region.pk}/plants/{case.plant.pk}/"
    production = plant + f"production/?start_date={NOW.date()}&end_date={NOW.date()}"
    paths = [
        "/api/tenants/",
        base + "change-requests/?scope=history",
        base + "change-requests/?scope=mine",
        base + f"change-requests/{proposal.pk}/",
        base + f"change-requests/{member_decided.pk}/",
        production,
    ]
    reads = [reader.get(path) for reader in (administrator, viewer) for path in paths]
    reads += [administrator.get(base + "invitations/"), administrator.get(base + "members/")]
    assert {response.status_code for response in reads} == {200}
    export = administrator.get(plant + "performance/export/")
    assert export.status_code == 200
    workbook = [
        [list(row) for row in sheet.iter_rows(values_only=True)]
        for sheet in load_workbook(BytesIO(export.content)).worksheets
    ]
    invitation = WorkspaceInvitation.objects.get(email=SUPPORT_INVITEE)
    rendered = []
    with transaction.atomic():
        for language in ("en", "tr"):
            message = compose_invitation(invitation.pk, language, NOW)
            assert isinstance(message, EmailMultiAlternatives)
            rendered.append([message.subject, message.body, str(message.alternatives[0][0])])
    invited_with = "support-preview-link"
    WorkspaceInvitation.objects.filter(pk=invitation.pk).update(
        token_hash=invitation_digest(invited_with)
    )
    previews = [
        Client(headers={"Accept-Language": language}).post(
            "/api/invitations/preview/", {"token": invited_with}, content_type="application/json"
        )
        for language in ("en", "tr")
    ]
    assert [preview.json()["inviter"] for preview in previews] == [
        "Pyracast support",
        "Pyracast destek ekibi",
    ]
    shown = _shown(
        [
            [response.json() for response in reads],
            [response.json() for response in writes],
            workbook,
            rendered,
            [preview.json() for preview in previews],
        ]
    )
    for hidden in (OPERATOR_NAME, OPERATOR_HANDLE, OPERATOR_ADDRESS, DECIDER_ADDRESS):
        assert hidden not in shown
    assert "recorded_by_id" not in shown
    detail = administrator.get(base + f"change-requests/{proposal.pk}/").json()
    assert (detail["reviewed_by"], detail["proposed_by"]) == (
        {"name": "Pyracast support"},
        {"name": case.proposer.username},
    )
    decided = viewer.get(base + f"change-requests/{member_decided.pk}/").json()
    assert decided["reviewed_by"] == {"name": "Pyracast support"}
    assert ChangeRequest.objects.get(pk=proposal.pk).reviewed_by_id == visit.user_id
    assert ProductionObservation.objects.filter(recorded_by_id=visit.user_id).exists()


@pytest.mark.django_db(transaction=True)
def test_customer_layout_payload_uses_field_sources_and_hides_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.plant_operations import make_plant

    system, _ = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/")
    assert response.status_code == 200, response.content
    payload = response.json()
    plant_data = payload["results"][0]
    assert "forecast_reasons" in plant_data["parameters"]
    assert "mounting_type" not in plant_data["current_configuration"]
    assert "inverter_capacity_mw" not in plant_data["current_configuration"]
    row = plant_data["capacity"]["rows"][0]
    assert "arrays" in row
    assert "stations" in row
    assert "storage" in row
    assert "other_generation" in row
    assert "field_sources" in row
    assert "field_sources" in row["arrays"][0]

    def walk_keys(node: object) -> set[str]:
        found: set[str] = set()
        if isinstance(node, dict):
            for key, value in node.items():
                found.add(key)
                if key != "field_sources":
                    found.update(walk_keys(value))
        elif isinstance(node, list):
            for item in node:
                found.update(walk_keys(item))
        return found

    keys = walk_keys(payload)
    assert "provenance" not in keys
    assert keys <= CUSTOMER_FIELDS | {"results", "next", "previous"}


@pytest.mark.django_db(transaction=True)
def test_revert_effective_carries_only_the_post_undo_value_and_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    system, plant = case.system, case.plant
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot09 = start + timedelta(hours=9)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)
    slot12 = start + timedelta(hours=12)
    slot13 = start + timedelta(hours=13)
    assert plant.current_configuration_id is not None

    # Pre-meter run-0 entry recorded by a support operator on slot09 with provider text and an
    # internal identifier in its stored manual source; revert_effective must never copy it.
    support_client, visit = _operator_in_visit(system.tenant.pk)
    sensitive_manual_source = "EPİAŞ Solcast private-site-k05 987654"
    support_saved = support_client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/changes/",
        {
            "configuration_id": plant.current_configuration_id,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": slot09.isoformat(),
                    "ends_at": slot10.isoformat(),
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": 2.25,
                    "source": sensitive_manual_source,
                }
            ],
        },
        content_type="application/json",
        headers=support_headers(support_client, visit),
    )
    assert support_saved.status_code == 200, support_saved.content

    eic = "40X000000000001R"
    realtime_identity = EpiasPlant(987654, eic, "EPİAŞ Solcast Realtime", "Solar")
    settlement_identity = EpiasPlant(987655, eic, "EPİAŞ Solcast Settlement", "Solar")

    class _NamedMeterClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (realtime_identity,)

        def resolve_settlement_plant(self, code: str) -> EpiasPlant | None:
            return settlement_identity if code == eic else None

    conn = connect(plant, system.admin, _NamedMeterClient(), identity=realtime_identity)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    assert configuration.code_run == 1

    realtime_sha = "r" * 64
    settlement_sha = "s" * 64
    for kind, provider_id, provider_name, values, sha, raw_marker in (
        (
            EpiasSourceKind.SETTLEMENT_INJECTION,
            settlement_identity.id,
            settlement_identity.name,
            ["3.75" if hour == 10 else None for hour in range(24)],
            settlement_sha,
            PRIVATE_VALUES[1],
        ),
        (
            EpiasSourceKind.REALTIME_GENERATION,
            realtime_identity.id,
            realtime_identity.name,
            ["3.25" if hour in (9, 11) else None for hour in range(24)],
            realtime_sha,
            PRIVATE_VALUES[2],
        ),
    ):
        provider_plant = {"id": provider_id, "eic": conn.eic, "name": provider_name}
        job = EpiasCollectionJob.objects.create(
            plant=plant,
            connection=conn,
            configuration=configuration,
            connection_revision=conn.revision,
            source_kind=kind,
            target_date=DAY,
            provider_plant=provider_plant,
            status=EpiasJobStatus.SUCCEEDED,
            scheduled_for=NOW + timedelta(minutes=1),
            available_at=NOW,
        )
        EpiasSnapshot.objects.create(
            job=job,
            connection=conn,
            configuration=configuration,
            attempt=1,
            source_kind=kind,
            target_date=DAY,
            provider_plant=provider_plant,
            raw_payload={"marker": raw_marker, "provider": "EPİAŞ", "site_id": "private-site-k05"},
            readings=hourly_readings(values, DAY),
            content_sha256=sha,
            collected_at=NOW,
            available_at=NOW,
        )

    saved_revisions = change_production(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(slot09, slot10, None, "set", Decimal("5.0"), source="Manual"),
            ProductionChange(slot10, slot11, None, "set", Decimal("5.25"), source="Manual"),
            ProductionChange(slot11, slot12, None, "set", Decimal("5.5"), source="Manual"),
            ProductionChange(slot12, slot13, None, "set", Decimal("5.75"), source="Manual"),
        ],
    )["ids"]

    allowed_outcome_keys = {"intervals", "token"}
    allowed_interval_keys = {
        "starts_at",
        "ends_at",
        "energy_mwh",
        "quality",
        "source_kind",
        "provisional",
    }
    allowed_sources = {"earlier_entered", "meter"}
    hidden_tokens = (
        sensitive_manual_source,
        "private-site-k05",
        str(realtime_identity.id),
        str(settlement_identity.id),
        eic,
        realtime_identity.name,
        settlement_identity.name,
        OPERATOR_NAME,
        OPERATOR_HANDLE,
        OPERATOR_ADDRESS,
        realtime_sha,
        settlement_sha,
        "snapshot_id",
        "recorded_by_id",
        "configuration_id",
        "code_run",
    )
    path = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/"
    )
    for role, user in (("admin", system.member), ("viewer", case.proposer)):
        client = Client()
        client.force_login(user)
        for language in ("en", "tr"):
            response = client.get(
                path,
                {
                    "start_date": DAY.isoformat(),
                    "end_date": DAY.isoformat(),
                    "native_intervals": "true",
                },
                headers={"Accept-Language": language},
            )
            assert response.status_code == 200, (role, language, response.content)
            intervals = response.json()["intervals"]
            by_slot = {
                (
                    datetime.fromisoformat(row["starts_at"]),
                    datetime.fromisoformat(row["ends_at"]),
                ): row["revert_effective"]
                for row in intervals
            }

            def iso_z(stamp: datetime) -> str:
                return stamp.isoformat().replace("+00:00", "Z")

            assert by_slot[(slot09, slot10)]["intervals"] == [
                {
                    "starts_at": iso_z(slot09),
                    "ends_at": iso_z(slot10),
                    "energy_mwh": 2.25,
                    "quality": "valid",
                    "source_kind": "earlier_entered",
                    "provisional": False,
                }
            ]
            assert by_slot[(slot10, slot11)]["intervals"] == [
                {
                    "starts_at": iso_z(slot10),
                    "ends_at": iso_z(slot11),
                    "energy_mwh": 3.75,
                    "quality": "valid",
                    "source_kind": "meter",
                    "provisional": False,
                }
            ]
            assert by_slot[(slot11, slot12)]["intervals"] == [
                {
                    "starts_at": iso_z(slot11),
                    "ends_at": iso_z(slot12),
                    "energy_mwh": 3.25,
                    "quality": "valid",
                    "source_kind": "meter",
                    "provisional": True,
                }
            ]
            assert by_slot[(slot12, slot13)]["intervals"] == []

            for row in intervals:
                revert_value = row["revert_effective"]
                if revert_value is None:
                    continue
                surface = f"{role} {language} {row['starts_at']}"
                assert set(revert_value) == allowed_outcome_keys, surface
                for entry in revert_value["intervals"]:
                    assert set(entry) == allowed_interval_keys, surface
                    assert entry["source_kind"] in allowed_sources, surface
                encoded = _shown(revert_value)
                disclosures = _confidentiality_hits(
                    encoded,
                    set(_keys(revert_value)),
                    set(_json_strings(revert_value)),
                    surface,
                )
                assert disclosures == [], surface
                for hidden in hidden_tokens:
                    assert hidden not in encoded, (surface, hidden)

    # A member revert proposal covering slot09 must likewise never expose the stored manual source.
    proposal = submit_production(
        WorkspaceMember(case.proposer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Restore earlier value",
        changes=[
            ProductionChange(
                slot09,
                slot10,
                saved_revisions[0],
                "revert",
                expected_revert_token=by_slot[(slot09, slot10)]["token"],
            )
        ],
    )
    inbox_path = f"/api/tenants/{system.tenant.pk}/change-requests/{proposal.pk}/"
    for role, user in (("admin", system.member), ("viewer", case.proposer)):
        client = Client()
        client.force_login(user)
        detail = client.get(inbox_path)
        assert detail.status_code == 200
        item = detail.json()["production_items"][0]
        for field_name in ("revert_effective", "proposed"):
            encoded = _shown(item[field_name])
            disclosures = _confidentiality_hits(
                encoded,
                set(_keys(item[field_name])),
                set(_json_strings(item[field_name])),
                f"inbox {role} {field_name}",
            )
            assert disclosures == [], (role, field_name)
            for hidden in hidden_tokens:
                assert hidden not in encoded, (role, field_name, hidden)


def test_forecast_assumptions_and_open_outage_filter_have_a_public_contract() -> None:
    output = StringIO()
    call_command("spectacular", format="openapi-json", stdout=output)
    schema = json.loads(output.getvalue())
    types = schema["components"]["schemas"]
    forecast = types["PlantForecastOutput"]["properties"]
    assert forecast["assumed_state"]["nullable"] is True
    fields = types["AssumedStateOutput"]["properties"]
    assert {key: field["type"] for key, field in fields.items()} == {
        "stations_in_service": "integer",
        "station_count": "integer",
        "panels_mwp": "number",
        "whole_plant": "boolean",
        "since": "string",
    }
    assert fields["since"]["format"] == "date"
    assert fields["since"]["nullable"]
    assert set(fields) | {"assumed_state"} <= CUSTOMER_FIELDS
    assert "morning_update" not in types["IncidentPage"]["properties"]
    assert "forecast_update" in forecast
    path = next(path for path in schema["paths"] if path.endswith("/plants/{plant_id}/outages/"))
    params = schema["paths"][path]["get"]["parameters"]
    assert "scope" in {item["name"] for item in params}
