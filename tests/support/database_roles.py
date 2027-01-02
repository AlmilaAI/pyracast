import socket
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Never

import httpx
import psycopg
import pytest
from django.conf import settings
from django.db import connection

from pyracast.links import runtime

BOOTSTRAP = (Path(__file__).resolve().parents[2] / "deploy/bootstrap.sql").read_text()


def server_parameters(database: str) -> dict[str, Any]:
    default = settings.DATABASES["default"]
    return {
        "host": default["HOST"],
        "port": default["PORT"],
        "user": default["USER"],
        "password": default["PASSWORD"],
        "dbname": database,
    }


@contextmanager
def cluster_roles() -> Iterator[None]:
    # Roles belong to the cluster, advisory locks to one database: lock in a shared database.
    with psycopg.connect(**server_parameters("postgres"), autocommit=True) as lock:
        lock.execute("SELECT pg_advisory_lock(hashtext('pyracast-bootstrap'))")
        try:
            yield
        finally:
            lock.execute("SELECT pg_advisory_unlock(hashtext('pyracast-bootstrap'))")


@pytest.fixture(scope="module")
def links_role(django_db_setup: None) -> None:
    # Use the production grants without changing ownership or other roles in the worker database.
    _, grants, _ = BOOTSTRAP.split("$links$")
    with cluster_roles(), psycopg.connect(**connection.get_connection_params()) as db:
        if not db.execute("SELECT 1 FROM pg_roles WHERE rolname='pyracast_links'").fetchone():
            db.execute("CREATE ROLE pyracast_links")
        db.execute(("DO $links$" + grants + "$links$;").encode())


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> Never:
        pytest.fail("Use a mock transport for maker requests.")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


def _collector_role(enabled: bool) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE pyracast_links" if enabled else "RESET ROLE")


def collect(pk: int, *, transport: httpx.MockTransport) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        # Some replies simulate a concurrent operator action such as revoking a grant.
        _collector_role(False)
        try:
            return transport.handle_request(request)
        finally:
            _collector_role(True)

    _collector_role(True)
    try:
        runtime.collect(pk, transport=httpx.MockTransport(respond))
    finally:
        _collector_role(False)
