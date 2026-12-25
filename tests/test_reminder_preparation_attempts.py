import logging
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import DatabaseError, close_old_connections, connection, connections
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.accounts.adapters import mail_lifetime
from pyracast.accounts.authorization import Member
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.notifications import jobs, preparation
from pyracast.notifications import mail as mail_rendering
from pyracast.notifications.jobs import LEASE_DURATION, pending_notification_ids
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.outbox import send_outbound_mail
from pyracast.notifications.overview import reminder_overview
from pyracast.notifications.reminder_notice import reminder_footer
from pyracast.notifications.reminder_slot import method_waiting
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import first_capacity_day
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import declared_parameters
from tests.support.domain import NOW
from tests.support.method_email import (
    MORNING,
    TODAY,
    TOMORROW,
    earlier_forecast,
    enroll_reminder,
    finished_morning,
    issue,
)
from tests.support.method_issues import enroll
from tests.support.notification_groups import second_workspace
from tests.support.notification_report_data import report_delivery
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, attached_sheet, configured, member_set, ready
from tests.support.outbox import pending_mail_ids

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
CYCLE = timedelta(seconds=30)


class WorkerCrash(BaseException):
    pass


@pytest.fixture
def monotonic(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    reading = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: reading[0])
    )
    return reading


def stored(delivery_id: int, *fields: str) -> tuple[Any, ...]:
    return tuple(NotificationDelivery.objects.values_list(*fields).get(pk=delivery_id))


def lease_end(delivery_id: int) -> datetime:
    (expires_at,) = stored(delivery_id, "lease_expires_at")
    assert isinstance(expires_at, datetime)
    return expires_at


def counted_compose(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    composed: list[int] = []
    compose = preparation.compose

    def counting(delivery: NotificationDelivery, now: datetime, **options: Any) -> Any:
        composed.append(delivery.pk)
        return compose(delivery, now, **options)

    monkeypatch.setattr(preparation, "compose", counting)
    return composed


def in_own_connection[T](work: Callable[[], T]) -> Callable[[], T]:
    def run() -> T:
        close_old_connections()
        try:
            return work()
        finally:
            connections.close_all()

    return run


def backend_pid() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        (pid,) = cursor.fetchone()
    return int(pid)


def until_waiting_for_a_lock(pid: int) -> None:
    with connection.cursor() as cursor:
        for _ in range(400):
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted)", [pid]
            )
            (waiting,) = cursor.fetchone()
            if waiting:
                return
            time.sleep(0.025)
    raise AssertionError("The other session never waited for a lock.")


def held_rendering(monkeypatch: pytest.MonkeyPatch) -> tuple[Event, Event]:
    rendering, release = Event(), Event()
    render = mail_rendering.render_message

    def held(*args: Any, **kwargs: Any) -> EmailMultiAlternatives:
        rendering.set()
        assert release.wait(20)
        return render(*args, **kwargs)

    monkeypatch.setattr(preparation, "render_message", held)
    return rendering, release


