import contextlib
import logging
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import dramatiq
import pytest
from django.conf import LazySettings
from django.core.checks import run_checks
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from dramatiq import Actor, Broker
from dramatiq.brokers.rabbitmq import RabbitmqBroker
from dramatiq.brokers.stub import StubBroker
from dramatiq.middleware.time_limit import TimeLimitExceeded

from pyracast.background import broker as broker_module
from pyracast.background.failures import (
    PhaseOutcome,
    queue_depth,
    queue_full,
    queued_messages,
)
from pyracast.forecasts import runtime
from pyracast.method_forecasts.scheduler import awaiting_method_issue
from pyracast.notifications.runtime import dispatch_notifications, publish_outbound_mail
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import (
    CALIBRATION,
    COLLECTION,
    METERING,
    METHOD_ISSUE,
    OUTBOUND_MAIL,
    REMINDER,
    WORKER_QUEUES,
    register_actors,
)
from pyracast.orchestration.management.commands import worker as command
from pyracast.plants.runtime import dispatch_calibrations
from pyracast.shutdown import ShutdownRequest
from tests.support.domain import NOW
from tests.support.kinds import stub_actors
from tests.support.rabbitmq import FakeRabbitmq, install_fake_rabbitmq


def test_the_shared_worker_consumes_live_and_past_day_forecast_jobs() -> None:
    assert "method" in WORKER_QUEUES
    actors = register_actors(StubBroker())
    assert actors["issue_method_forecast"].queue_name == "method"
    assert "retrospective" in WORKER_QUEUES
    assert actors["compute_retrospective_unit"].queue_name == "retrospective"
    assert "outages" in WORKER_QUEUES
    assert actors["judge_stops"].queue_name == "outages"


def test_the_worker_arms_each_actor_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = StubBroker()
    interrupted = threading.Event()

    def overrun() -> None:
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                time.sleep(0.01)
        except TimeLimitExceeded:
            interrupted.set()
            raise

    def register(target: Broker) -> None:
        dramatiq.actor(broker=target, actor_name="overrun", time_limit=50, max_retries=0)(
            overrun
        ).send()

    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch, collect_forecast=register)
    monkeypatch.setattr(ShutdownRequest, "wait", lambda _self, _timeout=None: interrupted.wait(3))

    call_command("worker", threads=1)

    assert interrupted.is_set()


def test_the_worker_records_a_running_job_in_its_liveness_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = StubBroker()
    recorded: list[str] = []

    def register(target: Broker) -> None:
        dramatiq.actor(broker=target, actor_name="judge_stops", queue_name="outages")(
            lambda: recorded.extend(path.name for path in tmp_path.iterdir())
        ).send()

    def drained(_self: ShutdownRequest, _timeout: float | None = None) -> bool:
        broker.join("outages", timeout=3000)
        return True

    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch, judge_stops=register)
    monkeypatch.setattr(ShutdownRequest, "wait", drained)

    call_command("worker", threads=1, liveness_dir=tmp_path)

    assert len(recorded) == 1
    assert list(tmp_path.iterdir()) == []


def test_a_message_of_a_removed_job_is_dropped_and_the_next_one_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broker = StubBroker()
    ran = threading.Event()

    def register(target: Broker) -> None:
        judge = dramatiq.actor(
            broker=target, actor_name="judge_stops", queue_name="outages", max_retries=0
        )(lambda _plant_id: ran.set())
        queued = judge.message(1).copy(actor_name="detect_outages")
        broker.enqueue(queued)
        broker.enqueue(queued.copy(args=(), kwargs={"unknown": 1}))
        judge.send(1)

    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch, judge_stops=register)

    def drained(_self: ShutdownRequest, _timeout: float | None = None) -> bool:
        broker.join("outages", timeout=3000)
        return True

    monkeypatch.setattr(ShutdownRequest, "wait", drained)

    call_command("worker", threads=1, liveness_dir=tmp_path)

    assert ran.is_set()
    assert broker.dead_letters == []
    assert [entry for entry in caplog.records if entry.levelno >= logging.ERROR] == []
    assert list(tmp_path.iterdir()) == []


def test_the_worker_drains_for_ten_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    broker, worker = MagicMock(), MagicMock()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    stub_actors(monkeypatch)
    monkeypatch.setattr(command, "Worker", MagicMock(return_value=worker))
    monkeypatch.setattr(ShutdownRequest, "wait", MagicMock(return_value=True))

    call_command("worker")

    worker.stop.assert_called_once_with(timeout=600_000)
    broker.emit_after.assert_called_once_with("process_boot")


