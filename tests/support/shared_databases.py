import fcntl
from collections.abc import Callable
from pathlib import Path

import psycopg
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


def drop_shared_databases(run_directory: Path) -> None:
    names = [built.read_text(encoding="utf-8") for built in run_directory.glob("*.database")]
    if not names:
        return
    server = connections[DEFAULT_DB_ALIAS].get_connection_params() | {"dbname": "postgres"}
    with psycopg.connect(**server, autocommit=True) as session:
        for name in names:
            session.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))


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
    return name
