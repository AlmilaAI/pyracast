from typing import Any
from unittest.mock import MagicMock

import pika  # type: ignore[import-untyped]
import psycopg
import pytest

from scripts import dev_dependencies as dependencies
from scripts import start_postgres


@pytest.fixture
def local_dependencies(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("PGHOST", "127.0.0.1")
    monkeypatch.setenv("PGPORT", "55432")
    monkeypatch.setenv("PGDATABASE", "pyracast")
    monkeypatch.setenv("PGPASSWORD", "private-database-password")
    monkeypatch.setenv(
        "PYRACAST_RABBITMQ_URL", "amqp://guest:private-broker-password@127.0.0.1:5672/%2F"
    )
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connect = MagicMock(return_value=connection)
    monkeypatch.setattr(psycopg, "connect", connect)
    broker = MagicMock()
    broker_connect = MagicMock(return_value=broker)
    monkeypatch.setattr(pika, "BlockingConnection", broker_connect)
    postgres = MagicMock()
    monkeypatch.setattr(start_postgres, "main", postgres)
    return {
        "connection": connection,
        "connect": connect,
        "broker": broker,
        "broker_connect": broker_connect,
        "postgres": postgres,
    }


def test_reuses_available_dependencies_and_names_their_targets(
    local_dependencies: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    dependencies.ensure_dependencies()

    local_dependencies["connection"].execute.assert_called_once_with("SELECT 1")
    local_dependencies["broker"].close.assert_called_once()
    local_dependencies["postgres"].assert_not_called()
    output = capsys.readouterr().out
    assert "PostgreSQL 127.0.0.1:55432/pyracast" in output
    assert "RabbitMQ 127.0.0.1:5672" in output
    assert "private" not in output


def test_starts_the_durable_database_when_the_loopback_database_is_down(
    local_dependencies: dict[str, Any],
) -> None:
    local_dependencies["connect"].side_effect = [
        psycopg.OperationalError("private-password"),
        local_dependencies["connection"],
    ]

    dependencies.ensure_dependencies()

    local_dependencies["postgres"].assert_called_once_with(["--port", "55432"])


def test_provisions_the_database_on_the_port_it_probes(
    local_dependencies: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PGPORT")
    local_dependencies["connect"].side_effect = [
        psycopg.OperationalError("down"),
        local_dependencies["connection"],
    ]

    dependencies.ensure_dependencies()

    assert {call.kwargs["port"] for call in local_dependencies["connect"].call_args_list} == {
        "5432"
    }
    local_dependencies["postgres"].assert_called_once_with(["--port", "5432"])


def test_reports_a_database_that_stays_down_without_its_connection_details(
    local_dependencies: dict[str, Any],
) -> None:
    local_dependencies["connect"].side_effect = psycopg.OperationalError("private-password")

    with pytest.raises(
        RuntimeError,
        match=r"^PostgreSQL did not become available; see docker logs pyracast-postgres\.$",
    ) as failure:
        dependencies.ensure_dependencies()

    assert "private" not in str(failure.value)


@pytest.mark.parametrize("host", ["db.example.com", "10.0.0.5", "::1"])
def test_refuses_a_database_outside_the_ipv4_loopback_the_helper_serves(
    local_dependencies: dict[str, Any], monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("PGHOST", host)

    with pytest.raises(RuntimeError, match="loopback"):
        dependencies.ensure_dependencies()

    local_dependencies["connect"].assert_not_called()
    local_dependencies["postgres"].assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        psycopg.errors.InvalidPassword("private-password"),
        psycopg.errors.InvalidAuthorizationSpecification("private-role"),
    ],
)
def test_rejected_database_credentials_are_reported_as_authentication(
    local_dependencies: dict[str, Any], error: psycopg.Error
) -> None:
    local_dependencies["connect"].side_effect = error

    with pytest.raises(RuntimeError, match="rejected the configured credentials") as failure:
        dependencies.ensure_dependencies()

    assert "private" not in str(failure.value)
    local_dependencies["postgres"].assert_not_called()


def test_rejected_broker_credentials_are_reported_as_authentication(
    local_dependencies: dict[str, Any],
) -> None:
    local_dependencies["broker_connect"].side_effect = pika.exceptions.ProbableAuthenticationError(
        "private-broker-password"
    )

    with pytest.raises(RuntimeError, match="rejected the configured credentials") as failure:
        dependencies.ensure_dependencies()

    assert "private" not in str(failure.value)


def test_a_broker_that_is_down_points_to_the_documented_container(
    local_dependencies: dict[str, Any],
) -> None:
    local_dependencies["broker_connect"].side_effect = pika.exceptions.AMQPConnectionError()

    with pytest.raises(RuntimeError, match="README"):
        dependencies.ensure_dependencies()
