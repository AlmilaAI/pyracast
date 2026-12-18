import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import cache
from io import StringIO
from threading import Event
from typing import Any

import pytest
from django.apps import apps
from django.apps.registry import Apps
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone
from psycopg import sql

from pyracast.change_requests.models import IncidentChange, ProductionChangeItem
from pyracast.connections.secrets import api_key_fingerprints, decrypt_api_key
from pyracast.db import RenameInPlace
from pyracast.forecasts.models import (
    CollectionJob,
    ForecastSnapshot,
    HistoricalReferenceImport,
    RequestAttempt,
)
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.metering.models import EpiasSnapshot
from pyracast.plants.models import (
    CalibrationRun,
    Plant,
    PlantEvent,
    PlantSubmission,
    ProductionObservation,
)
from pyracast.regions.models import AuditEvent, Region
from tests.support.domain import NOW, System
from tests.support.migrations import (
    constraints,
    forward,
    historical_create,
    historical_rows,
    legacy_configuration,
    legacy_epias_job,
    legacy_proposal,
    legacy_system,
    migrate,
    migrate_schema,
    record_cutover_facts,
)

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = (
    ("accounts", "0004_invitation_and_administrator_change_checks"),
    ("change_requests", "0003_decision_reason_and_incident_interval_checks"),
    ("connections", "0003_provider_account_and_binding_checks"),
    ("forecasts", "0003_lease_import_and_archive_checks"),
    ("incidents", "0002_incident_kind_choices"),
    ("metering", "0003_lease_check_and_snapshot_trigger"),
    ("notifications", "0004_recipient_and_time_shape_checks"),
    ("plants", "0003_lease_check_and_observation_trigger"),
    ("regions", "0002_audit_event_details"),
)
NAMING = (
    ("accounts", "0005_schema_naming_convention"),
    ("change_requests", "0004_schema_naming_convention"),
    ("connections", "0004_schema_naming_convention"),
    ("forecasts", "0004_schema_naming_convention"),
    ("incidents", "0003_schema_naming_convention"),
    ("metering", "0004_schema_naming_convention"),
    ("notifications", "0005_schema_naming_convention"),
    ("plants", "0004_schema_naming_convention"),
    ("regions", "0003_schema_naming_convention"),
)
COLUMNS = {
    "change_requests_changerequest": {"submitted_at": "created_at"},
    "forecasts_collectionjob": {"scheduled_slot": "scheduled_for"},
    "forecasts_historicalreferenceimport": {
        "sha256": "content_sha256",
        "imported_at": "created_at",
    },
    "incidents_incidentrevision": {"recorded_at": "created_at"},
    "metering_epiascollectionjob": {"target_day": "target_date", "next_attempt_at": "available_at"},
    "metering_epiassnapshot": {"target_day": "target_date"},
    "plants_calibrationrun": {"input_fingerprint": "input_sha256"},
    "plants_plantconfiguration": {
        "surface_tilt": "surface_tilt_degrees",
        "surface_azimuth": "surface_azimuth_degrees",
    },
    "plants_plantsubmission": {
        "surface_tilt": "surface_tilt_degrees",
        "surface_azimuth": "surface_azimuth_degrees",
    },
    "plants_productionobservation": {"recorded_at": "created_at"},
}
DROPPED_DECLARATION_COLUMNS = {
    table: {"surface_tilt_degrees", "surface_azimuth_degrees"}
    for table in ("plants_plantconfiguration", "plants_plantsubmission")
}
ADDED: dict[str, dict[str, object]] = {
    "accounts_tenant": {"is_internal": False, "designation_revision": 1},
    "forecasts_requestattempt": {"http_status": None},
    "metering_epiascollectionjob": {
        "requirement_id": None,
        "receipt_id": None,
        "subscription_id": None,
        "status": "superseded",
        "background": True,
        "dispatched_at": None,
        "last_call": "",
        "last_call_status": "",
        "attempt_ended_at": None,
        "active_meter_request_id": None,
    },
    "metering_epiassnapshot": {"meter_publication_id": None},
    "metering_epiasconnection": {
        "disconnect_cause": "",
        "disconnected_by_id": None,
        "reconnect_required": False,
        "realtime_edition_id": None,
        "settlement_edition_id": None,
        "settlement_candidates": [],
    },
    "plants_plantconfiguration": {"code_run": 0},
    "plants_productionobservation": {"code_run": 0},
}
# notifications.0007 moves the address lists into recipient rows.
RECIPIENT_LISTS = {
    "notifications_reminderschedule": {"recipients", "recipient_memberships"},
    "notifications_notificationdelivery": {
        "recipients",
        "recipient_memberships",
        "revoked_recipients",
    },
}
RECIPIENT_TABLES = (
    "notifications_deliveryrecipient",
    "notifications_reminderrecipient",
    "notifications_reminderrecipienttie",
)
NAME = r'"?\w+"?'
RENAME = re.compile(
    rf"ALTER TABLE {NAME} RENAME (?:COLUMN|CONSTRAINT) {NAME} TO {NAME}"
    rf"|ALTER INDEX {NAME} RENAME TO {NAME}"
)
QUOTED = r'"\w+"'
RENAME_IN_PLACE = re.compile(
    rf"ALTER TABLE {QUOTED} RENAME CONSTRAINT ({QUOTED}) TO ({QUOTED})"
    rf"|ALTER INDEX ({QUOTED}) RENAME TO ({QUOTED})"
)
LOCK = re.compile(rf"LOCK TABLE {QUOTED} IN ACCESS EXCLUSIVE MODE")


