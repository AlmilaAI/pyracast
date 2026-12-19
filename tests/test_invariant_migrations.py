import json
import math
import sys
import uuid
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.apps.registry import Apps
from django.db import connection, models, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import F
from django.utils import timezone
from psycopg import sql

from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.models import (
    CollectionJob,
    HistoricalReferenceImport,
    ReferenceCapacityNormalization,
)
from pyracast.metering.models import EpiasConnectionRevision
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.plants.models import CalibrationRun, Plant, ProductionObservation
from tests.support.capacity_normalization import normalize, scaled_binding
from tests.support.domain import NOW, System, make_system
from tests.support.invariants import (
    BINDING_REVISION_RULE,
    CALIBRATION_RUN_RULE,
    CODE_RUN_RULE,
    IMPORT_SHAPE_RULE,
    LEASE_RULES,
    METER_PERIOD_RULE,
    NORMALIZATION_FACTOR_RULE,
    OBSERVATION_CODE_RUN_LINEAGE_RULE,
    OBSERVATION_LINEAGE_RULE,
    PLANT_AUTOMATION_RULE,
    PLANT_NOTICE_RULE,
    PROVIDER_ACCOUNT_RULE,
    SITE_BINDING_RULE,
    STORED_RULES,
    lease_violations,
    stored_violations,
    violations,
)
from tests.support.metering import connected
from tests.support.migrations import (
    checks,
    constraints,
    forward,
    historical_create,
    historical_rows,
    historical_state,
    legacy_configuration,
    legacy_epias_job,
    legacy_system,
    migrate,
    migrate_schema,
    record_cutover_facts,
    row_values,
    triggers,
)
from tests.support.plant_training import actual_snapshot_for

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = {
    "connections": ("connections", "0002_initial"),
    "forecasts": ("forecasts", "0002_collection_endpoint_and_request_purpose_checks"),
    "metering": ("metering", "0002_epias_vocabulary_choices"),
    "notifications": ("notifications", "0002_delivery_vocabulary_checks"),
    "plants": ("plants", "0002_plant_event_action_and_calibration_error_checks"),
}
INVARIANTS = {
    "connections": ("connections", "0003_provider_account_and_binding_checks"),
    "forecasts": ("forecasts", "0003_lease_import_and_archive_checks"),
    "metering": ("metering", "0003_lease_check_and_snapshot_trigger"),
    "notifications": ("notifications", "0003_delivery_lease_check"),
    "plants": ("plants", "0003_lease_check_and_observation_trigger"),
}
NEW_CHECKS = {
    "connections_provideraccount": {
        "provideraccount_daily_quota_chk",
        "provideraccount_credential_revision_chk",
        "provideraccount_authentication_failed_revision_chk",
    },
    "connections_sitebinding": {"sitebinding_validated_chk"},
    "forecasts_collectionjob": {
        "collectionjob_lease_chk",
        "collectionjob_reference_import_chk",
        "collectionjob_import_status_chk",
    },
    "forecasts_referencecapacitynormalization": {
        "referencecapacitynormalization_target_over_source_chk"
    },
    "metering_epiascollectionjob": {"epiascollectionjob_lease_chk"},
    "plants_calibrationrun": {
        "calibrationrun_lease_chk",
        "calibrationrun_completed_at_chk",
        "calibrationrun_assessment_chk",
    },
    "plants_plant": {"plant_automation_chk"},
    "notifications_notificationdelivery": {"notificationdelivery_lease_chk"},
}
HISTORICAL_CHECKS = {
    **NEW_CHECKS,
    "forecasts_referencecapacitynormalization": {"referencecapacitynormalization_factor_chk"},
}
LEASE_MIGRATIONS = {
    "forecasts_collectionjob": INVARIANTS["forecasts"],
    "metering_epiascollectionjob": INVARIANTS["metering"],
    "plants_calibrationrun": INVARIANTS["plants"],
    "notifications_notificationdelivery": INVARIANTS["notifications"],
}
PLANT_TABLES = ("plants_calibrationrun", "plants_plant")
REVISIONS = "metering_epiasconnectionrevision"
BEFORE_METER_PERIODS = ("metering", "0014_plan_link_continuity")
METER_PERIODS = ("metering", "0015_meter_periods")
METER_PERIOD_GUARD = "epiasconnectionrevision_meter_period_guard"
CODE_RUNS = ("metering", "0018_plant_code_proposal")
INDEPENDENT_CONNECTIONS = ("metering", "0027_independent_connections")
GLOBAL_ORDER = """
          AND previous.id < metering_epiasconnectionrevision.id
          AND NOT EXISTS (
              SELECT 1 FROM metering_epiasconnectionrevision AS other
              WHERE other.eic = metering_epiasconnectionrevision.eic
                AND other.connection_id <> metering_epiasconnectionrevision.connection_id
                AND other.id > previous.id
                AND other.id < metering_epiasconnectionrevision.id)"""
