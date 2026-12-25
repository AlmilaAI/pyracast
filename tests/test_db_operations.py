import re
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import cache
from threading import Event
from typing import Any

import pytest
from django.conf import LazySettings
from django.db import connection, connections, models, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ModelState, ProjectState
from django.db.migrations.writer import MigrationWriter
from django.db.models.functions import Lower
from psycopg import sql

from pyracast.db import RenameInPlace, RenameModelWithGeneratedNames

pytestmark = pytest.mark.django_db(transaction=True)

NAMING = (
    ("accounts", "0005_schema_naming_convention"),
    ("change_requests", "0004_schema_naming_convention"),
    ("connections", "0004_schema_naming_convention"),
    ("forecasts", "0004_schema_naming_convention"),
    ("incidents", "0003_schema_naming_convention"),
    ("metering", "0004_schema_naming_convention"),
    ("notifications", "0005_schema_naming_convention"),
    ("plants", "0004_schema_naming_convention"),
    ("regions", "0003_schema_naming_convention"),
)
NAME = r'"?\w+"?'
RENAME = re.compile(
    rf"ALTER TABLE {NAME} RENAME (?:COLUMN|CONSTRAINT) {NAME} TO {NAME}"
    rf"|ALTER INDEX {NAME} RENAME TO {NAME}"
)
QUOTED = r'"\w+"'
RENAME_IN_PLACE = re.compile(
    rf"ALTER TABLE {QUOTED} RENAME CONSTRAINT ({QUOTED}) TO ({QUOTED})"
    rf"|ALTER INDEX ({QUOTED}) RENAME TO ({QUOTED})"
)
LOCK = re.compile(rf"LOCK TABLE {QUOTED} IN ACCESS EXCLUSIVE MODE")


def _scalar(query: str, *params: int | str) -> Any:
    with connection.cursor() as cursor:
        cursor.execute(query, params)
        row = cursor.fetchone()
    assert row is not None
    return row[0]


def _lock_requests(pid: int, *relations: int) -> set[tuple[str, str, bool]]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relation::regclass::text, mode, granted FROM pg_locks "
            "WHERE pid = %s AND relation = ANY(%s)",
            [pid, list(relations)],
        )
        return set(cursor.fetchall())


def _constraint_and_index_names(table: str) -> tuple[set[str], set[str]]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass",
            [table],
        )
        constraints = {name for (name,) in cursor.fetchall()}
        cursor.execute(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = current_schema() AND tablename = %s",
            [table],
        )
        indexes = {name for (name,) in cursor.fetchall()}
    return constraints, indexes


def _generated_names(table: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass "
            "UNION ALL SELECT relname FROM pg_class "
            "WHERE oid = pg_get_serial_sequence(%s, 'id')::regclass",
            [table, table],
        )
        return {name for (name,) in cursor.fetchall()}


def _project_state(
    model_name: str,
    table: str,
    *,
    indexes: list[models.Index] | None = None,
    constraints: list[models.BaseConstraint] | None = None,
) -> ProjectState:
    state = ProjectState()
    state.add_model(
        ModelState(
            app_label="accounts",
            name=model_name,
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("code", models.CharField(max_length=32)),
                ("score", models.IntegerField()),
                ("active", models.BooleanField(default=True)),
            ],
            options={
                "db_table": table,
                "indexes": list(indexes or []),
                "constraints": list(constraints or []),
            },
        )
    )
    return state


@contextmanager
def _isolated_table(*names: str) -> Iterator[None]:
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            for name in names:
                cursor.execute(
                    sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(sql.Identifier(name))
                )