@pytest.mark.parametrize("configured", ["", "  "])
def test_a_missing_broker_url_stops_production_processes_at_start(
    settings: LazySettings, monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    monkeypatch.delenv("PYRACAST_RABBITMQ_URL", raising=False)
    settings.DEBUG = False
    settings.PYRACAST_RABBITMQ_URL = configured

    with pytest.raises(ImproperlyConfigured, match="PYRACAST_RABBITMQ_URL"):
        broker_module.make_broker()
    with pytest.raises(ImproperlyConfigured, match="PYRACAST_RABBITMQ_URL"):
        call_command("worker")


def test_the_deployment_check_refuses_a_release_without_a_broker_url(
    settings: LazySettings,
) -> None:
    settings.DEBUG = False
    settings.PYRACAST_RABBITMQ_URL = ""
    refused = {message.id for message in run_checks(include_deployment_checks=True)}
    settings.PYRACAST_RABBITMQ_URL = "amqp://pyracast:secret@rabbitmq:5672/%2F"
    accepted = {message.id for message in run_checks(include_deployment_checks=True)}

    assert "background.E001" in refused
    assert "background.E001" not in accepted


def test_development_uses_the_local_broker_without_a_url(
    settings: LazySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructor = MagicMock()
    monkeypatch.setattr(broker_module, "RabbitmqBroker", constructor)
    monkeypatch.delenv("PYRACAST_RABBITMQ_URL", raising=False)
    settings.DEBUG = True
    settings.PYRACAST_RABBITMQ_URL = ""

    broker_module.make_broker()

    assert constructor.call_args.kwargs["url"].startswith("amqp://guest:guest@127.0.0.1:5672/%2F?")


def test_a_queue_ten_batches_deep_receives_no_more_collections(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    broker = StubBroker()
    actor = COLLECTION.make_actor(broker)
    for identifier in range(1000):
        actor.send(identifier)
    monkeypatch.setattr(runtime, "enqueue_due", MagicMock())
    monkeypatch.setattr(runtime, "pending_job_ids", MagicMock(return_value=[3, 5]))
    monkeypatch.setattr(runtime, "defer_held_back_jobs", MagicMock())

    outcome = runtime.dispatch_collections(actor, NOW, held_back=awaiting_method_issue)

    assert outcome == PhaseOutcome(published=0)
    assert broker.queues[actor.queue_name].qsize() == 1000
    assert f"publication_skipped queue={actor.queue_name} depth=1000" in pyracast_logs.text


def market_round(
    actor: Actor[[int], None], monkeypatch: pytest.MonkeyPatch
) -> Callable[[], object]:
    for name, answer in (
        ("_schedule_market", None),
        ("reserve", None),
        ("withdrawal_projection_context", None),
        ("pending_epias_ids", [3, 5]),
        ("reserve_epias_dispatch", True),
        ("release_epias_dispatch", None),
    ):
        monkeypatch.setattr(dispatcher, name, MagicMock(return_value=answer))
    return partial(dispatcher.dispatch_epias, {METERING.actor: actor}, now=NOW)


@pytest.mark.parametrize(("depth", "published"), [(999, 2), (1000, 0)])
def test_metering_jobs_are_sent_only_below_ten_batches(
    monkeypatch: pytest.MonkeyPatch, depth: int, published: int
) -> None:
    broker = StubBroker()
    actor = METERING.make_actor(broker)
    for identifier in range(depth):
        actor.send(identifier)

    assert market_round(actor, monkeypatch)() == published
    assert broker.queues[actor.queue_name].qsize() == depth + published


def test_a_queue_ten_batches_deep_receives_no_more_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = StubBroker()
    actor = OUTBOUND_MAIL.make_actor(broker)
    for identifier in range(1000):
        actor.send(identifier)
    expired, publish = MagicMock(return_value=0), MagicMock(return_value=2)
    monkeypatch.setattr("pyracast.notifications.runtime.end_expired_mail", expired)
    monkeypatch.setattr("pyracast.notifications.runtime.publish_due_mail", publish)

    assert publish_outbound_mail(actor) == 0
    expired.assert_called_once()
    publish.assert_not_called()
    broker.queues[actor.queue_name].get_nowait()

    assert publish_outbound_mail(actor) == 2


@pytest.fixture
def rabbitmq(monkeypatch: pytest.MonkeyPatch) -> FakeRabbitmq:
    return install_fake_rabbitmq(monkeypatch)


def collection_round(
    broker: RabbitmqBroker, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], object]:
    actor = COLLECTION.make_actor(broker)
    monkeypatch.setattr(runtime, "enqueue_due", MagicMock())
    monkeypatch.setattr(runtime, "pending_job_ids", MagicMock(return_value=[3, 5]))
    monkeypatch.setattr(runtime, "defer_held_back_jobs", MagicMock())
    return partial(runtime.dispatch_collections, actor, NOW, held_back=awaiting_method_issue)


def metering_round(broker: RabbitmqBroker, monkeypatch: pytest.MonkeyPatch) -> Callable[[], object]:
    return market_round(METERING.make_actor(broker), monkeypatch)


def calibration_round(
    broker: RabbitmqBroker, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], object]:
    actor = CALIBRATION.make_actor(broker)
    monkeypatch.setattr("pyracast.plants.runtime._schedule", MagicMock())
    monkeypatch.setattr(
        "pyracast.plants.runtime.pending_calibration_ids", MagicMock(return_value=[3, 5])
    )
    return partial(dispatch_calibrations, actor)


def reminder_round(broker: RabbitmqBroker, monkeypatch: pytest.MonkeyPatch) -> Callable[[], object]:
    actor = REMINDER.make_actor(broker)
    monkeypatch.setattr("pyracast.notifications.runtime.enqueue_due", MagicMock())
    monkeypatch.setattr(
        "pyracast.notifications.runtime.pending_notification_ids", MagicMock(return_value=[3, 5])
    )
    monkeypatch.setattr(
        "pyracast.notifications.runtime.publish_outbound_mail", MagicMock(return_value=0)
    )
    return partial(dispatch_notifications, actor, MagicMock(), NOW)


def mail_tick(broker: RabbitmqBroker, monkeypatch: pytest.MonkeyPatch) -> Callable[[], object]:
    actor = OUTBOUND_MAIL.make_actor(broker)
    monkeypatch.setattr("pyracast.notifications.runtime.end_expired_mail", MagicMock())

    def publish_due_mail(send: Callable[[int], object], _now: object, **_eligible: object) -> int:
        for identifier in (3, 5):
            send(identifier)
        return 2

    monkeypatch.setattr("pyracast.notifications.runtime.publish_due_mail", publish_due_mail)
    return partial(publish_outbound_mail, actor)


PUBLISHERS = {
    "default": collection_round,
    "epias": metering_round,
    "calibration": calibration_round,
    "notifications": reminder_round,
    "mail": mail_tick,
}


@pytest.mark.parametrize("loss", ["connection", "channel"])
@pytest.mark.parametrize("publisher", sorted(PUBLISHERS))
def test_every_round_after_a_lost_broker_connection_publishes_again(
    rabbitmq: FakeRabbitmq, monkeypatch: pytest.MonkeyPatch, publisher: str, loss: str
) -> None:
    broker = RabbitmqBroker(url="amqp://broker.invalid/", confirm_delivery=True)
    publish = PUBLISHERS[publisher](broker, monkeypatch)
    queue = "notifications" if publisher == "mail" else publisher
    publish()
    assert rabbitmq.published(queue) == 2

    rabbitmq.drop(loss)
    delivered = []
    for _round in range(3):
        before = rabbitmq.published(queue)
        with contextlib.suppress(Exception):
            publish()
        delivered.append(rabbitmq.published(queue) - before)

    assert delivered == [2, 2, 2]


def test_an_unreadable_queue_depth_still_sends_and_the_next_round_publishes(
    rabbitmq: FakeRabbitmq,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    broker = RabbitmqBroker(url="amqp://broker.invalid/", confirm_delivery=True)
    publish = collection_round(broker, monkeypatch)
    rabbitmq.reachable = False

    outcome = publish()

    assert outcome == PhaseOutcome(published=0, error="ConnectionClosed")
    assert "queue_depth_unavailable queue=default" in pyracast_logs.text
    actor = METHOD_ISSUE.make_actor(broker)
    assert queued_messages(actor, logging.getLogger("pyracast")) == 0
    assert "queue_depth_unavailable queue=method" in pyracast_logs.text
    assert rabbitmq.attempts > 2
    rabbitmq.reachable = True
    assert publish() == PhaseOutcome(published=2)
    assert rabbitmq.published("default") == 2


def test_the_queue_depth_comes_from_the_broker_holding_the_queue(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    rabbitmq = MagicMock(spec=RabbitmqBroker)
    rabbitmq.get_queue_message_counts.return_value = (1000, 0, 0)
    deep = SimpleNamespace(broker=rabbitmq, queue_name="epias")
    unknown = SimpleNamespace(broker=MagicMock(), queue_name="epias")

    assert queue_depth(cast("Actor[[int], None]", deep)) == 1000
    assert queue_full(cast("Actor[[int], None]", deep), logging.getLogger("pyracast.test"))
    rabbitmq.get_queue_message_counts.assert_called_with("epias")
    assert queue_depth(cast("Actor[[int], None]", unknown)) is None
    assert not queue_full(cast("Actor[[int], None]", unknown), logging.getLogger("pyracast.test"))
    assert "publication_skipped queue=epias depth=1000" in pyracast_logs.text
