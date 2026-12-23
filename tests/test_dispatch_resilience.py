import logging
import re
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.core.management import CommandError, call_command
from django.db import OperationalError
from django.db.models import Q
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.background.failures import ItemsFailedError, PhaseOutcome
from pyracast.forecasts import runtime, scheduler
from pyracast.forecasts.scheduler import CollectionSchedulingError
from pyracast.metering import scheduler as meter_scheduler
from pyracast.metering.models import EpiasSourceKind, MeterCollection
from pyracast.method_forecasts.scheduler import awaiting_method_issue
from pyracast.orchestration import dispatcher as command
from pyracast.orchestration.kinds import register_actors
from pyracast.retention import Retention
from pyracast.shutdown import ShutdownRequest
from tests.support.domain import NOW, make_system
from tests.support.kinds import stub_actors


@pytest.fixture(autouse=True)
def no_restore_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """These dispatcher runs stub the database, which holds no restore hold."""
    monkeypatch.setattr("pyracast.orchestration.dispatcher.standing_hold", lambda: None)


@pytest.fixture(autouse=True)
def isolated_outage_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(command, "check_open_stops", MagicMock())
    monkeypatch.setattr(command, "dispatch_stop_judgements", MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_outage_detection", MagicMock(return_value=0))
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
        "purge_expired",
        "dispatch_access_probe",
        "dispatch_collections",
        "dispatch_calibrations",
        "dispatch_epias",
    ],
)
def test_dispatch_failure_does_not_suppress_email_and_one_shot_reports_failure(
    failed_phase: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broker = MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)
    monkeypatch.setattr(command, "dispatch_revalidations", MagicMock(return_value=0))
    monkeypatch.setattr(command, "RETENTION", ())
    operations = {}
    for name in (
        "purge_expired",
        "dispatch_access_probe",
        "dispatch_collections",
        "dispatch_calibrations",
        "dispatch_notifications",
        "dispatch_epias",
    ):
        operations[name] = MagicMock()
        monkeypatch.setattr(command, name, operations[name])
    operations["dispatch_access_probe"].return_value = 0
    operations["dispatch_collections"].return_value = PhaseOutcome()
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
    monkeypatch.setattr(command, "dispatch_revalidations", MagicMock(return_value=0))
    notifications = MagicMock()
    monkeypatch.setattr(command, "dispatch_notifications", notifications)
    monkeypatch.setattr(command, "RETENTION", ())
    for name in (
        "purge_expired",
        "warn_before_purge",
        "publish_outbound_mail",
        "dispatch_calibrations",
        "dispatch_epias",
    ):
        monkeypatch.setattr(command, name, MagicMock())
    monkeypatch.setattr(command, "dispatch_collections", MagicMock(return_value=PhaseOutcome()))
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
    monkeypatch.setattr(command, "dispatch_revalidations", MagicMock(return_value=0))
    monkeypatch.setattr(command, "RETENTION", ())
    for name in (
        "purge_expired",
        "warn_before_purge",
        "publish_outbound_mail",
        "dispatch_calibrations",
        "dispatch_notifications",
    ):
        monkeypatch.setattr(command, name, MagicMock())
    collection = MagicMock(side_effect=[ConnectionError("private-broker-url"), PhaseOutcome()])
    monkeypatch.setattr(command, "dispatch_collections", collection)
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
    monkeypatch.setattr(meter_scheduler, "reconcile_projections", lambda pk, _: cycles[-1].add(pk))
    call_command("dispatch", loop=True, poll_seconds=0.001, stop_file=stop_file)

    assert cycles[0] == feeds
    assert all(set().union(*cycles[first : first + 10]) == feeds for first in range(1, 12))
    assert max(map(len, cycles[1:])) == 2


def mock_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(command, "make_broker", MagicMock())
    stub_actors(monkeypatch)
    monkeypatch.setattr(command, "dispatch_revalidations", MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_forward_forecast_updates", MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_background", MagicMock(return_value=0))


def recorded_phases(record: MagicMock) -> dict[str, tuple[str, int | None, int]]:
    return {
        call.args[0]: (call.args[2], call.kwargs["published"], call.kwargs["duration_ms"])
        for call in record.call_args_list
    }


