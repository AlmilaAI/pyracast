from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast

import django.core.management.commands.migrate as django_migrate
import psycopg
from django.apps import apps
from django.core.management.base import CommandError, CommandParser
from django.core.management.commands.migrate import Command as DjangoMigrateCommand
from django.db import DatabaseError, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.migration import Migration
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState

from pyracast.accounts.management.commands._replaced_history import (
    adopt_new_history,
    holds_replaced_history,
)
from pyracast.db import Precondition

if TYPE_CHECKING:
    from django.db.migrations.executor import _ProgressCallbackT as ProgressCallback

# Session locks survive the commits between atomic and non-atomic migrations.
MIGRATION_LOCK = (0x50595241, 0x4D494752)
READ_TIMEOUTS = (
    "SELECT current_setting('lock_timeout'), current_setting('statement_timeout'), "
    "current_setting('idle_in_transaction_session_timeout')"
)
SET_TIMEOUTS = (
    "SELECT set_config('lock_timeout', %s, false), set_config('statement_timeout', %s, false), "
    "set_config('idle_in_transaction_session_timeout', %s, false)"
)
RESTORE_TIMEOUTS = (
    "SELECT set_config('lock_timeout', %s, false), set_config('statement_timeout', %s, false), "
    "set_config('idle_in_transaction_session_timeout', %s, false), pg_advisory_unlock(%s, %s)"
)


@contextmanager
def migration_session(
    connection: BaseDatabaseWrapper,
    *,
    lock_timeout: int,
    statement_timeout: int,
    idle_in_transaction_timeout: int = 0,
) -> Iterator[None]:
    """A data migration may compute between statements, so 0 (no idle bound) is the default."""
    if (
        any(value < 1 or value > 2_147_483 for value in (lock_timeout, statement_timeout))
        or not 0 <= idle_in_transaction_timeout <= 2_147_483
    ):
        raise CommandError(
            "Migration timeouts must be between 1 and 2147483 seconds; the idle bound may be 0."
        )
    if connection.settings_dict["OPTIONS"].get("pool") not in (None, False):
        raise CommandError("Run migrations through a direct connection without connection pooling.")
    if connection.vendor != "postgresql" or cast(DatabaseWrapper, connection).pg_version < 180000:
        raise CommandError("Pyracast migrations require PostgreSQL 18 or newer.")
    if not connection.get_autocommit():
        raise CommandError(
            "Run migrations outside a transaction, using a direct database connection."
        )
    with connection.cursor() as cursor:
        cursor.execute(READ_TIMEOUTS)
        previous = cursor.fetchone()
        cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", MIGRATION_LOCK)
        if not cursor.fetchone()[0]:
            raise CommandError("Another Pyracast migration is running. Retry after it completes.")
    locked_connection = connection.connection

    def require_locked_connection(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        if connection.connection is not locked_connection:
            raise CommandError("Migration connection changed; its session lock was lost.")
        return execute(sql, params, many, context)

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                SET_TIMEOUTS,
                [f"{lock_timeout}s", f"{statement_timeout}s", f"{idle_in_transaction_timeout}s"],
            )
        with connection.execute_wrapper(require_locked_connection):
            yield
        if connection.connection is not locked_connection:
            raise CommandError("Migration connection changed; its session lock was lost.")
    finally:
        try:
            if connection.connection is locked_connection and connection.is_usable():
                with connection.cursor() as cursor:
                    cursor.execute(RESTORE_TIMEOUTS, [*previous, *MIGRATION_LOCK])
            else:
                connection.close()
        except BaseException:
            connection.close()
            raise


def refuse_replaced_history(connection: BaseDatabaseWrapper) -> None:
    project = {
        config.label for config in apps.get_app_configs() if config.name.startswith("pyracast.")
    }
    on_disk = MigrationLoader(None, ignore_no_migrations=True).disk_migrations
    # Django skips ledger rows without a file, so a database built from replaced migration
    # files would pass as migrated and meet code written for a different schema.
    replaced = sorted(
        f"{app}.{name}"
        for app, name in MigrationRecorder(connection).applied_migrations()
        if app in project and (app, name) not in on_disk
    )
    if replaced:
        raise CommandError(
            "The migration ledger names Pyracast migrations that are not on disk: "
            f"{', '.join(replaced)}. The database predates the current migration baseline; "
            "reset it with deploy/reset_database.py or restore a backup taken after the reset."
        )


