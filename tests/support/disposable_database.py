import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

from django.db import connections
from psycopg import sql

from tests.support.shared_databases import drop_database, server_session


@contextmanager
def disposable_database(label: str) -> Iterator[str]:
    base = connections.databases["default"]
    source = str(connections["default"].settings_dict["NAME"]).removeprefix("test_")
    name = f"{source[:24]}_{label}_{uuid.uuid4().hex[:10]}"
    alias = f"disposable_{uuid.uuid4().hex[:12]}"
    with server_session() as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        options = dict(cast(dict[str, object], base.get("OPTIONS", {})))
        connections.databases[alias] = {**base, "NAME": name, "OPTIONS": options}
        # Django's test cases let only the databases a test declares connect by themselves.
        connections[alias].connect()
        try:
            yield alias
        finally:
            connections[alias].close()
            del connections[alias]
            del connections.databases[alias]
    finally:
        drop_database(name)
