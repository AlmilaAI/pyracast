import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any, ClassVar

import django.core.management.commands.migrate as django_migrate
import pytest
from django.core.management import call_command
from django.core.management.commands.migrate import Command as DjangoMigrateCommand
from django.db import connection, models
from django.db.migrations import CreateModel, Migration
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import ProjectState

from pyracast.accounts.management.commands import migrate as project_migrate
from pyracast.accounts.models import Tenant
from pyracast.forecasts.models import ForecastResult
from pyracast.hosted_weather.models import WeatherUsage
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from tests.support.delivery_health import NOW, recent_forecast
from tests.support.domain import make_system
from tests.support.interrupt_migrate import LEDGER_INSERT
from tests.support.weather_accounts import seed_calls

pytestmark = pytest.mark.django_db(transaction=True)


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
    seed_calls(month=date(2026, 12, 1), calls=7)
    return current_rows()


WRITTEN_MODELS: tuple[type[models.Model], ...] = (
    Tenant,
    ForecastResult,
    NotificationDelivery,
    WeatherUsage,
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


def reporting_executor(
    progress: list[tuple[str, bool]],
) -> project_migrate.LedgeredMigrationExecutor:
    return project_migrate.LedgeredMigrationExecutor(
        connection, lambda action, migration=None, fake=False: progress.append((action, fake))
    )


def test_an_atomic_migration_is_recorded_before_its_deferred_statements_run() -> None:
    progress: list[tuple[str, bool]] = []
    executor = reporting_executor(progress)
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

    progress: list[tuple[str, bool]] = []

    reporting_executor(progress).apply_migration(ProjectState(), migration, **options)

    assert applied == [("0001_probe", options["fake"], options["fake_initial"])]
    assert progress == []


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
