from django.apps import apps
from django.core.management.base import CommandError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.exceptions import AmbiguityError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from psycopg import sql

MigrationKey = tuple[str, str]

# (introduced_key, dropped_key, table_name, max_seed_rows) for each table seeded during migrations.
_SEED_LIMITS: tuple[tuple[MigrationKey, MigrationKey | None, str, int], ...] = (
    (("hosted_weather", "0003_weather_history"), None, "hosted_weather_weatherhistorysettings", 1),
    (
        ("hosted_weather", "0003_weather_history"),
        ("hosted_weather", "0014_weather_accounts"),
        "hosted_weather_weatherhistoryhold",
        1,
    ),
    (
        ("hosted_weather", "0012_weather_extensions"),
        None,
        "hosted_weather_weatherarchivefloor",
        8,
    ),
    (("hosted_weather", "0014_weather_accounts"), None, "hosted_weather_weatherservice", 2),
    (("hosted_weather", "0014_weather_accounts"), None, "hosted_weather_weatherterms", 2),
    (("hosted_weather", "0019_weather_store_road"), None, "hosted_weather_weatherservice", 3),
    (("hosted_weather", "0019_weather_store_road"), None, "hosted_weather_weatherterms", 3),
    (("hosted_weather", "0020_weather_centre_road"), None, "hosted_weather_weatherservice", 4),
    (("hosted_weather", "0020_weather_centre_road"), None, "hosted_weather_weatherterms", 4),
    (("metering", "0012_production_admission"), None, "metering_marketaccount", 1),
    (("metering", "0023_shared_market_directory"), None, "metering_directoryhead", 2),
)


def _project_apps() -> set[str]:
    return {
        config.label for config in apps.get_app_configs() if config.name.startswith("pyracast.")
    }


def _retired_keys(loader: MigrationLoader) -> set[MigrationKey]:
    project = _project_apps()
    return {
        key
        for key, migration in loader.disk_migrations.items()
        if key[0] in project and getattr(migration, "retired_data", False)
    }


def _active_seed_limits(applied: set[MigrationKey]) -> dict[str, int]:
    return {
        table: max_rows
        for introduced, removed, table, max_rows in _SEED_LIMITS
        if introduced in applied and (removed is None or removed not in applied)
    }


def _is_dependency_closed(loader: MigrationLoader, applied: set[MigrationKey]) -> bool:
    nodes = loader.graph.node_map
    for key in applied:
        node = nodes.get(key)
        if node is None or not all(parent.key in applied for parent in node.parents):
            return False
    return True


def _is_pristine_bootstrap(
    connection: BaseDatabaseWrapper,
    loader: MigrationLoader,
    applied: set[MigrationKey],
) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
        if schema is None:
            return False
        cursor.execute(
            "SELECT c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relkind IN ('r', 'p') AND c.relname <> 'django_migrations'",
            [schema],
        )
        tables = {str(name) for (name,) in cursor.fetchall()}
        if not applied:
            return not tables
        if not _is_dependency_closed(loader, applied):
            return False
        seed_limits = _active_seed_limits(applied)
        if not seed_limits.keys() <= tables:
            return False
        for table in sorted(tables - seed_limits.keys()):
            cursor.execute(
                sql.SQL("SELECT EXISTS (SELECT 1 FROM {}.{})").format(
                    sql.Identifier(schema), sql.Identifier(table)
                )
            )
            if cursor.fetchone()[0]:
                return False
        for table, max_rows in seed_limits.items():
            cursor.execute(
                sql.SQL("SELECT count(*) FROM {}.{}").format(
                    sql.Identifier(schema), sql.Identifier(table)
                )
            )
            if cursor.fetchone()[0] > max_rows:
                return False
    return True


def refuse_unapplied_retired_history(connection: BaseDatabaseWrapper) -> None:
    loader = MigrationLoader(None, ignore_no_migrations=True)
    retired = _retired_keys(loader)
    applied = set(MigrationRecorder(connection).applied_migrations())
    missing = sorted(f"{app}.{name}" for app, name in (retired - applied))
    if not missing or _is_pristine_bootstrap(connection, loader, applied):
        return
    raise CommandError(
        "This database is missing Pyracast migrations whose one-time data code has been "
        f"retired: {', '.join(missing)}. Migrate an older copy forward with an earlier release "
        "first, or recreate the database from scratch (a database partly built with targeted "
        "migrate must be recreated)."
    )


def refuse_backward_retired_migrations(
    connection: BaseDatabaseWrapper,
    *,
    app_label: str | None,
    migration_name: str | None,
) -> None:
    if not app_label or not migration_name:
        return
    executor = MigrationExecutor(connection)
    if app_label not in executor.loader.migrated_apps:
        return
    if migration_name == "zero":
        targets: list[tuple[str, str | None]] = [(app_label, None)]
    else:
        try:
            migration = executor.loader.get_migration_by_prefix(app_label, migration_name)
        except AmbiguityError, KeyError:
            return
        targets = [(migration.app_label, migration.name)]
    retired = _retired_keys(executor.loader)
    retired_backward = [
        f"{migration.app_label}.{migration.name}"
        for migration, backwards in executor.migration_plan(targets)
        if backwards and (migration.app_label, migration.name) in retired
    ]
    if retired_backward:
        raise CommandError(
            "Cannot unapply Pyracast migrations whose data code has been retired: "
            f"{', '.join(retired_backward)}."
        )