def statements(app: str, name: str, *, backwards: bool = False) -> list[str]:
    output = StringIO()
    call_command("sqlmigrate", app, name, backwards=backwards, stdout=output)
    lines = [line for line in output.getvalue().splitlines() if not line.startswith("--")]
    return [" ".join(part.split()) for part in " ".join(lines).split(";") if part.strip()]


@cache
def owning_tables(app: str, name: str) -> dict[tuple[str, str], str]:
    loader = MigrationLoader(None)
    before = loader.project_state((app, name), at_end=False).apps
    owners: dict[tuple[str, str], str] = {}
    for operation in loader.get_migration(app, name).operations:
        if isinstance(operation, RenameInPlace):
            table = f'"{before.get_model(app, operation.model_name)._meta.db_table}"'
            old, new = f'"{operation.old_name}"', f'"{operation.item.name}"'
            owners[old, new] = owners[new, old] = table
    return owners


@pytest.mark.parametrize(("app", "name"), NAMING)
@pytest.mark.parametrize("backwards", [False, True])
def test_naming_migrations_lock_each_table_before_they_rename_in_it(
    app: str, name: str, backwards: bool
) -> None:
    issued = [
        statement
        for statement in statements(app, name, backwards=backwards)
        if statement not in {"BEGIN", "COMMIT"}
    ]
    locks = [index for index, statement in enumerate(issued) if LOCK.fullmatch(statement)]
    in_place = [
        index for index, statement in enumerate(issued) if RENAME_IN_PLACE.fullmatch(statement)
    ]
    assert in_place
    assert [index + 1 for index in locks] == in_place
    assert [
        statement
        for index, statement in enumerate(issued)
        if index not in locks and not RENAME.fullmatch(statement)
    ] == []
    owners = owning_tables(app, name)
    for index in in_place:
        renamed = RENAME_IN_PLACE.fullmatch(issued[index])
        assert renamed
        source, target = (group for group in renamed.groups() if group)
        assert issued[index - 1] == f"LOCK TABLE {owners[source, target]} IN ACCESS EXCLUSIVE MODE"


def lock_requests(pid: int, *relations: int) -> set[tuple[str, str, bool]]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relation::regclass::text, mode, granted FROM pg_locks "
            "WHERE pid = %s AND relation = ANY(%s)",
            [pid, list(relations)],
        )
        return set(cursor.fetchall())


def scalar(query: str, *params: int) -> Any:
    with connection.cursor() as cursor:
        cursor.execute(query, params)
        row = cursor.fetchone()
    assert row is not None
    return row[0]


