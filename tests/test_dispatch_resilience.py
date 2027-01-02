import logging
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.background.failures import ItemsFailedError, PhaseOutcome
from pyracast.metering import scheduler as meter_scheduler
from pyracast.metering.models import EpiasSourceKind, MeterCollection
from pyracast.method_forecasts import past_schedule
from pyracast.orchestration import dispatcher as command
from pyracast.orchestration.kinds import register_actors
from pyracast.retention import Retention
from pyracast.shutdown import ShutdownRequest
from tests.support.domain import NOW
from tests.support.kinds import stub_actors


@pytest.fixture(autouse=True)
def no_restore_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """These dispatcher runs stub the database, which holds no restore hold."""
    monkeypatch.setattr("pyracast.orchestration.dispatcher.standing_hold", lambda: None)


@pytest.fixture(autouse=True)
def isolated_outage_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(command, "enter_price_stops", MagicMock())
    monkeypatch.setattr(command, "check_open_stops", MagicMock())
    monkeypatch.setattr(command, "settle_unseen_stop_questions", MagicMock())
    monkeypatch.setattr(command, "dispatch_stop_judgements", MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_forward_forecast_updates", MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_background", MagicMock(return_value=0))
    monkeypatch.setattr(command, "reconcile", MagicMock(return_value=PhaseOutcome()))


@pytest.fixture(autouse=True)
def isolated_monitoring(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    record = MagicMock()
    monkeypatch.setattr(command, "record_dispatch_phase", record)
    monkeypatch.setattr(
        command, "dispatch_method_issues", MagicMock(return_value=PhaseOutcome(published=0))
    )
    monkeypatch.setattr(command, "dispatch_access_probe", MagicMock(return_value=0))
    return record


@pytest.mark.parametrize(
    "failed_phase",
    [
        "purge_bin",
        "enter_past_price_stops",
        "dispatch_access_probe",
        "dispatch_epias",
    ],
)
def test_dispatch_failure_does_not_suppress_email_and_one_shot_reports_failure(
    failed_phase: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broker = MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)
    monkeypatch.setattr(command, "RETENTION", ())
    operations = {}
    for name in (
        "purge_bin",
        "enter_past_price_stops",
        "dispatch_access_probe",
        "dispatch_method_issues",
        "dispatch_notifications",
        "dispatch_epias",
    ):
        operations[name] = MagicMock()
        monkeypatch.setattr(command, name, operations[name])
    operations["dispatch_access_probe"].return_value = 0
    operations["dispatch_method_issues"].return_value = PhaseOutcome()
    monkeypatch.setattr(command, "warn_before_purge", MagicMock())
    operations[failed_phase].side_effect = RuntimeError("private-provider-response")
    monkeypatch.setattr(command, "logger", logging.getLogger("test.dispatch"), raising=False)

    with pytest.raises(CommandError, match="dispatch phase"):
        call_command("dispatch")

    operations["dispatch_notifications"].assert_called_once()
    assert all(operation.call_count == 1 for operation in operations.values())
    assert "private-provider-response" not in caplog.text
    assert "RuntimeError" in caplog.text
    broker.close.assert_called_once()


def test_dispatch_monitoring_failure_does_not_skip_other_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)
    notifications = MagicMock()
    monkeypatch.setattr(command, "dispatch_notifications", notifications)
    monkeypatch.setattr(command, "RETENTION", ())
    for name in (
        "purge_bin",
        "warn_before_purge",
        "publish_outbound_mail",
        "dispatch_epias",
    ):
        monkeypatch.setattr(command, name, MagicMock())
    monkeypatch.setattr(command, "dispatch_method_issues", MagicMock(return_value=PhaseOutcome()))
    monkeypatch.setattr(command, "record_dispatch_phase", MagicMock(side_effect=ConnectionError))
    with pytest.raises(CommandError, match="monitoring"):
        call_command("dispatch")
    notifications.assert_called_once()


def test_dispatch_loop_recovers_after_a_failed_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)
    monkeypatch.setattr(command, "RETENTION", ())
    for name in (
        "purge_bin",
        "warn_before_purge",
        "publish_outbound_mail",
        "dispatch_notifications",
    ):
        monkeypatch.setattr(command, name, MagicMock())
    collection = MagicMock(side_effect=[ConnectionError("private-broker-url"), PhaseOutcome()])
    monkeypatch.setattr(command, "dispatch_method_issues", collection)
    stop_file = tmp_path / "stop"
    cycles = []

    def finish(_: object, **_kwargs: object) -> None:
        cycles.append("finished")
        if len(cycles) == 2:
            stop_file.touch()

    monkeypatch.setattr(command, "dispatch_epias", finish)
    call_command("dispatch", loop=True, poll_seconds=0.001, stop_file=stop_file)
    assert cycles == ["finished", "finished"]
    assert collection.call_count == 2
    broker.close.assert_called_once()


