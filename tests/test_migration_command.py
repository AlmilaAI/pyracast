import itertools
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from typing import Any, ClassVar, cast

import psycopg
import pytest
from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.management.commands.migrate import Command as DjangoMigrateCommand
from django.db import DatabaseError, connection, transaction
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations import Migration
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models.signals import pre_migrate

from pyracast.accounts.management.commands.migrate import MIGRATION_LOCK, migration_session
from pyracast.accounts.models import Tenant
from pyracast.db import Precondition
from pyracast.migration_history import HISTORY
from pyracast.schema_catalog import read_catalog

pytestmark = pytest.mark.django_db(transaction=True)


def session_settings() -> tuple[str, str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('lock_timeout'), current_setting('statement_timeout')"
        )
        return cast(tuple[str, str], cursor.fetchone())


def assert_migration_lock_released_after_close() -> None:
    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as contender:
        contender.execute("SET lock_timeout = '5s'")
        contender.execute("SELECT pg_advisory_lock(%s,%s)", MIGRATION_LOCK)
        assert contender.execute("SELECT pg_advisory_unlock(%s,%s)", MIGRATION_LOCK).fetchone() == (
            True,
        )


def test_standard_migrate_command_remains_idempotent() -> None:
    output = StringIO()
    call_command("migrate", interactive=False, verbosity=1, stdout=output)
    assert "No migrations to apply" in output.getvalue()
    call_command("migrate", check_unapplied=True, verbosity=0)
    call_command("migrate", plan=True, verbosity=0)


def test_the_project_migrations_on_disk_are_the_recorded_history_in_chain_order() -> None:
    loader = MigrationLoader(None)
    disk = loader.disk_migrations
    configs = [config for config in apps.get_app_configs() if config.name.startswith("pyracast.")]
    project = {config.label for config in configs if any(config.get_models())}
    assert {label for label, _ in disk} & {config.label for config in configs} == project
    baseline = {app: {"0001_initial"} for app in project}
    assert {
        app: {
            name for (label, name), migration in disk.items() if label == app and migration.initial
        }
        for app in project
    } == baseline
    assert len(set(HISTORY)) == len(HISTORY)
    assert sorted(key for key in disk if key[0] in project) == sorted(HISTORY)
    for app in project:
        chain = [key for key in HISTORY if key[0] == app]
        for previous, key in itertools.pairwise(chain):
            assert previous in disk[key].dependencies
        assert loader.graph.leaf_nodes(app) == [chain[-1]]


@contextmanager
def ledger_rows(*rows: tuple[str, str]) -> Iterator[None]:
    with connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO django_migrations (app, name, applied) VALUES (%s, %s, now())", rows
        )
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.executemany("DELETE FROM django_migrations WHERE app = %s AND name = %s", rows)


@pytest.mark.parametrize(
    "options", [{"plan": True}, {"check_unapplied": True}, {"interactive": False}]
)
def test_migrate_refuses_a_ledger_that_names_unknown_project_migrations(
    options: dict[str, bool],
) -> None:
    started: list[object] = []

    def record(**kwargs: object) -> None:
        started.append(kwargs)

    pre_migrate.connect(record, dispatch_uid="fence-test")
    try:
        with (
            ledger_rows(("plants", "0099_unknown"), ("accounts", "0099_unknown")),
            pytest.raises(CommandError, match="unknown Pyracast migrations") as refusal,
        ):
            call_command("migrate", verbosity=0, **options)
    finally:
        pre_migrate.disconnect(dispatch_uid="fence-test")
    message = str(refusal.value)
    assert "accounts.0099_unknown, plants.0099_unknown" in message
    assert "deploy/reset_database.py" in message
    assert started == []
    assert_migration_lock_released_after_close()
    call_command("migrate", check_unapplied=True, verbosity=0)


def test_the_plan_asks_a_precondition_once_every_earlier_migration_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (leaf,) = MigrationLoader(None).graph.leaf_nodes("accounts")

    def refuse(stored: StateApps, _: BaseDatabaseSchemaEditor) -> None:
        stored.get_model("accounts", "Tenant").objects.get()

    class Refusing(Migration):
        dependencies: ClassVar[list[tuple[str, str]]] = [leaf]
        operations: ClassVar[list[Operation]] = [Precondition(refuse)]

    class Later(Migration):
        dependencies: ClassVar[list[tuple[str, str]]] = [("accounts", "9000_refusing")]
        operations: ClassVar[list[Operation]] = [Precondition(lambda *_: pytest.fail("asked"))]

    load_disk = MigrationLoader.load_disk

    def with_pending(loader: MigrationLoader) -> None:
        load_disk(loader)
        for migration in (
            Refusing("9000_refusing", "accounts"),
            Later("9001_later", "accounts"),
        ):
            loader.disk_migrations["accounts", migration.name] = migration

    monkeypatch.setattr(MigrationLoader, "load_disk", with_pending)
    with pytest.raises(ObjectDoesNotExist):
        call_command("migrate", plan=True, verbosity=0)
    assert_migration_lock_released_after_close()

    Tenant.objects.create(name="Solar Company")
    call_command("migrate", plan=True, verbosity=0)


