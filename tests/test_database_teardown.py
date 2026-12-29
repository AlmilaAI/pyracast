import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from django.apps import apps
from django.contrib.auth import get_permission_codename
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command, get_commands, load_command_class
from django.core.management.color import no_style
from django.db import OperationalError, connection
from django.db.models.signals import post_migrate
from psycopg import sql

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Tenant
from pyracast.plants.models import Plant
from pyracast.regions.operations import submit_region
from tests.database_teardown.management.commands.flush import emptied_tables, tables_with_storage
from tests.support import shared_databases
from tests.support.prepared_rows import prepared, stored_rows
from tests.support.shared_databases import (
    acquire_cached_migrated_database,
    drop_database,
    drop_shared_databases,
    pin_cached_migrated_database,
    server_session,
    shared_database,
    staging_lock_key,
    template_database_prefix,
)
from tests.support.workspaces import administered_workspace

pytestmark = pytest.mark.django_db(transaction=True)

REFERENCE_TABLES = {ContentType._meta.db_table, Permission._meta.db_table}

type ContentTypeRow = tuple[int, str, str]
type PermissionRow = tuple[int, int, str, str]


def teardown_flush() -> None:
    call_command(
        "flush",
        verbosity=0,
        interactive=False,
        database="default",
        reset_sequences=False,
        allow_cascade=False,
        inhibit_post_migrate=False,
    )


def reference_rows() -> tuple[set[ContentTypeRow], set[PermissionRow]]:
    return (
        set(ContentType.objects.values_list("id", "app_label", "model")),
        set(Permission.objects.values_list("id", "content_type_id", "codename", "name")),
    )


def reference_natural_keys() -> tuple[set[tuple[str, str]], set[tuple[str, str, str]]]:
    return (
        set(ContentType.objects.values_list("app_label", "model")),
        set(
            Permission.objects.values_list(
                "content_type__app_label", "content_type__model", "codename"
            )
        ),
    )


def installed_natural_keys() -> tuple[set[tuple[str, str]], set[tuple[str, str, str]]]:
    content_types: set[tuple[str, str]] = set()
    permissions: set[tuple[str, str, str]] = set()
    for model in apps.get_models():
        options = model._meta
        assert options.model_name is not None
        natural_key = (options.app_label, options.model_name)
        content_types.add(natural_key)
        codenames = [
            get_permission_codename(action, options) for action in options.default_permissions
        ]
        codenames += [codename for codename, _ in options.permissions]
        permissions |= {(*natural_key, codename) for codename in codenames}
    return content_types, permissions


def row_count(table: str) -> int:
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
        (count,) = cursor.fetchone()
    return int(count)


def tables_with_rows() -> set[str]:
    tables = connection.introspection.django_table_names(only_existing=True, include_views=False)
    return {table for table in tables if row_count(table)}


def tables_with_row_triggers() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT DISTINCT tgrelid::regclass::text FROM pg_trigger WHERE NOT tgisinternal"
        )
        return {table for (table,) in cursor.fetchall()}


def store_workspace_rows() -> None:
    tenant, administrator = administered_workspace()
    region = submit_region(Member(administrator), tenant.pk, name="Site", latitude=40, longitude=29)
    Plant.objects.create(region=region, name="Site")
    administrator.user_permissions.add(Permission.objects.get(codename="view_tenant"))


def delete_one_permission() -> None:
    Permission.objects.filter(pk__in=Permission.objects.order_by("pk").values("pk")[:1]).delete()


def rename_one_content_type() -> None:
    ContentType.objects.filter(app_label="accounts", model="tenant").update(model="renamed")


def empty_reference_tables() -> None:
    connection.ops.execute_sql_flush(
        connection.ops.sql_flush(no_style(), sorted(REFERENCE_TABLES), allow_cascade=True)
    )


def delete_view_tenant_permission(**kwargs: Any) -> None:
    Permission.objects.filter(codename="view_tenant").delete()


def test_a_teardown_flush_keeps_the_content_types_and_permissions_as_they_are() -> None:
    teardown_flush()
    store_workspace_rows()
    before = reference_rows()

    for _ in range(2):
        teardown_flush()
        assert reference_rows() == before
        assert (
            ContentType.objects.get_for_model(Tenant).pk
            == ContentType.objects.get(app_label="accounts", model="tenant").pk
        )


