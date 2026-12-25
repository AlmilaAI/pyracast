from functools import cache
from itertools import chain
from typing import Any

from django.apps import apps
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management.commands.flush import Command as DjangoFlushCommand
from django.db import connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models.signals import post_migrate
from psycopg import sql

# TransactionTestCase teardown without available_apps or serialized rollback.
TEARDOWN_CALL = {
    "interactive": False,
    "reset_sequences": False,
    "allow_cascade": False,
    "inhibit_post_migrate": False,
}
REFERENCE_RECEIVER_MODULES = frozenset(
    {"django.contrib.auth.management", "django.contrib.contenttypes.management"}
)
REFERENCE_TABLES = frozenset({ContentType._meta.db_table, Permission._meta.db_table})
REFERENCE_FINGERPRINT = sql.SQL(
    "SELECT"
    " (SELECT md5(coalesce(string_agg(ROW(id, app_label, model)::text, ',' ORDER BY id), ''))"
    " FROM {content_types}),"
    " (SELECT md5(coalesce(string_agg(ROW(id, content_type_id, codename, name)::text, ','"
    " ORDER BY id), '')) FROM {permissions})"
).format(
    content_types=sql.Identifier(ContentType._meta.db_table),
    permissions=sql.Identifier(Permission._meta.db_table),
)

TABLES_WITH_STORAGE = (
    "SELECT relname FROM pg_class WHERE relkind = 'r'"
    " AND relnamespace = 'public'::regnamespace AND pg_relation_size(oid) > 0"
)

type Fingerprint = tuple[str, str]

rebuilt_reference_rows: dict[str, Fingerprint] = {}


def is_teardown_call(options: dict[str, Any]) -> bool:
    return all(options.get(name) is value for name, value in TEARDOWN_CALL.items())


def only_reference_receivers() -> bool:
    return all(
        receiver.__module__ in REFERENCE_RECEIVER_MODULES
        for config in apps.get_app_configs()
        if config.models_module is not None
        for receiver in chain(*post_migrate._live_receivers(config))
    )


def reference_fingerprint(connection: BaseDatabaseWrapper) -> Fingerprint:
    with connection.cursor() as cursor:
        cursor.execute(REFERENCE_FINGERPRINT)
        content_types, permissions = cursor.fetchone()
    return content_types, permissions


@cache
def emptied_tables(database: str) -> frozenset[str]:
    tables = connections[database].introspection.django_table_names(include_views=False)
    return frozenset(tables) - REFERENCE_TABLES


def tables_with_storage(connection: BaseDatabaseWrapper) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(TABLES_WITH_STORAGE)
        return [table for (table,) in cursor.fetchall()]


def filled_tables(connection: BaseDatabaseWrapper) -> list[str]:
    emptied = emptied_tables(connection.alias)
    return [table for table in tables_with_storage(connection) if table in emptied]


def empty_all_but_reference_tables(connection: BaseDatabaseWrapper) -> None:
    tables = [sql.Identifier(table) for table in filled_tables(connection)]
    if not tables:
        return
    listed = sql.SQL(", ").join(tables)
    with connection.cursor() as cursor:
        with transaction.atomic(using=connection.alias):
            # Waits, as TRUNCATE does, for a transaction another connection left open.
            cursor.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(listed))
            # Neither foreign keys nor row triggers see these deletes.
            cursor.execute("SET LOCAL session_replication_role = replica")
            cursor.execute(
                sql.SQL("; ").join(sql.SQL("DELETE FROM {}").format(table) for table in tables)
            )
        # Gives the storage back, so the next teardown skips these tables and rows keep the
        # physical order they are written in.
        cursor.execute(sql.SQL("VACUUM (SKIP_DATABASE_STATS) {}").format(listed))


class Command(DjangoFlushCommand):
    """Keeps the rows post_migrate would recreate while they are exactly as it last left them."""

    def handle(self, *args: Any, **options: Any) -> None:
        database = options["database"]
        connection = connections[database]
        if not is_teardown_call(options):
            super().handle(*args, **options)
            return
        if not only_reference_receivers():
            rebuilt_reference_rows.pop(database, None)
            super().handle(*args, **options)
            return
        if rebuilt_reference_rows.get(database) == reference_fingerprint(connection):
            empty_all_but_reference_tables(connection)
            ContentType.objects.clear_cache()
            return
        super().handle(*args, **options)
        rebuilt_reference_rows[database] = reference_fingerprint(connection)