def test_migrate_ignores_ledger_rows_of_other_apps_missing_from_disk() -> None:
    with ledger_rows(("auth", "9999_removed_upstream")):
        call_command("migrate", plan=True, verbosity=0)
        call_command("migrate", check_unapplied=True, verbosity=0)


def test_migration_lock_survives_transaction_commits_and_restores_timeouts() -> None:
    before = session_settings()
    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as contender:
        with migration_session(connection, lock_timeout=2, statement_timeout=45):
            assert session_settings() == ("2s", "45s")
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            assert contender.execute(
                "SELECT pg_try_advisory_lock(%s,%s)", MIGRATION_LOCK
            ).fetchone() == (False,)
        assert contender.execute(
            "SELECT pg_try_advisory_lock(%s,%s)", MIGRATION_LOCK
        ).fetchone() == (True,)
        assert contender.execute("SELECT pg_advisory_unlock(%s,%s)", MIGRATION_LOCK).fetchone() == (
            True,
        )
    assert session_settings() == before


@pytest.mark.parametrize("close_owner", [False, True])
def test_another_migration_is_rejected_before_schema_work(close_owner: bool) -> None:
    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as owner:
        owner.execute("SELECT pg_advisory_lock(%s,%s)", MIGRATION_LOCK)
        with pytest.raises(CommandError, match="Another Pyracast migration"):
            call_command("migrate", interactive=False, verbosity=0)
        # Client close does not wait for PostgreSQL to end the lock-owning session.
        assert owner.execute("SELECT pg_advisory_unlock(%s,%s)", MIGRATION_LOCK).fetchone() == (
            True,
        )
        if close_owner:
            owner.close()
        call_command("migrate", check_unapplied=True, verbosity=0)


def test_failed_migration_releases_lock_and_restores_session() -> None:
    before = session_settings()
    with (
        pytest.raises(RuntimeError, match="migration failed"),
        migration_session(connection, lock_timeout=2, statement_timeout=45),
    ):
        raise RuntimeError("migration failed")
    assert session_settings() == before
    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as contender:
        assert contender.execute(
            "SELECT pg_try_advisory_lock(%s,%s)", MIGRATION_LOCK
        ).fetchone() == (True,)
        assert contender.execute("SELECT pg_advisory_unlock(%s,%s)", MIGRATION_LOCK).fetchone() == (
            True,
        )


