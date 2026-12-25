import pickle
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import cast

from django.db import connection, transaction
from psycopg import sql

from tests.database_teardown.management.commands.flush import (
    empty_all_but_reference_tables,
    filled_tables,
)

LAST_IDENTIFIERS = (
    "SELECT sequencename, last_value FROM pg_sequences"
    " WHERE schemaname = 'public' AND last_value IS NOT NULL"
)
RAISE_LAST_IDENTIFIERS = (
    "SELECT setval(format('public.%%I', sequencename), stored.last_value)"
    " FROM pg_sequences JOIN unnest(%s::text[], %s::bigint[]) AS stored(sequencename, last_value)"
    " USING (sequencename)"
    " WHERE schemaname = 'public' AND coalesce(pg_sequences.last_value, 0) < stored.last_value"
)


@dataclass(frozen=True)
class Preparation:
    rows: dict[str, bytes]
    last_identifiers: dict[str, int]
    result: bytes


_preparations: dict[str, Preparation] = {}


def _copy(table: str, direction: str) -> sql.Composed:
    return sql.SQL("COPY {} {} (FORMAT binary)").format(sql.Identifier(table), sql.SQL(direction))


@contextmanager
def _as_owner() -> Iterator[None]:
    """A test may have given up the rights that filling every table takes."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_user, session_user")
        role, owner = cursor.fetchone()
        if role == owner:
            yield
            return
        cursor.execute("RESET ROLE")
        try:
            yield
        finally:
            cursor.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))


def stored_rows() -> dict[str, bytes]:
    rows = {}
    with connection.cursor() as cursor:
        for table in filled_tables(connection):
            with cursor.copy(_copy(table, "TO STDOUT")) as copy:
                rows[table] = b"".join(copy)
    return rows


def last_identifiers() -> dict[str, int]:
    with connection.cursor() as cursor:
        cursor.execute(LAST_IDENTIFIERS)
        return dict(cursor.fetchall())


def put_back(state: Preparation) -> None:
    """Leave exactly these rows, and new rows after them although a test restarted the sequences."""
    empty_all_but_reference_tables(connection)
    with transaction.atomic(), connection.cursor() as cursor:
        # The rows passed every foreign key and trigger when they were first stored.
        cursor.execute("SET LOCAL session_replication_role = replica")
        for table, content in state.rows.items():
            with cursor.copy(_copy(table, "FROM STDIN")) as copy:
                copy.write(content)
        cursor.execute(
            RAISE_LAST_IDENTIFIERS,
            [list(state.last_identifiers), list(state.last_identifiers.values())],
        )


def prepared[T](name: str, build: Callable[[], T]) -> T:
    """Build a costly state once in each worker and put its rows back for every later test.

    `build` runs in a transactional test, before the test stores anything of its own, and returns
    all that the test needs beside the rows as values that can be pickled.
    """
    if name in _preparations:
        with _as_owner():
            put_back(_preparations[name])
    else:
        result = pickle.dumps(build())
        with _as_owner():
            _preparations[name] = Preparation(stored_rows(), last_identifiers(), result)
    return cast("T", pickle.loads(_preparations[name].result))  # noqa: S301 -- Written above.