def _normalize_sql(statements: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in statements:
        lines = [line for line in raw.splitlines() if not line.strip().startswith("--")]
        for part in " ".join(lines).split(";"):
            statement = " ".join(part.split())
            if statement and statement not in {"BEGIN", "COMMIT"}:
                cleaned.append(statement)
    return cleaned


@cache
def _owning_tables(app: str, name: str) -> dict[tuple[str, str], str]:
    loader = MigrationLoader(None)
    before = loader.project_state((app, name), at_end=False).apps
    owners: dict[tuple[str, str], str] = {}
    for operation in loader.get_migration(app, name).operations:
        if isinstance(operation, RenameInPlace):
            table = f'"{before.get_model(app, operation.model_name)._meta.db_table}"'
            old, new = f'"{operation.old_name}"', f'"{operation.item.name}"'
            owners[old, new] = owners[new, old] = table
    return owners


@pytest.mark.parametrize(("app", "name"), NAMING)
@pytest.mark.parametrize("backwards", [False, True])
def test_naming_migrations_lock_each_table_before_they_rename_in_it(
    app: str, name: str, backwards: bool
) -> None:
    loader = MigrationLoader(None)
    migration = loader.get_migration(app, name)
    state = loader.project_state((app, name), at_end=False)
    with connection.schema_editor(collect_sql=True, atomic=False) as editor:
        if backwards:
            migration.unapply(state.clone(), editor, collect_sql=True)
        else:
            migration.apply(state.clone(), editor, collect_sql=True)
    issued = _normalize_sql(editor.collected_sql)
    locks = [index for index, statement in enumerate(issued) if LOCK.fullmatch(statement)]
    in_place = [
        index for index, statement in enumerate(issued) if RENAME_IN_PLACE.fullmatch(statement)
    ]
    assert in_place
    assert [index + 1 for index in locks] == in_place
    assert [
        statement
        for index, statement in enumerate(issued)
        if index not in locks and not RENAME.fullmatch(statement)
    ] == []
    owners = _owning_tables(app, name)
    for index in in_place:
        renamed = RENAME_IN_PLACE.fullmatch(issued[index])
        assert renamed
        source, target = (group for group in renamed.groups() if group)
        assert issued[index - 1] == f"LOCK TABLE {owners[source, target]} IN ACCESS EXCLUSIVE MODE"


def test_rename_in_place_renames_indexes_and_constraints_with_lock_order_forward_and_back() -> None:
    suffix = uuid.uuid4().hex[:10]
    table = f"dbop_probe_{suffix}"
    old_idx = f"old_idx_{suffix}"
    new_idx = f"new_idx_{suffix}"
    old_partial = f"old_part_{suffix}"
    new_partial = f"new_part_{suffix}"
    old_expr = f"old_expr_{suffix}"
    new_expr = f"new_expr_{suffix}"
    old_uniq = f"old_uniq_{suffix}"
    new_uniq = f"new_uniq_{suffix}"
    old_chk = f"old_chk_{suffix}"
    new_chk = f"new_chk_{suffix}"

    old_indexes = [models.Index(fields=["code"], name=old_idx)]
    old_constraints: list[models.BaseConstraint] = [
        models.UniqueConstraint(fields=["code"], condition=models.Q(active=True), name=old_partial),
        models.UniqueConstraint(Lower("code"), name=old_expr),
        models.UniqueConstraint(fields=["code", "score"], name=old_uniq),
        models.CheckConstraint(condition=models.Q(score__gte=0), name=old_chk),
    ]
    operations: list[tuple[RenameInPlace, str, str, str]] = [
        (
            RenameInPlace("Probe", old_idx, models.Index(fields=["code"], name=new_idx)),
            "index",
            old_idx,
            new_idx,
        ),
        (
            RenameInPlace(
                "Probe",
                old_partial,
                models.UniqueConstraint(
                    fields=["code"], condition=models.Q(active=True), name=new_partial
                ),
            ),
            "index",
            old_partial,
            new_partial,
        ),
        (
            RenameInPlace(
                "Probe",
                old_expr,
                models.UniqueConstraint(Lower("code"), name=new_expr),
            ),
            "index",
            old_expr,
            new_expr,
        ),
        (
            RenameInPlace(
                "Probe",
                old_uniq,
                models.UniqueConstraint(fields=["code", "score"], name=new_uniq),
            ),
            "constraint",
            old_uniq,
            new_uniq,
        ),
        (
            RenameInPlace(
                "Probe",
                old_chk,
                models.CheckConstraint(condition=models.Q(score__gte=0), name=new_chk),
            ),
            "constraint",
            old_chk,
            new_chk,
        ),
    ]

    before = _project_state("Probe", table, indexes=old_indexes, constraints=old_constraints)
    after = before.clone()
    for op, _, old_name, new_name in operations:
        assert op.describe() == f"Rename {old_name} on Probe to {new_name}"
        op.state_forwards("accounts", after)

    after_model = after.models["accounts", "probe"]
    assert [idx.name for idx in after_model.options["indexes"]] == [new_idx]
    assert [con.name for con in after_model.options["constraints"]] == [
        new_partial,
        new_expr,
        new_uniq,
        new_chk,
    ]

    for op, kind, old_name, new_name in operations:
        expected_lock = f'LOCK TABLE "{table}" IN ACCESS EXCLUSIVE MODE'
        expected_fwd = (
            f'ALTER INDEX "{old_name}" RENAME TO "{new_name}"'
            if kind == "index"
            else f'ALTER TABLE "{table}" RENAME CONSTRAINT "{old_name}" TO "{new_name}"'
        )
        expected_bwd = (
            f'ALTER INDEX "{new_name}" RENAME TO "{old_name}"'
            if kind == "index"
            else f'ALTER TABLE "{table}" RENAME CONSTRAINT "{new_name}" TO "{old_name}"'
        )
        with connection.schema_editor(collect_sql=True, atomic=False) as editor:
            op.database_forwards("accounts", editor, before, after)
        assert _normalize_sql(editor.collected_sql) == [expected_lock, expected_fwd]
        with connection.schema_editor(collect_sql=True, atomic=False) as editor:
            op.database_backwards("accounts", editor, after, before)
        assert _normalize_sql(editor.collected_sql) == [expected_lock, expected_bwd]

    with _isolated_table(table):
        with connection.schema_editor() as editor:
            editor.create_model(before.apps.get_model("accounts", "Probe"))

        constraints_before, indexes_before = _constraint_and_index_names(table)
        assert {old_idx, old_partial, old_expr} <= indexes_before
        assert {old_uniq, old_chk} <= constraints_before

        with connection.schema_editor() as editor:
            for op, _, _, _ in operations:
                op.database_forwards("accounts", editor, before, after)

        constraints_after, indexes_after = _constraint_and_index_names(table)
        assert {new_idx, new_partial, new_expr} <= indexes_after
        assert {old_idx, old_partial, old_expr}.isdisjoint(indexes_after)
        assert {new_uniq, new_chk} <= constraints_after
        assert {old_uniq, old_chk}.isdisjoint(constraints_after)

        with connection.schema_editor() as editor:
            for op, _, _, _ in reversed(operations):
                op.database_backwards("accounts", editor, after, before)

        constraints_reverted, indexes_reverted = _constraint_and_index_names(table)
        assert constraints_reverted == constraints_before
        assert indexes_reverted == indexes_before


def test_rename_in_place_waits_for_its_table_before_locking_the_index() -> None:
    suffix = uuid.uuid4().hex[:10]
    table = f"dbop_lock_{suffix}"
    old_name = f"old_lock_idx_{suffix}"
    new_name = f"new_lock_idx_{suffix}"
    old_constraint = models.UniqueConstraint(
        fields=["code"], condition=models.Q(active=True), name=old_name
    )
    new_constraint = models.UniqueConstraint(
        fields=["code"], condition=models.Q(active=True), name=new_name
    )
    before = _project_state("LockProbe", table, constraints=[old_constraint])
    after = before.clone()
    op = RenameInPlace("LockProbe", old_name, new_constraint)
    op.state_forwards("accounts", after)

    with _isolated_table(table):
        with connection.schema_editor() as editor:
            editor.create_model(before.apps.get_model("accounts", "LockProbe"))

        table_oid = _scalar("SELECT %s::regclass::oid", table)
        index_oid = _scalar("SELECT %s::regclass::oid", old_name)
        started, worker_pid = Event(), []

        def rename() -> None:
            try:
                worker_pid.append(_scalar("SELECT pg_backend_pid()"))
                started.set()
                with connection.schema_editor() as editor:
                    op.database_forwards("accounts", editor, before, after)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        sql.SQL("LOCK TABLE {} IN SHARE UPDATE EXCLUSIVE MODE").format(
                            sql.Identifier(table)
                        )
                    )
                holder = _scalar("SELECT pg_backend_pid()")
                running = pool.submit(rename)
                assert started.wait(timeout=10)
                waiter = worker_pid[0]
                deadline = time.monotonic() + 10
                while not running.done() and not _scalar(
                    "SELECT %s = ANY(pg_blocking_pids(%s))", holder, waiter
                ):
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
                assert _lock_requests(waiter, table_oid, index_oid) == {
                    (table, "AccessExclusiveLock", False)
                }
            running.result(timeout=20)

        _, indexes = _constraint_and_index_names(table)
        assert new_name in indexes
        assert old_name not in indexes


