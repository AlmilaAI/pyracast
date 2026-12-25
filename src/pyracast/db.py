from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta
from time import monotonic
from typing import Any

from django.apps.registry import Apps
from django.db import (
    IntegrityError,
    OperationalError,
    connection,
    migrations,
    models,
    transaction,
)
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import ProjectState
from django.db.transaction import TransactionManagementError


def stored_rows(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor, model: str
) -> models.QuerySet[Any]:
    """The rows of the historical `model` ("app_label.ModelName"), read and written on the
    connection the migration runs on. A historical model has only its fields of that state,
    so the rows are not typed as the current model."""
    rows: models.QuerySet[Any] = apps.get_model(model)._default_manager.using(
        schema_editor.connection.alias
    )
    return rows


def forget_content_types(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor, dropped: models.Q
) -> None:
    """Deletes the content types of models a migration drops, with their permissions. The
    migration depends on the `admin` app, whose log entries then lose their type."""
    stored_rows(apps, schema_editor, "contenttypes.ContentType").filter(dropped).delete()


def check_deferred_constraints(schema_editor: BaseDatabaseSchemaEditor) -> None:
    """PostgreSQL refuses ALTER TABLE while a changed row still waits for a deferred check."""
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class Precondition(migrations.RunPython):
    """Raises when the stored rows forbid the migration it opens. `migrate --plan` asks it too, so
    a release is refused while the site still serves."""

    def __init__(self, check: Callable[[Any, BaseDatabaseSchemaEditor], None]) -> None:
        super().__init__(check, migrations.RunPython.noop)


class RenameInPlace(Operation):
    """Rename a model constraint or index with ALTER ... RENAME: nothing is dropped, rebuilt or
    validated again. `item` is the object as the model now declares it; it differs from the
    stored one only in its name and in columns an earlier RenameField renamed, which
    PostgreSQL follows by itself."""

    reduces_to_sql = True

    def __init__(
        self, model_name: str, old_name: str, item: models.Index | models.BaseConstraint
    ) -> None:
        self.model_name = model_name
        self.old_name = old_name
        self.item = item

    def state_forwards(self, app_label: str, state: ProjectState) -> None:
        model = state.models[app_label, self.model_name.lower()]
        option = "indexes" if isinstance(self.item, models.Index) else "constraints"
        items = list(model.options[option])
        position = next(index for index, item in enumerate(items) if item.name == self.old_name)
        items[position] = self.item
        model.options[option] = items
        state.reload_model(app_label, self.model_name.lower(), delay=True)

    def database_forwards(
        self,
        app_label: str,
        schema_editor: BaseDatabaseSchemaEditor,
        from_state: ProjectState,
        to_state: ProjectState,
    ) -> None:
        model = to_state.apps.get_model(app_label, self.model_name)
        self.rename(schema_editor, model, self.old_name, self.item.name)

    def database_backwards(
        self,
        app_label: str,
        schema_editor: BaseDatabaseSchemaEditor,
        from_state: ProjectState,
        to_state: ProjectState,
    ) -> None:
        model = to_state.apps.get_model(app_label, self.model_name)
        self.rename(schema_editor, model, self.item.name, self.old_name)

    def rename(
        self,
        schema_editor: BaseDatabaseSchemaEditor,
        model: type[models.Model],
        old: str,
        new: str,
    ) -> None:
        # Locked first, so autovacuum cannot hold the table while it waits for this transaction.
        schema_editor.execute(_lock_sql(schema_editor, model))
        schema_editor.execute(self.rename_sql(schema_editor, model, old, new))

    def rename_sql(
        self,
        schema_editor: BaseDatabaseSchemaEditor,
        model: type[models.Model],
        old: str,
        new: str,
    ) -> str:
        quote = schema_editor.quote_name
        item = self.item
        # Django builds these as indexes, which have no row in pg_constraint.
        if isinstance(item, models.Index) or (
            isinstance(item, models.UniqueConstraint)
            and (item.condition is not None or item.contains_expressions)
        ):
            return f"ALTER INDEX {quote(old)} RENAME TO {quote(new)}"
        table = quote(model._meta.db_table)
        return f"ALTER TABLE {table} RENAME CONSTRAINT {quote(old)} TO {quote(new)}"

    def describe(self) -> str:
        return f"Rename {self.old_name} on {self.model_name} to {self.item.name}"


class RenameModelWithGeneratedNames(migrations.RenameModel):
    """Rename a model's table together with the names PostgreSQL derived from the table name:
    the constraint `<table>_<suffix>` for each of `generated` and the sequence of the
    generated integer key. RenameModel reverses through database_forwards with the names
    swapped, so the reverse renames them back."""

    def __init__(self, old_name: str, new_name: str, generated: Sequence[str]) -> None:
        super().__init__(old_name, new_name)
        self.generated = tuple(generated)

    def deconstruct(self) -> tuple[str, Sequence[Any], dict[str, Any]]:
        name, args, kwargs = super().deconstruct()
        return name, args, {**kwargs, "generated": self.generated}

    def database_forwards(
        self,
        app_label: str,
        schema_editor: BaseDatabaseSchemaEditor,
        from_state: ProjectState,
        to_state: ProjectState,
    ) -> None:
        target = to_state.apps.get_model(app_label, self.new_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, target):
            return
        source = from_state.apps.get_model(app_label, self.old_name)
        super().database_forwards(app_label, schema_editor, from_state, to_state)

        old, new = source._meta.db_table, target._meta.db_table
        quote = schema_editor.quote_name
        for suffix in self.generated:
            schema_editor.execute(
                f"ALTER TABLE {quote(new)} RENAME CONSTRAINT {quote(f'{old}_{suffix}')} "
                f"TO {quote(f'{new}_{suffix}')}"
            )
        sequence = f"{target._meta.pk.column}_seq"
        schema_editor.execute(
            f"ALTER SEQUENCE {quote(f'{old}_{sequence}')} RENAME TO {quote(f'{new}_{sequence}')}"
        )


