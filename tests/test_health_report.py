import json
from collections.abc import Callable
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from dramatiq.brokers.rabbitmq import RabbitmqBroker
from dramatiq.common import xq_name

from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import (
    EVENT_MAIL,
    PLANT_NOTICE_MAIL,
    Membership,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    OutboundMailStatus,
    Tenant,
    WorkspaceRole,
)
from pyracast.background.failures import ItemsFailedError
from pyracast.notifications.models import ReminderSchedule
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import QUEUES
from pyracast.orchestration.models import DispatcherPhase, DispatcherStatus
from pyracast.plants.models import Plant
from pyracast.regions.models import Region
from tests.support.budgets import assert_scale_invariant, captured_statements
from tests.support.command_output import process_streams
from tests.support.delivery_health import NOW, AnsweringBroker, dispatched
from tests.support.domain import System, make_system
from tests.support.notifications import store
from tests.support.plant_operations import make_plant
from tests.support.rabbitmq import install_fake_rabbitmq

pytestmark = pytest.mark.django_db(transaction=True)
COMMAND = "pyracast.platform_admin.management.commands.check_delivery_health"


def unreachable_broker() -> RabbitmqBroker:
    raise ImproperlyConfigured("no broker in this test")


def printed(
    monkeypatch: pytest.MonkeyPatch,
    *arguments: str,
    broker: Callable[[], RabbitmqBroker] = lambda: cast(RabbitmqBroker, AnsweringBroker()),
) -> tuple[dict[str, Any], bool]:
    monkeypatch.setattr(f"{COMMAND}.timezone.now", lambda: NOW)
    monkeypatch.setattr("pyracast.background.broker.make_broker", broker)
    with process_streams() as (output, _):
        try:
            call_command("check_delivery_health", *arguments)
        except CommandError:
            failed = True
        else:
            failed = False
    report: dict[str, Any] = json.loads(output.getvalue())
    assert report["healthy"] is not failed
    return report, failed


def healthy_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    system, plant = make_plant(monkeypatch)
    dispatched()
    return system, plant


class Broker:
    def __init__(self, channel: Channel | None) -> None:
        self._channel = channel
        self.closed = 0

    @property
    def channel(self) -> Channel:
        if self._channel is None:
            raise ConnectionError("the broker is down")
        return self._channel

    def close(self) -> None:
        self.closed += 1


class Channel:
    def __init__(self, counts: dict[str, tuple[int, int]]) -> None:
        self.counts = counts
        self.declared: list[tuple[str, bool]] = []

    def queue_declare(self, queue: str, passive: bool = False) -> SimpleNamespace:
        self.declared.append((queue, passive))
        messages, consumers = self.counts[queue]
        return SimpleNamespace(
            method=SimpleNamespace(message_count=messages, consumer_count=consumers)
        )


def test_the_broker_section_reports_each_queue_and_dead_letters_or_idle_queues_never_decide_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_system(approved=True)
    dispatched()
    channel = Channel(
        {
            "notifications": (1, 1),
            "notifications.XQ": (0, 0),
            "epias": (0, 1),
            "epias.XQ": (5, 0),
            "method": (2, 1),
            "method.XQ": (0, 0),
            "retrospective": (0, 0),
            "retrospective.XQ": (2, 0),
            "outages": (4, 1),
            "outages.XQ": (1, 0),
            "outreach": (0, 1),
            "outreach.XQ": (0, 0),
            "links": (0, 1),
            "links.XQ": (0, 0),
        }
    )
    broker = Broker(channel)

    report, failed = printed(monkeypatch, broker=lambda: cast(RabbitmqBroker, broker))

    assert failed is False
    declared = {"missing": False, "dead_letters_missing": False}
    assert report["broker"] == {
        "reachable": True,
        "queues": {
            "notifications": {"messages": 1, "consumers": 1, "dead_letters": 0, **declared},
            "epias": {"messages": 0, "consumers": 1, "dead_letters": 5, **declared},
            "method": {"messages": 2, "consumers": 1, "dead_letters": 0, **declared},
            "retrospective": {"messages": 0, "consumers": 0, "dead_letters": 2, **declared},
            "outages": {"messages": 4, "consumers": 1, "dead_letters": 1, **declared},
            "links": {"messages": 0, "consumers": 1, "dead_letters": 0, **declared},
            "outreach": {"messages": 0, "consumers": 1, "dead_letters": 0, **declared},
        },
    }
    assert (report["missing_queues"], report["unconsumed_queues"]) == ([], [])
    assert all(passive for _, passive in channel.declared)
    assert broker.closed == 1