def test_rename_model_with_generated_names_renames_table_constraints_and_sequence_both_ways() -> (
    None
):
    suffix = uuid.uuid4().hex[:10]
    old_model = f"OldProbe{suffix}"
    new_model = f"NewProbe{suffix}"
    old_table = f"accounts_{old_model.lower()}"
    new_table = f"accounts_{new_model.lower()}"
    generated = ("pkey", "id_not_null", "code_not_null", "score_not_null", "active_not_null")

    before = ProjectState()
    before.add_model(
        ModelState(
            app_label="accounts",
            name=old_model,
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("code", models.CharField(max_length=32)),
                ("score", models.IntegerField()),
                ("active", models.BooleanField(default=True)),
            ],
        )
    )
    rename = RenameModelWithGeneratedNames(old_model, new_model, generated)
    after = before.clone()
    rename.state_forwards("accounts", after)

    expected_old = {f"{old_table}_{name}" for name in (*generated, "id_seq")}
    expected_new = {f"{new_table}_{name}" for name in (*generated, "id_seq")}

    with _isolated_table(old_table, new_table):
        with connection.schema_editor() as editor:
            editor.create_model(before.apps.get_model("accounts", old_model))
        assert _generated_names(old_table) == expected_old

        with connection.schema_editor() as editor:
            rename.database_forwards("accounts", editor, before, after)
        assert _generated_names(new_table) == expected_new
        assert _scalar("SELECT to_regclass(%s)", old_table) is None

        with connection.schema_editor() as editor:
            rename.database_backwards("accounts", editor, after, before)
        assert _generated_names(old_table) == expected_old
        assert _scalar("SELECT to_regclass(%s)", new_table) is None