HISTORICAL_RULES = {
    rule: rule.removesuffix("))") + GLOBAL_ORDER + "))"
    for rule in (METER_PERIOD_RULE, CODE_RUN_RULE)
}
OBSERVATION_CODE_RUNS = ("plants", "0029_plant_code_run")
IMPORT_JOBS = "plants_productionimportjob"
DIRECTORY_REFRESHES = "metering_directoryrefresh"
# A stored rule holds from the migration that adds its table or column.
RULE_MIGRATIONS = {
    ("notifications_outboundmail", PLANT_NOTICE_RULE): (
        "notifications",
        "0023_plant_notice_authority",
    ),
    (IMPORT_JOBS, LEASE_RULES[IMPORT_JOBS]): ("plants", "0034_production_import_job"),
    (DIRECTORY_REFRESHES, LEASE_RULES[DIRECTORY_REFRESHES]): (
        "metering",
        "0023_shared_market_directory",
    ),
    (REVISIONS, METER_PERIOD_RULE): METER_PERIODS,
    (REVISIONS, CODE_RUN_RULE): CODE_RUNS,
    ("plants_productionobservation", OBSERVATION_CODE_RUN_LINEAGE_RULE): OBSERVATION_CODE_RUNS,
}
NEW_TRIGGERS = {
    "forecastsnapshot_publication_guard",
    "historicalreferenceimport_immutable",
    "epiassnapshot_immutable",
    "productionobservation_revision_guard",
}
CLEAN = dict.fromkeys(
    (
        "forecasts_collectionjob",
        "metering_epiascollectionjob",
        "plants_calibrationrun",
        "notifications_notificationdelivery",
    ),
    0,
)
LEASES_CLEAN = dict.fromkeys(LEASE_RULES, 0)
UNAVAILABLE = {
    "format": "plain",
    "kind": "unavailable",
    "subject": "Pyracast forecast unavailable",
    "body": "Tomorrow's saved forecast could not be prepared.",
    "prepared_at": NOW.isoformat(),
}


def _installed(
    expected_checks: Mapping[str, set[str]] = NEW_CHECKS,
) -> tuple[set[str], set[str]]:
    found = {name for table, names in expected_checks.items() for name in checks(table) & names}
    unique = {
        name
        for name, details in constraints("connections_sitebinding").items()
        if details["unique"] and name == "sitebinding_region_region_revision_uniq"
    }
    return found | unique, triggers() & NEW_TRIGGERS


def _all_new(
    expected_checks: Mapping[str, set[str]] = NEW_CHECKS,
) -> tuple[set[str], set[str]]:
    return (
        set().union(*expected_checks.values()) | {"sitebinding_region_region_revision_uniq"},
        NEW_TRIGGERS,
    )


