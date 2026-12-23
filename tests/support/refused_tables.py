from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest
from django.db import connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.signals import connection_created
from psycopg import sql


def _role() -> sql.Identifier:
    return sql.Identifier(f"{connection.settings_dict['NAME']}_app")


@pytest.fixture
def application_role(transactional_db: None) -> Iterator[None]:
    """The test's session gives up the rights of the superuser that owns the tables, as the
    application has none in production, and waits only shortly for a lock."""
    role = _role()

    def become(target: BaseDatabaseWrapper) -> None:
        with target.cursor() as cursor:
            cursor.execute(sql.SQL("SET ROLE {}").format(role))
            cursor.execute("SET lock_timeout = '100ms'")

    def reconnected(connection: BaseDatabaseWrapper, **_: object) -> None:
        if connection.alias == "default":
            become(connection)

    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE ROLE {}").format(role))
        for kind in ("TABLES", "SEQUENCES"):
            cursor.execute(
                sql.SQL("GRANT ALL ON ALL {} IN SCHEMA public TO {}").format(sql.SQL(kind), role)
            )
    connection_created.connect(reconnected)
    become(connection)
    try:
        yield
    finally:
        connection_created.disconnect(reconnected)
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            cursor.execute("RESET lock_timeout")
            cursor.execute(sql.SQL("DROP OWNED BY {}").format(role))
            cursor.execute(sql.SQL("DROP ROLE {}").format(role))


def _tables(owner: psycopg.Connection, prefix: str) -> sql.Composed:
    rows = owner.execute(
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname = 'public' AND starts_with(tablename, %s)",
        [prefix],
    ).fetchall()
    assert rows
    return sql.SQL(", ").join(sql.Identifier(name) for (name,) in rows)


@contextmanager
def revoked(prefix: str) -> Iterator[None]:
    """The application may read no table whose name starts with `prefix`."""
    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as owner:
        names = {"tables": _tables(owner, prefix), "role": _role()}
        owner.execute(sql.SQL("REVOKE SELECT ON {tables} FROM {role}").format(**names))
        try:
            yield
        finally:
            owner.execute(sql.SQL("GRANT SELECT ON {tables} TO {role}").format(**names))


@contextmanager
def locked(prefix: str) -> Iterator[None]:
    """Another session holds every table whose name starts with `prefix`."""
    with psycopg.connect(**connection.get_connection_params()) as holder:
        tables = _tables(holder, prefix)
        holder.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(tables))
        yield
        holder.rollback()
