import itertools
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from typing import Any, ClassVar, cast

import django.core.management.commands.migrate as django_migrate
import psycopg
import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.management.commands.migrate import Command as DjangoMigrateCommand
from django.db import DatabaseError, connection, models, transaction
from django.db.migrations import CreateModel, Migration
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import ProjectState
from django.db.models.signals import pre_migrate

from pyracast.accounts.management.commands import migrate as project_migrate
from pyracast.accounts.management.commands.migrate import MIGRATION_LOCK, migration_session
from pyracast.accounts.models import Tenant
from pyracast.forecasts.models import ForecastResult
from pyracast.hosted_weather.models import WeatherHistoryAllowance
from pyracast.migration_history import HISTORY
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from tests.support.delivery_health import NOW, recent_forecast
from tests.support.domain import make_system
from tests.support.interrupt_migrate import LEDGER_INSERT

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
    # Regions and connections reference each other; Django breaks that cycle in a second file.
    baseline["connections"].add("0002_initial")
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
def test_migrate_refuses_a_ledger_that_names_project_migrations_missing_from_disk(
    options: dict[str, bool],
) -> None:
    started: list[object] = []

    def record(**kwargs: object) -> None:
        started.append(kwargs)

    pre_migrate.connect(record, dispatch_uid="fence-test")
    try:
        with (
            ledger_rows(("plants", "0099_replaced_history"), ("accounts", "0099_replaced")),
            pytest.raises(CommandError) as refusal,
        ):
            call_command("migrate", verbosity=0, **options)
    finally:
        pre_migrate.disconnect(dispatch_uid="fence-test")
    message = str(refusal.value)
    assert "accounts.0099_replaced, plants.0099_replaced_history" in message
    assert "deploy/reset_database.py" in message
    assert started == []
    assert_migration_lock_released_after_close()
    call_command("migrate", check_unapplied=True, verbosity=0)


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


ROOT = Path(__file__).resolve().parents[1]
LEDGER_TABLES = ("ledger_app_parent", "ledger_app_child")
# A non-atomic migration on disk is listed here with the reason it repeats safely after an
# interruption, also on an empty database after a reset.
NON_ATOMIC_MIGRATIONS: dict[tuple[str, str], str] = {}


def unlisted_non_atomic(disk: Mapping[tuple[str, str], Migration]) -> list[str]:
    return sorted(
        f"{app}.{name}"
        for (app, name), migration in disk.items()
        if not migration.atomic and (app, name) not in NON_ATOMIC_MIGRATIONS
    )


def test_every_non_atomic_migration_on_disk_is_written_to_repeat() -> None:
    assert (
        unlisted_non_atomic(MigrationLoader(None, ignore_no_migrations=True).disk_migrations) == []
    )


def test_the_guard_names_a_non_atomic_migration_that_is_not_listed() -> None:
    concurrent = type("Migration", (Migration,), {"atomic": False})("0002_concurrent", "plants")

    assert unlisted_non_atomic({("plants", "0002_concurrent"): concurrent}) == [
        "plants.0002_concurrent"
    ]


def ledger_migrate(mode: str, *target: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- This interpreter on the repository's own script.
        [sys.executable, "-m", "tests.support.interrupt_migrate", mode, *target],
        cwd=ROOT,
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.settings",
            "LEDGER_DATABASE": str(connection.settings_dict["NAME"]),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def ledger_state() -> tuple[set[str], set[str], int]:
    tables = set(LEDGER_TABLES) & set(connection.introspection.table_names())
    with connection.cursor() as cursor:
        cursor.execute("SELECT name FROM django_migrations WHERE app = 'ledger_app'")
        recorded = {name for (name,) in cursor.fetchall()}
        cursor.execute(
            "SELECT count(*) FROM pg_constraint WHERE contype = 'f' "
            "AND conrelid = to_regclass('ledger_app_child')"
        )
        (foreign_keys,) = cursor.fetchone()
    return tables, recorded, foreign_keys


@pytest.fixture
def ledger_app() -> Iterator[None]:
    yield
    # An interrupted run may leave a table without its ledger row, which migrate zero cannot undo.
    with connection.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS ledger_app_child, ledger_app_parent")
        cursor.execute("DELETE FROM django_migrations WHERE app = 'ledger_app'")


def written_rows() -> dict[str, list[dict[str, Any]]]:
    system = make_system(approved=True)
    recent_forecast(system)
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=NOW,
        available_at=NOW,
        preparation_deadline=NOW + timedelta(minutes=15),
        transmit_started_at=NOW,
    )
    WeatherHistoryAllowance.objects.create(month=date(2026, 12, 1), calls=7)
    return current_rows()


WRITTEN_MODELS: tuple[type[models.Model], ...] = (
    Tenant,
    ForecastResult,
    NotificationDelivery,
    WeatherHistoryAllowance,
)


