from collections.abc import Iterator
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.exceptions import InconsistentMigrationHistory
from django.db.migrations.recorder import MigrationRecorder
from psycopg import sql

from pyracast.accounts.management.commands._replaced_history import RENAME, RENAMED, REPLACED
from pyracast.accounts.models import Tenant
from pyracast.migration_history import HISTORY
from pyracast.schema_catalog import Catalog, differences, read_catalog, recorded
from tests.support.disposable_database import disposable_database

pytestmark = pytest.mark.django_db(transaction=True)

type Ledger = list[tuple[str, str]]

# Makes every condition again from PostgreSQL's own text, as restoring a dump does.
RESTORE = """DO $$
DECLARE
    made record;
BEGIN
    FOR made IN
        SELECT conrelid::regclass AS held_by, conname, pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE contype IN ('c', 'x') AND connamespace = current_schema()::regnamespace
    LOOP
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', made.held_by, made.conname);
        EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s',
            made.held_by, made.conname, made.definition);
    END LOOP;
    FOR made IN
        SELECT indexrelid::regclass AS name, pg_get_indexdef(indexrelid) AS definition
        FROM pg_index JOIN pg_class ON pg_class.oid = indexrelid
        WHERE relnamespace = current_schema()::regnamespace
            AND NOT EXISTS (SELECT FROM pg_constraint WHERE conindid = indexrelid)
    LOOP
        EXECUTE format('DROP INDEX %s', made.name);
        EXECUTE made.definition;
    END LOOP;
END $$"""


def ledger(db: BaseDatabaseWrapper) -> Ledger:
    rows = MigrationRecorder(db).migration_qs.values_list("app", "name")
    return sorted((app, name) for app, name in rows)


def state(db: BaseDatabaseWrapper) -> tuple[Ledger, Catalog]:
    return ledger(db), read_catalog(db)


@pytest.fixture
def earlier(migrated_template_database: str) -> Iterator[str]:
    """A database as the replaced migrations left it: their ledger, the names PostgreSQL gave
    before two tables' columns and one table were renamed, and a column at another place."""
    with disposable_database("adopt", template=migrated_template_database) as alias:
        db = connections[alias]
        recorder = MigrationRecorder(db)
        recorder.migration_qs.filter(app__in={app for app, _ in REPLACED}).delete()
        for key in REPLACED:
            recorder.record_applied(*key)
        with db.cursor() as cursor:
            for kind, table, old, new in RENAMED:
                cursor.execute(
                    RENAME[kind].format(
                        table=sql.Identifier(table),
                        old=sql.Identifier(new),
                        new=sql.Identifier(old),
                    )
                )
            cursor.execute("ALTER TABLE regions_region DROP COLUMN purge_warning_sent_at")
            cursor.execute(
                "ALTER TABLE regions_region ADD COLUMN purge_warning_sent_at timestamptz"
            )
        Tenant.objects.using(alias).create(name="Solar Company")
        yield alias


def test_a_database_of_the_replaced_migrations_is_adopted_once(earlier: str) -> None:
    db = connections[earlier]
    before = state(db)
    others = [key for key in before[0] if key[0] not in {app for app, _ in REPLACED}]

    with pytest.raises(CommandError, match="holds the replaced migrations"):
        call_command("migrate", database=earlier, check_unapplied=True, verbosity=0)
    planned = StringIO()
    call_command("migrate", database=earlier, plan=True, stdout=planned)
    assert "replace the migration history" in planned.getvalue()
    assert state(db) == before

    call_command("migrate", database=earlier, interactive=False, verbosity=0)

    adopted = state(db)
    assert adopted[0] == sorted([*others, *HISTORY])
    # Only the place of the moved column differs from a new database.
    assert differences(adopted[1], recorded()) == [
        found for found in differences(before[1], recorded()) if "columns regions_region." in found
    ]
    assert Tenant.objects.using(earlier).get().name == "Solar Company"
    call_command("migrate", database=earlier, check_unapplied=True, verbosity=0)
    call_command("migrate", database=earlier, interactive=False, verbosity=0)
    assert state(db) == adopted


@pytest.fixture
def restored(earlier: str) -> str:
    with connections[earlier].cursor() as cursor:
        cursor.execute(RESTORE)
    return earlier


def test_a_database_once_restored_from_a_dump_is_adopted(restored: str) -> None:
    rewritten = differences(read_catalog(connections[restored]), recorded())
    for written_otherwise in (
        "constraints accounts_membership.membership_role_chk: changed",
        "constraints hosted_weather_weatherfeed.weatherfeed_point_chk: changed",
        "indexes metering_meterrequirement.meterrequirement_one_open_uniq: changed",
    ):
        assert written_otherwise in rewritten

    call_command("migrate", database=restored, plan=True, stdout=StringIO())
    call_command("migrate", database=restored, interactive=False, verbosity=0)

    call_command("migrate", database=restored, check_unapplied=True, verbosity=0)