def test_a_teardown_flush_empties_every_other_table() -> None:
    teardown_flush()
    store_workspace_rows()
    filled = tables_with_rows()
    assert Tenant._meta.db_table in filled
    assert "auth_user_user_permissions" in filled
    assert filled & tables_with_row_triggers() - REFERENCE_TABLES

    teardown_flush()

    assert tables_with_rows() == REFERENCE_TABLES


@pytest.mark.parametrize(
    "change",
    [delete_one_permission, rename_one_content_type, empty_reference_tables],
    ids=["a permission deleted", "a content type renamed", "both tables emptied"],
)
def test_changed_reference_rows_are_rebuilt_as_django_creates_them(
    change: Callable[[], None],
) -> None:
    teardown_flush()
    change()

    for _ in range(2):
        teardown_flush()
        assert reference_natural_keys() == installed_natural_keys()


def test_any_other_post_migrate_receiver_runs_at_every_teardown_flush() -> None:
    contenttypes = apps.get_app_config("contenttypes")
    calls: list[str] = []

    def record(**kwargs: Any) -> None:
        calls.append(kwargs["using"])

    teardown_flush()
    post_migrate.connect(record, sender=contenttypes, weak=False)
    try:
        teardown_flush()
        teardown_flush()
    finally:
        post_migrate.disconnect(record, sender=contenttypes)

    assert calls == ["default", "default"]


def test_rows_a_removed_receiver_changed_are_rebuilt_at_the_next_teardown_flush() -> None:
    teardown_flush()
    post_migrate.connect(delete_view_tenant_permission, weak=False)
    try:
        teardown_flush()
    finally:
        post_migrate.disconnect(delete_view_tenant_permission)

    teardown_flush()

    assert reference_natural_keys() == installed_natural_keys()


def test_a_flush_that_inhibits_post_migrate_leaves_the_reference_tables_empty() -> None:
    teardown_flush()

    call_command(
        "flush",
        verbosity=0,
        interactive=False,
        database="default",
        reset_sequences=False,
        allow_cascade=False,
        inhibit_post_migrate=True,
    )

    assert tables_with_rows() == set()


def test_transactional_teardown_flushes_through_the_database_teardown_command() -> None:
    app = get_commands()["flush"]

    assert app == "tests.database_teardown"
    assert type(load_command_class(app, "flush")).__module__ == (
        "tests.database_teardown.management.commands.flush"
    )


def test_a_teardown_flush_returns_the_storage_of_the_tables_it_empties() -> None:
    teardown_flush()
    store_workspace_rows()
    assert Tenant._meta.db_table in tables_with_storage(connection)

    teardown_flush()

    assert not set(tables_with_storage(connection)) & emptied_tables("default")


def test_a_teardown_flush_waits_for_a_transaction_another_connection_left_open() -> None:
    teardown_flush()
    with psycopg.connect(**connection.get_connection_params()) as writer:
        writer.execute(
            sql.SQL("INSERT INTO {} (name) VALUES ('Unfinished')").format(
                sql.Identifier(Tenant._meta.db_table)
            )
        )
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '100ms'")
            with pytest.raises(OperationalError, match="lock timeout"):
                teardown_flush()
            cursor.execute("RESET lock_timeout")
        writer.commit()

    teardown_flush()

    assert tables_with_rows() == REFERENCE_TABLES


def test_a_prepared_state_is_built_once_and_replaces_all_other_rows() -> None:
    built: list[Plant] = []

    def build() -> Plant:
        store_workspace_rows()
        built.append(Plant.objects.select_related("region__tenant").get())
        return built[-1]

    first = prepared("probe", build)
    stored = stored_rows()
    Plant.objects.update(name="Changed by a test")
    teardown_flush()
    store_workspace_rows()

    second = prepared("probe", build)

    assert len(built) == 1
    assert stored_rows() == stored
    assert second.region.tenant == first.region.tenant
    assert Plant.objects.get().name == second.name == first.name


