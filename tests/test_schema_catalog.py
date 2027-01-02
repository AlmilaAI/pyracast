import ast
import importlib
import inspect
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from typing import Any, cast

import pytest
from django.apps import apps
from django.db import connection, models

from pyracast.outreach.queue import forget_notes_of_deleted_workspaces
from pyracast.retention import RETENTION, TABLE_RETENTION, PolicyGroup, SweepTarget, Swept
from pyracast.schema_catalog import read_catalog
from pyracast.schema_objects import (
    SCHEMA_OBJECTS,
    CompositeForeignKey,
    ConstraintTrigger,
    Extension,
    RowTrigger,
)

pytestmark = pytest.mark.django_db(transaction=True)


def project_tables() -> list[str]:
    return sorted(
        {
            model._meta.db_table
            for model in apps.get_models(include_auto_created=True)
            if model.__module__.startswith("pyracast.")
        }
    )


def foreign_keys() -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.conname, child.relname,
                ARRAY(
                    SELECT a.attname::text
                    FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, position)
                    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
                    ORDER BY k.position
                ), parent.relname,
                ARRAY(
                    SELECT a.attname::text
                    FROM unnest(c.confkey) WITH ORDINALITY AS k(attnum, position)
                    JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.attnum
                    ORDER BY k.position
                ), c.convalidated, c.condeferrable, c.condeferred
            FROM pg_constraint c
            JOIN pg_class child ON child.oid = c.conrelid
            JOIN pg_namespace ns ON ns.oid = child.relnamespace
            JOIN pg_class parent ON parent.oid = c.confrelid
            WHERE c.contype = 'f' AND ns.nspname = current_schema()
                AND child.relname::text = ANY(%s)
            """,
            (project_tables(),),
        )
        return list(cursor.fetchall())


def test_composite_foreign_keys_equal_the_declared_schema_objects() -> None:
    declared = {
        item.name: (item.table, item.columns, item.target, item.target_columns)
        for item in SCHEMA_OBJECTS
        if isinstance(item, CompositeForeignKey)
    }
    actual = {
        name: (child, tuple(columns), parent, tuple(targets))
        for name, child, columns, parent, targets, *_ in foreign_keys()
        if len(columns) > 1
    }
    assert actual == declared


def test_every_foreign_key_is_validated_and_initially_deferred() -> None:
    rows = foreign_keys()
    model_foreign_keys = {
        (
            model._meta.db_table,
            (field.column,),
            field.target_field.model._meta.db_table,
            (field.target_field.column,),
        )
        for model in apps.get_models(include_auto_created=True)
        if model.__module__.startswith("pyracast.")
        for field in model._meta.local_fields
        if isinstance(field, models.ForeignKey)
        and field.deconstruct()[3].get("db_constraint", True)
    }
    actual = {
        (child, tuple(columns), parent, tuple(targets))
        for _, child, columns, parent, targets, *_ in rows
    }
    assert model_foreign_keys <= actual
    assert all(
        validated and deferred and initially_deferred
        for *_, validated, deferred, initially_deferred in rows
    )


def test_triggers_and_their_functions_equal_the_declared_schema_objects() -> None:
    declared = {
        (
            item.table,
            item.name,
            (
                f"CREATE CONSTRAINT TRIGGER {item.name} {item.timing} ON public.{item.table} "
                f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {item.function}()"
                if isinstance(item, ConstraintTrigger)
                else f"CREATE TRIGGER {item.name} {item.timing} ON public.{item.table} "
                f"FOR EACH ROW EXECUTE FUNCTION {item.function}()"
            ),
            item.function,
            item.body,
        )
        for item in SCHEMA_OBJECTS
        if isinstance(item, (RowTrigger, ConstraintTrigger))
    }
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), p.proname, p.prosrc
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace ns ON ns.oid = c.relnamespace
            JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE ns.nspname = current_schema() AND NOT t.tgisinternal
            """
        )
        triggers = set(cursor.fetchall())
        cursor.execute(
            """
            SELECT p.proname
            FROM pg_proc p
            JOIN pg_namespace ns ON ns.oid = p.pronamespace
            WHERE ns.nspname = current_schema() AND NOT EXISTS (
                SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e'
            )
            """
        )
        functions = {name for (name,) in cursor.fetchall()}
    assert triggers == declared
    assert functions == {item[3] for item in declared}