def test_phase_records_duration_and_published_count(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    isolated_monitoring: MagicMock,
) -> None:
    mock_runtime(monkeypatch)
    monkeypatch.setattr(command, "dispatch_notifications", MagicMock(return_value=3))
    monkeypatch.setattr(
        command, "dispatch_collections", MagicMock(return_value=PhaseOutcome(published=2))
    )
    monkeypatch.setattr(
        command, "dispatch_method_issues", MagicMock(return_value=PhaseOutcome(published=4))
    )
    monkeypatch.setattr(command, "dispatch_background", MagicMock(return_value=1))
    monkeypatch.setattr(command, "dispatch_calibrations", MagicMock(return_value=1))
    monkeypatch.setattr(command, "purge_expired", MagicMock(return_value={"plants": 4}))
    monkeypatch.setattr(command, "warn_before_purge", MagicMock())
    monkeypatch.setattr(command, "RETENTION", ())
    monkeypatch.setattr(command, "dispatch_epias", MagicMock(return_value=0))
    call_command("dispatch")
    phases = recorded_phases(isolated_monitoring)
    assert {name: values[:2] for name, values in phases.items()} == {
        "notifications": ("", 3),
        "collection": ("", 2),
        "method": ("", 4),
        "calibration": ("", 1),
        "retention": ("", None),
        "metering": ("", 0),
        "reconcile": ("", None),
        "background": ("", 1),
        "outage_detection": ("", 0),
    }
    assert all(values[2] >= 0 for values in phases.values())
    finished = [
        record.getMessage()
        for record in pyracast_logs.records
        if record.getMessage().startswith("dispatch_phase_finished")
    ]
    assert len(finished) == 9
    assert re.fullmatch(
        r"dispatch_phase_finished phase=method duration_ms=\d+ published=4 error=", finished[0]
    )
    assert re.fullmatch(
        r"dispatch_phase_finished phase=background duration_ms=\d+ published=1 error=",
        finished[-2],
    )


