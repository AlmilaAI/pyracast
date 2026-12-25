import fcntl
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from django.contrib.contenttypes.models import ContentType
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.backends.base.creation import TEST_DATABASE_PREFIX
from psycopg import sql


def shared_database(run_directory: Path, label: str, build: Callable[[], str]) -> str:
    """Name the database `build` made for this run; the first worker to ask builds it."""
    built = run_directory / f"{label}.database"
    with built.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not built.exists():
            built.write_text(build(), encoding="utf-8")
    return built.read_text(encoding="utf-8")


def reach_server_directly() -> None:
    """Leave out Docker's own process, which hands every query to a published port on.

    The server behind such a port names another address than the configured one.
    """
    with server_session() as session:
        identity = "SELECT pg_postmaster_start_time(), system_identifier FROM pg_control_system()"
        server = session.execute(identity).fetchone()
        own = session.execute("SELECT host(inet_server_addr()), inet_server_port()").fetchone()
    assert own is not None
    address, port = own
    if address is None:
        return
    direct = connections[DEFAULT_DB_ALIAS].get_connection_params() | {
        "host": address,
        "port": port,
        "connect_timeout": 2,
        "dbname": "postgres",
    }
    try:
        with psycopg.connect(**direct) as session:
            if session.execute(identity).fetchone() != server:
                return
    except psycopg.OperationalError:
        return
    for alias in connections:
        connections[alias].settings_dict.update(HOST=address, PORT=str(port))


@contextmanager
def server_session() -> Iterator[psycopg.Connection]:
    """Connect beside the test databases, with time to copy or drop one on a busy server."""
    server = connections[DEFAULT_DB_ALIAS].get_connection_params() | {"dbname": "postgres"}
    with psycopg.connect(**server, autocommit=True) as session:
        session.execute("SET statement_timeout = '300s'")
        session.execute("SET lock_timeout = '300s'")
        yield session


def drop_database(name: str) -> None:
    with server_session() as session:
        session.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def drop_shared_databases(run_directory: Path) -> None:
    for built in run_directory.glob("*.database"):
        drop_database(built.read_text(encoding="utf-8"))


def migrated_database() -> str:
    """Make a database that holds every migration and no test's rows."""
    connection = connections[DEFAULT_DB_ALIAS]
    database, test = connection.settings_dict, connection.settings_dict["TEST"]
    own_name, own_test_name = database["NAME"], test["NAME"]
    test["NAME"] = name = f"{TEST_DATABASE_PREFIX}{own_name}_migrated"
    try:
        connection.creation.create_test_db(verbosity=0, autoclobber=True)
    finally:
        # PostgreSQL refuses to copy a database that still has a session.
        connection.close()
        database["NAME"], test["NAME"] = own_name, own_test_name
        # Migrating cached the new database's content types under the alias of the tests' own.
        ContentType.objects.clear_cache()
    return name
