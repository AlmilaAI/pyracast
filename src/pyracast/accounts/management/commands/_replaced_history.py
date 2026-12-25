import re
from collections import Counter

from django.core.management.base import CommandError
from django.db import transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from psycopg import sql

from pyracast.migration_history import HISTORY
from pyracast.schema_catalog import Catalog, differences, read_catalog, recorded

type MigrationKey = tuple[str, str]

# What PostgreSQL named after a table or a column that a replaced migration renamed later:
# the kind of object, its table, its name and the name a new database gives it.
RENAMED: tuple[tuple[str, str, str, str], ...] = (
    *(
        ("constraint", table, f"{table}_{old}_not_null", f"{table}_{new}_not_null")
        for table, old, new in (
            ("accounts_supportread", "screen", "resource"),
            ("change_requests_changerequest", "submitted_at", "created_at"),
            ("incidents_incidentrevision", "recorded_at", "created_at"),
            ("metering_eicverification", "available_at", "requested_at"),
            ("metering_epiascollectionjob", "next_attempt_at", "available_at"),
            ("metering_epiascollectionjob", "target_day", "target_date"),
            ("metering_epiassnapshot", "target_day", "target_date"),
            ("plants_productionobservation", "recorded_at", "created_at"),
        )
    ),
    (
        "constraint",
        "hosted_weather_weatherhistorysettings",
        "hosted_weather_weatherhistorysettings_calls_per_load_not_null",
        "hosted_weather_weatherhistoryset_calls_per_point_entry_not_null",
    ),
    (
        "constraint",
        "hosted_weather_weatherhistorysettings",
        "hosted_weather_weatherhistorysettings_calls_per_load_check",
        "hosted_weather_weatherhistorysettin_calls_per_point_entry_check",
    ),
    *(
        (
            "constraint",
            "metering_plantcodeproposal",
            f"metering_eiclookup_{suffix}",
            f"metering_plantcodeproposal_{suffix}",
        )
        for suffix in (
            "available_at_not_null",
            "candidates_not_null",
            "eic_not_null",
            "epias_name_not_null",
            "id_not_null",
            "manual_candidates_not_null",
            "manual_error_not_null",
            "manual_only_not_null",
            "outcome_not_null",
            "pkey",
            "plant_id_not_null",
            "provider_plant_id_check",
            "settlement_plant_id_check",
        )
    ),
    (
        "constraint",
        "metering_plantcodeproposal",
        "metering_eiclookup_plant_id_085ceb8b_fk_plants_plant_id",
        "metering_plantcodeproposal_plant_id_d2640692_fk_plants_plant_id",
    ),
    (
        "index",
        "metering_plantcodeproposal",
        "metering_eiclookup_plant_id_085ceb8b",
        "metering_plantcodeproposal_plant_id_d2640692",
    ),
    (
        "sequence",
        "metering_plantcodeproposal",
        "metering_eiclookup_id_seq",
        "metering_plantcodeproposal_id_seq",
    ),
)
RENAME = {
    "constraint": sql.SQL("ALTER TABLE {table} RENAME CONSTRAINT {old} TO {new}"),
    "index": sql.SQL("ALTER INDEX {old} RENAME TO {new}"),
    "sequence": sql.SQL("ALTER SEQUENCE {old} RENAME TO {new}"),
}


def holds_replaced_history(connection: BaseDatabaseWrapper) -> bool:
    applied = MigrationRecorder(connection).applied_migrations()
    return not applied.keys().isdisjoint(set(REPLACED) - set(HISTORY))


