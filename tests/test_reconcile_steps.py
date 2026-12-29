import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from django.db import OperationalError, connection
from dramatiq.brokers.stub import StubBroker

from pyracast.background.failures import ItemsFailedError
from pyracast.method_forecasts import retrospective_throttle
from pyracast.method_forecasts.background_admission import CycleAdmission
from pyracast.orchestration import dispatcher, reconcile
from pyracast.orchestration.kinds import register_actors
from pyracast.orchestration.models import DispatcherStatus

pytestmark = pytest.mark.django_db(transaction=True)

QUIET_NOW = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
STEPS = (
    "reconcile_weather_availability",
    "_pending_publications",
    "reconcile_filed_plan_availability",
    "sweep_expired_weather_claims",
    "reconcile_pending_meter_publications",
    "reconcile_completed_meter_jobs",
    "reconcile_method_facts",
    "reconcile_weather_feeds",
    "reconcile_retrospective",
    "reconcile_forecast_updates",
    "prune_old_morning_opportunities",
)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    recorded = MagicMock()
    for name in STEPS:
        getattr(recorded, name).return_value = 0
        monkeypatch.setattr(reconcile, name, getattr(recorded, name))
    recorded._pending_publications.return_value = {"plan", "meter"}
    return recorded


def _ran(steps: MagicMock) -> list[str]:
    return [name for name, _args, _kwargs in steps.mock_calls]


def _lose_connection(*_args: object, **_kwargs: object) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_terminate_backend(pg_backend_pid())")


def test_a_failing_first_step_leaves_the_later_steps_running_and_the_phase_failed(
    steps: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    steps.reconcile_weather_availability.side_effect = RuntimeError("weather")
    operation = dict(dispatcher.phases(register_actors(StubBroker()), QUIET_NOW))["reconcile"]

    with caplog.at_level(logging.ERROR, logger=reconcile.__name__):
        assert dispatcher._run_phase("reconcile", operation) == ["reconcile"]

    assert _ran(steps) == list(STEPS)
    assert DispatcherStatus.objects.get(phase="reconcile").last_error == "RuntimeError"
    assert any(
        isinstance(r.msg, dict)
        and r.msg.get("event") == "reconcile_step_failed"
        and r.msg.get("step") == "weather_availability"
        for r in caplog.records
    )


def test_a_failed_publication_check_still_runs_both_publishers(steps: MagicMock) -> None:
    steps._pending_publications.side_effect = OperationalError("probe")
    with pytest.raises(OperationalError, match="probe"):
        reconcile.reconcile(QUIET_NOW)
    assert _ran(steps) == list(STEPS)


def test_the_first_unexpected_error_wins_over_failed_items_and_later_errors(
    steps: MagicMock,
) -> None:
    first = RuntimeError("facts")
    steps.reconcile_pending_meter_publications.side_effect = ItemsFailedError(2)
    steps.reconcile_method_facts.side_effect = first
    steps.reconcile_retrospective.side_effect = ValueError("past days")

    with pytest.raises(RuntimeError) as failed:
        reconcile.reconcile(QUIET_NOW)

    assert failed.value is first
    assert _ran(steps) == list(STEPS)


def test_failed_items_of_all_steps_are_counted_together(steps: MagicMock) -> None:
    steps.reconcile_weather_availability.side_effect = ItemsFailedError(1)
    steps.reconcile_weather_feeds.side_effect = ItemsFailedError(2)

    with pytest.raises(ItemsFailedError) as failed:
        reconcile.reconcile(QUIET_NOW)

    assert failed.value.count == 3
    assert _ran(steps) == list(STEPS)


def test_the_shared_answers_are_asked_again_after_a_failed_writing_step(
    steps: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_work_open = MagicMock(return_value=True)
    monkeypatch.setattr(retrospective_throttle, "live_work_open", live_work_open)
    admission = CycleAdmission(QUIET_NOW)
    assert admission.live_priority(QUIET_NOW)
    live_work_open.return_value = False
    steps.reconcile_method_facts.side_effect = RuntimeError("facts")

    with pytest.raises(RuntimeError):
        reconcile.reconcile(QUIET_NOW, admission=admission)

    assert live_work_open.call_count == 2
    steps.prune_old_morning_opportunities.assert_called_once_with(QUIET_NOW)


def test_steps_after_a_dropped_connection_run_on_a_new_one(steps: MagicMock) -> None:
    answers = []

    def read(*_args: object, **_kwargs: object) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            answers.append(cursor.fetchone())

    steps.reconcile_weather_availability.side_effect = _lose_connection
    steps.reconcile_forecast_updates.side_effect = read

    with pytest.raises(OperationalError):
        reconcile.reconcile(QUIET_NOW)

    assert answers == [(1,)]


def test_an_unreachable_database_is_waited_for_once(
    steps: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = MagicMock(side_effect=OperationalError("connection timeout expired"))
    steps.reconcile_weather_availability.side_effect = _lose_connection

    with monkeypatch.context() as unreachable:
        unreachable.setattr(connection, "connect", connect)
        with pytest.raises(OperationalError) as failed:
            reconcile.reconcile(QUIET_NOW)

    assert "terminating connection" in str(failed.value)
    assert _ran(steps) == ["reconcile_weather_availability"]
    connect.assert_called_once_with()


def test_a_connection_lost_in_the_last_step_is_not_waited_for(
    steps: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = MagicMock(side_effect=OperationalError("connection timeout expired"))
    steps.prune_old_morning_opportunities.side_effect = _lose_connection

    with monkeypatch.context() as unreachable:
        unreachable.setattr(connection, "connect", connect)
        with pytest.raises(OperationalError):
            reconcile.reconcile(QUIET_NOW)

    assert _ran(steps) == list(STEPS)
    connect.assert_not_called()
