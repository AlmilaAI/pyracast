import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import pytest
from django.apps import apps
from django.db import connection, models

from pyracast.retention import TABLE_RETENTION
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


_INDEX_HEADER = re.compile(r"^CREATE (?:UNIQUE )?INDEX \S+ ON \S+ (USING .+)$", re.S)
_PLACEHOLDER_RETENTION = re.compile(r"\b(?:unknown|tbd|todo|n/a|none)\b", re.IGNORECASE)
# Pre-existing FK indexes repeated by a unique index; drop each when its table next migrates.
KNOWN_DUPLICATE_INDEXES: frozenset[tuple[str, tuple[str, ...]]] = frozenset(
    {
        (
            "notifications_reminderschedule",
            ("notifications_reminderschedule_region_id_42f96b0f", "reminderschedule_region_uniq"),
        ),
        (
            "plants_plant",
            ("plant_region_uniq", "plants_plant_region_id_d02a3966"),
        ),
    }
)


def duplicate_indexes(rows: Iterable[Sequence[str]]) -> frozenset[tuple[str, tuple[str, ...]]]:
    groups: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
    for row in rows:
        table, name, definition = row[0], row[1], row[2]
        options, tablespace = row[11], row[12]
        match = _INDEX_HEADER.fullmatch(definition)
        assert match is not None, definition
        groups[(table, match.group(1), options, tablespace)].append(name)
    return frozenset(
        (table, tuple(sorted(names)))
        for (table, _, _, _), names in groups.items()
        if len(names) > 1
    )


def retention_registry_problems(tables: Iterable[str], registry: Mapping[str, str]) -> list[str]:
    schema_tables = set(tables)
    problems = [
        f"{table}: missing retention entry" for table in sorted(schema_tables - registry.keys())
    ]
    problems += [
        f"{table}: retention entry for absent table"
        for table in sorted(registry.keys() - schema_tables)
    ]
    for table in sorted(schema_tables & registry.keys()):
        reason = registry[table].strip()
        if not reason or _PLACEHOLDER_RETENTION.search(reason):
            problems.append(f"{table}: invalid retention reason {registry[table]!r}")
    return problems


def test_no_table_adds_an_index_with_an_identical_definition() -> None:
    assert duplicate_indexes(read_catalog(connection)["indexes"]) == KNOWN_DUPLICATE_INDEXES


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
        {("t", ("idx_a", "idx_b")), ("t", ("idx_p", "idx_u"))}
    )


def test_every_table_in_the_schema_names_its_retention_or_why_it_stays() -> None:
    tables = [row[0] for row in read_catalog(connection)["tables"]]

    assert retention_registry_problems(tables, TABLE_RETENTION) == []


def test_retention_registry_guard_catches_missing_extra_and_placeholder_entries() -> None:
    problems = retention_registry_problems(
        ["a", "b", "c", "d"],
        {"a": "Kept permanently.", "b": "unknown", "c": "  ", "e": "Removed table."},
    )

    assert problems == [
        "d: missing retention entry",
        "e: retention entry for absent table",
        "b: invalid retention reason 'unknown'",
        "c: invalid retention reason '  '",
    ]