def _held_rules() -> tuple[tuple[str, str], ...]:
    """The stored rules the migrated state holds, under its collection slot column."""
    applied = MigrationRecorder(connection).applied_migrations()
    held = tuple(
        entry
        for entry in STORED_RULES
        if entry not in RULE_MIGRATIONS or RULE_MIGRATIONS[entry] in applied
    )
    if INDEPENDENT_CONNECTIONS not in applied:
        held = tuple((table, HISTORICAL_RULES.get(rule, rule)) for table, rule in held)
    with connection.cursor() as cursor:
        description = connection.introspection.get_table_description(
            cursor, "forecasts_collectionjob"
        )
    if "scheduled_for" in {column.name for column in description}:
        return held
    # The audit as the columns before the naming migrations spell it, on the tables that exist then.
    return tuple(
        (table, rule.replace("scheduled_for", "scheduled_slot"))
        for table, rule in held
        if table != "notifications_outboundmail"
    )


def audit() -> dict[str, int]:
    return stored_violations(_held_rules())


def stored_row(rows: models.QuerySet[Any]) -> dict[str, Any]:
    """The row under the column names of the migrated state."""
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT to_jsonb(stored) FROM {} AS stored WHERE id = %s").format(
                sql.Identifier(rows.model._meta.db_table)
            ),
            [rows.values_list("pk", flat=True).get()],
        )
        (row,) = cursor.fetchone()
    return dict(json.loads(row))


def _tuples() -> dict[tuple[str, int], str]:
    """The physical row version of every job row: an UPDATE gives a row a new xmin."""
    found: dict[tuple[str, int], str] = {}
    with connection.cursor() as cursor:
        for table in CLEAN:
            cursor.execute(sql.SQL("SELECT id, xmin::text FROM {}").format(sql.Identifier(table)))
            found |= {(table, key): version for key, version in cursor.fetchall()}
    return found