def test_a_queue_holding_messages_without_a_consumer_turns_the_report_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_system(approved=True)
    dispatched()
    counts = {queue: (0, 1) for queue in QUEUES} | {xq_name(queue): (0, 0) for queue in QUEUES}
    channel = Channel(
        counts | {"method": (2, 0), "retrospective": (0, 0), xq_name("epias"): (5, 0)}
    )
    broker = Broker(channel)

    report, failed = printed(monkeypatch, broker=lambda: cast(RabbitmqBroker, broker))

    assert failed is True
    assert report["missing_queues"] == []
    assert report["unconsumed_queues"] == ["method"]
    assert report["alarms"] == {}


@pytest.mark.parametrize("phase", ["method", "outage_detection"])
def test_the_report_detects_when_forecast_or_outage_dispatch_has_not_run(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    dispatched()
    DispatcherStatus.objects.filter(phase=phase).delete()

    report, _ = printed(monkeypatch)

    assert report["unhealthy_dispatch_phases"] == [phase]


@pytest.mark.parametrize("failure", ["configuration", "connection"])
def test_a_broker_that_does_not_answer_fails_the_report_while_every_phase_succeeded(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    make_system(approved=True)
    dispatched()
    broker = Broker(None)

    report, failed = printed(
        monkeypatch,
        broker=unreachable_broker
        if failure == "configuration"
        else lambda: cast(RabbitmqBroker, broker),
    )

    assert failed is True
    assert report["broker"] == {"reachable": False, "queues": {}}
    assert report["unhealthy_dispatch_phases"] == []
    assert broker.closed == (failure == "connection")


def test_the_broker_section_reads_a_lost_connection_again_on_a_fresh_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_system(approved=True)
    dispatched()
    rabbitmq = install_fake_rabbitmq(monkeypatch)
    rabbitmq.declare(*QUEUES, *(xq_name(queue) for queue in QUEUES))
    broker = RabbitmqBroker(url="amqp://broker.invalid/", confirm_delivery=True)
    assert broker.channel.is_open
    rabbitmq.drop()

    report, failed = printed(monkeypatch, broker=lambda: broker)

    assert failed is False
    assert report["broker"]["reachable"] is True
    assert rabbitmq.attempts == 2
    rabbitmq.reachable = False

    report, failed = printed(
        monkeypatch,
        broker=lambda: RabbitmqBroker(url="amqp://broker.invalid/", confirm_delivery=True),
    )

    assert failed is True
    assert report["broker"] == {"reachable": False, "queues": {}}
    assert rabbitmq.attempts == 4


def fake_broker_report(
    monkeypatch: pytest.MonkeyPatch, *declared: str, refusal: int | None = None
) -> tuple[dict[str, Any], bool, int]:
    make_system(approved=True)
    dispatched()
    rabbitmq = install_fake_rabbitmq(monkeypatch)
    rabbitmq.declare(*declared)
    rabbitmq.refusal = refusal
    rabbitmq.queues["method"].extend([b"waiting"] * 2)
    rabbitmq.consumers["method"] = 1
    report, failed = printed(
        monkeypatch,
        broker=lambda: RabbitmqBroker(url="amqp://broker.invalid/", confirm_delivery=True),
    )
    return report, failed, rabbitmq.attempts


def test_a_work_queue_the_broker_has_not_declared_fails_the_report_and_keeps_the_other_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    declared = [queue for queue in QUEUES if queue != "notifications"]

    report, failed, connections = fake_broker_report(
        monkeypatch, *declared, *(xq_name(queue) for queue in declared)
    )

    assert failed is True
    assert report["unhealthy_dispatch_phases"] == []
    assert report["broker"]["reachable"] is True
    assert report["broker"]["queues"]["notifications"] == {
        "messages": None,
        "consumers": None,
        "dead_letters": None,
        "missing": True,
        "dead_letters_missing": True,
    }
    assert (report["missing_queues"], report["unconsumed_queues"]) == (["notifications"], [])
    assert report["broker"]["queues"]["method"] == {
        "messages": 2,
        "consumers": 1,
        "dead_letters": 0,
        "missing": False,
        "dead_letters_missing": False,
    }
    assert connections == 1


def test_a_missing_dead_letter_queue_of_a_declared_queue_leaves_the_report_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, failed, connections = fake_broker_report(
        monkeypatch, *QUEUES, *(xq_name(queue) for queue in QUEUES if queue != "epias")
    )

    assert failed is False
    assert report["broker"]["reachable"] is True
    assert report["broker"]["queues"]["epias"] == {
        "messages": 0,
        "consumers": 0,
        "dead_letters": None,
        "missing": False,
        "dead_letters_missing": True,
    }
    assert report["broker"]["queues"]["method"]["messages"] == 2
    assert connections == 1


def test_a_queue_read_the_broker_refuses_for_another_reason_is_a_broker_that_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, failed, connections = fake_broker_report(monkeypatch, *QUEUES, refusal=403)

    assert failed is True
    assert report["broker"] == {"reachable": False, "queues": {}}
    assert connections == 2


MAIL_OUTCOMES = ("overdue_outbound_mail", "failed_outbound_mail", "uncertain_outbound_mail")


def ended_event_mail(status: OutboundMailStatus, error: OutboundMailError) -> None:
    for kind in EVENT_MAIL:
        OutboundMail.objects.create(
            kind=kind,
            recipient="" if kind in PLANT_NOTICE_MAIL else "administrator@example.com",
            language="en",
            context={} if kind in PLANT_NOTICE_MAIL else {"subject_id": "1"},
            status=status,
            last_error=error,
            created_at=NOW - timedelta(hours=1),
            available_at=NOW - timedelta(hours=1),
            expires_at=NOW + timedelta(days=1),
            finished_at=NOW - timedelta(minutes=30),
        )


@pytest.mark.parametrize(
    "error", [OutboundMailError.SUBJECT_UNAVAILABLE, OutboundMailError.RECIPIENT_UNAVAILABLE]
)
def test_an_event_mail_skipped_because_its_subject_or_recipient_is_gone_is_no_failure(
    monkeypatch: pytest.MonkeyPatch, error: OutboundMailError
) -> None:
    healthy_plant(monkeypatch)
    ended_event_mail(OutboundMailStatus.SKIPPED, error)

    report, failed = printed(monkeypatch)
    assert [report[key] for key in MAIL_OUTCOMES] == [0, 0, 0]
    assert failed is False


def test_a_failed_event_mail_of_every_kind_fails_the_report_like_other_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy_plant(monkeypatch)
    ended_event_mail(OutboundMailStatus.FAILED, OutboundMailError.MAIL_REJECTED)

    report, failed = printed(monkeypatch)
    assert [report[key] for key in MAIL_OUTCOMES] == [0, len(EVENT_MAIL), 0]
    assert failed is True


def test_a_purge_warning_that_fails_an_item_fails_the_retention_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy_plant(monkeypatch)
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)

    def warning_fails(_: datetime) -> int:
        raise ItemsFailedError(1)

    monkeypatch.setattr(dispatcher, "warn_before_purge", warning_fails)
    assert dispatcher._run_phase("retention", dispatcher._retention) == ["retention"]

    report, failed = printed(monkeypatch)
    assert report["unhealthy_dispatch_phases"] == ["retention"]
    assert failed is True


def test_the_lag_argument_moves_the_overdue_and_dispatch_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_system(approved=True)
    dispatched(NOW - timedelta(minutes=7))
    enqueue_mail(
        OutboundMailKind.PASSWORD_CHANGED,
        "member@example.com",
        language="en",
        expires_at=NOW + timedelta(days=1),
        now=NOW - timedelta(minutes=7),
    )

    report, failed = printed(monkeypatch, "--max-lag-minutes", "5")
    assert report["overdue_outbound_mail"] == 1
    assert report["unhealthy_dispatch_phases"] == list(DispatcherPhase.values)
    assert failed is True

    report, failed = printed(monkeypatch, "--max-lag-minutes", "10")
    assert report["overdue_outbound_mail"] == 0
    assert report["unhealthy_dispatch_phases"] == []
    assert failed is False


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_the_whole_report_reads_a_fixed_number_of_statements_whatever_the_tenants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_system(approved=True)
    dispatched()
    added = 0

    def seed(count: int) -> None:
        nonlocal added
        for _ in range(count):
            added += 1
            user = User.objects.create(
                username=f"owner-{added}", email=f"owner-{added}@example.com"
            )
            EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
            tenant = Tenant.objects.create(name=f"Tenant {added}")
            membership = Membership.objects.create(
                user=user, tenant=tenant, role=WorkspaceRole.ADMIN
            )
            region = Region.objects.create(
                tenant=tenant,
                name=f"Site {added}",
                latitude=40 + added / 100,
                longitude=30,
                timezone="Europe/Istanbul",
            )
            Region.objects.filter(pk=region.pk).update(
                status="approved",
                approved_revision=1,
                approved_at=NOW,
            )
            store(
                ReminderSchedule.objects.create(
                    region=region,
                    enabled=True,
                    effective_from=NOW,
                    include_workspace_members=True,
                ),
                [user.email],
                {user.email: [membership.pk]},
            )

    def report() -> None:
        printed(monkeypatch)

    assert_scale_invariant(seed, report, small=1, large=4)
    with captured_statements() as statements:
        report()
    # BEGIN, the isolation, the statement_timeout, eighteen reads and COMMIT.
    assert len(statements) <= 22