def test_failed_cleanup_closes_connection_and_releases_lock() -> None:
    def fail_unlock(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if "pg_advisory_unlock" in sql:
            raise DatabaseError("cleanup failed")
        return execute(sql, params, many, context)

    with (
        connection.execute_wrapper(fail_unlock),
        pytest.raises(DatabaseError, match="cleanup failed"),
        migration_session(connection, lock_timeout=2, statement_timeout=45),
    ):
        pass
    assert connection.connection is None
    assert_migration_lock_released_after_close()


def test_sql_failure_rolls_back_before_restoring_migration_session() -> None:
    before = session_settings()
    with (
        pytest.raises(DatabaseError, match="division by zero"),
        migration_session(connection, lock_timeout=2, statement_timeout=45),
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute("SELECT 1 / 0")
    assert session_settings() == before


def test_schema_lock_wait_is_bounded() -> None:
    before = session_settings()
    with psycopg.connect(**connection.get_connection_params()) as owner:
        owner.execute("LOCK TABLE accounts_tenant IN ACCESS EXCLUSIVE MODE")
        with (
            pytest.raises(DatabaseError, match="lock timeout"),
            migration_session(connection, lock_timeout=1, statement_timeout=45),
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT count(*) FROM accounts_tenant")
    assert session_settings() == before


@pytest.mark.parametrize("timeout", [0, -1, 2_147_484])
def test_invalid_migration_timeout_rejected(timeout: int) -> None:
    with pytest.raises(CommandError, match="timeouts must be"):
        call_command("migrate", lock_timeout_seconds=timeout, verbosity=0)


def test_migration_refuses_enclosing_transaction() -> None:
    with (
        transaction.atomic(),
        pytest.raises(CommandError, match="outside a transaction"),
        migration_session(connection, lock_timeout=2, statement_timeout=45),
    ):
        pytest.fail("An outer transaction cannot wrap non-atomic migrations")


@pytest.mark.parametrize(("vendor", "version"), [("sqlite", 180006), ("postgresql", 170000)])
def test_unsupported_database_rejected(vendor: str, version: int) -> None:
    class UnsupportedDatabase:
        pass

    database: Any = UnsupportedDatabase()
    database.vendor = vendor
    database.pg_version = version
    database.settings_dict = {"OPTIONS": {}}
    with (
        pytest.raises(CommandError, match="PostgreSQL 18"),
        migration_session(database, lock_timeout=2, statement_timeout=45),
    ):
        pytest.fail("Unsupported database accepted")


def test_lost_migration_connection_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    database = connection
    with migration_session(database, lock_timeout=2, statement_timeout=45):
        monkeypatch.setattr(database, "is_usable", lambda: False)
    assert database.connection is None
    assert_migration_lock_released_after_close()


@pytest.mark.parametrize("reconnect", [False, True])
def test_migration_cannot_continue_after_losing_the_locked_connection(reconnect: bool) -> None:
    def replace_connection() -> None:
        connection.close()
        if reconnect:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")

    with (
        pytest.raises(CommandError, match="session lock was lost"),
        migration_session(connection, lock_timeout=2, statement_timeout=45),
    ):
        replace_connection()
    assert connection.connection is None
    assert_migration_lock_released_after_close()


@pytest.mark.parametrize("pool", [True, {}])
def test_migration_rejects_django_connection_pool(
    monkeypatch: pytest.MonkeyPatch, pool: bool | dict[str, object]
) -> None:
    monkeypatch.setitem(connection.settings_dict["OPTIONS"], "pool", pool)
    with (
        pytest.raises(CommandError, match="without connection pooling"),
        migration_session(connection, lock_timeout=2, statement_timeout=45),
    ):
        pytest.fail("Session lock cannot migrate through a pool")


def idle_in_transaction_setting() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('idle_in_transaction_session_timeout')")
        return cast(tuple[str], cursor.fetchone())[0]


def test_runtime_sessions_end_a_transaction_left_idle() -> None:
    assert idle_in_transaction_setting() == "2min"


def test_migration_session_sets_its_own_idle_transaction_bound_and_restores_it() -> None:
    with migration_session(connection, lock_timeout=2, statement_timeout=45):
        assert idle_in_transaction_setting() == "0"
    assert idle_in_transaction_setting() == "2min"
    observed: list[str] = []

    def fail_after_reading() -> None:
        observed.append(idle_in_transaction_setting())
        raise RuntimeError("migration failed")

    with (
        pytest.raises(RuntimeError, match="migration failed"),
        migration_session(
            connection, lock_timeout=2, statement_timeout=45, idle_in_transaction_timeout=30
        ),
    ):
        fail_after_reading()
    assert observed == ["30s"]
    assert idle_in_transaction_setting() == "2min"


def test_migrate_command_takes_an_idle_transaction_bound() -> None:
    call_command("migrate", idle_in_transaction_timeout_seconds=0, verbosity=0)
    with pytest.raises(CommandError, match="timeouts must be"):
        call_command("migrate", idle_in_transaction_timeout_seconds=-1, verbosity=0)
    assert idle_in_transaction_setting() == "2min"


def test_migrate_command_accepts_leaf_and_delegates_invalid_targets_to_django() -> None:
    call_command("migrate", "accounts", plan=True, verbosity=0)
    call_command("migrate", "plants", "0001", plan=True, verbosity=0)
    with pytest.raises(CommandError):
        call_command("migrate", "staticfiles", "0001", plan=True, verbosity=0)
    with pytest.raises(CommandError):
        call_command("migrate", "plants", "9999", plan=True, verbosity=0)
    with pytest.raises(CommandError):
        call_command("migrate", "auth", "00", plan=True, verbosity=0)


MIGRATION_DIAG_VALUE = "contact@plant.example"


@pytest.mark.parametrize(
    ("statement", "expected_parts"),
    [
        pytest.param(
            "CREATE UNIQUE INDEX migration_diag_unique ON migration_diag_probe_rows (email)",
            (
                "SQLSTATE=23505",
                "schema=public",
                "table=migration_diag_probe_rows",
                "constraint=migration_diag_unique",
            ),
            id="unique-index",
        ),
        pytest.param(
            "ALTER TABLE migration_diag_probe_rows "
            "ADD CONSTRAINT migration_diag_price_chk CHECK (price IS NOT NULL) NOT VALID; "
            "UPDATE migration_diag_probe_rows SET id = id + 10",
            (
                "SQLSTATE=23514",
                "schema=public",
                "table=migration_diag_probe_rows",
                "constraint=migration_diag_price_chk",
            ),
            id="check-on-update",
        ),
        pytest.param(
            "ALTER TABLE migration_diag_probe_rows ALTER COLUMN price SET NOT NULL",
            (
                "SQLSTATE=23502",
                "schema=public",
                "table=migration_diag_probe_rows",
                "column=price",
            ),
            id="not-null-column",
        ),
        pytest.param(
            "SELECT 'contact@plant.example'::integer",
            ("SQLSTATE=22P02",),
            id="invalid-input-syntax",
        ),
    ],
)
def test_migrate_omits_row_values_and_names_diagnostics_on_database_error(
    statement: str, expected_parts: tuple[str, ...], tmp_path: Path
) -> None:
    root = Path(__file__).resolve().parents[1]
    migrations = tmp_path / "migration_diag_probe" / "migrations"
    migrations.mkdir(parents=True)
    (tmp_path / "migration_diag_probe" / "__init__.py").touch()
    (migrations / "__init__.py").touch()
    fill = (
        "CREATE TABLE migration_diag_probe_rows (id integer, email text, price numeric); "
        "INSERT INTO migration_diag_probe_rows VALUES "
        "(1, 'contact@plant.example', 1234.56), (2, 'contact@plant.example', NULL)"
    )
    for name, dependency, sql in (
        ("0001_rows", None, fill),
        ("0002_rule", "0001_rows", statement),
    ):
        needs = [] if dependency is None else [("migration_diag_probe", dependency)]
        (migrations / f"{name}.py").write_text(
            "from django.db import migrations\n\n\n"
            "class Migration(migrations.Migration):\n"
            f"    dependencies = {needs!r}\n"
            f"    operations = [migrations.RunSQL({sql!r})]\n",
            encoding="utf-8",
        )
    (tmp_path / "migration_diag_settings.py").write_text(
        "from tests.settings import *\n\n"
        "INSTALLED_APPS = [*INSTALLED_APPS, 'migration_diag_probe']\n"
        f"DATABASES['default']['NAME'] = {str(connection.settings_dict['NAME'])!r}\n",
        encoding="utf-8",
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import pyracast.cli as cli; cli.main()",
                "migrate",
                "--noinput",
            ],
            cwd=root,
            env={
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "migration_diag_settings",
                "PYTHONPATH": os.pathsep.join([str(tmp_path), str(root)]),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS migration_diag_probe_rows")
            cursor.execute("DELETE FROM django_migrations WHERE app = 'migration_diag_probe'")

    printed = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Applying migration_diag_probe.0002_rule..." in result.stdout
    for part in expected_parts:
        assert part in result.stderr
    assert "PostgreSQL container log" in result.stderr
    assert MIGRATION_DIAG_VALUE not in printed
    assert "1234.56" not in printed


@pytest.mark.parametrize("mode", ["django", "psycopg", "plain"])
def test_migrate_formats_database_and_psycopg_errors_without_values(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    before = session_settings()

    def fail_handle(_self: object, *_args: object, **_options: object) -> None:
        if mode == "plain":
            raise DatabaseError(f"row value {MIGRATION_DIAG_VALUE}")
        if mode == "psycopg":
            raw = connection.connection
            assert raw is not None
            raw.execute("SELECT 'contact@plant.example'::integer")
        with connection.cursor() as cursor:
            cursor.execute("SELECT 'contact@plant.example'::integer")

    monkeypatch.setattr(DjangoMigrateCommand, "handle", fail_handle)
    with pytest.raises(CommandError) as failure:
        call_command("migrate", interactive=False, verbosity=0)

    message = str(failure.value)
    assert failure.value.__cause__ is None
    assert failure.value.__suppress_context__ is True
    assert MIGRATION_DIAG_VALUE not in message
    assert "PostgreSQL container log" in message
    if mode == "plain":
        assert "SQLSTATE=" not in message
    else:
        assert "SQLSTATE=22P02" in message
    assert session_settings() == before
    assert_migration_lock_released_after_close()


@pytest.mark.migration
def test_filed_plan_migration_round_trip() -> None:
    before = read_catalog(connection)
    tables = {"plants_filedplanconfirmation", "plants_filedplanconfirmationhour"}
    assert tables <= set(connection.introspection.table_names())
    try:
        call_command("migrate", "plants", "0004", interactive=False, verbosity=0)
        remaining = set(connection.introspection.table_names())
        assert tables.isdisjoint(remaining)
        assert {"plants_plantproductionplan", "plants_methodissue", "plants_plant"} <= remaining
    finally:
        call_command("migrate", "plants", "0005", interactive=False, verbosity=0)
    assert tables <= set(connection.introspection.table_names())
    assert read_catalog(connection) == before
