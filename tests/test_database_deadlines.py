import socket
import sys
from datetime import timedelta

import psycopg
import pytest
from django.db import OperationalError, connection, connections, transaction

from pyracast.background import deadlines
from pyracast.db import limited_transaction


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_application_database_sessions_start_with_finite_limits() -> None:
    for alias in ("default", "auth_cache"):
        database = connections[alias]
        assert database.get_connection_params()["connect_timeout"] == 5
        with database.cursor() as cursor:
            cursor.execute(
                "SELECT current_setting('lock_timeout')::interval = interval '5 seconds', "
                "current_setting('statement_timeout')::interval = interval '60 seconds'"
            )
            assert cursor.fetchone() == (True, True)


@pytest.mark.django_db(transaction=True)
def test_database_maintenance_has_a_separate_finite_statement_timeout() -> None:
    with connection._nodb_cursor() as cursor:
        assert cursor.db.get_connection_params()["connect_timeout"] == 5
        cursor.execute(
            "SELECT current_setting('lock_timeout')::interval = interval '5 seconds', "
            "current_setting('statement_timeout')::interval = interval '300 seconds'"
        )
        assert cursor.fetchone() == (True, True)


@pytest.mark.django_db(transaction=True)
def test_postgresql_cancels_a_blocked_operation_and_the_session_can_continue() -> None:
    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as contender:
        contender.execute("SET lock_timeout = '100ms'")
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(1740573, 1)")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                contender.execute("SELECT pg_advisory_xact_lock(1740573, 1)")
        assert contender.execute("SELECT 1").fetchone() == (1,)
        contender.execute("SET statement_timeout = '100ms'")
        with pytest.raises(psycopg.errors.QueryCanceled):
            contender.execute("SELECT pg_sleep(1)")
        assert contender.execute("SELECT 1").fetchone() == (1,)


@pytest.mark.django_db(transaction=True)
def test_a_limited_transaction_ends_a_slow_statement_and_leaves_the_session_as_it_was() -> None:
    limit = timedelta(milliseconds=100)
    with connection.cursor() as cursor:
        with pytest.raises(OperationalError, match="statement timeout"), limited_transaction(limit):
            cursor.execute("SELECT pg_sleep(5)")
        with limited_transaction(limit):
            cursor.execute("SELECT 1")
        cursor.execute("SELECT current_setting('statement_timeout')::interval")
        assert cursor.fetchone() == (timedelta(seconds=60),)


@pytest.mark.skipif(sys.platform != "linux", reason="reads Linux TCP socket options")
@pytest.mark.django_db(transaction=True)
def test_an_application_session_socket_detects_a_gone_peer() -> None:
    connection.ensure_connection()
    descriptor = connection.connection.pgconn.socket
    with socket.socket(fileno=socket.dup(descriptor)) as session:
        if session.family == socket.AF_UNIX:
            pytest.skip("libpq ignores keepalives on a Unix socket; the hosted run uses TCP")
        options = {
            name: session.getsockopt(level, option)
            for name, level, option in (
                ("keepalive", socket.SOL_SOCKET, socket.SO_KEEPALIVE),
                ("idle", socket.IPPROTO_TCP, socket.TCP_KEEPIDLE),
                ("interval", socket.IPPROTO_TCP, socket.TCP_KEEPINTVL),
                ("count", socket.IPPROTO_TCP, socket.TCP_KEEPCNT),
                ("user_timeout", socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT),
            )
        }

    assert options == {
        "keepalive": 1,
        "idle": deadlines.DATABASE_KEEPALIVE_IDLE_SECONDS,
        "interval": deadlines.DATABASE_KEEPALIVE_INTERVAL_SECONDS,
        "count": deadlines.DATABASE_KEEPALIVE_COUNT,
        "user_timeout": deadlines.DATABASE_DEAD_PEER_SECONDS * 1000,
    }