def adopt_new_history(connection: BaseDatabaseWrapper, *, write: bool) -> None:
    """Gives a database built by the replaced migrations the ledger of the new ones."""
    # The replaced ledger holds every name of the new one, so Django's own check of the
    # migrations of other packages answers before the ledger changes.
    MigrationLoader(connection).check_consistent_history(connection)
    recorder = MigrationRecorder(connection)
    replaced = recorder.migration_qs.filter(app__in={app for app, _ in REPLACED})
    with transaction.atomic(using=connection.alias):
        applied = Counter[MigrationKey](replaced.values_list("app", "name"))
        expected = Counter(REPLACED)
        _refuse(
            [f"{app}.{name}: not applied" for app, name in sorted((expected - applied).elements())]
            + [f"{app}.{name}: unknown" for app, name in sorted((applied - expected).elements())]
            + _schema_differences(connection, _with_old_names(recorded()))
        )
        if not write:
            return
        with connection.cursor() as cursor:
            for kind, table, old, new in RENAMED:
                cursor.execute(
                    RENAME[kind].format(
                        table=sql.Identifier(table),
                        old=sql.Identifier(old),
                        new=sql.Identifier(new),
                    )
                )
        _refuse(_schema_differences(connection, recorded()))
        replaced.delete()
        for key in HISTORY:
            recorder.record_applied(*key)


def _refuse(found: list[str]) -> None:
    if found:
        raise CommandError(
            "This database holds the migrations from before the history was restarted, but not "
            "exactly the state the new history starts from. Nothing was changed. "
            f"Differences: {'; '.join(found)}."
        )


def _with_old_names(catalog: Catalog) -> Catalog:
    old_names = {new: old for _, _, old, new in RENAMED}
    name = re.compile(rf"\b(?:{'|'.join(old_names)})\b")
    return {
        category: [
            [name.sub(lambda found: old_names[found[0]], value) for value in row] for row in rows
        ]
        for category, rows in catalog.items()
    }


def _schema_differences(connection: BaseDatabaseWrapper, expected: Catalog) -> list[str]:
    found = _as_first_written(_without_positions(read_catalog(connection)))
    return differences(found, _without_positions(expected))


# Once a dump was restored, PostgreSQL writes two conditions with other brackets: a list of
# varchar values, `x IN ('a', 'b')`, and the latitude range that opens a point check.
RESTORED_VALUE = r"\(('(?:[^']|'')*'::character varying)\)::text"
RESTORED_LIST = re.compile(rf"ARRAY\[{RESTORED_VALUE}(?:, {RESTORED_VALUE})*\]")
LATITUDES = "(latitude >= ('-90'::integer)::numeric) AND (latitude <= (90)::numeric)"


def _as_first_written(catalog: Catalog) -> Catalog:
    def first_written(definition: str) -> str:
        return RESTORED_LIST.sub(
            lambda found: f"({re.sub(RESTORED_VALUE, r'\1', found[0])})::text[]", definition
        ).replace(f"CHECK (({LATITUDES} AND", f"CHECK ((({LATITUDES}) AND")

    return catalog | {
        category: [[first_written(value) for value in row] for row in catalog[category]]
        for category in ("constraints", "indexes")
    }


def _without_positions(catalog: Catalog) -> Catalog:
    """An old table keeps its columns in the order in which migrations added them."""
    return catalog | {"columns": [[*row[:2], *row[3:]] for row in catalog["columns"]]}


