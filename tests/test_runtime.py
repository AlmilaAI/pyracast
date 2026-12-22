import signal
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from django.conf import LazySettings
from django.core.management import CommandError, call_command
from django.db.models import Q
from dramatiq import Worker
from dramatiq.brokers.stub import StubBroker

from pyracast.background import broker as broker_module
from pyracast.background.failures import PhaseOutcome
from pyracast.forecasts import runtime
from pyracast.forecasts.models import CollectionJob, ForecastResult, RequestAttempt
from pyracast.method_forecasts.background_admission import BackgroundKind, CycleAdmission
from pyracast.method_forecasts.scheduler import awaiting_method_issue
from pyracast.orchestration.kinds import COLLECTION
from pyracast.retention import SWEEP_BATCH, Retention
from pyracast.shutdown import ShutdownRequest
from tests.support.domain import NOW, make_system
from tests.support.kinds import stub_actors


@pytest.fixture(autouse=True)
def no_restore_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """These dispatcher runs stub the database, which holds no restore hold."""
    monkeypatch.setattr("pyracast.orchestration.dispatcher.standing_hold", lambda: None)


@pytest.fixture(autouse=True)
def isolated_dispatch_monitoring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pyracast.orchestration.dispatcher.record_dispatch_phase", MagicMock())
    monkeypatch.setattr(
        "pyracast.orchestration.dispatcher.dispatch_background", MagicMock(return_value=0)
    )
    monkeypatch.setattr(
        "pyracast.orchestration.dispatcher.dispatch_forward_forecast_updates",
        MagicMock(return_value=0),
    )
    monkeypatch.setattr(
        "pyracast.orchestration.dispatcher.reconcile", MagicMock(return_value=PhaseOutcome())
    )
    monkeypatch.setattr(
        "pyracast.orchestration.dispatcher.dispatch_stop_judgements", MagicMock(return_value=0)
    )
    monkeypatch.setattr(
        "pyracast.orchestration.dispatcher.dispatch_outage_detection", MagicMock(return_value=0)
    )
    monkeypatch.setattr(
        "pyracast.orchestration.dispatcher.dispatch_outage_shadow", MagicMock(return_value=0)
    )