def table_columns(table: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = %s
            """,
            (table,),
        )
        return {name for (name,) in cursor.fetchall()}


def test_plants_and_reminders_are_stored_in_their_one_current_shape() -> None:
    assert "deleted_at" not in table_columns("plants_plant")
    assert "retired_at" not in table_columns("notifications_reminderschedule")
    assert "grouped" not in table_columns("notifications_notificationdelivery")


def test_extensions_equal_the_declared_schema_objects() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT extname FROM pg_extension WHERE extname <> 'plpgsql'")
        installed = {name for (name,) in cursor.fetchall()}
    assert installed == {item.name for item in SCHEMA_OBJECTS if isinstance(item, Extension)}


def test_forecasts_reference_facts_capacity_and_configuration_of_the_same_plant() -> None:
    keys = {
        (tuple(columns), parent, tuple(targets))
        for _, child, columns, parent, targets, *_ in foreign_keys()
        if child == "plants_methodissue" and len(columns) > 1
    }
    assert keys == {
        (("configuration_id", "plant_id"), "plants_plantconfiguration", ("id", "plant_id")),
        (("facts_id", "plant_id"), "plants_plantmethodfacts", ("id", "plant_id")),
        (("capacity_id", "plant_id"), "plants_plantcapacity", ("id", "plant_id")),
    }


_INDEX_HEADER = re.compile(r"^CREATE (UNIQUE )?INDEX \S+ ON \S+ (USING .+)$", re.S)


def duplicate_indexes(rows: Iterable[Sequence[str]]) -> frozenset[tuple[str, tuple[str, ...]]]:
    groups: dict[tuple[str, bool, str, str, str], list[str]] = defaultdict(list)
    for row in rows:
        table, name, definition = row[0], row[1], row[2]
        options, tablespace = row[11], row[12]
        match = _INDEX_HEADER.fullmatch(definition)
        assert match is not None, definition
        groups[(table, bool(match.group(1)), match.group(2), options, tablespace)].append(name)
    return frozenset(
        (table, tuple(sorted(names)))
        for (table, _, _, _, _), names in groups.items()
        if len(names) > 1
    )


def _resolve_sweep(target: SweepTarget) -> Callable[..., Any]:
    if isinstance(target, str):
        module_name, attr = target.rsplit(".", 1)
        resolved = getattr(importlib.import_module(module_name), attr)
        assert callable(resolved), target
        return cast(Callable[..., Any], resolved)
    return target


def _module_symbols(
    module: Any,
) -> tuple[str, dict[str, ast.AST], dict[str, str]]:
    module_source = inspect.getsource(module)
    tree = ast.parse(module_source)
    definitions: dict[str, ast.AST] = {}
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            definitions[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    definitions[f"{node.name}.{item.name}"] = item
        elif (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value.value
    return module_source, definitions, constants


def _reachable_source(function: Callable[..., Any]) -> str:
    """Source text of `function` plus project helpers and string constants it references."""
    chunks: list[str] = []
    seen: set[tuple[str, str]] = set()
    pending: list[Callable[..., Any]] = [function]
    while pending:
        current_fn = pending.pop()
        module = inspect.getmodule(current_fn)
        assert module is not None, current_fn
        key = (module.__name__, current_fn.__qualname__)
        if key in seen:
            continue
        seen.add(key)
        module_source, definitions, constants = _module_symbols(module)
        start = definitions.get(current_fn.__qualname__) or definitions.get(current_fn.__name__)
        assert start is not None, current_fn
        queue: list[ast.AST] = [start]
        seen_names: set[str] = set()
        while queue:
            current = queue.pop()
            chunks.append(ast.get_source_segment(module_source, current) or "")
            for child in ast.walk(current):
                if isinstance(child, ast.Name):
                    if child.id in definitions and child.id not in seen_names:
                        seen_names.add(child.id)
                        queue.append(definitions[child.id])
                    elif child.id in constants and child.id not in seen_names:
                        seen_names.add(child.id)
                        chunks.append(constants[child.id])
                    elif inspect.isfunction(
                        target := vars(module).get(child.id)
                    ) and target.__module__.startswith("pyracast."):
                        pending.append(target)
    return "\n".join(chunks)


def _sweep_names_table(sweep: SweepTarget, table: str, model_names: dict[str, str]) -> bool:
    source = _reachable_source(_resolve_sweep(sweep))
    tokens = {table}
    if model_name := model_names.get(table):
        tokens.add(model_name)
    return any(re.search(rf"\b{re.escape(token)}\b", source) for token in tokens)


def retention_registry_problems(
    tables: Iterable[str],
    policies: Sequence[Swept | PolicyGroup],
    *,
    scheduled: Sequence[Callable[..., Any]] = (),
    model_names: dict[str, str] | None = None,
) -> list[str]:
    schema_tables = set(tables)
    seen: set[str] = set()
    problems: list[str] = []
    linked_sweeps: set[Callable[..., Any]] = set()
    names = (
        model_names
        if model_names is not None
        else {
            model._meta.db_table: model.__name__
            for model in apps.get_models(include_auto_created=True)
        }
    )
    for entry in policies:
        for table in entry.tables:
            if table in seen:
                problems.append(f"{table}: listed in more than one policy")
            seen.add(table)
        if isinstance(entry, Swept):
            if not entry.sweeps:
                problems.append(f"{entry.tables}: swept policy names no function")
            for sweep in entry.sweeps:
                resolved = _resolve_sweep(sweep)
                linked_sweeps.add(resolved)
                for table in entry.tables:
                    if not _sweep_names_table(resolved, table, names):
                        problems.append(f"{table}: sweep {resolved.__name__} does not name it")
    for table in sorted(schema_tables - seen):
        problems.append(f"{table}: missing retention policy")
    for table in sorted(seen - schema_tables):
        problems.append(f"{table}: retention policy for absent table")
    for sweep in scheduled:
        if sweep not in linked_sweeps:
            problems.append(f"{sweep.__name__}: scheduled sweep is not linked to any table")
    return problems


def test_no_table_adds_an_index_with_an_identical_definition() -> None:
    assert duplicate_indexes(read_catalog(connection)["indexes"]) == frozenset()


def test_duplicate_index_guard_catches_exact_duplicates_and_allows_prefixes() -> None:
    def row(table: str, name: str, definition: str) -> list[str]:
        return [
            table,
            name,
            definition,
            "false",
            "false",
            "false",
            "true",
            "true",
            "false",
            "false",
            "false",
            "",
            "",
        ]

    sample = [
        row("t", "idx_a", "CREATE INDEX idx_a ON public.t USING btree (plant_id)"),
        row("t", "idx_b", "CREATE INDEX idx_b ON public.t USING btree (plant_id)"),
        row("t", "idx_u1", "CREATE UNIQUE INDEX idx_u1 ON public.t USING btree (slug)"),
        row("t", "idx_u2", "CREATE UNIQUE INDEX idx_u2 ON public.t USING btree (slug)"),
        # A plain index and a unique index on the same columns have distinct definitions.
        row("t", "idx_u", "CREATE UNIQUE INDEX idx_u ON public.t USING btree (code)"),
        row("t", "idx_p", "CREATE INDEX idx_p ON public.t USING btree (code)"),
        # Overlapping prefix, distinct opclass, sort order and partial predicate must pass.
        row("t", "idx_prefix", "CREATE INDEX idx_prefix ON public.t USING btree (plant_id, day)"),
        row(
            "t",
            "idx_like",
            "CREATE INDEX idx_like ON public.t USING btree (code varchar_pattern_ops)",
        ),
        row("t", "idx_desc", "CREATE INDEX idx_desc ON public.t USING btree (plant_id DESC)"),
        row("t", "idx_part", "CREATE INDEX idx_part ON public.t USING btree (code) WHERE (active)"),
    ]

    assert duplicate_indexes(sample) == frozenset(
        {("t", ("idx_a", "idx_b")), ("t", ("idx_u1", "idx_u2"))}
    )


def test_every_table_in_the_schema_names_its_retention_or_why_it_stays() -> None:
    tables = [row[0] for row in read_catalog(connection)["tables"]]

    assert (
        retention_registry_problems(
            tables, TABLE_RETENTION, scheduled=[entry.sweep for entry in RETENTION]
        )
        == []
    )
    by_table = {table: entry for entry in TABLE_RETENTION for table in entry.tables}
    mail_policy = by_table["notifications_outboundmail"]
    assert isinstance(mail_policy, Swept)
    assert "last_told" in mail_policy.note
    outreach_policy = by_table["outreach_outreachmail"]
    assert isinstance(outreach_policy, Swept)
    assert forget_notes_of_deleted_workspaces in outreach_policy.sweeps
    call_policy = by_table["outreach_workspacecallrecord"]
    assert isinstance(call_policy, PolicyGroup)
    assert call_policy.policy == "workspace"


def test_retention_registry_guard_catches_unlisted_duplicate_and_mismatched_sweeps() -> None:
    problems = retention_registry_problems(
        ["a", "outreach_workspacecallrecord", "d"],
        (
            PolicyGroup("evidence", ("a",)),
            PolicyGroup("reference", ("a", "e")),
            Swept(0, (forget_notes_of_deleted_workspaces,), ("outreach_workspacecallrecord",)),
        ),
        scheduled=[forget_notes_of_deleted_workspaces],
    )

    assert problems == [
        "a: listed in more than one policy",
        "outreach_workspacecallrecord: sweep forget_notes_of_deleted_workspaces does not name it",
        "d: missing retention policy",
        "e: retention policy for absent table",
    ]
