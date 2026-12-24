from unittest.mock import MagicMock

import psycopg
import pytest
from django.core.management import CommandError, call_command
from django.db import connection

from pyracast.forecasts.models import CollectionJob, DispatcherStatus
from pyracast.orchestration import dispatcher as command
from tests.support.kinds import stub_actors

pytestmark = pytest.mark.django_db(transaction=True)


def test_dispatch_reconnects_after_its_postgresql_session_is_terminated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)
    monkeypatch.setattr(command, "dispatch_revalidations", MagicMock(return_value=0))
    monkeypatch.setattr(command, "RETENTION", ())
    for operation in (
        "dispatch_collections",
        "dispatch_epias",
        "purge_expired",
    ):
        monkeypatch.setattr(command, operation, MagicMock())
    sessions: list[int] = []

    def interrupt_notifications(*_: object, **_kwargs: object) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            sessions.append(cursor.fetchone()[0])
        with (
            psycopg.connect(**connection.get_connection_params(), autocommit=True) as controller,
            controller.cursor() as cursor,
        ):
            cursor.execute("SELECT pg_terminate_backend(%s)", (sessions[0],))
            assert cursor.fetchone() == (True,)
        CollectionJob.objects.count()

    def next_phase(_: object, **_kwargs: object) -> None:
        assert CollectionJob.objects.count() == 0
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            sessions.append(cursor.fetchone()[0])

    monkeypatch.setattr(command, "dispatch_notifications", interrupt_notifications)
    monkeypatch.setattr(command, "dispatch_epias", next_phase)
    with pytest.raises(CommandError, match="notifications"):
        call_command("dispatch")
    assert len(sessions) == 2
    assert sessions[0] != sessions[1]
    failed = DispatcherStatus.objects.get(phase="notifications")
    assert failed.last_error == "OperationalError"
    assert failed.succeeded_at is None
    assert DispatcherStatus.objects.get(phase="metering").succeeded_at is not None
    broker.close.assert_called_once()