REPLACED: tuple[MigrationKey, ...] = (
    ("accounts", "0001_initial"),
    ("accounts", "0002_workspace_names_need_not_be_unique"),
    ("accounts", "0003_workspace_invitation_role"),
    ("accounts", "0004_invitation_and_administrator_change_checks"),
    ("accounts", "0005_schema_naming_convention"),
    ("accounts", "0006_expire_invitations_with_the_previous_link"),
    ("accounts", "0007_invitation_token_minted_at_send"),
    ("accounts", "0008_invitation_revocation_reason_and_acceptor"),
    ("accounts", "0009_workspace_administrator_names"),
    ("accounts", "0010_support_visits"),
    ("accounts", "0011_support_screens"),
    ("accounts", "0012_platform_accounts_hold_no_membership"),
    ("accounts", "0013_support_reads_by_resource"),
    ("accounts", "0014_support_editing_and_changes"),
    ("accounts", "0015_workspace_designation_and_service_cursors"),
    ("change_requests", "0001_initial"),
    ("change_requests", "0002_change_vocabulary_checks"),
    ("change_requests", "0003_decision_reason_and_incident_interval_checks"),
    ("change_requests", "0004_schema_naming_convention"),
    ("change_requests", "0005_outage_effect"),
    ("change_requests", "0006_production_change_item_decimal_energy"),
    ("change_requests", "0007_incident_change_expected_return_on"),
    ("change_requests", "0008_planned_stop"),
    ("change_requests", "0009_optional_incident_title"),
    ("connections", "0001_initial"),
    ("connections", "0002_initial"),
    ("connections", "0003_provider_account_and_binding_checks"),
    ("connections", "0004_schema_naming_convention"),
    ("connections", "0005_provider_account_key_fingerprint"),
    ("connections", "0006_drop_provider_accounts"),
    ("forecasts", "0001_initial"),
    ("forecasts", "0002_collection_endpoint_and_request_purpose_checks"),
    ("forecasts", "0003_lease_import_and_archive_checks"),
    ("forecasts", "0004_schema_naming_convention"),
    ("forecasts", "0005_collection_times_shape_check"),
    ("forecasts", "0006_collection_outcomes_and_ledger_status"),
    ("forecasts", "0007_remove_weather_reference"),
    ("forecasts", "0008_shadow_forecast_dispatch_phase"),
    ("forecasts", "0009_retrospective_dispatch_phase"),
    ("forecasts", "0010_remove_collection_schedule"),
    ("forecasts", "0011_outage_dispatch_phase"),
    ("forecasts", "0012_preparation_and_background"),
    ("forecasts", "0013_restore_hold"),
    ("forecasts", "0014_remove_calibration_phase"),
    ("forecasts", "0015_remove_collection_phase"),
    ("forecasts", "0016_drop_provider_forecasts"),
    ("hosted_weather", "0001_initial"),
    ("hosted_weather", "0002_hostedrun_version"),
    ("hosted_weather", "0003_weather_history"),
    ("hosted_weather", "0004_weather_history_rechecks"),
    ("hosted_weather", "0005_hosted_weather_contracts_and_availability"),
    ("hosted_weather", "0006_weather_acquisition_coordination"),
    ("hosted_weather", "0007_weather_feeds"),
    ("hosted_weather", "0012_weather_extensions"),
    ("hosted_weather", "0013_weather_grid_changes"),
    ("hosted_weather", "0014_weather_accounts"),
    ("hosted_weather", "0015_weather_withdrawals"),
    ("hosted_weather", "0016_morning_opportunity"),
    ("hosted_weather", "0017_satellite_backfill_usage"),
    ("hosted_weather", "0018_satellite_light_day"),
    ("hosted_weather", "0019_weather_store_road"),
    ("hosted_weather", "0020_weather_centre_road"),
    ("incidents", "0001_initial"),
    ("incidents", "0002_incident_kind_choices"),
    ("incidents", "0003_schema_naming_convention"),
    ("incidents", "0004_create_idempotency_key"),
    ("incidents", "0005_outage_detection"),
    ("incidents", "0006_outage_reference_selection"),
    ("incidents", "0007_declared_panel_capacity"),
    ("incidents", "0008_outage_candidate_retirement"),
    ("incidents", "0009_outage_effect"),
    ("incidents", "0010_detection_restart_debt"),
    ("incidents", "0011_outage_reference_state"),
    ("incidents", "0012_open_loss_answer"),
    ("incidents", "0013_expected_return_on"),
    ("incidents", "0014_stop_ended_from_production"),
    ("incidents", "0015_planned_stop"),
    ("incidents", "0016_stop_decision"),
    ("incidents", "0017_withdraw_partial_loss_cards"),
    ("incidents", "0018_drop_seasonal_reference_reason"),
    ("incidents", "0019_drop_reference_scan"),
    ("metering", "0001_initial"),
    ("metering", "0002_epias_vocabulary_choices"),
    ("metering", "0003_lease_check_and_snapshot_trigger"),
    ("metering", "0004_schema_naming_convention"),
    ("metering", "0005_epias_connection_revisions"),
    ("metering", "0006_official_plant_schedules"),
    ("metering", "0007_official_schedule_jobs"),
    ("metering", "0008_official_schedule_discovery"),
    ("metering", "0009_official_schedule_source_periods"),
    ("metering", "0010_officialschedulejob_automatic_returns"),
    ("metering", "0011_official_schedule_job_refused_call"),
    ("metering", "0012_production_admission"),
    ("metering", "0013_background_collection"),
    ("metering", "0014_plan_link_continuity"),
    ("metering", "0015_meter_periods"),
    ("metering", "0016_market_response_changed"),
    ("metering", "0017_manual_plan_catalogue_contradiction"),
    ("metering", "0018_plant_code_proposal"),
    ("metering", "0019_official_schedule_knowledge"),
    ("metering", "0020_meter_editions"),
    ("metering", "0021_market_confirmation"),
    ("metering", "0022_meter_evidence"),
    ("metering", "0023_shared_market_directory"),
    ("metering", "0024_official_publications"),
    ("metering", "0025_meter_collection"),
    ("metering", "0026_market_dispatch_cleanup"),
    ("metering", "0027_independent_connections"),
    ("metering", "0028_market_prices"),
    ("metering", "0029_price_read_answered"),
    ("method_forecasts", "0001_initial"),
    ("method_forecasts", "0002_retrospective_values"),
    ("method_forecasts", "0003_retrospective_unit_dispatch"),
    ("method_forecasts", "0004_morning_checks"),
    ("method_forecasts", "0005_outage_shadow_sample"),
    ("method_forecasts", "0006_retrospective_capacity"),
    ("method_forecasts", "0007_started_check"),
    ("method_forecasts", "0008_unsupported_layout_reasons"),
    ("method_forecasts", "0009_layout_refusal_reasons"),
    ("method_forecasts", "0010_retrospective_replacements"),
    ("method_forecasts", "0011_retrospective_withdrawal_authority"),
    ("method_forecasts", "0012_shadow_slot_phase_and_status"),
    ("method_forecasts", "0013_remove_outage_shadow_sample"),
    ("notifications", "0001_initial"),
    ("notifications", "0002_delivery_vocabulary_checks"),
    ("notifications", "0003_delivery_lease_check"),
    ("notifications", "0004_recipient_and_time_shape_checks"),
    ("notifications", "0005_schema_naming_convention"),
    ("notifications", "0006_outbound_mail"),
    ("notifications", "0007_reminder_recipient_rows"),
    ("notifications", "0008_review_and_role_mail"),
    ("notifications", "0009_purge_warning_mail"),
    ("notifications", "0010_delivery_preparation_metadata"),
    ("notifications", "0011_recipient_roles"),
    ("notifications", "0012_recipient_limit_ceiling"),
    ("notifications", "0013_forecast_email_names"),
    ("notifications", "0014_passkey_mail_kinds"),
    ("notifications", "0015_delivery_method_issue"),
    ("notifications", "0016_delivery_region_revision"),
    ("notifications", "0017_drop_reminder_departure_mark"),
    ("notifications", "0018_delivery_today_issue"),
    ("notifications", "0019_mailbox_only_bcc"),
    ("notifications", "0020_prepared_message_before_marker_not_valid"),
    ("notifications", "0021_validate_prepared_message_before_marker"),
    ("notifications", "0022_restored_delivery_and_mail"),
    ("notifications", "0023_plant_notice_authority"),
    ("notifications", "0024_no_shadow_delivery_issue"),
    ("notifications", "0025_delivery_figure_identity"),
    ("notifications", "0026_updated_forecast_mail"),
    ("notifications", "0027_one_regular_forecast_mail"),
    ("notifications", "0028_zero_price_mail"),
    ("notifications", "0029_provisional_forecast"),
    ("notifications", "0030_update_after_an_ended_update"),
    ("notifications", "0031_mail_time_and_updates"),
    ("notifications", "0032_updates_throughout_the_day"),
    ("notifications", "0033_drop_provider_snapshots"),
    ("notifications", "0034_waiting_tasks_mail"),
    ("notifications", "0035_send_time_callable_default"),
    ("notifications", "0036_first_email_step"),
    ("orchestration", "0001_initial"),
    ("outreach", "0001_initial"),
    ("outreach", "0002_comparisons"),
    ("outreach", "0003_offers"),
    ("outreach", "0004_several_firms"),
    ("outreach", "0005_offer_confirmations"),
    ("outreach", "0006_invoices"),
    ("outreach", "0007_last_mail_day"),
    ("plants", "0001_initial"),
    ("plants", "0002_plant_event_action_and_calibration_error_checks"),
    ("plants", "0003_lease_check_and_observation_trigger"),
    ("plants", "0004_schema_naming_convention"),
    ("plants", "0005_calibration_preparation_due_at"),
    ("plants", "0006_submission_updated_at"),
    ("plants", "0007_plant_parameters_revision"),
    ("plants", "0008_calibration_run_available_at"),
    ("plants", "0009_technical_details_names"),
    ("plants", "0010_forecast_issuance_without_native_intervals"),
    ("plants", "0011_shadow_forecast_issues"),
    ("plants", "0012_published_series"),
    ("plants", "0013_method_issue_origin"),
    ("plants", "0014_method_issue_reference"),
    ("plants", "0015_production_plans"),
    ("plants", "0016_configuration_location"),
    ("plants", "0017_plant_capacity"),
    ("plants", "0018_capacity_only_in_list"),
    ("plants", "0019_declaration"),
    ("plants", "0020_method_issue_stages"),
    ("plants", "0021_outage_history_rechecked_event"),
    ("plants", "0022_system_metering"),
    ("plants", "0023_background_service"),
    ("plants", "0024_plan_link_continuity"),
    ("plants", "0025_configuration_binding_label"),
    ("plants", "0026_capacity_row_station_count"),
    ("plants", "0027_capacity_layout"),
    ("plants", "0028_open_blend_v3_and_layout_refusals"),
    ("plants", "0029_plant_code_run"),
    ("plants", "0030_plant_regime"),
    ("plants", "0031_open_blend_v4"),
    ("plants", "0032_method_facts_origin"),
    ("plants", "0033_production_observation_basis_and_import"),
    ("plants", "0034_production_import_job"),
    ("plants", "0035_site_facts_validity_and_withdrawal_impacts"),
    ("plants", "0036_shadow_method_issues"),
    ("plants", "0037_production_observation_decimal_energy"),
    ("plants", "0038_plant_forecast_interval"),
    ("plants", "0039_forecast_updates"),
    ("plants", "0040_plant_next_stop_check_at"),
    ("plants", "0041_plant_sensor_readings"),
    ("plants", "0042_plant_stop_judgement"),
    ("plants", "0043_open_blend_v5"),
    ("plants", "0044_read_a_file_again"),
    ("plants", "0045_file_before_approval"),
    ("plants", "0046_open_blend_v5_shared"),
    ("plants", "0047_open_blend_v6"),
    ("plants", "0048_drop_calibration"),
    ("plants", "0049_open_blend_v7"),
    ("plants", "0050_drop_unread_licence_fields"),
    ("regions", "0001_initial"),
    ("regions", "0002_audit_event_details"),
    ("regions", "0003_schema_naming_convention"),
    ("regions", "0004_region_purge_started_at"),
    ("regions", "0005_location_request_withdraw_and_decision_reason"),
    ("regions", "0006_reminder_schedule_audit"),
    ("regions", "0007_audit_region_resubmitted"),
    ("regions", "0008_region_purge_warning_sent_at"),
    ("regions", "0009_audit_connection_validation_failed"),
    ("regions", "0010_region_created_audit_and_purge_findings"),
    ("regions", "0011_plant_review_names"),
    ("regions", "0012_independent_approval"),
    ("regions", "0013_region_purge_not_before"),
    ("regions", "0014_drop_provider_records"),
    ("regions", "0015_delivery_ends_at"),
    ("weather_centres", "0001_initial"),
    ("weather_centres", "0002_weathernext"),
    ("weather_centres", "0003_icon_run"),
    ("weather_centres", "0004_keep_late_runs"),
)