@pytest.mark.django_db(transaction=True)
def test_stub_queue_duplicate_delivery_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    make_system(approved=True)
    job = CollectionJob.objects.get()
    monkeypatch.setattr(
        runtime, "datetime", MagicMock(now=MagicMock(return_value=job.scheduled_for))
    )
    broker = StubBroker()
    actor = COLLECTION.make_actor(broker)
    worker = Worker(broker, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        actor.send(job.pk)
        actor.send(job.pk)
        broker.join(actor.queue_name, timeout=10000, fail_fast=True)
        worker.join()
    finally:
        worker.stop()
        broker.close()
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert ForecastResult.objects.filter(snapshot__job=job).count() == 1
    assert RequestAttempt.objects.filter(job=job).count() == 1


def test_dispatch_schedules_before_sending_and_repeats_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled = MagicMock()
    pending = MagicMock(return_value=[3, 5])
    monkeypatch.setattr(runtime, "enqueue_due", scheduled)
    monkeypatch.setattr(runtime, "pending_job_ids", pending)
    monkeypatch.setattr(runtime, "defer_held_back_jobs", MagicMock())
    broker = StubBroker()
    actor = COLLECTION.make_actor(broker)
    hold = MagicMock(return_value=Q(pk=0))
    assert runtime.dispatch_collections(actor, NOW, held_back=hold) == PhaseOutcome(published=2)
    assert runtime.dispatch_collections(actor, NOW, held_back=hold) == PhaseOutcome(published=2)
    assert broker.queues[actor.queue_name].qsize() == 4
    assert scheduled.call_count == 2
    assert pending.call_args.args == scheduled.call_args.args
    assert pending.call_args.kwargs == {"held_back": hold.return_value}
    assert hold.call_args.args == (NOW,)


def test_rabbitmq_broker_configuration(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    constructor = MagicMock()
    monkeypatch.setattr(broker_module, "RabbitmqBroker", constructor)
    settings.PYRACAST_RABBITMQ_URL = "amqp://example.invalid/test"
    broker_module.make_broker()
    parameters = parse_qs(urlsplit(constructor.call_args.kwargs["url"]).query)
    assert parameters == {
        "socket_timeout": ["5"],
        "stack_timeout": ["10"],
        "blocked_connection_timeout": ["10"],
        "heartbeat": ["30"],
        "connection_attempts": ["1"],
    }
    assert constructor.call_args.kwargs["confirm_delivery"] is True


def test_rabbitmq_failover_urls_preserve_explicit_parameters(settings: LazySettings) -> None:
    settings.PYRACAST_RABBITMQ_URL = (
        "amqp://node1.invalid/?heartbeat=60;amqp://node2.invalid/?socket_timeout=8"
    )
    broker = broker_module.make_broker()
    first, second = broker.parameters
    assert first.host == "node1.invalid"
    assert first.heartbeat == 60
    assert first.socket_timeout == 5
    assert second.host == "node2.invalid"
    assert second.socket_timeout == 8
    assert second.blocked_connection_timeout == 10
    broker.close()


def test_dispatch_command_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.orchestration import dispatcher as command

    broker, actor, purge, sweep = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    send = MagicMock(return_value=PhaseOutcome())
    moment = datetime(2026, 11, 19, 3, 0, tzinfo=UTC)
    monkeypatch.setattr(command, "timezone", SimpleNamespace(now=lambda: moment))
    monkeypatch.setattr(command, "purge_expired", purge)
    monkeypatch.setattr(command, "warn_before_purge", MagicMock())
    sweep.return_value = 0
    monkeypatch.setattr(command, "RETENTION", (Retention("rows", timedelta(days=7), sweep),))
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    monkeypatch.setattr(command, "dispatch_collections", send)
    revalidation_actor, send_revalidations = MagicMock(), MagicMock(return_value=0)
    monkeypatch.setattr(command, "dispatch_revalidations", send_revalidations)
    calibration_actor, send_calibrations = MagicMock(), MagicMock()
    monkeypatch.setattr(command, "dispatch_calibrations", send_calibrations)
    notification_actor, send_notifications = MagicMock(), MagicMock()
    mail_actor = MagicMock()
    monkeypatch.setattr(command, "dispatch_notifications", send_notifications)
    meter_actor = MagicMock()
    epias_actor, send_epias = MagicMock(), MagicMock()
    monkeypatch.setattr(command, "dispatch_epias", send_epias)
    morning_actor = MagicMock()
    method_actor, send_method_issues = MagicMock(), MagicMock(return_value=PhaseOutcome())
    monkeypatch.setattr(command, "dispatch_method_issues", send_method_issues)
    import_actor = MagicMock()
    retrospective_actor, weather_actor = MagicMock(), MagicMock()
    forward_update_actor, background_update_actor = MagicMock(), MagicMock()
    send_forward_updates = MagicMock(return_value=0)
    send_background = MagicMock(return_value=0)
    reconcile = MagicMock(return_value=PhaseOutcome())
    monkeypatch.setattr(command, "dispatch_forward_forecast_updates", send_forward_updates)
    monkeypatch.setattr(command, "dispatch_background", send_background)
    monkeypatch.setattr(command, "reconcile", reconcile)
    outage_actor, shadow_actor = MagicMock(), MagicMock()
    publish_outages, publish_shadow = MagicMock(return_value=0), MagicMock(return_value=0)
    check_stops = MagicMock()
    monkeypatch.setattr(command, "check_open_stops", check_stops)
    monkeypatch.setattr(command, "dispatch_stop_judgements", MagicMock(return_value=0))
    monkeypatch.setattr(command, "dispatch_outage_detection", publish_outages)
    monkeypatch.setattr(command, "dispatch_outage_shadow", publish_shadow)
    stub_actors(
        monkeypatch,
        collect_forecast=lambda _: actor,
        calibrate_plant=lambda _: calibration_actor,
        send_forecast_reminder=lambda _: notification_actor,
        send_outbound_mail=lambda _: mail_actor,
        collect_epias=lambda _: epias_actor,
        acquire_meter_period=lambda _: meter_actor,
        revalidate_provider_account=lambda _: revalidation_actor,
        collect_morning_weather=lambda _: morning_actor,
        issue_method_forecast=lambda _: method_actor,
        compute_retrospective_unit=lambda _: retrospective_actor,
        import_production_history=lambda _: import_actor,
        deliver_weather_feed=lambda _: weather_actor,
        update_forecast_forward=lambda _: forward_update_actor,
        update_forecast_background=lambda _: background_update_actor,
        judge_stops=lambda _: MagicMock(),
        detect_outages=lambda _: outage_actor,
        evaluate_outage_shadow=lambda _: shadow_actor,
    )
    call_command("dispatch")
    purge.assert_called_once_with(moment)
    sweep.assert_called_once_with(moment - timedelta(days=7), SWEEP_BATCH)
    send.assert_called_once_with(actor, now=moment, held_back=awaiting_method_issue)
    send_revalidations.assert_called_once_with(revalidation_actor)
    send_calibrations.assert_called_once_with(calibration_actor)
    send_notifications.assert_called_once_with(notification_actor, mail_actor, now=moment)
    send_epias.assert_called_once()
    assert send_epias.call_args.args[0]["collect_epias"] is epias_actor
    assert send_epias.call_args.args[0]["acquire_meter_period"] is meter_actor
    admission = send_epias.call_args.kwargs["admission"]
    assert isinstance(admission, CycleAdmission)
    assert send_epias.call_args.kwargs == {
        "now": moment,
        "admission": admission,
        "sweep_turn": None,
    }
    send_method_issues.assert_called_once_with(morning_actor, method_actor, now=moment)
    reconcile.assert_called_once_with(moment, admission=admission)
    send_forward_updates.assert_called_once_with(
        forward_update_actor, now=moment, admission=admission
    )
    send_background.assert_called_once_with(
        {
            BackgroundKind.PRODUCTION_IMPORT: import_actor,
            BackgroundKind.WEATHER: weather_actor,
            BackgroundKind.PRODUCTION: meter_actor,
            BackgroundKind.FORECAST_UPDATE: background_update_actor,
            BackgroundKind.PAST_DAY: retrospective_actor,
        },
        admission=admission,
    )
    check_stops.assert_called_once_with(moment)
    publish_outages.assert_called_once_with(outage_actor, now=moment)
    publish_shadow.assert_called_once_with(shadow_actor, now=moment)

    broker.close.assert_called_once()
    with pytest.raises(CommandError, match="positive"):
        call_command("dispatch", poll_seconds=0)
    monkeypatch.setattr(ShutdownRequest, "wait", MagicMock(side_effect=KeyboardInterrupt))
    call_command("dispatch", loop=True, poll_seconds=1)
    assert send.call_count == 2
    assert purge.call_count == 2
    assert send_calibrations.call_count == 2
    assert send_notifications.call_count == 2
    assert send_epias.call_count == 2
    assert send_method_issues.call_count == 2
    assert reconcile.call_count == 2
    second_admission = send_epias.call_args.kwargs["admission"]
    assert isinstance(second_admission, CycleAdmission)
    assert second_admission is not admission
    assert send_epias.call_args.kwargs == {
        "now": moment,
        "admission": second_admission,
        "sweep_turn": None,
    }
    assert reconcile.call_args.kwargs == {"admission": second_admission}
    assert send_background.call_count == 2
    assert publish_outages.call_count == 2
    assert publish_shadow.call_count == 2
    assert broker.close.call_count == 2


def test_worker_command_stops_on_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.orchestration.management.commands import worker as command

    broker, actor, worker = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    calibration_registration = MagicMock()
    notification_registration = MagicMock()
    mail_registration = MagicMock()
    epias_registration = MagicMock()
    revalidation_registration = MagicMock()
    method_registration = MagicMock()
    retrospective_registration, weather_registration = MagicMock(), MagicMock()
    outages_registration, shadow_registration = MagicMock(), MagicMock()
    stub_actors(
        monkeypatch,
        collect_forecast=lambda _: actor,
        calibrate_plant=calibration_registration,
        send_forecast_reminder=notification_registration,
        send_outbound_mail=mail_registration,
        collect_epias=epias_registration,
        revalidate_provider_account=revalidation_registration,
        issue_method_forecast=method_registration,
        compute_retrospective_unit=retrospective_registration,
        import_production_history=MagicMock(),
        deliver_weather_feed=weather_registration,
        judge_stops=MagicMock(),
        detect_outages=outages_registration,
        evaluate_outage_shadow=shadow_registration,
    )
    create_worker = MagicMock(return_value=worker)
    monkeypatch.setattr(command, "Worker", create_worker)
    monkeypatch.setattr(ShutdownRequest, "wait", MagicMock(side_effect=KeyboardInterrupt))
    call_command("worker", threads=2)
    create_worker.assert_called_once_with(
        broker,
        worker_threads=2,
        queues={"default", "calibration", "epias", "method", "retrospective", "outages"},
    )
    calibration_registration.assert_called_once_with(broker)
    notification_registration.assert_called_once_with(broker)
    mail_registration.assert_called_once_with(broker)
    epias_registration.assert_called_once_with(broker)
    revalidation_registration.assert_called_once_with(broker)
    method_registration.assert_called_once_with(broker)
    retrospective_registration.assert_called_once_with(broker)
    weather_registration.assert_called_once_with(broker)
    outages_registration.assert_called_once_with(broker)
    shadow_registration.assert_called_once_with(broker)
    worker.start.assert_called_once()
    worker.stop.assert_called_once()
    broker.close.assert_called_once()
    with pytest.raises(CommandError, match="positive"):
        call_command("worker", threads=0)


def test_notification_worker_consumes_only_its_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.orchestration.management.commands import worker as command

    broker, worker = MagicMock(), MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)
    constructor = MagicMock(return_value=worker)
    monkeypatch.setattr(command, "Worker", constructor)
    monkeypatch.setattr(ShutdownRequest, "wait", MagicMock(side_effect=KeyboardInterrupt))
    call_command("worker", threads=2, queues=["notifications"])
    constructor.assert_called_once_with(broker, worker_threads=2, queues={"notifications"})
    worker.stop.assert_called_once()


@pytest.mark.parametrize("command_name", ["worker", "dispatch"])
def test_commands_handle_termination_and_restore_previous_handlers(
    command_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.orchestration import dispatcher as dispatch
    from pyracast.orchestration.management.commands import worker

    command = worker if command_name == "worker" else dispatch
    broker = MagicMock()
    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)

    def terminate(*_: object, **__: object) -> None:
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)

    if command_name == "worker":
        instance = MagicMock()
        instance.start.side_effect = terminate
        instance.stop.side_effect = terminate
        monkeypatch.setattr(command, "Worker", lambda *args, **kwargs: instance)
        call_command(command_name)
        instance.stop.assert_called_once()
    else:
        monkeypatch.setattr(command, "purge_expired", terminate)
        monkeypatch.setattr(command, "warn_before_purge", MagicMock())
        monkeypatch.setattr(command, "RETENTION", ())
        for operation in (
            "dispatch_collections",
            "dispatch_calibrations",
            "dispatch_notifications",
            "dispatch_epias",
        ):
            monkeypatch.setattr(command, operation, MagicMock())
        call_command(command_name, loop=True, poll_seconds=60)

    broker.close.assert_called_once()
    assert signal.getsignal(signal.SIGTERM) == previous


