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


@dataclass(frozen=True)
class Preparation:
    rows: dict[str, bytes]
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


def put_back(rows: dict[str, bytes]) -> None:
    """Leave exactly these rows. Their identifiers are free: a flush never sets a sequence back."""
    empty_all_but_reference_tables(connection)
    with transaction.atomic(), connection.cursor() as cursor:
        # The rows passed every foreign key and trigger when they were first stored.
        cursor.execute("SET LOCAL session_replication_role = replica")
        for table, content in rows.items():
            with cursor.copy(_copy(table, "FROM STDIN")) as copy:
                copy.write(content)


def prepared[T](name: str, build: Callable[[], T]) -> T:
    """Build a costly state once in each worker and put its rows back for every later test.

    `build` runs in a transactional test, before the test stores anything of its own, and returns
    all that the test needs beside the rows as values that can be pickled.
    """
    if name in _preparations:
        with _as_owner():
            put_back(_preparations[name].rows)
    else:
        result = pickle.dumps(build())
        _preparations[name] = Preparation(stored_rows(), result)
    return cast("T", pickle.loads(_preparations[name].result))  # noqa: S301 -- Written above.