def test_a_retention_sweep_runs_beside_retention_steps_whose_items_failed(
    monkeypatch: pytest.MonkeyPatch, isolated_monitoring: MagicMock
) -> None:
    mock_runtime(monkeypatch)
    for name in ("dispatch_notifications", "dispatch_calibrations", "dispatch_epias"):
        monkeypatch.setattr(command, name, MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_collections", MagicMock(return_value=PhaseOutcome()))
    monkeypatch.setattr(command, "purge_expired", MagicMock(side_effect=ItemsFailedError(1)))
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


@pytest.mark.django_db(transaction=True)
def test_collection_scheduling_failure_records_region_count_and_published_jobs(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    isolated_monitoring: MagicMock,
) -> None:
    make_system(approved=True)
    mock_runtime(monkeypatch)

    def contended(*args: object) -> list[int]:
        raise OperationalError("private lock detail")

    monkeypatch.setattr(scheduler, "_enqueue_region", contended)
    monkeypatch.setattr(runtime, "pending_job_ids", MagicMock(return_value=[11, 19]))
    for name in ("dispatch_notifications", "dispatch_calibrations", "dispatch_epias"):
        monkeypatch.setattr(command, name, MagicMock(return_value=0))
    monkeypatch.setattr(command, "purge_expired", MagicMock(return_value={}))
    monkeypatch.setattr(command, "RETENTION", ())
    with pytest.raises(CommandError, match="collection"):
        call_command("dispatch")
    assert recorded_phases(isolated_monitoring)["collection"][:2] == (
        "collection_regions_failed:1",
        2,
    )
    assert "private lock detail" not in pyracast_logs.text


@pytest.mark.parametrize(
    ("scheduling", "error"),
    [
        (CollectionSchedulingError([4, 8]), "collection_regions_failed:2"),
        (None, "ConnectionError"),
    ],
)
def test_collection_keeps_its_first_cause_when_publishing_fails(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    scheduling: Exception | None,
    error: str,
) -> None:
    monkeypatch.setattr(runtime, "enqueue_due", MagicMock(side_effect=scheduling))
    monkeypatch.setattr(runtime, "pending_job_ids", MagicMock(return_value=[11, 19]))
    monkeypatch.setattr(runtime, "defer_held_back_jobs", MagicMock())
    monkeypatch.setattr(runtime, "close_old_connections", MagicMock())
    actor = MagicMock()
    actor.send.side_effect = [None, ConnectionError("private-broker-url")]
    assert runtime.dispatch_collections(
        actor, NOW, held_back=awaiting_method_issue
    ) == PhaseOutcome(published=1, error=error)
    assert "collection_publish_failed published=1 error_type=ConnectionError" in pyracast_logs.text
    assert "private-broker-url" not in pyracast_logs.text


@pytest.mark.parametrize(
    ("scheduling", "error"),
    [
        (None, "OperationalError"),
        (CollectionSchedulingError([4, 8]), "collection_regions_failed:2"),
    ],
)
def test_a_failed_collection_hold_is_recorded_and_publication_goes_on(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    scheduling: Exception | None,
    error: str,
) -> None:
    hold = Q(pk=-1)
    monkeypatch.setattr(runtime, "enqueue_due", MagicMock(side_effect=scheduling))
    defer = MagicMock(side_effect=OperationalError("private lock detail"))
    monkeypatch.setattr(runtime, "defer_held_back_jobs", defer)
    pending = MagicMock(return_value=[11, 19])
    monkeypatch.setattr(runtime, "pending_job_ids", pending)
    reset = MagicMock()
    monkeypatch.setattr(runtime, "close_old_connections", reset)
    actor = MagicMock()

    assert runtime.dispatch_collections(actor, NOW, held_back=lambda _: hold) == PhaseOutcome(
        published=2, error=error
    )

    assert [call.args for call in actor.send.call_args_list] == [(11,), (19,)]
    assert reset.call_count == (1 if scheduling is None else 2)
    assert "collection_hold_failed error_type=OperationalError" in pyracast_logs.text
    assert "private lock detail" not in pyracast_logs.text
    defer.assert_called_once_with(NOW, hold)
    assert pending.call_args.kwargs["held_back"] is hold


def test_a_full_collection_queue_still_records_the_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    hold = Q(pk=-1)
    monkeypatch.setattr(runtime, "enqueue_due", MagicMock())
    monkeypatch.setattr(runtime, "queue_full", MagicMock(return_value=True))
    defer = MagicMock(return_value=2)
    monkeypatch.setattr(runtime, "defer_held_back_jobs", defer)
    pending = MagicMock()
    monkeypatch.setattr(runtime, "pending_job_ids", pending)
    actor = MagicMock()

    assert runtime.dispatch_collections(actor, NOW, held_back=lambda _: hold) == PhaseOutcome(
        published=0
    )

    defer.assert_called_once_with(NOW, hold)
    pending.assert_not_called()
    actor.send.assert_not_called()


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
    monkeypatch.setattr(method_scheduler, "_schedule_shadow", MagicMock())
    monkeypatch.setattr(method_scheduler, "pending_shadow_job_ids", MagicMock(return_value=[]))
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


@pytest.mark.parametrize("failed", [("judgement",), ("detection",), ("judgement", "detection")])
def test_outage_phase_isolates_its_independent_dispatchers(
    failed: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    actors = register_actors(StubBroker())
    judge = MagicMock(return_value=2, side_effect=ValueError if "judgement" in failed else None)
    detector = MagicMock(
        return_value=3, side_effect=RuntimeError if "detection" in failed else None
    )
    monkeypatch.setattr(command, "dispatch_stop_judgements", judge)
    monkeypatch.setattr(command, "dispatch_outage_detection", detector)

    result = dict(command.phases(actors, NOW))["outage_detection"]()

    judge.assert_called_once_with(actors["judge_stops"], now=NOW)
    detector.assert_called_once_with(actors["detect_outages"], now=NOW)
    assert result.published == (0 if "judgement" in failed else 2) + (
        0 if "detection" in failed else 3
    )
    assert result.error == ("ValueError" if "judgement" in failed else "RuntimeError")