def waiting_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Plant, NotificationDelivery, PlantMethodFacts, datetime]:
    """A due delivery at the morning update whose update job is still pending in its window."""
    system, plant, delivery = report_delivery(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    delivery.scheduled_for = delivery.available_at = MORNING
    delivery.preparation_deadline = MORNING + timedelta(minutes=15)
    delivery.save(update_fields=("scheduled_for", "available_at", "preparation_deadline"))
    MethodSlotJob.objects.create(
        plant=plant, slot_at=MORNING, available_at=MORNING, status=SlotStatus.PENDING
    )
    return plant, delivery, facts, MORNING + timedelta(minutes=1)


def test_a_poison_preparation_ends_failed_within_the_budget_while_other_mail_flows(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    system, _ = configured()
    other = second_workspace(system)
    configure_reminders(
        Member(other.member),
        other.tenant.pk,
        other.region.pk,
        expected_member_set=member_set(other.tenant.pk),
        enabled=True,
        recipients=["second@example.com"],
        language="en",
        now=NOW,
    )
    enqueue_due(SLOT)
    poison, second = (
        NotificationDelivery.objects.get(schedule__region=region).pk
        for region in (system.region, other.region)
    )
    assert pending_notification_ids(SLOT) == [poison, second]
    asked = SLOT + timedelta(minutes=1)
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "default@example.com",
        language="en",
        expires_at=asked + mail_lifetime(OutboundMailKind.LOGIN_CODE),
        now=asked,
        code="123456",
    )
    crashes: list[int] = []
    compose = preparation.compose

    def poisoned(delivery: NotificationDelivery, now: datetime, **options: Any) -> Any:
        if delivery.pk == poison:
            crashes.append(delivery.attempts)
            raise WorkerCrash
        return compose(delivery, now, **options)

    monkeypatch.setattr(preparation, "compose", poisoned)
    cycle = SLOT
    wire: list[tuple[datetime, list[str]]] = []
    listed_under_a_live_lease: list[datetime] = []
    ended_at: datetime | None = None

    def handle_one_cycle(redelivered: int | None) -> int | None:
        current = redelivered
        try:
            if redelivered is not None:
                jobs.process_notification(redelivered, cycle)
            due = pending_notification_ids(cycle)
            if (
                poison in due
                and NotificationDelivery.objects.filter(
                    pk=poison, status="sending", lease_expires_at__gt=cycle
                ).exists()
            ):
                listed_under_a_live_lease.append(cycle)
            for delivery_id in due:
                current = delivery_id
                jobs.process_notification(delivery_id, cycle)
            current = None
            for mail_id in pending_mail_ids(cycle):
                send_outbound_mail(mail_id, cycle)
        except WorkerCrash:
            return current
        return None

    with replying(lambda message: wire.append((cycle, message.recipients()))):
        redelivered = None
        while cycle <= SLOT + timedelta(hours=1):
            redelivered = handle_one_cycle(redelivered)
            if ended_at is None and stored(poison, "status") == ("failed",):
                ended_at = cycle
            cycle += CYCLE

    assert stored(
        poison, "status", "last_error", "attempts", "lease_token", "prepared_message"
    ) == ("failed", "interrupted_connection", 8, None, None)
    assert ended_at is not None
    assert ended_at < SLOT + timedelta(minutes=45)
    assert crashes == list(range(1, 9))
    assert listed_under_a_live_lease == []
    assert wire == [
        (SLOT + CYCLE, ["second@example.com"]),
        (SLOT + 2 * CYCLE, ["default@example.com"]),
    ]
    assert stored(second, "status") == ("sent",)
    assert OutboundMail.objects.get().status == "sent"


def test_a_kill_after_the_freeze_spends_one_attempt_and_leaves_the_delivery_unprepared(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 40)
    tomorrow = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    (delivery_id,) = enqueue_due(SLOT)
    linked: list[tuple[int | None, int | None]] = []
    build = mail_rendering.build_message

    def crash_after_the_freeze(delivery: NotificationDelivery) -> EmailMultiAlternatives:
        if not linked:
            linked.append(stored(delivery.pk, "method_issue_id", "today_issue_id"))
            raise WorkerCrash
        return build(delivery)

    monkeypatch.setattr(jobs, "build_message", crash_after_the_freeze)
    with replying(lambda _: None) as sent:
        with pytest.raises(WorkerCrash):
            jobs.process_notification(delivery_id, SLOT)
        assert linked == [(tomorrow.pk, today.pk)]
        assert stored(
            delivery_id,
            "status",
            "attempts",
            "prepared_message",
            "method_issue_id",
            "today_issue_id",
            "forecast_kind",
            "prepared_at",
        ) == ("sending", 1, None, None, None, "", None)
        ended = lease_end(delivery_id)
        assert not jobs.process_notification(delivery_id, ended)
        assert stored(delivery_id, "status") == ("retry",)
        assert jobs.process_notification(delivery_id, ended)
    assert stored(delivery_id, "status", "attempts") == ("sent", 2)
    assert len(sent) == 1


def test_a_kill_reading_a_frozen_message_spends_one_attempt_and_resends_the_same_content(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    delivery = ready()
    messages: list[EmailMessage] = []

    def refuse_first(message: EmailMessage) -> None:
        messages.append(message)
        if len(messages) == 1:
            raise NotSentError

    field = NotificationDelivery._meta.get_field("prepared_message")
    decode = field.from_db_value
    decoded: list[object] = []
    armed = [True]

    def crashing_decode(value: Any, *args: Any) -> Any:
        if armed[0] and value is not None:
            decoded.append(value)
            raise WorkerCrash
        return decode(value, *args)

    with replying(refuse_first):
        assert not jobs.process_notification(delivery.pk, SLOT)
        assert stored(delivery.pk, "status", "attempts") == ("retry", 1)
        (prepared,) = stored(delivery.pk, "prepared_message")
        (retry_at,) = stored(delivery.pk, "available_at")
        monkeypatch.setattr(field, "from_db_value", crashing_decode)
        with pytest.raises(WorkerCrash):
            jobs.process_notification(delivery.pk, retry_at)
        assert len(decoded) == 1
        assert stored(delivery.pk, "status", "attempts") == ("sending", 2)
        assert not jobs.process_notification(delivery.pk, retry_at + CYCLE)
        assert len(decoded) == 1
        ended = lease_end(delivery.pk)
        assert not jobs.process_notification(delivery.pk, ended)
        assert len(decoded) == 1
        armed[0] = False
        assert stored(delivery.pk, "status", "attempts", "prepared_message") == (
            "retry",
            2,
            prepared,
        )
        assert jobs.process_notification(delivery.pk, ended)
    assert stored(delivery.pk, "status", "attempts") == ("sent", 3)
    first, second = messages
    assert isinstance(first, EmailMultiAlternatives)
    assert isinstance(second, EmailMultiAlternatives)
    assert (
        second.subject,
        second.body,
        second.alternatives,
        second.attachments,
        second.extra_headers,
    ) == (first.subject, first.body, first.alternatives, first.attachments, first.extra_headers)


def test_a_wait_for_the_morning_forecast_spends_no_attempt(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    plant, delivery, facts, now = waiting_delivery(monkeypatch)
    with replying(lambda _: None) as sent:
        for _ in range(2):
            assert not jobs.process_notification(delivery.pk, now)
            assert stored(
                delivery.pk,
                "status",
                "attempts",
                "lease_token",
                "prepared_message",
                "available_at",
            ) == ("pending", 0, None, None, now + CYCLE)
            now += CYCLE
        selected = issue(facts, TOMORROW, MORNING, 63, delay=now - MORNING)
        MethodSlotJob.objects.filter(plant=plant, slot_at=MORNING).update(
            status=SlotStatus.SUCCEEDED, finished_at=now
        )
        assert jobs.process_notification(delivery.pk, now)
    assert stored(delivery.pk, "status", "attempts", "method_issue_id") == (
        "sent",
        1,
        selected.pk,
    )
    assert len(sent) == 1


def workbook_text(sheet: Worksheet) -> str:
    return " ".join(str(cell) for row in sheet.iter_rows(values_only=True) for cell in row)


def test_a_plant_renamed_during_composition_keeps_one_name_in_the_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch, name="Old name", at=NOW)
    finished_morning(facts.plant)
    issue(facts, TODAY, SLOT - timedelta(days=1), 40)
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    (delivery_id,) = enqueue_due(SLOT)
    rendering, release = held_rendering(monkeypatch)
    declared = declared_parameters(Plant.objects.get(pk=facts.plant_id))
    assert declared is not None
    first_day = first_capacity_day(facts.plant_id)
    assert first_day is not None
    renamed_parameters = replace(declared, name="New name", production_start=first_day)
    renamer: list[int] = []
    renaming = Event()

    def rename() -> Plant:
        renamer.append(backend_pid())
        renaming.set()
        return revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            facts.plant_id,
            renamed_parameters,
        )

    with replying(lambda _: None) as sent, ThreadPoolExecutor(2) as pool:
        delivering = pool.submit(
            in_own_connection(lambda: jobs.process_notification(delivery_id, SLOT))
        )
        renamed: Future[Plant] | None = None
        try:
            assert rendering.wait(20)
            renamed = pool.submit(in_own_connection(rename))
            assert renaming.wait(20)
            until_waiting_for_a_lock(renamer[0])
            assert not renamed.done()
        finally:
            release.set()
        assert delivering.result(timeout=30)
        assert renamed is not None
        assert renamed.result(timeout=30).name == "New name"
    (message,) = sent
    assert isinstance(message, EmailMultiAlternatives)
    ((html, _),) = message.alternatives
    texts = (message.subject, message.body, str(html), workbook_text(attached_sheet(message)))
    assert all("Old name" in text for text in texts)
    assert not any("New name" in text for text in texts)
    assert reminder_footer() in message.body
    assert Plant.objects.get(pk=facts.plant_id).name == "New name"


def test_a_duplicate_message_during_preparation_prepares_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    rendering, release = held_rendering(monkeypatch)
    duplicate: list[int] = []
    redelivering = Event()

    def redeliver() -> bool:
        duplicate.append(backend_pid())
        redelivering.set()
        return jobs.process_notification(delivery.pk, SLOT)

    with replying(lambda _: None) as sent, ThreadPoolExecutor(2) as pool:
        delivering = pool.submit(
            in_own_connection(lambda: jobs.process_notification(delivery.pk, SLOT))
        )
        redelivered: Future[bool] | None = None
        try:
            assert rendering.wait(20)
            redelivered = pool.submit(in_own_connection(redeliver))
            assert redelivering.wait(20)
            until_waiting_for_a_lock(duplicate[0])
        finally:
            release.set()
        assert delivering.result(timeout=30)
        assert redelivered is not None
        assert redelivered.result(timeout=30) is False
    assert len(sent) == 1
    assert stored(delivery.pk, "status", "attempts") == ("sent", 1)


def test_a_preparation_held_past_its_lease_transmits_nothing_and_the_next_claim_sends_once(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    delivery = ready()
    render = mail_rendering.render_message

    def slow(*args: Any, **kwargs: Any) -> EmailMultiAlternatives:
        monotonic[0] += (LEASE_DURATION + timedelta(minutes=1)).total_seconds()
        return render(*args, **kwargs)

    monkeypatch.setattr(preparation, "render_message", slow)
    with replying(lambda _: None) as sent:
        assert not jobs.process_notification(delivery.pk, SLOT)
        assert sent == []
        assert stored(delivery.pk, "status", "last_error", "attempts") == (
            "retry",
            "interrupted_connection",
            1,
        )
        (retry_at,) = stored(delivery.pk, "available_at")
        assert jobs.process_notification(delivery.pk, retry_at)
    assert len(sent) == 1
    assert stored(delivery.pk, "status", "attempts") == ("sent", 2)


def test_a_failed_readiness_check_spends_an_attempt_and_sends_the_plain_notice(
    monkeypatch: pytest.MonkeyPatch,
    monotonic: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    plant, delivery, facts, now = waiting_delivery(monkeypatch)
    earlier_forecast(facts)
    assert method_waiting(delivery, plant.pk, now)
    sentinel = now + timedelta(days=1)
    checks: list[int] = []

    def failing_check(record: NotificationDelivery, plant_id: int, at: datetime) -> bool:
        checks.append(record.pk)
        record.available_at = sentinel
        raise ValueError("The readiness check failed.")

    monkeypatch.setattr(preparation, "method_waiting", failing_check)
    composed = counted_compose(monkeypatch)
    available_on_the_wire: list[object] = []

    def accept(message: EmailMessage) -> None:
        available_on_the_wire.extend(stored(delivery.pk, "available_at"))

    with (
        caplog.at_level(logging.ERROR, logger="pyracast.notifications.jobs"),
        replying(accept) as sent,
    ):
        assert jobs.process_notification(delivery.pk, now)
    assert checks == [delivery.pk]
    (prepared,) = stored(delivery.pk, "prepared_message")
    assert stored(delivery.pk, "status", "attempts", "forecast_kind") == (
        "sent",
        1,
        "unavailable",
    )
    assert prepared["format"] == "plain"
    (message,) = sent
    assert not message.attachments
    assert not getattr(message, "alternatives", None)
    assert composed == []
    assert any(
        record.getMessage().startswith("notification_readiness_check_failed")
        and f"delivery_id={delivery.pk}" in record.getMessage()
        for record in caplog.records
    )
    assert available_on_the_wire
    assert sentinel not in available_on_the_wire


def test_a_readiness_check_the_database_refuses_leaves_the_email_to_the_next_attempt(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    _, delivery, facts, now = waiting_delivery(monkeypatch)
    selected = issue(facts, TOMORROW, MORNING, 63)
    MethodSlotJob.objects.update(status=SlotStatus.SUCCEEDED, finished_at=MORNING)
    sentinel = now + timedelta(days=1)

    def refused_check(record: NotificationDelivery, plant_id: int, at: datetime) -> bool:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE notifications_notificationdelivery SET available_at = %s WHERE id = %s",
                [sentinel, record.pk],
            )
            cursor.execute("SELECT 1/0")
        return True

    with replying(lambda _: None) as sent:
        with monkeypatch.context() as fault:
            fault.setattr(preparation, "method_waiting", refused_check)
            assert not jobs.process_notification(delivery.pk, now)
        assert stored(delivery.pk, "status", "last_error", "attempts", "prepared_message") == (
            "retry",
            "mail_preparation_failed",
            1,
            None,
        )
        (retry_at,) = stored(delivery.pk, "available_at")
        assert now < retry_at < sentinel
        assert jobs.process_notification(delivery.pk, retry_at)
    assert len(sent) == 1
    assert stored(delivery.pk, "status", "method_issue_id") == ("sent", selected.pk)


def test_preparations_slower_than_their_lease_never_end_the_email(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    delivery = ready()
    build = mail_rendering.build_message

    def slow(record: NotificationDelivery) -> EmailMultiAlternatives:
        monotonic[0] += (LEASE_DURATION + timedelta(minutes=1)).total_seconds()
        return build(record)

    now = SLOT
    with replying(lambda _: None) as sent:
        with monkeypatch.context() as fault:
            fault.setattr(jobs, "build_message", slow)
            for _ in range(9):
                assert not jobs.process_notification(delivery.pk, now)
                assert stored(delivery.pk, "status", "interrupted_attempts") == ("retry", 0)
                (now,) = stored(delivery.pk, "available_at")
        assert jobs.process_notification(delivery.pk, now)
    assert len(sent) == 1


def test_a_worker_paused_past_its_lease_before_preparation_composes_nothing(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    delivery = ready()
    composed = counted_compose(monkeypatch)
    claim = jobs._claim
    paused = [True]

    def claim_then_pause(delivery_id: int, clock: Any, **options: Any) -> Any:
        claimed = claim(delivery_id, clock, **options)
        if paused[0]:
            paused[0] = False
            monotonic[0] += (LEASE_DURATION + timedelta(minutes=1)).total_seconds()
        return claimed

    monkeypatch.setattr(jobs, "_claim", claim_then_pause)
    with replying(lambda _: None) as sent:
        assert not jobs.process_notification(delivery.pk, SLOT)
        assert composed == []
        assert sent == []
        assert stored(delivery.pk, "status", "attempts", "prepared_message") == (
            "retry",
            1,
            None,
        )
        (retry_at,) = stored(delivery.pk, "available_at")
        assert jobs.process_notification(delivery.pk, retry_at)
    assert len(sent) == 1
    assert stored(delivery.pk, "status", "attempts") == ("sent", 2)


@pytest.mark.parametrize("fails", [False, True])
def test_an_email_cancelled_while_its_records_are_read_stays_cancelled(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float], fails: bool
) -> None:
    delivery = ready()
    read = preparation.delivery_record

    def cancelled_meanwhile(record: NotificationDelivery, now: datetime) -> Any:
        NotificationDelivery.objects.filter(pk=record.pk).update(
            status="cancelled", lease_token=None, lease_expires_at=None
        )
        if fails:
            raise DatabaseError("The record cannot be read.")
        return read(record, now)

    monkeypatch.setattr(jobs, "delivery_record", cancelled_meanwhile)
    with replying(lambda _: None) as sent:
        assert not jobs.process_notification(delivery.pk, SLOT)
    assert sent == []
    assert stored(delivery.pk, "status", "prepared_message") == ("cancelled", None)


def test_the_history_shows_a_new_attempt_without_the_previous_error(
    monkeypatch: pytest.MonkeyPatch, monotonic: list[float]
) -> None:
    delivery = ready()
    schedule = delivery.schedule
    seen: list[tuple[str, str]] = []

    def history() -> tuple[str, str]:
        overview = reminder_overview(schedule, SLOT, administrator=True)
        (row,) = [row for row in overview.deliveries if row.id == delivery.pk]
        return row.status, row.last_error

    def crash_in_send(message: EmailMessage, **_: object) -> None:
        (attempts,) = stored(delivery.pk, "attempts")
        if attempts == 2:
            with ThreadPoolExecutor(1) as pool:
                seen.append(pool.submit(in_own_connection(history)).result(timeout=30))
        raise WorkerCrash

    monkeypatch.setattr(jobs, "send", crash_in_send)
    now = SLOT
    for _ in range(8):
        with pytest.raises(WorkerCrash):
            jobs.process_notification(delivery.pk, now)
        now = lease_end(delivery.pk)
        assert not jobs.process_notification(delivery.pk, now)
    assert seen == [("sending", "")]
    assert stored(delivery.pk, "status", "last_error", "attempts") == (
        "failed",
        "interrupted_connection",
        8,
    )
    assert history() == ("failed", "interrupted_connection")
# Run once beside this change.