@pytest.mark.parametrize(
    ("table", "check", "old", "new"),
    [
        ("accounts_membership", "membership_role_chk", ", ('viewer'::character varying)::text", ""),
        ("hosted_weather_weatherfeed", "weatherfeed_point_chk", "(90)", "(91)"),
    ],
    ids=["value-less", "latitude-limit"],
)
def test_a_changed_check_of_a_restored_database_is_refused(
    restored: str, table: str, check: str, old: str, new: str
) -> None:
    db = connections[restored]
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s", [check]
        )
        definition = cursor.fetchone()[0]
        assert old in definition
        cursor.execute(
            f"ALTER TABLE {table} DROP CONSTRAINT {check},"
            f" ADD CONSTRAINT {check} {definition.replace(old, new)}"
        )
    before = state(db)

    for options in ({"plan": True}, {"interactive": False}):
        with pytest.raises(CommandError, match="Nothing was changed") as refusal:
            call_command("migrate", database=restored, verbosity=0, **options)
        assert f"Differences: constraints {table}.{check}: changed." in str(refusal.value)
        assert state(db) == before


@pytest.mark.parametrize(
    ("statement", "named"),
    [
        (
            "DELETE FROM django_migrations WHERE name = '0050_drop_unread_licence_fields'",
            "plants.0050_drop_unread_licence_fields: not applied",
        ),
        (
            "INSERT INTO django_migrations (app, name, applied) VALUES ('plants', '0099_x', now())",
            "plants.0099_x: unknown",
        ),
        (
            "INSERT INTO django_migrations (app, name, applied)"
            " VALUES ('plants', '0001_initial', now())",
            "plants.0001_initial: unknown",
        ),
        (
            "ALTER TABLE accounts_tenant ALTER COLUMN name TYPE varchar(150)",
            "columns accounts_tenant.name: changed",
        ),
        (
            "DROP TRIGGER methodissueversion_guard ON plants_methodissueversion",
            "triggers plants_methodissueversion.methodissueversion_guard: missing",
        ),
        (
            "ALTER SEQUENCE metering_eiclookup_id_seq RENAME TO metering_plantcodeproposal_id_seq",
            "sequences metering_eiclookup_id_seq: missing",
        ),
    ],
    ids=["row-missing", "row-unknown", "row-twice", "column", "trigger", "already-renamed"],
)
def test_any_other_state_is_refused_and_left_as_it_is(
    earlier: str, statement: str, named: str
) -> None:
    db = connections[earlier]
    with db.cursor() as cursor:
        cursor.execute(statement)
    before = state(db)

    for options in ({"plan": True}, {"interactive": False}):
        with pytest.raises(CommandError, match="Nothing was changed") as refusal:
            call_command("migrate", database=earlier, verbosity=0, **options)
        assert named in str(refusal.value)
        assert state(db) == before


@pytest.mark.parametrize(
    "arguments",
    [("orchestration", "zero"), ("plants",), ("--fake",), ("--fake-initial",)],
    ids=["backwards", "one-app", "fake", "fake-initial"],
)
def test_only_the_plain_command_adopts(earlier: str, arguments: tuple[str, ...]) -> None:
    before = state(connections[earlier])
    for plan in (True, False):
        with pytest.raises(CommandError, match="Nothing was changed"):
            call_command("migrate", *arguments, database=earlier, plan=plan, verbosity=0)
        assert state(connections[earlier]) == before


def test_a_missing_migration_of_another_package_is_refused(earlier: str) -> None:
    db = connections[earlier]
    MigrationRecorder(db).migration_qs.filter(app="auth", name="0001_initial").delete()
    before = state(db)
    for plan in (True, False):
        with pytest.raises(InconsistentMigrationHistory, match=r"dependency auth\.0001_initial"):
            call_command("migrate", database=earlier, plan=plan, interactive=False, verbosity=0)
        assert state(db) == before


def test_an_interrupted_adoption_leaves_the_replaced_ledger(earlier: str) -> None:
    db = connections[earlier]
    before = state(db)

    def interrupt(execute: Any, statement: Any, params: Any, many: bool, context: Any) -> Any:
        if params and "orchestration" in params and str(statement).startswith("INSERT"):
            raise KeyboardInterrupt
        return execute(statement, params, many, context)

    with pytest.raises(KeyboardInterrupt), db.execute_wrapper(interrupt):
        call_command("migrate", database=earlier, interactive=False, verbosity=0)

    assert state(db) == before
    call_command("migrate", database=earlier, interactive=False, verbosity=0)
    call_command("migrate", database=earlier, check_unapplied=True, verbosity=0)