def test_rename_model_with_generated_names_round_trips_through_migration_writer() -> None:
    rename = next(
        operation
        for operation in MigrationLoader(None)
        .get_migration("hosted_weather", "0004_weather_history_rechecks")
        .operations
        if isinstance(operation, RenameModelWithGeneratedNames)
    )
    name, args, kwargs = rename.deconstruct()
    rebuilt = RenameModelWithGeneratedNames(*args, **kwargs)

    source, imports = MigrationWriter.serialize(rename)
    namespace: dict[str, Any] = {}
    exec("\n".join(sorted(imports)), namespace)  # noqa: S102
    written = eval(source, namespace)  # noqa: S307

    assert name == "RenameModelWithGeneratedNames"
    for operation in (rebuilt, written):
        assert type(operation) is RenameModelWithGeneratedNames
        assert (operation.old_name, operation.new_name) == ("HostedRunAbsence", "HostedRunRecheck")
        assert operation.generated == rename.generated
        assert operation.deconstruct() == (name, args, kwargs)
    assert "pkey" in rename.generated


def test_rename_model_with_generated_names_emits_no_sql_when_routing_denies_it(
    settings: LazySettings,
) -> None:
    class ReadOnlyRouter:
        def allow_migrate(self, _db: str, _app_label: str, **_hints: object) -> bool:
            return False

    settings.DATABASE_ROUTERS = [ReadOnlyRouter()]
    loader = MigrationLoader(None)
    rename = next(
        operation
        for operation in loader.get_migration(
            "hosted_weather", "0004_weather_history_rechecks"
        ).operations
        if isinstance(operation, RenameModelWithGeneratedNames)
    )
    before = loader.project_state([("hosted_weather", "0003_weather_history")])
    after = before.clone()
    rename.state_forwards("hosted_weather", after)

    with connection.schema_editor(collect_sql=True, atomic=False) as editor:
        rename.database_forwards("hosted_weather", editor, before, after)
    assert editor.collected_sql == []
# Run once beside this change.