def ask_pending_preconditions(connection: BaseDatabaseWrapper) -> None:
    executor = MigrationExecutor(connection)
    loader = executor.loader
    for migration, _backwards in executor.migration_plan(loader.graph.leaf_nodes()):
        preconditions = [
            operation for operation in migration.operations if isinstance(operation, Precondition)
        ]
        node = loader.graph.node_map[migration.app_label, migration.name]
        parents = [parent.key for parent in node.parents]
        # The rows have the shape a precondition reads only once every earlier migration ran.
        if preconditions and loader.applied_migrations.keys() >= set(parents):
            stored = loader.project_state(parents).apps
            with connection.schema_editor() as editor:
                for precondition in preconditions:
                    precondition.code(stored, editor)


class LedgeredMigrationExecutor(MigrationExecutor):
    """Records an atomic migration in its own transaction, before its deferred SQL runs."""

    progress_callback: ProgressCallback

    def __init__(
        self, connection: BaseDatabaseWrapper | None, progress_callback: ProgressCallback
    ) -> None:
        super().__init__(connection, progress_callback)

    def apply_migration(
        self,
        state: ProjectState,
        migration: Migration,
        fake: bool = False,
        fake_initial: bool = False,
    ) -> ProjectState:
        if (
            fake
            or fake_initial
            or not migration.atomic
            or not self.connection.features.can_rollback_ddl
        ):
            return super().apply_migration(state, migration, fake, fake_initial)
        self.progress_callback("apply_start", migration, fake)
        with self.connection.schema_editor(atomic=True) as schema_editor:
            state = migration.apply(state, schema_editor)
            self.record_migration(migration.app_label, migration.name)
        self.progress_callback("apply_success", migration, fake)
        return state


@contextmanager
def ledgered_executor() -> Iterator[None]:
    # Django's migrate command looks its executor up by this module name (6.1.4); an upgrade
    # that stops doing so reopens the ledger gap the interrupted-migration test pins.
    names = vars(django_migrate)
    django_executor = names["MigrationExecutor"]
    names["MigrationExecutor"] = LedgeredMigrationExecutor
    try:
        yield
    finally:
        names["MigrationExecutor"] = django_executor


def _psycopg_error(error: BaseException) -> psycopg.Error | None:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, psycopg.Error):
            return current
        current = current.__cause__ or current.__context__
    return None


def _format_database_error(error: DatabaseError | psycopg.Error) -> str:
    pg_error = _psycopg_error(error)
    parts = [type(pg_error or error).__name__]
    if pg_error is not None:
        diag = pg_error.diag
        fields = (
            ("SQLSTATE", pg_error.sqlstate or diag.sqlstate),
            ("schema", diag.schema_name),
            ("table", diag.table_name),
            ("column", diag.column_name),
            ("constraint", diag.constraint_name),
        )
        parts += [f"{label}={value}" for label, value in fields if value]
    return (
        f"Database error during migration ({', '.join(parts)}). "
        "Row values are omitted; inspect the PostgreSQL container log on the host for details."
    )


@contextmanager
def row_values_omitted() -> Iterator[None]:
    """PostgreSQL names the values of the refused row; they must not reach the release log."""
    try:
        yield
    except (DatabaseError, psycopg.Error) as error:
        raise CommandError(_format_database_error(error)) from None


class Command(DjangoMigrateCommand):
    def add_arguments(self, parser: CommandParser) -> None:
        super().add_arguments(parser)
        parser.add_argument("--lock-timeout-seconds", type=int, default=5)
        parser.add_argument("--statement-timeout-seconds", type=int, default=900)
        parser.add_argument("--idle-in-transaction-timeout-seconds", type=int, default=0)

    def handle(self, *args: Any, **options: Any) -> str | None:
        connection = connections[options["database"]]
        with (
            row_values_omitted(),
            migration_session(
                connection,
                lock_timeout=options["lock_timeout_seconds"],
                statement_timeout=options["statement_timeout_seconds"],
                idle_in_transaction_timeout=options["idle_in_transaction_timeout_seconds"],
            ),
        ):
            if holds_replaced_history(connection):
                if options["check_unapplied"]:
                    raise CommandError(
                        "This database holds the replaced migrations; migrate adopts the new ones."
                    )
                if options["app_label"] or options["fake"] or options["fake_initial"]:
                    raise CommandError(
                        "This database holds the replaced migrations. Nothing was changed; run "
                        "migrate without an app and without --fake to adopt the new ones."
                    )
                adopt_new_history(connection, write=not options["plan"])
                if options["plan"]:
                    self.stdout.write("Planned: replace the migration history by the new one.")
                    return None
            refuse_replaced_history(connection)
            with ledgered_executor():
                result = super().handle(*args, **options)
            if options["plan"]:
                ask_pending_preconditions(connection)
            return result