def current_rows() -> dict[str, list[dict[str, Any]]]:
    return {
        model.__name__: list(model._default_manager.order_by("pk").values())
        for model in WRITTEN_MODELS
    }


def test_an_interrupted_migration_leaves_no_gap_and_the_next_migrate_continues(
    ledger_app: None,
) -> None:
    rows = written_rows()

    interrupted = ledger_migrate("ledger")

    assert interrupted.returncode == 137, interrupted.stderr
    assert ledger_state() == ({"ledger_app_parent"}, {"0001_parent"}, 0)
    continued = ledger_migrate("none")
    assert continued.returncode == 0, continued.stderr
    assert ledger_state() == (set(LEDGER_TABLES), {"0001_parent", "0002_child"}, 1)
    assert current_rows() == rows


@pytest.mark.parametrize("mode", ["constraint", "rejected"])
def test_a_migration_stopped_in_its_deferred_statements_leaves_neither_table_nor_ledger_row(
    ledger_app: None, mode: str
) -> None:
    stopped = ledger_migrate(mode)

    assert stopped.returncode == (137 if mode == "constraint" else 1), stopped.stderr
    assert ledger_state() == ({"ledger_app_parent"}, {"0001_parent"}, 0)
    continued = ledger_migrate("none")
    assert continued.returncode == 0, continued.stderr
    assert ledger_state() == (set(LEDGER_TABLES), {"0001_parent", "0002_child"}, 1)


class ProbeMigration(Migration):
    operations: ClassVar[list[Operation]] = [
        CreateModel("Parent", [("id", models.BigAutoField(primary_key=True, serialize=False))]),
        CreateModel(
            "Child",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("parent", models.ForeignKey("ledger_probe.parent", models.CASCADE)),
            ],
        ),
    ]


class NonAtomicProbeMigration(ProbeMigration):
    atomic = False


def probe_migration(*, atomic: bool = True) -> Migration:
    kind = ProbeMigration if atomic else NonAtomicProbeMigration
    return kind("0001_probe", "ledger_probe")


@contextmanager
def probe_tables() -> Iterator[list[str]]:
    statements: list[str] = []

    def record(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        statements.append(sql)
        return execute(sql, params, many, context)

    try:
        with connection.execute_wrapper(record):
            yield statements
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS ledger_probe_child, ledger_probe_parent")
            cursor.execute("DELETE FROM django_migrations WHERE app = 'ledger_probe'")


def test_an_atomic_migration_is_recorded_before_its_deferred_statements_run() -> None:
    progress: list[tuple[str, bool]] = []
    executor = project_migrate.LedgeredMigrationExecutor(
        connection, lambda action, migration=None, fake=False: progress.append((action, fake))
    )
    migration = probe_migration()

    with probe_tables() as statements:
        executor.apply_migration(ProjectState(), migration)

        ledger = next(i for i, sql in enumerate(statements) if sql.startswith(LEDGER_INSERT))
        foreign_key = next(i for i, sql in enumerate(statements) if "FOREIGN KEY" in sql)
        assert ledger < foreign_key
        assert {"ledger_probe_parent", "ledger_probe_child"} <= set(
            connection.introspection.table_names()
        )
        assert ("ledger_probe", "0001_probe") in executor.recorder.applied_migrations()
    assert progress == [("apply_start", False), ("apply_success", False)]


@pytest.mark.parametrize("case", ["fake", "fake initial", "not atomic", "no transactional DDL"])
def test_every_other_migration_is_applied_as_django_applies_it(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    applied: list[tuple[str, bool, bool]] = []

    def django_applies(
        self: MigrationExecutor,
        state: ProjectState,
        migration: Migration,
        fake: bool = False,
        fake_initial: bool = False,
    ) -> ProjectState:
        applied.append((migration.name, fake, fake_initial))
        return state

    monkeypatch.setattr(MigrationExecutor, "apply_migration", django_applies)
    migration = probe_migration(atomic=case != "not atomic")
    options = {"fake": case == "fake", "fake_initial": case == "fake initial"}
    if case == "no transactional DDL":
        monkeypatch.setattr(connection.features, "can_rollback_ddl", False)

    project_migrate.LedgeredMigrationExecutor(connection).apply_migration(
        ProjectState(), migration, **options
    )

    assert applied == [("0001_probe", options["fake"], options["fake_initial"])]


def test_the_migrate_command_applies_with_the_ledgered_executor_only_while_it_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executors: list[type[MigrationExecutor]] = []

    def handle(self: DjangoMigrateCommand, *args: Any, **options: Any) -> None:
        executors.append(vars(django_migrate)["MigrationExecutor"])

    monkeypatch.setattr(DjangoMigrateCommand, "handle", handle)

    call_command("migrate", verbosity=0)

    assert executors == [project_migrate.LedgeredMigrationExecutor]
    assert vars(django_migrate)["MigrationExecutor"] is MigrationExecutor