def test_new_rows_follow_a_prepared_state_after_a_test_restarted_the_sequences() -> None:
    def build() -> int:
        return Tenant.objects.create(name="Prepared").pk

    stored = prepared("probe of identifiers", build)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT setval(pg_get_serial_sequence(%s, 'id'), 1, false)", [Tenant._meta.db_table]
        )

    assert prepared("probe of identifiers", build) == stored
    assert Tenant.objects.create(name="New").pk == stored + 1


def test_the_tests_reach_the_database_server_at_its_own_address() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT host(inet_server_addr())")
        (address,) = cursor.fetchone()
    assert address in (None, connection.settings_dict["HOST"], "127.0.0.1", "::1")


def test_a_shared_database_is_built_once_and_dropped_with_the_run(tmp_path: Path) -> None:
    name = f"{connection.settings_dict['NAME']}_shared"
    built: list[str] = []

    def build() -> str:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        built.append(name)
        return name

    try:
        assert [shared_database(tmp_path, "probe", build) for _ in range(2)] == [name, name]
        assert built == [name]
        left_open = psycopg.connect(**connection.get_connection_params() | {"dbname": name})
    finally:
        drop_shared_databases(tmp_path)
    left_open.close()

    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [name])
        assert cursor.fetchone() is None


def _create_empty_database(name: str) -> str:
    with server_session() as session:
        session.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return name


def _prefixed_databases(prefix: str) -> set[str]:
    with server_session() as session:
        rows = session.execute(
            "SELECT datname FROM pg_database WHERE starts_with(datname, %s)", [prefix]
        ).fetchall()
    return {str(name) for (name,) in rows}


def test_a_cached_migrated_template_is_published_atomically_leased_and_pruned_safely() -> None:
    owner = f"tpl_{os.getpid()}_prune"
    prefix = template_database_prefix(owner)
    stale_idle = f"{prefix}0000000000000001"
    stale_busy = f"{prefix}0000000000000002"
    orphan_staging = f"{prefix}0000000000000003_s_99999_abcdef"
    active_staging = f"{prefix}0000000000000004_s_99998_123456"
    foreign_backup = f"{prefix}manual_backup"
    copy_name = f"{prefix}copy_{os.getpid()}"
    built: list[str] = []

    def record_build(staging: str) -> str:
        built.append(staging)
        return _create_empty_database(staging)

    busy_connection: psycopg.Connection | None = None
    try:
        for db_name in (stale_idle, stale_busy, orphan_staging, active_staging, foreign_backup):
            _create_empty_database(db_name)
        busy_connection = psycopg.connect(
            **connection.get_connection_params() | {"dbname": stale_busy}
        )
        with server_session() as active_builder_session:
            active_builder_session.execute(
                "SELECT pg_advisory_lock(%s, %s)", staging_lock_key(active_staging)
            )
            try:
                # 1. Cache miss publishes atomically, prunes idle managed & unlocked staging DBs,
                #    and preserves busy DBs, active locked staging DBs, and non-matching backups.
                with acquire_cached_migrated_database(
                    own_name=owner, max_cached=1, build=record_build
                ) as lease:
                    first = lease.name
                    assert len(built) == 1
                    assert _prefixed_databases(prefix) == {
                        first,
                        stale_busy,
                        active_staging,
                        foreign_backup,
                    }
                    # A concurrent pruner for another key must skip our leased template.
                    with server_session() as pruner:
                        shared_databases._prune_old_templates(
                            pruner, prefix, f"{prefix}{'f' * 16}", max_cached=0
                        )
                    assert first in _prefixed_databases(prefix)
                    # Copying from the template succeeds while the shared lease is held.
                    with server_session() as copier:
                        copier.execute(
                            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                                sql.Identifier(copy_name), sql.Identifier(first)
                            )
                        )
                    drop_database(copy_name)
            finally:
                active_builder_session.execute(
                    "SELECT pg_advisory_unlock(%s, %s)", staging_lock_key(active_staging)
                )

        # 2. Cache hit reuses the template and cleans up newly unlocked orphan staging DBs.
        with acquire_cached_migrated_database(
            own_name=owner, max_cached=1, build=record_build
        ) as hit_lease:
            assert hit_lease.name == first
            assert len(built) == 1
            assert active_staging not in _prefixed_databases(prefix)

        # 3. Delayed worker pinning reuses the valid template and rebuilds if it was pruned.
        with pin_cached_migrated_database(first, own_name=owner, max_cached=1, build=record_build):
            assert len(built) == 1
        drop_database(first)
        with pin_cached_migrated_database(
            first, own_name=owner, max_cached=1, build=record_build
        ) as recovered:
            assert recovered.name == first
            assert len(built) == 2

        # 4. A failed build drops its staging database and never publishes the final name.
        drop_database(first)

        def fail_mid_build(staging: str) -> str:
            _create_empty_database(staging)
            raise RuntimeError("broken migration")

        with pytest.raises(RuntimeError, match="broken migration"):
            acquire_cached_migrated_database(own_name=owner, max_cached=1, build=fail_mid_build)
        assert _prefixed_databases(prefix) == {stale_busy, foreign_backup}
    finally:
        if busy_connection is not None:
            busy_connection.close()
        drop_database(copy_name)
        for leftover in _prefixed_databases(prefix):
            drop_database(leftover)