@pytest.mark.django_db(transaction=True)
def test_every_meter_feed_is_swept_at_once_after_a_start_and_then_within_ten_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feeds = {
        MeterCollection.objects.create(
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            eic=f"40W{number:012d}A",
            provider_plant_id=number,
            opened_at=NOW,
        ).pk
        for number in range(1, 13)
    }
    cycles: list[set[int]] = []
    stop_file = tmp_path / "stop"

    def metering_only(*args: Any, **turn: Any) -> list[command.Phase]:
        cycles.append(set())
        if len(cycles) == 21:
            stop_file.touch()
        return [phase for phase in phases(*args, **turn) if phase[0] == "metering"]

    phases = command.phases
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(command, "make_broker", StubBroker)
    monkeypatch.setattr(command, "phases", metering_only)
    monkeypatch.setattr(meter_scheduler, "feeds_missing_projections", lambda swept, _: swept)
    monkeypatch.setattr(meter_scheduler, "reconcile_projections", lambda pk, _: cycles[-1].add(pk))
    call_command("dispatch", loop=True, poll_seconds=0.001, stop_file=stop_file)

    assert cycles[0] == feeds
    assert all(set().union(*cycles[first : first + 10]) == feeds for first in range(1, 12))
    assert max(map(len, cycles[1:])) == 2


