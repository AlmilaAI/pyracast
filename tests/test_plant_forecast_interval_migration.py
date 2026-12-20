import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any, cast

import psycopg
import pytest
from django.db import IntegrityError, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

from pyracast.schema_catalog import differences, read_catalog, recorded

pytestmark = pytest.mark.django_db(transaction=True)

PREDECESSOR = [
    ("plants", "0037_production_observation_decimal_energy"),
    ("notifications", "0024_no_shadow_delivery_issue"),
]


def _db_prefix() -> str:
    source = str(connections["default"].settings_dict["NAME"])
    prefix = source.removeprefix("test_")[:24]
    assert prefix
    return prefix


def _admin_params() -> dict[str, Any]:
    params = dict(connections["default"].get_connection_params())
    params["dbname"] = "postgres"
    return params


@contextmanager
def _disposable_database(label: str) -> Iterator[str]:
    db_name = f"{_db_prefix()}_{label}_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(**_admin_params(), autocommit=True) as admin:
        admin.execute("SET statement_timeout = '300s'")
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    alias = f"disposable_{uuid.uuid4().hex[:12]}"
    base = connections.databases["default"]
    connections.databases[alias] = {
        **base,
        "NAME": db_name,
        "OPTIONS": dict(cast(dict[str, object], base.get("OPTIONS", {}))),
    }
    connections[alias].connect()
    try:
        yield alias
    finally:
        try:
            connections[alias].close()
        finally:
            with suppress(AttributeError):
                del connections[alias]
            connections.databases.pop(alias, None)
        with psycopg.connect(**_admin_params(), autocommit=True) as admin:
            admin.execute("SET statement_timeout = '300s'")
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


def test_forecast_interval_migration_defaults_preexisting_plant_and_preserves_reminders() -> None:
    with _disposable_database("interval_mig") as alias:
        db = connections[alias]
        executor = MigrationExecutor(db)
        executor.migrate(PREDECESSOR)
        apps = executor.loader.project_state(PREDECESSOR).apps

        User = apps.get_model("auth", "User")
        Tenant = apps.get_model("accounts", "Tenant")
        Region = apps.get_model("regions", "Region")
        Plant = apps.get_model("plants", "Plant")
        ReminderSchedule = apps.get_model("notifications", "ReminderSchedule")
        ReminderRecipient = apps.get_model("notifications", "ReminderRecipient")

        user = User.objects.using(alias).create(username="interval_mig_admin")
        tenant = Tenant.objects.using(alias).create(name="Interval Migration Workspace")
        now = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
        region = Region.objects.using(alias).create(
            tenant=tenant,
            name="Preexisting Region",
            latitude=39.0,
            longitude=32.0,
            timezone="Europe/Istanbul",
            status="approved",
            revision=1,
            approved_revision=1,
            approved_at=now,
        )
        existing_plant = Plant.objects.using(alias).create(
            region=region,
            name="Preexisting Plant",
            parameters_revision=1,
            automatic_calibration_enabled=False,
        )
        schedule = ReminderSchedule.objects.using(alias).create(
            configured_by=user,
            region=region,
            enabled=True,
            language="tr",
            times=["08:30"],
            effective_from=now,
            include_workspace_members=False,
            hide_recipients=True,
            revision=1,
        )
        recipient = ReminderRecipient.objects.using(alias).create(
            schedule=schedule,
            address="ops@example.com",
            key="ops@example.com",
            role="",
            address_only_bcc=False,
            role_members=[],
        )

        forward = MigrationExecutor(db)
        forward.migrate([("plants", "0038_plant_forecast_interval")])

        with db.cursor() as cursor:
            cursor.execute(
                "SELECT forecast_interval_minutes FROM plants_plant WHERE id = %s",
                [existing_plant.pk],
            )
            assert cursor.fetchone() == (60,)

            cursor.execute(
                "SELECT column_default, is_nullable "
                "FROM information_schema.columns "
                "WHERE table_name = 'plants_plant' AND column_name = 'forecast_interval_minutes'"
            )
            default_row = cursor.fetchone()
            assert default_row is not None
            assert "60" in str(default_row[0])
            assert default_row[1] == "NO"

            cursor.execute(
                "SELECT enabled, language, times, include_workspace_members, "
                "hide_recipients, revision FROM notifications_reminderschedule WHERE id = %s",
                [schedule.pk],
            )
            schedule_row = cursor.fetchone()
            assert schedule_row is not None
            assert (
                schedule_row[0],
                schedule_row[1],
                schedule_row[3],
                schedule_row[4],
                schedule_row[5],
            ) == (True, "tr", False, True, 1)
            assert schedule_row[2] in (["08:30"], '["08:30"]')
            cursor.execute(
                "SELECT address, key, role FROM notifications_reminderrecipient WHERE id = %s",
                [recipient.pk],
            )
            assert cursor.fetchone() == ("ops@example.com", "ops@example.com", "")

            other_region = Region.objects.using(alias).create(
                tenant=tenant,
                name="Raw Default Region",
                latitude=38.0,
                longitude=31.0,
                timezone="Europe/Istanbul",
                status="approved",
                revision=1,
                approved_revision=1,
                approved_at=now,
            )
            cursor.execute(
                "INSERT INTO plants_plant "
                "(region_id, name, parameters_revision, created_at, automatic_calibration_enabled) "
                "VALUES (%s, %s, 1, NOW(), FALSE) RETURNING forecast_interval_minutes",
                [other_region.pk, "Raw Insert Plant"],
            )
            assert cursor.fetchone() == (60,)

            for bad in (30, 0, None):
                with pytest.raises(IntegrityError), transaction.atomic(using=alias):
                    cursor.execute(
                        "UPDATE plants_plant SET forecast_interval_minutes = %s WHERE id = %s",
                        [bad, existing_plant.pk],
                    )

            cursor.execute(
                "INSERT INTO plants_plantevent "
                "(plant_id, actor_id, action, details, created_at) "
                "VALUES (%s, %s, %s, %s::jsonb, NOW()) RETURNING action",
                [
                    existing_plant.pk,
                    user.pk,
                    "forecast_interval_changed",
                    '{"previous_minutes": 60, "forecast_interval_minutes": 15}',
                ],
            )
            assert cursor.fetchone() == ("forecast_interval_changed",)

        final = MigrationExecutor(db)
        final.migrate(final.loader.graph.leaf_nodes())
        assert differences(read_catalog(db), recorded()) == []