def test_worker_command_closes_broker_when_stopping_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.orchestration.management.commands import worker as command

    broker, worker = MagicMock(), MagicMock()
    worker.start.side_effect = KeyboardInterrupt
    worker.stop.side_effect = RuntimeError("shutdown failed")
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    monkeypatch.setattr(command, "Worker", lambda *args, **kwargs: worker)
    stub_actors(monkeypatch)

    with pytest.raises(RuntimeError, match="shutdown failed"):
        call_command("worker")

    broker.close.assert_called_once()


@pytest.mark.parametrize("interval", [float("nan"), float("inf"), -float("inf")])
def test_dispatch_rejects_nonfinite_poll_interval(interval: float) -> None:
    with pytest.raises(CommandError, match="positive and finite"):
        call_command("dispatch", poll_seconds=interval)


def test_dispatch_does_not_start_cycle_after_shutdown_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.orchestration import dispatcher as command

    broker, purge = MagicMock(), MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    monkeypatch.setattr(command, "purge_expired", purge)

    def finish_registration(_: object) -> None:
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)

    stub_actors(monkeypatch, collect_epias=finish_registration)

    call_command("dispatch", loop=True)

    purge.assert_not_called()
    broker.close.assert_called_once()


@pytest.mark.parametrize("command_name", ["worker", "dispatch"])
def test_existing_stop_file_prevents_command_startup(
    command_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.orchestration import dispatcher as dispatch
    from pyracast.orchestration.management.commands import worker

    command = worker if command_name == "worker" else dispatch
    stop_file = tmp_path / "stop"
    stop_file.touch()
    broker = MagicMock()
    monkeypatch.setattr(command, "make_broker", broker)

    call_command(command_name, stop_file=stop_file)

    broker.assert_not_called()


def test_dispatch_repeats_after_poll_timeout_until_stop_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.orchestration import dispatcher as command

    broker = MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)
    monkeypatch.setattr(command, "RETENTION", ())
    for operation in (
        "purge_expired",
        "warn_before_purge",
        "publish_outbound_mail",
        "dispatch_collections",
        "dispatch_calibrations",
        "dispatch_notifications",
    ):
        monkeypatch.setattr(command, operation, MagicMock())
    stop_file = tmp_path / "stop"
    cycles: list[str] = []

    def finish_cycle(_: object, **_kwargs: object) -> None:
        cycles.append("completed")
        if len(cycles) == 2:
            stop_file.touch()

    monkeypatch.setattr(command, "dispatch_epias", finish_cycle)

    call_command("dispatch", loop=True, poll_seconds=0.001, stop_file=stop_file)

    assert cycles == ["completed", "completed"]
    broker.close.assert_called_once()