def test_cached_migrated_template_serializes_concurrent_builders_and_waits_for_readers() -> None:
    owner = f"tpl_{os.getpid()}_conc"
    prefix = template_database_prefix(owner)
    built: list[str] = []
    build_lock = threading.Lock()
    start_barrier = threading.Barrier(2)

    def counted_build(staging: str) -> str:
        with build_lock:
            built.append(staging)
        return _create_empty_database(staging)

    results: list[str] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            start_barrier.wait(timeout=10)
            with acquire_cached_migrated_database(
                own_name=owner, max_cached=2, build=counted_build
            ) as lease:
                results.append(lease.name)
        except BaseException as exc:
            errors.append(exc)

    try:
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive()
        assert errors == []
        assert len(results) == 2
        assert results[0] == results[1]
        assert len(built) == 1

        # rebuild=True must wait until an active reader releases its shared lease.
        rebuild_started = threading.Event()
        rebuild_finished = threading.Event()

        def rebuilder() -> None:
            try:
                rebuild_started.set()
                with acquire_cached_migrated_database(
                    own_name=owner, rebuild=True, max_cached=2, build=counted_build
                ):
                    rebuild_finished.set()
            except BaseException as exc:
                errors.append(exc)

        with pin_cached_migrated_database(
            results[0], own_name=owner, max_cached=2, build=counted_build
        ):
            thread = threading.Thread(target=rebuilder)
            thread.start()
            assert rebuild_started.wait(timeout=5)
            assert not rebuild_finished.wait(timeout=0.3)
        assert rebuild_finished.wait(timeout=15)
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert errors == []
        assert len(built) == 2
    finally:
        for leftover in _prefixed_databases(prefix):
            drop_database(leftover)


def test_cached_migrated_template_retries_once_on_schema_drift_and_fails_if_still_changing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = f"tpl_{os.getpid()}_drift"
    prefix = template_database_prefix(owner)
    keys = iter(["1" * 64, "1" * 64, "2" * 64, "2" * 64, "2" * 64])
    monkeypatch.setattr(shared_databases, "_current_key", lambda *_args: next(keys))
    built: list[str] = []

    def record_build(staging: str) -> str:
        built.append(staging)
        return _create_empty_database(staging)

    try:
        # First build sees drift from key 1 -> key 2 before publish; drops staging and retries once.
        with acquire_cached_migrated_database(
            own_name=owner, max_cached=2, build=record_build
        ) as lease:
            assert lease.name == f"{prefix}{'2' * 16}"
            assert len(built) == 2
            assert _prefixed_databases(prefix) == {lease.name}

        # Repeated drift on both attempts fails loudly without publishing or leaving staging behind.
        drop_database(f"{prefix}{'2' * 16}")
        drifting = iter(["3" * 64, "3" * 64, "4" * 64, "4" * 64, "5" * 64])
        monkeypatch.setattr(shared_databases, "_current_key", lambda *_args: next(drifting))
        with pytest.raises(RuntimeError, match="Schema inputs changed repeatedly"):
            acquire_cached_migrated_database(own_name=owner, max_cached=2, build=record_build)
        assert _prefixed_databases(prefix) == set()
    finally:
        for leftover in _prefixed_databases(prefix):
            drop_database(leftover)
