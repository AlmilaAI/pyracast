from datetime import UTC, datetime, timedelta

import pytest

from pyracast.orchestration import statement_share
from pyracast.orchestration.models import StatementTotals
from pyracast.orchestration.statement_share import heavy_share, measure_statements

pytestmark = pytest.mark.django_db(transaction=True)
START = datetime(2026, 12, 22, 6, tzinfo=UTC)
HOUR = timedelta(hours=1)


def measured(
    monkeypatch: pytest.MonkeyPatch, now: datetime, totals: dict[str, float] | None
) -> float | None:
    monkeypatch.setattr(statement_share, "_read_totals", lambda: totals)
    measure_statements(now)
    return heavy_share()


@pytest.mark.parametrize(
    ("after", "share"),
    [
        ({"1": 5600.0, "2": 450.0, "3": 450.0}, 0.4),
        # Less than 40 percent of the time.
        ({"1": 5600.0, "2": 450.0, "3": 500.0}, None),
        # Less than ten minutes of the hour.
        ({"1": 5599.0, "2": 10.0}, None),
        # The totals began again from zero, and a statement is new.
        ({"1": 100.0, "3": 700.0}, 700 / 800),
        ({}, None),
    ],
)
def test_a_statement_is_heavy_by_its_share_and_time_of_the_last_hour(
    monkeypatch: pytest.MonkeyPatch, after: dict[str, float], share: float | None
) -> None:
    before = {"1": 5000.0, "2": 0.0}
    assert measured(monkeypatch, START, before) is None

    assert measured(monkeypatch, START + HOUR, after) == (
        None if share is None else pytest.approx(share)
    )


def test_the_totals_are_read_once_an_hour_and_an_hour_without_it_ends_the_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    measured(monkeypatch, START, {"1": 0.0})
    assert measured(monkeypatch, START + HOUR, {"1": 1800.0}) == 1

    assert measured(monkeypatch, START + 2 * HOUR - timedelta(minutes=5), {}) == 1
    assert StatementTotals.objects.get().taken_at == START + HOUR
    assert measured(monkeypatch, START + 2 * HOUR, {"1": 1810.0}) is None


def test_a_database_without_the_totals_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(statement_share, "TOTALS", "SELECT missing FROM pg_no_such_statements")

    measure_statements(START)

    assert not StatementTotals.objects.exists()
    assert "statement_totals_unreadable" in caplog.text


def test_the_totals_are_kept_as_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(statement_share, "TOTALS", "SELECT '7'::text, 1.5::float8")

    measure_statements(START)

    assert StatementTotals.objects.get().seconds == {"7": 1.5}