def _lock_sql(schema_editor: BaseDatabaseSchemaEditor, model: type[models.Model]) -> str:
    table = schema_editor.quote_name(model._meta.db_table)
    return f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"


def _lease_rule(leased: Collection[str], kept: Collection[str]) -> models.Q:
    held = models.Q(lease_token__isnull=False, lease_expires_at__isnull=False)
    free = models.Q(lease_token__isnull=True, lease_expires_at__isnull=True)
    leased, kept = [str(status) for status in leased], [str(status) for status in kept]
    return (held & models.Q(status__in=[*leased, *kept])) | (free & ~models.Q(status__in=leased))


def lease_check(leased: Collection[str], *, kept: Collection[str] = ()) -> models.CheckConstraint:
    """A lease is held, with both columns, by every row in a leased status; a kept status may
    still hold the lease of its last owner; every other status holds none."""
    return models.CheckConstraint(condition=_lease_rule(leased, kept), name="%(class)s_lease_chk")


def choices_check(
    field: str, choices: type[models.TextChoices], *, name: str = "", blank: bool = False
) -> models.CheckConstraint:
    values = ["", *choices.values] if blank else choices.values
    return models.CheckConstraint(
        condition=models.Q(**{f"{field}__in": values}),
        name=name or f"%(class)s_{field}_chk",
    )


class JsonType(models.Func):
    function = "jsonb_typeof"
    output_field = models.TextField()


class JsonPathExists(models.Func):
    # Strict paths raise on a value of another structure; the trailing `true` turns that into
    # NULL, so the type test beside the path decides.
    template = "jsonb_path_exists(%(expressions)s::jsonpath, '{}', true)"
    output_field = models.BooleanField()


class JsonPathCount(models.Func):
    template = "jsonb_array_length(jsonb_path_query_array(%(expressions)s::jsonpath, '{}', true))"
    output_field = models.IntegerField()


TIME_ITEMS = (
    'strict $[*] ? (@.type() != "string" || !(@ like_regex "^([01][0-9]|2[0-3]):[0-5][0-9]$"))'
)


def json_shape(field: str, kind: str, breach: str = "") -> models.Q:
    """The JSON value has the type `kind` and nothing matches the strict jsonpath `breach`."""
    shape = models.Q(models.lookups.Exact(JsonType(field), kind))
    return shape & ~models.Q(JsonPathExists(field, models.Value(breach))) if breach else shape


def json_shape_check(field: str, kind: str, breach: str = "") -> models.CheckConstraint:
    return models.CheckConstraint(
        condition=json_shape(field, kind, breach), name=f"%(class)s_{field}_chk"
    )


def provenance_check(fields: tuple[str, ...]) -> models.CheckConstraint:
    if not fields:
        raise ValueError("provenance_check requires at least one allowed field name.")
    allowed = " || ".join(f'@.key == "{field}"' for field in fields)
    breach = (
        f"strict $.keyvalue() ? (!({allowed}) "
        '|| @.value.type() != "string" '
        '|| (@.value != "assumed" && @.value != "derived"))'
    )
    return json_shape_check("provenance", "object", breach)


def field_sources_check(fields: tuple[str, ...]) -> models.CheckConstraint:
    allowed = " || ".join(f'@.key == "{field}"' for field in fields)
    breach = (
        f"strict $.keyvalue() ? (!({allowed}) "
        '|| @.value.type() != "string" '
        '|| (@.value != "declared" && @.value != "derived" && @.value != "assumed"))'
    )
    return json_shape_check("field_sources", "object", breach)


def violated_constraint(error: IntegrityError) -> str | None:
    name = getattr(getattr(error.__cause__, "diag", None), "constraint_name", None)
    return name if isinstance(name, str) else None


@contextmanager
def read_snapshot() -> Iterator[None]:
    """Run the block in one REPEATABLE READ, READ ONLY transaction: every query sees the
    same committed state, takes no row lock and cannot write."""
    if connection.in_atomic_block:
        # PostgreSQL accepts the isolation level only as the transaction's first statement.
        raise TransactionManagementError("A read snapshot must open its own transaction.")
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield


def _limit_statements(limit: timedelta) -> None:
    with connection.cursor() as cursor:
        milliseconds = str(limit // timedelta(milliseconds=1))
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", [milliseconds])


@contextmanager
def limited_transaction(limit: timedelta) -> Iterator[None]:
    """Run the block in a transaction of its own in which no statement, its wait for a lock
    included, takes longer than `limit`."""
    with transaction.atomic(durable=True):
        _limit_statements(limit)
        yield


@contextmanager
def limited_savepoint(limit: timedelta) -> Iterator[None]:
    """The same limit for a read inside a transaction, which goes on when the read fails. The
    block is always rolled back: that restores the former limit, and nothing it writes stays."""
    with transaction.atomic():
        _limit_statements(limit)
        yield
        transaction.set_rollback(True)


@contextmanager
def no_query_after(limit: timedelta) -> Iterator[None]:
    """Refuse further queries once the block has run for `limit`. With the same limit for each
    statement, all of its reads together end within twice that time."""
    deadline = monotonic() + limit.total_seconds()

    def in_time(execute: Callable[..., Any], *query: Any) -> Any:
        if monotonic() > deadline:
            raise OperationalError("The reads of this block took too long.")
        return execute(*query)

    with connection.execute_wrapper(in_time):
        yield