@pytest.mark.usefixtures("leaf")
def test_invariant_migrations_repair_the_named_rows_and_reverse() -> None:
    migrate(*PREVIOUS.values())
    assert _installed(HISTORICAL_CHECKS) == (set(), set())
    assert _installed() == (set(), set())
    migrate(*INVARIANTS.values())
    assert _installed(HISTORICAL_CHECKS) == _all_new(HISTORICAL_CHECKS)
    schema = migrate_schema(*PREVIOUS.values())
    assert _installed(HISTORICAL_CHECKS) == (set(), set())
    assert _installed() == (set(), set())

    system = legacy_system(schema)
    plant_id, configuration_id = legacy_configuration(schema, system)
    jobs = historical_rows(schema, CollectionJob)
    held = historical_create(
        schema,
        CollectionJob,
        binding_id=system.binding.pk,
        scheduled_slot=NOW,
        target_date=NOW.date(),
        available_at=NOW,
    )
    released = historical_create(
        schema,
        CollectionJob,
        binding_id=system.binding.pk,
        scheduled_slot=NOW + timedelta(hours=1),
        target_date=NOW.date(),
        available_at=NOW,
    )
    _run(schema, system, plant_id, configuration_id)
    delivery = _delivery(schema, system)
    original = _observation(schema, system, plant_id, configuration_id, NOW - timedelta(days=2))
    observations = historical_rows(schema, ProductionObservation)
    observations.filter(pk=original.pk).update(is_current=False)
    correction = _observation(
        schema,
        system,
        plant_id,
        configuration_id,
        NOW - timedelta(days=2),
        supersedes_id=original.pk,
    )
    finished = _finished_run(schema, system, plant_id, configuration_id)
    automated = historical_rows(schema, Plant).filter(pk=plant_id)
    automated.update(
        automatic_calibration_enabled=True,
        automatic_calibration_enabled_by_id=system.member.pk,
        next_calibration_check_at=NOW,
    )
    stored_plant = automated.values().get()
    token = uuid.uuid4()
    # Main's claim marked an expired running job stale and kept its lease.
    jobs.filter(pk=released.pk).update(status="stale", lease_token=token, lease_expires_at=NOW)
    jobs.filter(pk=held.pk).update(
        status="running", lease_token=token, lease_expires_at=NOW + timedelta(minutes=5)
    )
    historical_rows(schema, NotificationDelivery).filter(pk=delivery.pk).update(
        status="uncertain", lease_token=token, lease_expires_at=NOW
    )
    valid = _tuples()
    del valid["forecasts_collectionjob", released.pk]
    stored_account = row_values(ProviderAccount.objects.filter(pk=system.account.pk))
    stored_binding = row_values(SiteBinding.objects.filter(pk=system.binding.pk))
    del valid["notifications_notificationdelivery", delivery.pk]
    assert set(audit()) == {f"forecasts_collectionjob: {LEASE_RULES['forecasts_collectionjob']}"}

    record_cutover_facts(plant_id, system.admin.pk, NOW)
    forward()

    assert stored_violations() == {}
    assert _installed() == _all_new()
    assert lease_violations() == LEASES_CLEAN
    released = CollectionJob.objects.get(pk=released.pk)
    assert (released.status, released.lease_token, released.lease_expires_at) == (
        "stale",
        None,
        None,
    )
    assert {key: _tuples()[key] for key in valid} == valid
    held = CollectionJob.objects.get(pk=held.pk)
    assert (held.lease_token, held.lease_expires_at) == (token, NOW + timedelta(minutes=5))
    delivery = NotificationDelivery.objects.get(pk=delivery.pk)
    assert (delivery.status, delivery.lease_token, delivery.lease_expires_at) == (
        "uncertain",
        token,
        NOW,
    )
    assert (
        row_values(ProviderAccount.objects.filter(pk=system.account.pk), stored_account)
        == stored_account
    )
    assert row_values(SiteBinding.objects.filter(pk=system.binding.pk), stored_binding) == (
        stored_binding
    )
    assert (delivery.forecast_kind, delivery.prepared_at) == ("unavailable", NOW)
    assert violations("connections_provideraccount", PROVIDER_ACCOUNT_RULE) == 0
    assert violations("connections_sitebinding", SITE_BINDING_RULE) == 0
    assert ProductionObservation.objects.get(pk=correction.pk).supersedes_id == original.pk
    assert violations("plants_productionobservation", OBSERVATION_LINEAGE_RULE) == 0
    finished = CalibrationRun.objects.get(pk=finished.pk)
    assert (finished.status, finished.completed_at, finished.assessment) == (
        "insufficient",
        NOW,
        "insufficient",
    )
    backfilled = dict(Plant.objects.filter(pk=plant_id).values().get())
    assert backfilled["calibration_preparation_due_at"] is not None
    parameters_revision = backfilled.pop("parameters_revision")
    assert parameters_revision == 1
    last_background_served_at = backfilled.pop("last_background_served_at")
    assert last_background_served_at is None
    assert {**backfilled, "calibration_preparation_due_at": None} == {
        **stored_plant,
        "calibration_preparation_due_at": None,
    }
    assert violations("plants_calibrationrun", CALIBRATION_RUN_RULE) == 0
    assert violations("plants_plant", PLANT_AUTOMATION_RULE) == 0


def _run(
    schema: Apps, system: System, plant_id: int, configuration_id: int, **values: object
) -> CalibrationRun:
    return historical_create(
        schema,
        CalibrationRun,
        **{
            "plant_id": plant_id,
            "configuration_id": configuration_id,
            "binding_id": system.binding.pk,
            "requested_by_id": system.member.pk,
            "window_start": NOW.date() - timedelta(days=7),
            "window_end": NOW.date() - timedelta(days=1),
            "cutoff_at": NOW,
        }
        | values,
    )