@pytest.mark.usefixtures("leaf")
def test_an_index_rename_waits_for_its_table_before_it_locks_the_index() -> None:
    migrate(("regions", "0002_audit_event_details"))
    table = scalar("SELECT 'regions_region'::regclass::oid")
    index = scalar("SELECT 'one_active_region_per_tenant_location'::regclass::oid")
    started, migrating_pid = Event(), []

    def migrating() -> None:
        try:
            migrating_pid.append(scalar("SELECT pg_backend_pid()"))
            started.set()
            migrate(("regions", "0003_schema_naming_convention"))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("LOCK TABLE regions_region IN SHARE UPDATE EXCLUSIVE MODE")
            holder = scalar("SELECT pg_backend_pid()")
            running = pool.submit(migrating)
            assert started.wait(timeout=10)
            waiter = migrating_pid[0]
            deadline = time.monotonic() + 10
            while not running.done() and not scalar(
                "SELECT %s = ANY(pg_blocking_pids(%s))", holder, waiter
            ):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert lock_requests(waiter, table, index) == {
                ("regions_region", "AccessExclusiveLock", False)
            }
        running.result(timeout=20)

    assert "region_tenant_location_uniq" in constraints("regions_region")


def columns(table: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s",
            (table,),
        )
        return {name for (name,) in cursor.fetchall()}


def catalog() -> dict[str, set[tuple[Any, ...]]]:
    queries = {
        "columns": """
            SELECT table_name, column_name, data_type, is_nullable, column_default
            FROM information_schema.columns WHERE table_schema = current_schema()
        """,
        "constraints": """
            SELECT t.relname, c.conname, c.contype, pg_get_constraintdef(c.oid),
                c.condeferrable, c.condeferred, c.convalidated
            FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace ns ON ns.oid = t.relnamespace
            WHERE ns.nspname = current_schema()
        """,
        "indexes": """
            SELECT tablename, indexname, indexdef FROM pg_indexes
            WHERE schemaname = current_schema()
        """,
        "triggers": """
            SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), p.prosrc
            FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_proc p ON p.oid = t.tgfoid
            JOIN pg_namespace ns ON ns.oid = c.relnamespace
            WHERE ns.nspname = current_schema() AND NOT t.tgisinternal
        """,
    }
    found: dict[str, set[tuple[Any, ...]]] = {}
    with connection.cursor() as cursor:
        for kind, query in queries.items():
            cursor.execute(query)
            found[kind] = set(cursor.fetchall())
    return found


def project_rows() -> dict[str, list[dict[str, Any]]]:
    """Every row of the project tables that exist in the migrated state."""
    existing = set(connection.introspection.table_names())
    tables = sorted(
        {
            model._meta.db_table
            for model in apps.get_models(include_auto_created=True)
            if model.__module__.startswith("pyracast.")
        }
        & existing
    )
    rows: dict[str, list[dict[str, Any]]] = {}
    with connection.cursor() as cursor:
        for table in tables:
            cursor.execute(
                sql.SQL("SELECT to_jsonb(stored) FROM {} AS stored").format(sql.Identifier(table))
            )
            rows[table] = sorted((json.loads(row) for (row,) in cursor.fetchall()), key=repr)
    return rows