def mock_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(command, "make_broker", MagicMock())
    stub_actors(monkeypatch)
    monkeypatch.setattr(command, "dispatch_forward_forecast_updates", MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_background", MagicMock(return_value=0))


def recorded_phases(record: MagicMock) -> dict[str, tuple[str, int | None, int]]:
    return {
        call.args[0]: (call.args[2], call.kwargs["published"], call.kwargs["duration_ms"])
        for call in record.call_args_list
    }


@pytest.mark.parametrize("enabled", [False, True])
def test_link_dispatch_runs_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    links = MagicMock(return_value=1)
    monkeypatch.setattr(command, "dispatch_links", links)
    monkeypatch.setattr(command, "dispatch_dollar_rates", MagicMock(return_value=0))
    actors = register_actors(StubBroker())
    with override_settings(PYRACAST_PLANT_LINKS=enabled):
        result = dict(command.phases(actors, NOW))["background"]()
    assert links.call_count == int(enabled)
    assert result == PhaseOutcome(published=int(enabled))


def test_phase_records_duration_and_published_count(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    isolated_monitoring: MagicMock,
) -> None:
    mock_runtime(monkeypatch)
    monkeypatch.setattr(command, "dispatch_notifications", MagicMock(return_value=3))
    monkeypatch.setattr(
        command, "dispatch_method_issues", MagicMock(return_value=PhaseOutcome(published=4))
    )
    monkeypatch.setattr(command, "dispatch_background", MagicMock(return_value=1))
    monkeypatch.setattr(command, "dispatch_dollar_rates", MagicMock(return_value=0))
    monkeypatch.setattr(command, "purge_bin", MagicMock(return_value={"plants": 4}))
    monkeypatch.setattr(command, "warn_before_purge", MagicMock())
    monkeypatch.setattr(command, "RETENTION", ())
    monkeypatch.setattr(command, "dispatch_epias", MagicMock(return_value=0))
    call_command("dispatch")
    phases = recorded_phases(isolated_monitoring)
    assert {name: values[:2] for name, values in phases.items()} == {
        "notifications": ("", 3),
        "method": ("", 4),
        "retention": ("", None),
        "metering": ("", 0),
        "reconcile": ("", None),
        "background": ("", 1),
        "outage_detection": ("", 0),
    }
    assert all(values[2] >= 0 for values in phases.values())
    finished = [
        record.msg
        for record in pyracast_logs.records
        if isinstance(record.msg, dict) and record.msg.get("event") == "dispatch_phase_finished"
    ]
    assert len(finished) == 7
    assert finished[0]["phase"] == "method"
    assert finished[0]["duration_ms"] >= 0
    assert finished[0]["published"] == 4
    assert finished[0]["error"] == ""
    assert finished[-2]["phase"] == "background"
    assert finished[-2]["duration_ms"] >= 0
    assert finished[-2]["published"] == 1
    assert finished[-2]["error"] == ""


@pytest.mark.parametrize(
    ("failing", "part"),
    [
        ("dispatch_forward_forecast_updates", "forward_updates"),
        ("wake", "kept_pasts"),
        ("dispatch_background", "work"),
        ("dispatch_dollar_rates", "dollar_rates"),
    ],
)
def test_a_lasting_fault_of_other_background_work_does_not_stop_the_weather(
    monkeypatch: pytest.MonkeyPatch,
    isolated_monitoring: MagicMock,
    pyracast_logs: pytest.LogCaptureFixture,
    failing: str,
    part: str,
) -> None:
    mock_runtime(monkeypatch)
    for name in ("dispatch_notifications", "dispatch_epias"):
        monkeypatch.setattr(command, name, MagicMock(return_value=0))
    monkeypatch.setattr(command, "RETENTION", ())
    monkeypatch.setattr(command, "purge_bin", MagicMock())
    monkeypatch.setattr(command, "warn_before_purge", MagicMock())
    work = {
        "dispatch_forward_forecast_updates": MagicMock(return_value=1),
        "dispatch_background": MagicMock(return_value=2),
        "dispatch_centre_run": MagicMock(return_value=0),
        "dispatch_country_run": MagicMock(return_value=4),
        "dispatch_dollar_rates": MagicMock(return_value=8),
    }
    for name, step in work.items():
        monkeypatch.setattr(command, name, step)
    work["wake"] = MagicMock()
    monkeypatch.setattr(past_schedule, "wake", work["wake"])
    work[failing].side_effect = RuntimeError("private detail")
    published = 15 - (work[failing].return_value if failing != "wake" else 0)

    with pytest.raises(CommandError, match="background"):
        call_command("dispatch")

    assert {name for name, step in work.items() if step.call_count != 1} == set()
    assert recorded_phases(isolated_monitoring)["background"][:2] == ("RuntimeError", published)
    told = [record.msg for record in pyracast_logs.records if isinstance(record.msg, dict)]
    assert [line["part"] for line in told if line["event"] == "background_part_failed"] == [part]
    assert "private detail" not in pyracast_logs.text


def test_a_retention_sweep_runs_beside_retention_steps_whose_items_failed(
    monkeypatch: pytest.MonkeyPatch, isolated_monitoring: MagicMock
) -> None:
    mock_runtime(monkeypatch)
    for name in ("dispatch_notifications", "dispatch_epias"):
        monkeypatch.setattr(command, name, MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_method_issues", MagicMock(return_value=PhaseOutcome()))
    monkeypatch.setattr(command, "purge_bin", MagicMock(side_effect=ItemsFailedError(1)))
    monkeypatch.setattr(command, "warn_before_purge", MagicMock())
    sweep = MagicMock(return_value=0)
    monkeypatch.setattr(
        command,
        "RETENTION",
        (
            Retention("failing", timedelta(0), MagicMock(side_effect=ItemsFailedError(2))),
            Retention("later", timedelta(0), sweep),
        ),
    )

    with pytest.raises(CommandError, match="retention"):
        call_command("dispatch")

    sweep.assert_called_once()
    assert recorded_phases(isolated_monitoring)["retention"][:2] == ("items_failed:3", None)


def test_mail_is_published_between_dispatch_cycles_and_a_failure_does_not_end_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(command, "MAIL_TICK_SECONDS", 0.001)
    calls: list[int] = []

    def published() -> int:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("private-broker-url")
        return 1

    shutdown = ShutdownRequest(tmp_path / "stop")

    assert not command._wait_publishing_mail(shutdown, 0.05, published)

    assert len(calls) >= 2
    assert "mail_publication_failed" in pyracast_logs.text
    assert "private-broker-url" not in pyracast_logs.text
    (tmp_path / "stop").touch()
    assert command._wait_publishing_mail(shutdown, 60, published)


@pytest.mark.parametrize(
    ("failure", "notifications_error", "method_error"),
    [
        (ItemsFailedError(2), "items_failed:2", "method_points_failed:2"),
        (RuntimeError("private scheduling detail"), "RuntimeError", "RuntimeError"),
    ],
)
def test_a_scheduling_failure_keeps_the_published_count_on_the_phase_record(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    isolated_monitoring: MagicMock,
    failure: Exception,
    notifications_error: str,
    method_error: str,
) -> None:
    from pyracast.background import failures
    from pyracast.method_forecasts import scheduler as method_scheduler
    from pyracast.notifications import runtime as notification_runtime

    monkeypatch.setattr(failures, "close_old_connections", MagicMock())
    monkeypatch.setattr(command, "close_old_connections", MagicMock())
    monkeypatch.setattr(method_scheduler, "close_old_connections", MagicMock())

    monkeypatch.setattr(notification_runtime, "publish_outbound_mail", MagicMock(return_value=1))
    monkeypatch.setattr(notification_runtime, "enqueue_due", MagicMock(side_effect=failure))
    monkeypatch.setattr(
        notification_runtime, "pending_notification_ids", MagicMock(return_value=[11, 12])
    )
    reminder_actor = MagicMock()
    reminder_actor.broker = None
    assert command._run_phase(
        "notifications",
        command._published(
            lambda: notification_runtime.dispatch_notifications(reminder_actor, MagicMock(), NOW)
        ),
    ) == ["notifications"]

    monkeypatch.setattr(method_scheduler, "reconcile_weather_availability", MagicMock())
    monkeypatch.setattr(method_scheduler, "sweep_expired_weather_claims", MagicMock())
    monkeypatch.setattr(
        method_scheduler, "schedule_morning_opportunities", MagicMock(side_effect=failure)
    )
    monkeypatch.setattr(
        method_scheduler, "pending_morning_opportunity_ids", MagicMock(return_value=[21, 22])
    )
    monkeypatch.setattr(method_scheduler, "_schedule_enrolled", MagicMock())
    monkeypatch.setattr(method_scheduler, "pending_method_job_ids", MagicMock(return_value=[]))
    weather_actor = MagicMock()
    weather_actor.broker = None
    method_actor = MagicMock()
    method_actor.broker = None
    assert command._run_phase(
        "method",
        lambda: method_scheduler.dispatch_method_issues(weather_actor, method_actor, NOW),
    ) == ["method"]

    assert {name: values[:2] for name, values in recorded_phases(isolated_monitoring).items()} == {
        "notifications": (notifications_error, 3),
        "method": (method_error, 2),
    }
    assert "private scheduling detail" not in pyracast_logs.text


def test_a_failed_stop_dispatch_is_the_outage_phases_error(monkeypatch: pytest.MonkeyPatch) -> None:
    judge = MagicMock(side_effect=ValueError)
    monkeypatch.setattr(command, "dispatch_stop_judgements", judge)
    actors = register_actors(StubBroker())

    result = dict(command.phases(actors, NOW))["outage_detection"]()

    judge.assert_called_once_with(actors["judge_stops"], now=NOW)
    assert (result.published, result.error) == (0, "ValueError")


@pytest.mark.django_db(transaction=True)
def test_dispatch_notifications_renews_a_broken_connection_before_publishing_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from django.db import OperationalError, connection
    from dramatiq.brokers.stub import StubBroker

    from pyracast.accounts.mail_intents import enqueue_mail
    from pyracast.accounts.models import OutboundMailKind
    from pyracast.notifications import runtime as notification_runtime
    from pyracast.orchestration.kinds import OUTBOUND_MAIL, REMINDER

    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "holder@example.com",
        language="en",
        code="123456",
        now=NOW,
        expires_at=NOW + timedelta(minutes=5),
    )

    def terminate_session(_now: object) -> list[int]:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(pg_backend_pid())")
        return []

    monkeypatch.setattr(notification_runtime, "datetime", SimpleNamespace(now=lambda _: NOW))
    monkeypatch.setattr(notification_runtime, "enqueue_due", lambda _now: [])
    monkeypatch.setattr(notification_runtime, "pending_notification_ids", terminate_session)
    broker = StubBroker()
    try:
        reminder_actor = REMINDER.make_actor(broker)
        mail_actor = OUTBOUND_MAIL.make_actor(broker)
        with pytest.raises(OperationalError):
            notification_runtime.dispatch_notifications(reminder_actor, mail_actor, NOW)
        assert broker.queues[mail_actor.queue_name].qsize() == 1
    finally:
        broker.close()


def test_dispatch_notifications_logs_both_errors_when_both_mail_steps_fail(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    from pyracast.notifications import runtime as notification_runtime

    monkeypatch.setattr(
        notification_runtime, "enqueue_due", MagicMock(side_effect=RuntimeError("first failure"))
    )
    monkeypatch.setattr(
        notification_runtime, "pending_notification_ids", MagicMock(return_value=[])
    )
    monkeypatch.setattr(
        notification_runtime,
        "publish_outbound_mail",
        MagicMock(side_effect=ValueError("second failure")),
    )
    actor = MagicMock()
    actor.broker = None
    with pytest.raises(RuntimeError, match="first failure"):
        notification_runtime.dispatch_notifications(actor, MagicMock(), NOW)
    error_types = {
        record.msg.get("error_type")
        for record in pyracast_logs.records
        if isinstance(record.msg, dict)
    }
    assert {"RuntimeError", "ValueError"} <= error_types