def _finished_run(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> CalibrationRun:
    return _run(
        schema,
        system,
        plant_id,
        configuration_id,
        status="insufficient",
        assessment="insufficient",
        completed_at=NOW,
    )


def _terminal_run_without_completion(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> models.Model:
    run = _finished_run(schema, system, plant_id, configuration_id)
    historical_rows(schema, CalibrationRun).filter(pk=run.pk).update(completed_at=None)
    return run


def _assessment_outside(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> models.Model:
    run = _finished_run(schema, system, plant_id, configuration_id)
    historical_rows(schema, CalibrationRun).filter(pk=run.pk).update(assessment="excellent")
    return run


def _automation_without_user(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> models.Model:
    plants = historical_rows(schema, Plant)
    plants.filter(pk=plant_id).update(
        automatic_calibration_enabled=True, next_calibration_check_at=NOW
    )
    return plants.get(pk=plant_id)


@pytest.mark.usefixtures("leaf")
@pytest.mark.parametrize(
    ("stored", "refusal", "correction"),
    [
        (
            _terminal_run_without_completion,
            r"plants_calibrationrun holds 1 row.*completion time",
            {"completed_at": NOW},
        ),
        (
            _assessment_outside,
            r"plants_calibrationrun\.assessment holds values outside.*'excellent'",
            {"assessment": "evaluated"},
        ),
        (
            _automation_without_user,
            r"plants_plant holds 1 row.*automation",
            {"automatic_calibration_enabled": False, "next_calibration_check_at": None},
        ),
    ],
)
def test_calibration_migration_refuses_run_and_automation_states_no_writer_produces(
    stored: Callable[[Apps, System, int, int], models.Model],
    refusal: str,
    correction: dict[str, object],
) -> None:
    schema = migrate_schema(PREVIOUS["plants"])
    system = legacy_system(schema)
    plant_id, configuration_id = legacy_configuration(schema, system)
    row = stored(schema, system, plant_id, configuration_id)
    rows = type(row)._default_manager.filter(pk=row.pk)
    kept = stored_row(rows)
    assert {label.partition(":")[0] for label in audit()} == {row._meta.db_table}

    with pytest.raises(ValueError, match=refusal):
        forward()

    assert not any(checks(table) & NEW_CHECKS[table] for table in PLANT_TABLES)
    assert stored_row(rows) == kept
    rows.update(**correction)
    record_cutover_facts(plant_id, system.admin.pk, NOW)
    forward()
    assert all(NEW_CHECKS[table] <= checks(table) for table in PLANT_TABLES)
    assert violations("plants_calibrationrun", CALIBRATION_RUN_RULE) == 0
    assert violations("plants_plant", PLANT_AUTOMATION_RULE) == 0


def _observation(
    schema: Apps,
    system: System,
    plant_id: int,
    configuration_id: int,
    start: datetime,
    **values: object,
) -> Any:
    return historical_create(
        schema,
        ProductionObservation,
        plant_id=plant_id,
        configuration_id=configuration_id,
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        energy_mwh=1,
        source="manual",
        recorded_by_id=system.member.pk,
        **values,
    )


@pytest.mark.usefixtures("leaf")
def test_observation_migration_refuses_a_revision_of_another_interval() -> None:
    schema = migrate_schema(PREVIOUS["plants"])
    system = legacy_system(schema)
    plant_id, configuration_id = legacy_configuration(schema, system)
    start = NOW - timedelta(days=2)
    earlier = _observation(schema, system, plant_id, configuration_id, start)
    later = _observation(schema, system, plant_id, configuration_id, start + timedelta(hours=1))
    linked = historical_rows(schema, ProductionObservation).filter(pk=later.pk)
    linked.update(supersedes_id=earlier.pk)
    assert violations("plants_productionobservation", OBSERVATION_LINEAGE_RULE) == 1

    with pytest.raises(
        ValueError, match=r"plants_productionobservation holds 1 row.*same plant and interval"
    ):
        forward()

    assert "productionobservation_revision_guard" not in triggers()
    assert linked.values_list("supersedes_id", flat=True).get() == earlier.pk
    linked.update(supersedes=None)
    record_cutover_facts(plant_id, system.admin.pk, NOW)
    forward()
    assert "productionobservation_revision_guard" in triggers()
    assert violations("plants_productionobservation", OBSERVATION_LINEAGE_RULE) == 0


@pytest.mark.usefixtures("leaf")
def test_provider_migration_refuses_accounts_and_bindings_no_writer_produces(
    subtests: pytest.Subtests,
) -> None:
    system = make_system(approved=True)
    migrate(PREVIOUS["connections"])
    target = INVARIANTS["connections"]
    cases: tuple[tuple[models.Model, str, object, str], ...] = (
        (system.account, "daily_quota", 0, "daily quota"),
        (system.account, "daily_quota", 11, "daily quota"),
        (system.account, "credential_revision", 0, "credential revision"),
        (system.account, "authentication_failed_revision", 0, "authentication failure"),
        (
            system.account,
            "authentication_failed_revision",
            F("credential_revision") + 1,
            "authentication failure",
        ),
        (system.binding, "validated_at", None, "validation"),
        (system.binding, "validated_credential_revision", None, "validation"),
        (system.binding, "validated_credential_revision", 0, "validation"),
    )
    for row, field, value, rule in cases:
        table = row._meta.db_table
        with subtests.test(table=table, field=field, value=str(value)), transaction.atomic():
            # Pending triggers from the row update would block the migration's ALTER TABLE.
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            rows = type(row)._default_manager.filter(pk=row.pk)
            original = row_values(rows, (field,))
            rows.update(**{field: value})
            changed = row_values(rows)
            assert {label.partition(":")[0] for label in audit()} == {table}

            with pytest.raises(ValueError, match=rf"{table} holds 1 row.*{rule}"):
                migrate(target)

            assert not checks(table) & NEW_CHECKS[table]
            assert row_values(rows) == changed
            rows.update(**original)
            migrate(target)
            assert NEW_CHECKS[table] <= checks(table)
            transaction.set_rollback(True)
    forward()
    for table in (ProviderAccount._meta.db_table, SiteBinding._meta.db_table):
        assert NEW_CHECKS[table] <= checks(table)


def _delivery(schema: Apps, system: System) -> NotificationDelivery:
    schedule = historical_create(
        schema, ReminderSchedule, region_id=system.region.pk, effective_from=NOW
    )
    return historical_create(
        schema,
        NotificationDelivery,
        schedule_id=schedule.pk,
        binding_id=system.binding.pk,
        scheduled_for=NOW,
        available_at=NOW,
        preparation_deadline=NOW,
        status="failed",
        last_error="mail_rejected",
        prepared_message=UNAVAILABLE,
    )


def _collection_job(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> models.Model:
    return historical_create(
        schema,
        CollectionJob,
        binding_id=system.binding.pk,
        scheduled_slot=NOW,
        target_date=NOW.date(),
        available_at=NOW,
    )


def _calibration_run(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> models.Model:
    return _run(schema, system, plant_id, configuration_id)


def _notification_delivery(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> models.Model:
    return _delivery(schema, system)


TOKEN = uuid.uuid4()
OWNERLESS = {"lease_token": None, "lease_expires_at": NOW + timedelta(days=1)}
FREE = {"lease_token": None, "lease_expires_at": None}


@pytest.mark.usefixtures("leaf")
@pytest.mark.parametrize(
    ("row", "stored", "correction"),
    [
        (_collection_job, {"status": "running"} | OWNERLESS, {"status": "pending"} | FREE),
        (_collection_job, {"lease_token": TOKEN, "lease_expires_at": NOW}, FREE),
        (_collection_job, {"status": "stale", "lease_token": TOKEN}, FREE),
        (legacy_epias_job, {"status": "running"} | OWNERLESS, {"status": "pending"} | FREE),
        (
            legacy_epias_job,
            {"status": "failed", "lease_token": TOKEN, "lease_expires_at": NOW},
            FREE,
        ),
        (_calibration_run, {"status": "running"} | OWNERLESS, {"status": "pending"} | FREE),
        (_calibration_run, {"lease_expires_at": NOW}, FREE),
        (_notification_delivery, {"status": "sending"} | OWNERLESS, {"status": "failed"} | FREE),
        (_notification_delivery, {"status": "uncertain", "lease_token": TOKEN}, FREE),
        (_notification_delivery, {"lease_token": TOKEN, "lease_expires_at": NOW}, FREE),
    ],
)
def test_lease_migrations_refuse_leases_no_writer_produces(
    row: Callable[[Apps, System, int, int], models.Model],
    stored: dict[str, object],
    correction: dict[str, object],
) -> None:
    schema = migrate_schema(*PREVIOUS.values())
    system = legacy_system(schema)
    plant_id, configuration_id = legacy_configuration(schema, system)
    created = row(schema, system, plant_id, configuration_id)
    rows = type(created)._default_manager.filter(pk=created.pk)
    table = created._meta.db_table
    check = f"{table.split('_', 1)[1]}_lease_chk"
    rows.update(**stored)
    kept = stored_row(rows)
    assert set(audit()) == {f"{table}: {LEASE_RULES[table]}"}

    with pytest.raises(ValueError, match=rf"{table} holds 1 row.*lease"):
        migrate(LEASE_MIGRATIONS[table])

    assert check not in checks(table)
    assert stored_row(rows) == kept
    rows.update(**correction)
    record_cutover_facts(plant_id, system.admin.pk, NOW)
    forward()
    assert check in checks(table)
    assert lease_violations() == LEASES_CLEAN


@pytest.mark.usefixtures("leaf")
def test_binding_migration_refuses_two_bindings_of_one_region_revision() -> None:
    system = make_system()
    duplicate = SiteBinding.objects.get(pk=system.binding.pk)
    duplicate.pk = None
    duplicate.region_revision += 1
    duplicate.save()
    migrate(PREVIOUS["connections"])
    SiteBinding.objects.filter(pk=duplicate.pk).update(
        region_revision=system.binding.region_revision
    )
    assert set(audit()) == {f"connections_sitebinding: {BINDING_REVISION_RULE}"}

    with pytest.raises(ValueError, match=r"connections_sitebinding holds 2 row.*one binding per"):
        forward()

    assert "sitebinding_region_region_revision_uniq" not in constraints("connections_sitebinding")
    assert SiteBinding.objects.filter(region=system.region).count() == 2
    SiteBinding.objects.filter(pk=duplicate.pk).update(region_revision=F("region_revision") + 1)
    forward()
    assert "sitebinding_region_region_revision_uniq" in constraints("connections_sitebinding")


@pytest.mark.usefixtures("leaf")
@pytest.mark.parametrize(
    ("values", "rule"),
    [
        ({"endpoint": "forecasts"}, "historical import endpoint"),
        ({"status": "pending"}, "succeeded import"),
    ],
)
def test_collection_migration_refuses_reference_imports_of_another_shape(
    values: dict[str, str], rule: str
) -> None:
    system = make_system()
    record = HistoricalReferenceImport.objects.create(
        binding=system.binding,
        content_sha256="a" * 64,
        source_name="fixture",
        source_settings={},
        imported_by=system.admin,
        created_at=NOW,
        interval_count=1,
    )
    job = CollectionJob.objects.create(
        binding=system.binding,
        reference_import=record,
        endpoint="historical_import",
        scheduled_for=NOW,
        target_date=NOW.date(),
        available_at=NOW,
        status="succeeded",
    )
    migrate(PREVIOUS["forecasts"])
    CollectionJob.objects.filter(pk=job.pk).update(**values)
    assert set(audit()) == {f"forecasts_collectionjob: {IMPORT_SHAPE_RULE}"}

    with pytest.raises(ValueError, match=rf"forecasts_collectionjob holds 1 row.*{rule}"):
        forward()

    assert not checks("forecasts_collectionjob") & NEW_CHECKS["forecasts_collectionjob"]
    assert CollectionJob.objects.filter(pk=job.pk, **values).exists()
    CollectionJob.objects.filter(pk=job.pk).update(endpoint="historical_import", status="succeeded")
    forward()
    assert NEW_CHECKS["forecasts_collectionjob"] <= checks("forecasts_collectionjob")


def _legacy_normalized_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    target = scaled_binding(system)
    actual_snapshot_for(system, date(2026, 11, 7))
    normalize(system, target)
    CollectionJob.objects.create(
        binding=target,
        scheduled_for=NOW,
        available_at=NOW,
        target_date=NOW.date() + timedelta(days=1),
    )
    migrate(PREVIOUS["forecasts"])


@pytest.mark.usefixtures("leaf")
def test_normalization_migration_refuses_a_factor_that_disagrees_with_its_capacities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _legacy_normalized_reference(monkeypatch)
    ReferenceCapacityNormalization.objects.update(factor=F("factor") * 2)
    assert set(audit()) == {
        f"forecasts_referencecapacitynormalization: {NORMALIZATION_FACTOR_RULE}"
    }

    with pytest.raises(
        ValueError, match=r"forecasts_referencecapacitynormalization holds 1 row.*factor"
    ):
        forward()

    ReferenceCapacityNormalization.objects.update(factor=F("factor") / 2)
    forward()
    assert "referencecapacitynormalization_target_over_source_chk" in checks(
        "forecasts_referencecapacitynormalization"
    )


LARGEST = sys.float_info.max
SMALLEST = math.ulp(0.0)
# (source, target, factor) at the edges of float8: subnormal and overflowing quotients, and
# products or tolerances that leave float8 although the quotient is representable.
FLOAT_LIMITS = (
    (1e308, 1e-10, 1e-10 / 1e308),
    (1e308, 1e-10, math.nextafter(1e-10 / 1e308, 1)),
    (1e308, sys.float_info.min, SMALLEST),
    (4.0, SMALLEST, SMALLEST),
    (1.5, SMALLEST, SMALLEST / 1.5),
    (1.0, 1e-320, 1e-320),
    (3.0, LARGEST, LARGEST / 3),
    (0.5, 6e307, 6e307 / 0.5),
    (math.nextafter(1.0, 0), LARGEST, LARGEST),
    (0.5, LARGEST, 1.0),
    (1e-10, 1e300, 1.0),
    (2.0, 3.0, 1.5),
    (2.0, 3.0, math.nextafter(1.5, 2)),
)


@pytest.mark.usefixtures("leaf")
def test_the_factor_count_is_the_exact_quotient_and_never_fails_at_the_float_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _legacy_normalized_reference(monkeypatch)
    rows = ReferenceCapacityNormalization.objects.all()

    for source, capacity, factor in FLOAT_LIMITS:
        rows.update(source_capacity_kw=source, target_capacity_kw=capacity, factor=factor)
        expected = int(factor != capacity / source)
        assert (
            violations("forecasts_referencecapacitynormalization", NORMALIZATION_FACTOR_RULE)
            == expected
        ), (source, capacity, factor)

    rows.update(source_capacity_kw=0.5, target_capacity_kw=LARGEST, factor=1.0)
    with pytest.raises(
        ValueError, match=r"forecasts_referencecapacitynormalization holds 1 row.*factor"
    ):
        forward()
    rows.update(source_capacity_kw=1e308, target_capacity_kw=1e-10, factor=1e-10 / 1e308)
    forward()
    assert "referencecapacitynormalization_target_over_source_chk" in checks(
        "forecasts_referencecapacitynormalization"
    )


@pytest.mark.usefixtures("leaf")
def test_the_meter_period_rule_is_audited_from_the_migration_that_adds_its_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, linked = connected(monkeypatch)
    first = EpiasConnectionRevision.objects.get(connection=linked)
    migrate(BEFORE_METER_PERIODS)
    assert audit() == {}

    migrate(METER_PERIODS)

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER TABLE {REVISIONS} DISABLE TRIGGER {METER_PERIOD_GUARD}")
        historical_create(
            historical_state(METER_PERIODS),
            EpiasConnectionRevision,
            connection_id=linked.pk,
            revision=first.revision + 1,
            provider_plant_id=first.provider_plant_id + 1,
            eic=first.eic,
            connected_at=first.connected_at,
            meter_period_start=first.meter_period_start,
        )
        assert set(audit()) == {f"{REVISIONS}: {HISTORICAL_RULES[METER_PERIOD_RULE]}"}
        transaction.set_rollback(True)


@pytest.mark.usefixtures("leaf")
def test_the_plant_notice_rule_is_audited_only_after_its_links_exist() -> None:
    rule = ("notifications_outboundmail", PLANT_NOTICE_RULE)
    migrate(("notifications", "0022_restored_delivery_and_mail"))
    assert rule not in _held_rules()
    assert audit() == {}

    migrate(("notifications", "0023_plant_notice_authority"))
    assert rule in _held_rules()
    assert audit() == {}