def renamed(rows: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    return {
        table: sorted(
            (
                {
                    **{COLUMNS.get(table, {}).get(key, key): value for key, value in row.items()},
                    **ADDED.get(table, {}),
                }
                for row in stored
            ),
            key=repr,
        )
        for table, stored in rows.items()
    }


def populate(schema: Apps) -> tuple[System, int]:
    system = legacy_system(schema)
    plant_id, configuration_id = legacy_configuration(schema, system)
    historical_rows(schema, Region).filter(pk=system.region.pk).update(
        status="approved",
        approved_binding_id=system.binding.pk,
    )
    historical_create(
        schema,
        AuditEvent,
        region_id=system.region.pk,
        action="region_approved",
        revision=1,
        actor_id=system.admin.pk,
        details={"binding_id": system.binding.pk},
    )
    historical_create(
        schema,
        PlantEvent,
        plant_id=plant_id,
        action="configuration_created",
        actor_id=system.member.pk,
        details={"configuration_id": configuration_id},
    )
    reviewed = {"status": "approved", "reviewed_by_id": system.member.pk, "closed_at": NOW}
    production = legacy_proposal(
        schema,
        system,
        plant_id,
        configuration_id,
        proposer_id=system.member.pk,
        kind="production",
        **reviewed,
    )
    start = NOW - timedelta(hours=1)
    observation = historical_create(
        schema,
        ProductionObservation,
        plant_id=plant_id,
        configuration_id=configuration_id,
        starts_at=start,
        ends_at=NOW,
        energy_mwh=1,
        source="manual",
        recorded_by_id=system.member.pk,
    )
    historical_create(
        schema,
        ProductionChangeItem,
        request_id=production.pk,
        starts_at=start,
        ends_at=NOW,
        action="set",
        energy_mwh=1,
        source="manual",
        quality="valid",
        applied_observation_id=observation.pk,
    )
    proposed = legacy_proposal(
        schema,
        system,
        plant_id,
        configuration_id,
        proposer_id=system.member.pk,
        kind="incident",
        **reviewed,
    )
    incident = historical_create(
        schema,
        PlantIncident,
        plant_id=plant_id,
        declared_configuration_id=configuration_id,
        kind="inverter",
        title="Outage",
        starts_at=start,
        created_by_id=system.member.pk,
        updated_by_id=system.member.pk,
    )
    revision = historical_create(
        schema,
        IncidentRevision,
        incident_id=incident.pk,
        revision=1,
        actor_id=system.member.pk,
        snapshot={"declared_configuration_id": configuration_id},
    )
    historical_create(
        schema,
        IncidentChange,
        request_id=proposed.pk,
        action="create",
        kind="inverter",
        title="Outage",
        starts_at=start,
        applied_revision_id=revision.pk,
    )
    job = historical_create(
        schema,
        CollectionJob,
        binding_id=system.binding.pk,
        scheduled_slot=NOW,
        available_at=NOW,
        target_date=NOW.date(),
    )
    historical_create(
        schema,
        RequestAttempt,
        provider_account_id=system.account.pk,
        binding_id=system.binding.pk,
        utc_day=NOW.date(),
        created_at=NOW,
        purpose="validation",
    )
    historical_create(
        schema,
        ForecastSnapshot,
        job_id=job.pk,
        binding_id=system.binding.pk,
        raw_payload={},
        normalized_intervals=[],
        source_kind="forecast",
        collected_at=NOW,
    )
    historical_create(
        schema,
        CalibrationRun,
        plant_id=plant_id,
        configuration_id=configuration_id,
        binding_id=system.binding.pk,
        requested_by_id=system.member.pk,
        cutoff_at=NOW,
        window_start=NOW.date() - timedelta(days=7),
        window_end=NOW.date() - timedelta(days=1),
    )
    meter_job = legacy_epias_job(schema, system, plant_id, configuration_id)
    historical_create(
        schema,
        PlantEvent,
        plant_id=plant_id,
        action="epias_connected",
        actor_id=system.admin.pk,
        details={"provider_plant_id": 2, "eic": meter_job.provider_plant["eic"], "revision": 1},
    )
    historical_create(
        schema,
        EpiasSnapshot,
        job_id=meter_job.pk,
        attempt=1,
        connection_id=meter_job.connection_id,
        configuration_id=configuration_id,
        target_day=NOW.date(),
        collected_at=NOW,
        available_at=NOW,
        raw_payload={},
        readings=[],
        content_sha256="0" * 64,
    )
    historical_create(
        schema,
        HistoricalReferenceImport,
        binding_id=system.binding.pk,
        sha256="1" * 64,
        source_name="export.json",
        source_settings={},
        imported_by_id=system.admin.pk,
        imported_at=NOW - timedelta(days=1),
        interval_count=0,
    )
    pending = historical_create(
        schema,
        Region,
        tenant_id=system.tenant.pk,
        name="Second site",
        latitude=41,
        longitude=30,
        timezone="Europe/Istanbul",
    )
    plant = historical_create(schema, Plant, region_id=pending.pk, name=pending.name)
    historical_create(
        schema,
        PlantSubmission,
        plant_id=plant.pk,
        submitted_by_id=system.member.pk,
        mounting_type="fixed",
        surface_tilt=25,
        surface_azimuth=180,
        dc_capacity_mw=10,
        export_limit_mw=10,
    )
    return system, plant_id


@pytest.mark.usefixtures("leaf")
def test_upgrade_keeps_every_row_and_builds_the_fresh_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = catalog()
    assert all(
        set(renames.values()) - DROPPED_DECLARATION_COLUMNS.get(table, set()) <= columns(table)
        for table, renames in COLUMNS.items()
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    schema = migrate_schema(*PREVIOUS)
    system, plant_id = populate(schema)
    assert all(set(renames) <= columns(table) for table, renames in COLUMNS.items())
    assert catalog() != fresh
    assert all(lists <= columns(table) for table, lists in RECIPIENT_LISTS.items())
    assert "revision" not in columns("notifications_reminderschedule")
    before = project_rows()
    assert all(before[table] for table in COLUMNS)
    assert not set(RECIPIENT_TABLES) & before.keys()

    record_cutover_facts(plant_id, system.admin.pk, NOW)
    forward()

    assert catalog() == fresh
    assert all(not lists & columns(table) for table, lists in RECIPIENT_LISTS.items())
    assert "revision" in columns("notifications_reminderschedule")
    after = project_rows()
    assert [
        (row["id"], row["calibration_preparation_due_at"] is not None)
        for row in after["plants_plant"]
    ] == [
        (row["id"], row["current_configuration_id"] is not None) for row in before["plants_plant"]
    ]
    for row in after["plants_plant"]:
        del row["calibration_preparation_due_at"]
        last_background_served_at = row.pop("last_background_served_at")
        assert last_background_served_at is None
        parameters_revision = row.pop("parameters_revision")
        assert parameters_revision == 1
    assert after["regions_region"]
    assert all(row["purge_started_at"] is None for row in after["regions_region"])
    assert [
        (row["id"], row["purge_warning_sent_at"] is not None) for row in after["regions_region"]
    ] == [(row["id"], row["deleted_at"] is not None) for row in before["regions_region"]]
    for row in after["regions_region"]:
        del row["purge_started_at"]
        del row["purge_warning_sent_at"]
        purge_not_before = row.pop("purge_not_before")
        assert purge_not_before is None
        purge_plant_ids = row.pop("purge_plant_ids")
        purge_bindings = row.pop("purge_bindings")
        assert purge_plant_ids is purge_bindings is None
    assert all(row["updated_at"] == row["created_at"] for row in after["plants_plantsubmission"])
    for row in after["plants_plantsubmission"]:
        del row["updated_at"]
        base_configuration_id = row.pop("base_configuration_id")
        assert base_configuration_id is None
    assert after["connections_provideraccount"]
    for row in after["connections_provideraccount"]:
        revalidation_due_at = row.pop("revalidation_due_at")
        assert revalidation_due_at is None
        key = row["encrypted_api_key"]
        api_key_fingerprint = row.pop("api_key_fingerprint")
        assert api_key_fingerprint == (
            api_key_fingerprints(decrypt_api_key(key))[0] if key else None
        )
    assert after["plants_calibrationrun"]
    assert all(row["available_at"] is None for row in after["plants_calibrationrun"])
    for row in after["plants_calibrationrun"]:
        del row["available_at"]
    assert after["incidents_plantincident"]
    for row in after["incidents_plantincident"]:
        idempotency_key = row.pop("idempotency_key")
        assert idempotency_key is None
    for table in (
        "accounts_servicecursor",
        "accounts_supportvisit",
        "forecasts_restorehold",
        "accounts_supportread",
        "accounts_supportediting",
        "accounts_supportchange",
        "notifications_outboundmail",
        "notifications_remindermemberrole",
    ):
        rows = after.pop(table)
        assert rows == [], table
    [facts] = after.pop("plants_plantmethodfacts")
    assert facts["site_location_change_id"] is None
    assert facts["reassessed_for_withdrawal_id"] is None
    assert facts["effective_from"] is None
    assert (facts["plant_id"], facts["revision"], facts["actor_id"]) == (
        plant_id,
        1,
        system.admin.pk,
    )
    capacities = {row["id"]: row for row in after.pop("plants_plantcapacity")}
    capacity_rows = after.pop("plants_plantcapacityrow")
    pairs = {
        capacities[row["capacity_id"]]["plant_id"]: (
            row["first_day"],
            row["export_limit_mw"],
            row["dc_capacity_mw"],
        )
        for row in capacity_rows
    }
    assert pairs == {
        plant_id: ("2025-11-01", 100, 130),
        before["plants_plantsubmission"][0]["plant_id"]: (NOW.date().isoformat(), 10, 10),
    }
    inverter_capacities = {
        capacities[row["capacity_id"]]["plant_id"]: row["inverter_capacity_mw"]
        for row in capacity_rows
    }
    rows_by_id = {row["id"]: row for row in capacity_rows}
    arrays = after.pop("plants_plantcapacityarray")
    assert len(arrays) == len(capacity_rows)
    array_mounts = {
        capacities[rows_by_id[array["row_id"]]["capacity_id"]]["plant_id"]: array["mount"]
        for array in arrays
    }
    assert array_mounts == {
        plant_id: "fixed",
        before["plants_plantsubmission"][0]["plant_id"]: "fixed",
    }
    for table in (
        "plants_plantcapacitystation",
        "plants_methodissue",
        "plants_plantfactsvalidity",
        "plants_withdrawalissueimpact",
        "method_forecasts_methodslotjob",
        "method_forecasts_methodcheck",
        "method_forecasts_retrospectiveunit",
        "method_forecasts_retrospectiverequest",
        "plants_publishedseries",
        "incidents_outagecandidate",
        "incidents_outagecandidateevidence",
        "incidents_outagedetectionscan",
        "incidents_outagereferencedecision",
        "method_forecasts_outageshadowsample",
        "plants_plantproductionplan",
        "plants_plantproductionplanhour",
        "plants_balancegroupmembership",
        "plants_marketparticipant",
        "plants_plantconsumptionsite",
        "plants_plantregime",
        "plants_plantregimeevidence",
        "plants_plantregimerow",
        "plants_productionimport",
        "plants_productionimportjob",
    ):
        rows = after.pop(table)
        assert rows == [], table
    floors = after.pop("hosted_weather_weatherarchivefloor")
    assert len(floors) == 8
    assert {(r["kind"], r["status"]) for r in floors} == {
        ("fixed_24h", "unverified"),
        ("single_run", "verified"),
    }
    weather_history_settings = after.pop("hosted_weather_weatherhistorysettings")
    assert weather_history_settings == [
        {
            "key": 1,
            "calls_per_point_entry": 2500,
            "calls_per_point_repair_month": 500,
            "calls_per_month": 10000,
            "monthly_guard_review": "seeded_default",
        }
    ]
    services = after.pop("hosted_weather_weatherservice")
    terms = after.pop("hosted_weather_weatherterms")
    assert len(services) == len(terms) == 2
    assert {row["mode"] for row in services} == {"paid", "free"}
    for service in services:
        (active,) = [term for term in terms if term["id"] == service["active_terms_id"]]
        assert active["service_id"] == service["id"]
        assert active["version"] == 1
        assert service["incident_sequence"] == 0
        assert service["rate_limited_until"] is None
        assert service["admission_paused"] is False
    for table in (
        "weatherusage",
        "weatherperiod",
        "weatherincident",
        "weatherreceipt",
        "weatherdiscoverycursor",
        "weatherextensionday",
        "weatherextensionspan",
        "weatherfeed",
        "weatherpointspend",
        "weatherpointrepairallowance",
        "hostedrunrecheck",
        "weatherpurchaseattempt",
        "weatheracquisitionconflict",
        "morningopportunity",
        "hostedrunevidence",
        "hostedrunavailability",
        "hostedrunwithdrawal",
        "weathergridchange",
        "weathergriddisposition",
    ):
        rows = after.pop(f"hosted_weather_{table}")
        assert rows == [], table
    market_accounts = after.pop("metering_marketaccount")
    assert market_accounts == [
        {
            "id": 1,
            "kind": "",
            "work_id": None,
            "reserved_until": None,
            "lease_token": None,
            "lease_expires_at": None,
            "provider_pause_until": None,
            "last_call": "",
            "last_call_status": "",
        }
    ]
    heads = after.pop("metering_directoryhead")
    assert sorted((row["scope"], row["current_edition_id"]) for row in heads) == [
        ("realtime", None),
        ("settlement", None),
    ]
    collections = after.pop("metering_metercollection")
    periods = after.pop("metering_meterperiod")
    requirements = after.pop("metering_meterrequirement")
    subscriptions = after.pop("metering_metersubscription")
    assert len(collections) == 1
    assert len(periods) == 90
    assert len(requirements) == 90
    assert len(subscriptions) == 1
    assert (
        collections[0]["source_kind"],
        collections[0]["eic"],
        collections[0]["provider_plant_id"],
        collections[0]["status"],
    ) == (
        "realtime_generation",
        before["metering_epiasconnection"][0]["eic"],
        before["metering_epiasconnection"][0]["provider_plant_id"],
        "active",
    )
    assert (
        subscriptions[0]["collection_id"],
        subscriptions[0]["connection_id"],
        subscriptions[0]["plant_id"],
        subscriptions[0]["meter_period_start"],
        subscriptions[0]["source_kind"],
        subscriptions[0]["active"],
    ) == (
        collections[0]["id"],
        before["metering_epiasconnection"][0]["id"],
        plant_id,
        1,
        "realtime_generation",
        True,
    )
    for table in (
        "metering_metertransmission",
        "metering_meterincident",
        "metering_directorycontent",
        "metering_directoryentry",
        "metering_directoryedition",
        "metering_directorynamenotice",
        "metering_directoryrefresh",
        "metering_plantcodeproposal",
        "metering_eicverification",
        "metering_meterrequest",
        "metering_metersend",
        "metering_meterreceipt",
        "metering_meteredition",
        "metering_meterpublication",
        "metering_meterwithdrawal",
        "metering_officialschedulehour",
        "metering_officialschedulebasis",
        "metering_schedulediscoveryjob",
        "metering_officialschedulejob",
        "metering_officialschedulemapping",
        "metering_officialschedulesnapshot",
        "metering_officialscheduleunit",
        "metering_officialattempt",
        "metering_officialedition",
        "metering_officialincident",
        "metering_officialinput",
        "metering_officialreceipt",
        "metering_officialrequest",
        "metering_officialresource",
        "metering_marketdispatchcleanup",
        "metering_officialsubscription",
        "metering_schedulereceipt",
        "metering_schedulestate",
        *RECIPIENT_TABLES,
    ):
        rows = after.pop(table)
        assert rows == [], table
    revisions = after.pop("metering_epiasconnectionrevision")
    evidence = after.pop("metering_epiasmeterevidence")
    assert [
        (
            row["connection_revision_id"],
            row["connection_id"],
            row["entry_kind"],
            row["source"],
            row["outcome"],
            row["settlement_plant_id"],
            row["effective_at"],
        )
        for row in evidence
    ] == [
        (
            row["id"],
            row["connection_id"],
            "opening",
            "migration_seed",
            "unknown",
            None,
            row["connected_at"],
        )
        for row in revisions
    ]
    assert [
        (row["connection_id"], row["revision"], row["provider_plant_id"], row["eic"])
        for row in revisions
    ] == [
        (row["id"], 1, row["provider_plant_id"], row["eic"])
        for row in before["metering_epiasconnection"]
    ]
    [revision] = revisions
    [configuration] = before["plants_plantconfiguration"]
    pending_id = before["plants_plantsubmission"][0]["plant_id"]
    knowledge = after.pop("metering_scheduleknowledge")
    assert all(row["available_at"] == row["recorded_at"] == NOW.isoformat() for row in knowledge)
    assert all(row["history_uncertain_before"] is row["basis_id"] is None for row in knowledge)
    assert sorted(
        (
            row["plant_id"],
            row["sequence"],
            row["configuration_id"],
            row["enabled_connection_revision_id"],
            row["comparison_eic"],
        )
        for row in knowledge
    ) == [
        (plant_id, 1, configuration["id"], None, ""),
        (plant_id, 2, configuration["id"], revision["id"], revision["eic"]),
        (plant_id, 3, configuration["id"], revision["id"], revision["eic"]),
        (pending_id, 1, None, None, None),
    ]
    for row in before["forecasts_forecastsnapshot"]:
        del row["weather_payload"], row["weather_error"]
    for table in ("incidents_plantincident", "change_requests_incidentchange"):
        for row in after[table]:
            effect = row.pop("effect")
            stations_out = row.pop("stations_out")
            assert (effect, stations_out) == ("unknown", [])
    for row in after["incidents_incidentrevision"]:
        declared_dc = row["snapshot"].pop("declared_dc_mw")
        assert declared_dc == 130
        effect = row["snapshot"].pop("effect")
        stations_out = row["snapshot"].pop("stations_out")
        assert (effect, stations_out) == ("unknown", [])
    for row in after["plants_calibrationrun"]:
        capacity_id = row.pop("capacity_id")
        code_run = row.pop("code_run")
        assert capacity_id is None
        assert code_run is None
    configurations = {row["id"]: row for row in after["plants_plantconfiguration"]}
    for row in after["plants_productionobservation"]:
        measurement_basis = row.pop("measurement_basis")
        production_import_id = row.pop("production_import_id")
        assert measurement_basis == configurations[row["configuration_id"]]["measurement_basis"]
        assert production_import_id is None
    expected = renamed(before)
    for table in ("incidents_plantincident", "change_requests_incidentchange"):
        for row in expected[table]:
            available_inverter = row.pop("available_inverter_mw")
            available_export = row.pop("available_export_mw")
            assert (available_inverter, available_export) == (None, None)
    for table, dropped_columns in DROPPED_DECLARATION_COLUMNS.items():
        for row in expected[table]:
            export_limit = row.pop("export_limit_mw")
            dc_capacity = row.pop("dc_capacity_mw")
            assert (export_limit, dc_capacity) == pairs[row["plant_id"]][1:]
            inverter_capacity = row.pop("inverter_capacity_mw")
            assert inverter_capacity == inverter_capacities[row["plant_id"]]
            mounting_type = row.pop("mounting_type")
            assert mounting_type == array_mounts[row["plant_id"]]
            for column in dropped_columns:
                del row[column]
            row["production_start"] = pairs[row["plant_id"]][0]
            if table == "plants_plantconfiguration":
                row["eic"] = ""
    bindings = {row["id"]: row for row in expected["connections_sitebinding"]}
    first_forecasts: dict[int, str] = {}
    for row in sorted(
        expected["forecasts_collectionjob"], key=lambda row: (row["created_at"], row["id"])
    ):
        if row["endpoint"] == "forecasts":
            first_forecasts.setdefault(row["binding_id"], row["scheduled_for"])
    for row in expected["regions_region"]:
        binding = bindings.get(row["approved_binding_id"])
        row["approved_revision"] = binding["region_revision"] if binding else None
        row["approved_at"] = first_forecasts[row["approved_binding_id"]] if binding else None
    for row in expected["plants_plantconfiguration"]:
        binding = bindings[row["binding_id"]]
        for field in ("region_revision", "latitude", "longitude", "timezone"):
            row[field] = binding[field]
    for row in expected["notifications_notificationdelivery"]:
        row["region_revision"] = bindings[row.pop("binding_id")]["region_revision"]
    assert after == expected
