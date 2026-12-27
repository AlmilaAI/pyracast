import logging

import pytest
from django.db import OperationalError, connection, transaction
from psycopg import sql

from pyracast import slow_statements
from pyracast.accounts.models import Tenant

pytestmark = pytest.mark.django_db(transaction=True)

PERSONAL = "someone@example.com"


@pytest.fixture
def lines(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> pytest.LogCaptureFixture:
    connection.ensure_connection()
    monkeypatch.setattr(slow_statements.logger, "propagate", True)
    monkeypatch.setattr(logging.getLogger("pyracast"), "propagate", True)
    caplog.set_level(logging.WARNING, logger=slow_statements.__name__)
    return caplog


def thresholds(monkeypatch: pytest.MonkeyPatch, slow: float, plan: float) -> None:
    monkeypatch.setattr(slow_statements, "SLOW_SECONDS", slow)
    monkeypatch.setattr(slow_statements, "PLAN_SECONDS", plan)


def logged(lines: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage() for record in lines.records if record.name == slow_statements.__name__
    ]


def test_a_slow_statement_is_logged_with_its_backend_and_without_values(
    lines: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    thresholds(monkeypatch, 0.05, 3600)
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        cursor.execute("SELECT pg_sleep(%s), %s::text", [0.1, PERSONAL])
        assert cursor.fetchone()[1] == PERSONAL
        backend = connection.connection.info.backend_pid

    (line,) = logged(lines)
    assert f"backend={backend} outcome=ok" in line
    assert "statement=SELECT pg_sleep(%s), %s::text plan=-" in line
    assert PERSONAL not in line


def test_a_very_slow_statement_gets_a_plan_without_its_conditions(
    lines: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    Tenant.objects.create(name=PERSONAL)
    thresholds(monkeypatch, 0, 0)

    with transaction.atomic():
        assert Tenant.objects.filter(name=PERSONAL).count() == 1
        # The plan's savepoint leaves the caller's transaction usable.
        assert Tenant.objects.count() == 1

    counted = next(line for line in logged(lines) if "WHERE" in line)
    assert "plan=cost=" in counted
    assert "on accounts_tenant" in counted
    assert not any(PERSONAL in line for line in logged(lines))
    assert not any("slow_statement_unreported" in line for line in logged(lines))


def test_a_statement_that_fails_is_logged_with_its_sqlstate(
    lines: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    thresholds(monkeypatch, 0.05, 0)

    def sleep_past_the_limit() -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '100ms'")
            cursor.execute("SELECT pg_sleep(%s)", [5])

    with pytest.raises(OperationalError):
        sleep_past_the_limit()

    (line,) = logged(lines)
    assert "outcome=57014" in line
    assert line.endswith("plan=-")


def test_a_composed_statement_is_logged_without_its_literals(
    lines: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    thresholds(monkeypatch, 0, 0)
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT {} AS {}").format(sql.Literal(PERSONAL), sql.Identifier("address"))
        )
        assert cursor.fetchone() == (PERSONAL,)

    (line,) = logged(lines)
    assert 'statement=SELECT ? AS "address" plan=cost=' in line
    assert PERSONAL not in line


def test_a_second_statement_in_one_text_is_never_run_again(
    lines: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    thresholds(monkeypatch, 0, 0)
    with connection.cursor() as cursor:
        cursor.execute("CREATE TEMPORARY SEQUENCE slow_probe")
        # The apostrophes pair up around the semicolon: only the raw text may be asked.
        cursor.execute("""SELECT 1 AS "o'"; SELECT nextval('slow_probe')""")
        cursor.execute("SELECT currval('slow_probe')")
        assert cursor.fetchone() == (1,)

    assert next(line for line in logged(lines) if "; SELECT" in line).endswith("plan=-")


def test_a_long_statement_keeps_its_start_and_its_end(
    lines: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    thresholds(monkeypatch, 0, 3600)
    columns = ", ".join(f"1 AS c{number}" for number in range(600))
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {columns} WHERE true")

    (line,) = logged(lines)
    assert "statement=SELECT 1 AS c0," in line
    assert " ... " in line
    assert "1 AS c599 WHERE true plan=-" in line
    assert len(line) < 2200


def test_a_plan_that_fails_keeps_the_line_and_the_callers_transaction(
    lines: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    thresholds(monkeypatch, 0, 0)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("CREATE TEMPORARY TABLE slow_probe (id int) ON COMMIT DROP")
        # PostgreSQL explains no LOCK, so asking for its plan fails.
        monkeypatch.setattr(slow_statements, "EXPLAINABLE", ("LOCK",))
        cursor.execute("LOCK TABLE slow_probe")
        assert Tenant.objects.count() == 0

    locked = next(line for line in logged(lines) if "statement=LOCK" in line)
    assert locked.endswith("plan=unavailable:SyntaxError")


def test_a_report_that_fails_leaves_the_statement_alone(
    lines: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> str:
        raise ValueError(PERSONAL)

    thresholds(monkeypatch, 0, 0)
    monkeypatch.setattr(slow_statements, "shown_text", fail)
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)

    assert logged(lines) == ["slow_statement_unreported error_type=ValueError"]


def test_a_connection_opened_inside_a_wrapper_block_keeps_the_blocks_wrapper_last() -> None:
    def passing(execute, *query):  # type: ignore[no-untyped-def]
        return execute(*query)

    connection.close()
    connection.execute_wrappers.remove(slow_statements.log_when_slow)
    with connection.execute_wrapper(passing), connection.cursor() as cursor:
        cursor.execute("SELECT 1")

    assert connection.execute_wrappers == [slow_statements.log_when_slow]
