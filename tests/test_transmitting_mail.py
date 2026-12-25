import io
import json
import subprocess
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.db import DatabaseError, OperationalError, connection, connections, transaction
from django.db.transaction import TransactionManagementError
from django.utils import timezone
from dramatiq.middleware.time_limit import TimeLimitExceeded

from deploy import watchdog
from pyracast import trash
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, OutboundMail, OutboundMailError, OutboundMailKind
from pyracast.background.deadlines import MAIL_EXCHANGE
from pyracast.erasure import erase_account
from pyracast.notifications import jobs, outbox, recipients, transmitting
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryError
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.outbox import send_outbound_mail
from pyracast.notifications.transmitting import SenderLock, sender_at_work
from tests.smtp_server import Script
from tests.support.notifications import SLOT, member_set, ready, smtp_wire

pytestmark = pytest.mark.django_db(transaction=True)
NOW = datetime.fromisoformat("2026-12-09T06:00:00+00:00")
SECOND = timedelta(seconds=1)
MARKED = NOW - timedelta(minutes=1)
LONG_AGO = NOW - MAIL_EXCHANGE - SECOND
MARKED_LONG_AGO = LONG_AGO - timedelta(minutes=1)
SENDER_LOCK_SPACE = 0x50594D53
ACCOUNT_ADDRESS = "person@example.com"
REMINDER_ADDRESS = "default@example.com"
NOTIFICATIONS_UNHEALTHY = {
    "Config": {
        "Labels": {"com.docker.compose.service": "notifications"},
        "Healthcheck": {"Test": ["CMD", "liveness"]},
    },
    "State": {"Status": "running", "Health": {"Status": "unhealthy"}},
}


def printed() -> dict[str, object]:
    output = io.StringIO()
    call_command("transmitting_mail", stdout=output)
    answer: dict[str, object] = json.loads(output.getvalue())
    return answer


def printed_at(now: datetime) -> dict[str, object]:
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(timezone, "now", lambda: now)
        return printed()


def transmitting_count() -> int:
    count = printed()["transmitting"]
    assert isinstance(count, int)
    return count


def services_to_stop() -> tuple[list[str], dict[str, str]]:
    """The watchdog's verdict on a stuck `notifications`: the services it would stop and those it
    defers, with the real command answering its guard and the liveness check failing again."""

    def host(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        if "transmitting_mail" in command:
            return subprocess.CompletedProcess(command, 0, json.dumps(printed()), "")
        return subprocess.CompletedProcess(command, 1, "", "")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(subprocess, "run", host)
        return watchdog.confirm_stage(
            watchdog.Run(),
            ["docker", "compose"],
            ("notifications",),
            {"notifications": NOTIFICATIONS_UNHEALTHY},
        )


def sender_locks(space: int = SENDER_LOCK_SPACE) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objsubid = 2 "
            "AND classid = %s::oid "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
            [space],
        )
        row = cursor.fetchone()
    assert row is not None
    return int(row[0])


def lease(status: str, ends: datetime | None, marker: datetime | None) -> dict[str, object]:
    return {
        "status": status,
        "lease_token": None if ends is None else uuid.uuid4(),
        "lease_expires_at": ends,
        "transmit_started_at": marker,
    }


def reminder(fields: dict[str, object]) -> NotificationDelivery:
    delivery = ready()
    prepared: dict[str, object] = {"prepared_message": {}} if fields["transmit_started_at"] else {}
    NotificationDelivery.objects.filter(pk=delivery.pk).update(**fields, **prepared)
    return delivery


def outbound_mail(fields: dict[str, object], now: datetime = NOW) -> OutboundMail:
    return OutboundMail.objects.create(
        kind=OutboundMailKind.PASSWORD_CHANGED,
        recipient=ACCOUNT_ADDRESS,
        language="en",
        created_at=now - timedelta(hours=1),
        available_at=now - timedelta(hours=1),
        expires_at=now + timedelta(days=1),
        **fields,
    )


def account() -> User:
    person = User.objects.create_user(username="person", email=ACCOUNT_ADDRESS)
    EmailAddress.objects.create(user=person, email=ACCOUNT_ADDRESS, primary=True, verified=True)
    return person


def queued_account_mail() -> OutboundMail:
    return outbound_mail(lease("pending", None, None), SLOT)


TABLES: dict[str, Callable[[dict[str, object]], object]] = {
    "reminder": reminder,
    "outbound_mail": outbound_mail,
}


class HeldSender:
    """Runs one send on its own connection; it stops at `hold` until the `running` block ends."""

    def __init__(self, send: Callable[[], bool]) -> None:
        self.send = send
        self.backend = 0
        self.reached, self.resume = Event(), Event()
        self.outcome: Future[bool] = Future()

    def hold(self) -> None:
        self.reached.set()
        assert self.resume.wait(timeout=20)

    def hold_at(self, verb: str) -> Callable[[str], None]:
        def reply(received: str) -> None:
            if received == verb:
                self.hold()

        return reply

    def paused[**P, R](self, step: Callable[P, R]) -> Callable[P, R]:
        def pause(*args: P.args, **kwargs: P.kwargs) -> R:
            self.hold()
            return step(*args, **kwargs)

        return pause

    def run(self) -> bool:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                row = cursor.fetchone()
            assert row is not None
            self.backend = int(row[0])
            return self.send()
        finally:
            connections.close_all()

    @contextmanager
    def running(self) -> Iterator[None]:
        with ThreadPoolExecutor(1) as pool:
            self.outcome = pool.submit(self.run)
            try:
                while not self.reached.wait(timeout=0.05):
                    assert not self.outcome.done(), self.outcome.exception()
                yield
            finally:
                self.resume.set()


@pytest.fixture
def relay() -> Iterator[Script]:
    with smtp_wire() as script:
        yield script


@pytest.mark.parametrize("table", sorted(TABLES))
@pytest.mark.parametrize(
    ("fields", "counted"),
    [
        (lease("sending", NOW + SECOND, None), 1),
        (lease("sending", NOW + SECOND, MARKED), 0),
        (lease("sending", LONG_AGO, MARKED_LONG_AGO), 0),
        (lease("sending", NOW, None), 0),
        (lease("sending", NOW - MAIL_EXCHANGE + SECOND, None), 0),
        (lease("uncertain", NOW + SECOND, MARKED), 0),
        (lease("uncertain", LONG_AGO, MARKED_LONG_AGO), 0),
        (lease("sent", None, MARKED), 0),
        (lease("retry", None, None), 0),
        (lease("uncertain", None, MARKED), 0),
    ],
)
def test_without_a_sender_at_work_only_a_claim_that_may_still_begin_counts(
    table: str, fields: dict[str, object], counted: int
) -> None:
    TABLES[table](fields)

    assert printed_at(NOW)["transmitting"] == counted


def trash_the_region(delivery: NotificationDelivery) -> None:
    region = delivery.schedule.region
    administrator = Membership.objects.get(tenant_id=region.tenant_id).user
    trash.trash_region(Member(administrator), region.tenant_id, region.pk)


def switch_the_reminder_off(delivery: NotificationDelivery) -> None:
    region = delivery.schedule.region
    administrator = Membership.objects.get(tenant_id=region.tenant_id).user
    configure_reminders(
        Member(administrator),
        region.tenant_id,
        region.pk,
        expected_member_set=member_set(region.tenant_id),
        language="en",
        enabled=False,
        recipients=[REMINDER_ADDRESS],
        now=SLOT,
    )


def reclaim_after_the_lease(delivery: NotificationDelivery) -> None:
    ended = NotificationDelivery.objects.get(pk=delivery.pk).lease_expires_at
    assert ended is not None
    assert not process_notification(delivery.pk, ended + SECOND)


@pytest.mark.parametrize(
    ("interrupt", "reason"),
    [
        (trash_the_region, NotificationDeliveryError.DEFINITION_TRASHED),
        (switch_the_reminder_off, NotificationDeliveryError.CANCELLED_BY_SETTINGS_CHANGE),
        (reclaim_after_the_lease, NotificationDeliveryError.INTERRUPTED_SEND),
    ],
)
def test_a_reminder_its_sender_is_still_transmitting_holds_the_heal_whatever_became_of_its_row(
    relay: Script, interrupt: Callable[[NotificationDelivery], None], reason: str
) -> None:
    delivery = ready([REMINDER_ADDRESS])
    sender = HeldSender(lambda: process_notification(delivery.pk, SLOT))
    relay.before_reply = sender.hold_at("RCPT")

    with sender.running():
        interrupt(delivery)
        row = NotificationDelivery.objects.get(pk=delivery.pk)
        assert (row.status, row.last_error) == ("uncertain", reason)
        assert transmitting_count() >= 1
        assert services_to_stop() == ([], {"notifications": "mail_transmitting"})

    assert sender.outcome.result(timeout=20)
    assert len(relay.transactions) == 1
    assert NotificationDelivery.objects.get(pk=delivery.pk).status == "sent"
    assert printed() == {"transmitting": 0, "oldest_seconds": 0}
    assert sender_locks() == 0


def test_an_account_mail_its_sender_is_still_transmitting_holds_the_heal_after_erasure(
    relay: Script,
) -> None:
    person = account()
    mail = queued_account_mail()
    sender = HeldSender(lambda: send_outbound_mail(mail.pk, SLOT))
    relay.before_reply = sender.hold_at("RCPT")

    with sender.running():
        erase_account(person.pk, execute=True)
        assert not OutboundMail.objects.exists()
        assert transmitting_count() >= 1
        assert services_to_stop()[0] == []

    assert not sender.outcome.result(timeout=20)
    assert len(relay.transactions) == 1
    assert not OutboundMail.objects.exists()
    assert printed() == {"transmitting": 0, "oldest_seconds": 0}


@pytest.mark.usefixtures("relay")
def test_a_reminder_sender_counts_while_its_marker_commits_after_its_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready([REMINDER_ADDRESS])
    sender = HeldSender(lambda: process_notification(delivery.pk, SLOT))
    monkeypatch.setattr(jobs, "record_roles", sender.paused(recipients.record_roles))

    with sender.running():
        ended = NotificationDelivery.objects.get(pk=delivery.pk).lease_expires_at
        assert ended is not None
        assert printed_at(ended + SECOND)["transmitting"] == 1

    assert sender.outcome.result(timeout=20)


@pytest.mark.usefixtures("relay")
def test_an_account_mail_sender_counts_while_it_composes_after_its_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mail = queued_account_mail()
    sender = HeldSender(lambda: send_outbound_mail(mail.pk, SLOT))
    monkeypatch.setattr(outbox, "_compose", sender.paused(outbox._compose))

    with sender.running():
        ended = OutboundMail.objects.get(pk=mail.pk).lease_expires_at
        assert ended is not None
        assert printed_at(ended + SECOND)["transmitting"] == 1

    assert sender.outcome.result(timeout=20)


def composing_until(monkeypatch: pytest.MonkeyPatch, reading: datetime) -> None:
    """The account mail sender's clock reads `reading` from its composition on."""
    clock = [SLOT]
    monkeypatch.setattr(outbox, "Clock", lambda _entered: SimpleNamespace(now=lambda: clock[0]))
    compose = outbox._compose

    def composing(mail: OutboundMail, now: datetime) -> EmailMultiAlternatives | OutboundMailError:
        clock[0] = reading
        return compose(mail, now)

    monkeypatch.setattr(outbox, "_compose", composing)


def test_an_account_mail_whose_lease_ends_while_it_composes_is_never_marked_or_sent(
    relay: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    mail = queued_account_mail()
    composing_until(monkeypatch, SLOT + outbox.LEASE_DURATION + SECOND)

    assert not send_outbound_mail(mail.pk, SLOT)

    mail.refresh_from_db()
    assert (mail.status, mail.last_error, mail.transmit_started_at) == (
        "retry",
        "interrupted_connection",
        None,
    )
    assert "MAIL" not in relay.commands


def test_an_account_mail_marker_records_the_reading_after_its_composition(
    relay: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    mail = queued_account_mail()
    composed_at = SLOT + timedelta(seconds=10)
    composing_until(monkeypatch, composed_at)

    assert send_outbound_mail(mail.pk, SLOT)

    mail.refresh_from_db()
    assert (mail.status, mail.transmit_started_at) == ("sent", composed_at)


def test_a_sender_handing_its_claim_to_its_lock_between_the_count_reads_is_still_counted() -> None:
    delivery = reminder(lease("sending", timezone.now() + timedelta(minutes=1), None))
    marked, counted = Event(), Event()

    def hand_off() -> None:
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_lock_shared(%s, %s)", [SENDER_LOCK_SPACE, 1])
                NotificationDelivery.objects.filter(pk=delivery.pk).update(
                    transmit_started_at=timezone.now(), prepared_message={}
                )
            marked.set()
            assert counted.wait(timeout=20)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        handing: list[Future[None]] = []

        def after_the_first_read(execute: Callable[..., Any], *args: Any) -> Any:
            result = execute(*args)
            if not handing:
                handing.append(pool.submit(hand_off))
                assert marked.wait(timeout=20), handing[0].exception()
            return result

        try:
            with connection.execute_wrapper(after_the_first_read):
                assert transmitting_count() >= 1
        finally:
            counted.set()
    handing[0].result()


def test_a_sender_whose_database_session_ends_stops_counting_and_keeps_its_outcome_error(
    relay: Script, caplog: pytest.LogCaptureFixture
) -> None:
    delivery = ready([REMINDER_ADDRESS])
    failed: list[BaseException] = []

    def first_failure(execute: Callable[..., Any], *args: Any) -> Any:
        try:
            return execute(*args)
        except Exception as error:
            failed.append(error)
            raise

    def send() -> bool:
        with connection.execute_wrapper(first_failure):
            return process_notification(delivery.pk, SLOT)

    sender = HeldSender(send)
    relay.before_reply = sender.hold_at("RCPT")

    with sender.running():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [sender.backend])
            assert cursor.fetchone() == (True,)
        assert printed() == {"transmitting": 0, "oldest_seconds": 0}

    with pytest.raises(OperationalError) as raised:
        sender.outcome.result(timeout=20)
    assert raised.value is failed[0]
    assert "mail_sender_lock_not_released" not in caplog.text
    assert len(relay.transactions) == 1


class Send(NamedTuple):
    send: Callable[[], bool]
    status: Callable[[], str]


def reminder_send() -> Send:
    delivery = ready([REMINDER_ADDRESS])
    return Send(
        lambda: process_notification(delivery.pk, SLOT),
        lambda: NotificationDelivery.objects.get(pk=delivery.pk).status,
    )


def account_mail_send() -> Send:
    mail = queued_account_mail()
    return Send(
        lambda: send_outbound_mail(mail.pk, SLOT),
        lambda: OutboundMail.objects.get(pk=mail.pk).status,
    )


SENDERS = {"reminder": reminder_send, "account_mail": account_mail_send}
MARKERS = {"reminder": (jobs, "_mark_transmit"), "account_mail": (outbox, "_authorize")}


@pytest.mark.parametrize("kind", sorted(SENDERS))
@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("sent", "sent"),
        ("retry", "retry"),
        ("failed", "failed"),
        ("uncertain", "uncertain"),
        ("cancelled", "sending"),
        ("outcome_not_written", "sending"),
    ],
)
def test_a_sender_holds_no_sender_lock_once_it_returns(
    relay: Script, monkeypatch: pytest.MonkeyPatch, kind: str, outcome: str, status: str
) -> None:
    send = SENDERS[kind]()
    if outcome == "retry":
        relay.mail_reply = "451 4.3.0 try later"
    elif outcome == "failed":
        relay.recipient_replies = dict.fromkeys(
            (REMINDER_ADDRESS, ACCOUNT_ADDRESS), "550 5.1.1 unknown mailbox"
        )
    elif outcome == "uncertain":
        relay.data_reply = "199 not a transaction reply"
    elif outcome == "cancelled":
        monkeypatch.setattr(*MARKERS[kind], lambda *_args: False)

    def refuse_after_transmission(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        if relay.transactions and "pg_advisory" not in sql:
            raise DatabaseError("outcome not written")
        return execute(sql, *args)

    if outcome == "outcome_not_written":
        with (
            connection.execute_wrapper(refuse_after_transmission),
            pytest.raises(DatabaseError, match="outcome not written"),
        ):
            send.send()
    else:
        assert send.send() is (outcome == "sent")

    assert sender_locks() == 0
    assert send.status() == status


@pytest.mark.parametrize("kind", sorted(SENDERS))
def test_a_refused_sender_lock_release_closes_the_connection_and_keeps_the_outcome(
    relay: Script, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    send = SENDERS[kind]()

    def refuse_unlock(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        if "pg_advisory_unlock_shared" in sql:
            raise DatabaseError("unlock refused")
        return execute(sql, *args)

    with connection.execute_wrapper(refuse_unlock):
        assert send.send()

    assert connection.connection is None
    assert "mail_sender_lock_not_released reason=DatabaseError" in caplog.text
    assert sender_locks() == 0
    assert send.status() == "sent"
    assert len(relay.transactions) == 1


@pytest.mark.parametrize(
    ("lock", "key"),
    [
        ("SELECT pg_advisory_lock_shared(%s, %s)", [0x50594F42, 1]),
        ("SELECT pg_advisory_lock_shared(%s)", [(SENDER_LOCK_SPACE << 32) | 5]),
    ],
)
def test_a_lock_outside_the_sender_lock_space_is_not_counted(lock: str, key: list[int]) -> None:
    with connection.cursor() as cursor:
        cursor.execute(lock, key)
    try:
        assert printed() == {"transmitting": 0, "oldest_seconds": 0}
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock_all()")


def test_the_oldest_sender_at_work_is_aged_by_the_monotonic_clock_alone(
    relay: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    began = 5000.0
    clock = [began]
    monkeypatch.setattr(transmitting, "monotonic", lambda: clock[0], raising=False)
    delivery = ready([REMINDER_ADDRESS])
    sender = HeldSender(lambda: process_notification(delivery.pk, SLOT))
    relay.before_reply = sender.hold_at("RCPT")
    wall = timezone.now()

    with sender.running():
        clock[0] = began + watchdog.LASTING_DEFERRAL_SECONDS - 1
        assert printed_at(wall)["oldest_seconds"] == watchdog.LASTING_DEFERRAL_SECONDS - 1
        assert printed_at(wall + 2 * SECOND)["oldest_seconds"] == (
            watchdog.LASTING_DEFERRAL_SECONDS - 1
        )
        assert printed_at(wall - timedelta(hours=1))["oldest_seconds"] == (
            watchdog.LASTING_DEFERRAL_SECONDS - 1
        )
        clock[0] = began + watchdog.LASTING_DEFERRAL_SECONDS
        assert printed_at(wall) == {
            "transmitting": 1,
            "oldest_seconds": watchdog.LASTING_DEFERRAL_SECONDS,
        }

    assert sender.outcome.result(timeout=20)


def test_senders_at_work_and_claims_that_may_still_begin_add_up_and_the_oldest_sender_sets_the_age(
    relay: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    began = 5000.0
    clock = [began]
    monkeypatch.setattr(transmitting, "monotonic", lambda: clock[0])
    delivery = ready([REMINDER_ADDRESS])
    outbound_mail(lease("sending", timezone.now() + timedelta(minutes=4), None))
    sender = HeldSender(lambda: process_notification(delivery.pk, SLOT))
    relay.before_reply = sender.hold_at("RCPT")

    with sender.running():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_lock_shared(%s, %s)", [SENDER_LOCK_SPACE, int(began) + 100]
            )
        try:
            clock[0] = began + 300
            assert printed() == {"transmitting": 3, "oldest_seconds": 300}
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock_all()")

    assert sender.outcome.result(timeout=20)
    assert printed() == {"transmitting": 1, "oldest_seconds": 0}


@pytest.mark.parametrize("table", sorted(TABLES))
def test_a_claim_that_may_still_begin_counts_without_an_age(table: str) -> None:
    TABLES[table](lease("sending", NOW + timedelta(minutes=4), None))

    assert printed_at(NOW) == {"transmitting": 1, "oldest_seconds": 0}


def test_the_command_prints_the_count_and_changes_no_row() -> None:
    reminder(lease("sending", NOW + timedelta(minutes=1), None))
    outbound_mail(lease("retry", None, None))
    before = (
        list(NotificationDelivery.objects.order_by("pk").values()),
        list(OutboundMail.objects.order_by("pk").values()),
    )

    assert printed_at(NOW) == {"transmitting": 1, "oldest_seconds": 0}
    assert before == (
        list(NotificationDelivery.objects.order_by("pk").values()),
        list(OutboundMail.objects.order_by("pk").values()),
    )


def test_no_mail_in_flight_prints_zero() -> None:
    outbound_mail(lease("sent", None, MARKED))

    assert printed_at(NOW) == {"transmitting": 0, "oldest_seconds": 0}


def test_a_sender_lock_already_gone_at_release_closes_the_connection_and_raises_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with sender_at_work() as at_work:
        with transaction.atomic():
            at_work.take()
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock_all()")

    assert connection.connection is None
    assert "mail_sender_lock_not_released reason=not_held" in caplog.text
    assert sender_locks() == 0


def test_an_interrupted_lock_acquisition_leaves_no_sender_after_rollback() -> None:
    def interrupt(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        result = execute(sql, *args)
        if "pg_advisory_lock_shared" in sql:
            raise TimeLimitExceeded
        return result

    with (
        pytest.raises(TimeLimitExceeded),
        connection.execute_wrapper(interrupt),
        sender_at_work(delivery_id=2**40) as at_work,
        transaction.atomic(),
    ):
        at_work.take()

    assert transmitting_count() == 0
    assert sender_locks(transmitting.DELIVERY_SENDER_LOCK_SPACE) == 0


def test_a_time_limit_during_the_release_closes_the_connection_and_propagates() -> None:
    def interrupt(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        if "pg_advisory_unlock_shared" in sql:
            raise TimeLimitExceeded
        return execute(sql, *args)

    with (
        pytest.raises(TimeLimitExceeded),
        connection.execute_wrapper(interrupt),
        sender_at_work() as at_work,
        transaction.atomic(),
    ):
        at_work.take()

    assert connection.connection is None
    assert sender_locks() == 0


def test_a_time_limit_while_the_release_checks_its_connection_closes_it_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted(_wrapper: object) -> bool:
        raise TimeLimitExceeded

    monkeypatch.setattr(type(connections["default"]), "is_usable", interrupted)
    with (
        pytest.raises(TimeLimitExceeded),
        sender_at_work() as at_work,
        transaction.atomic(),
    ):
        at_work.take()

    monkeypatch.undo()
    assert connection.connection is None
    assert sender_locks() == 0


def test_the_sender_lock_refuses_a_pooled_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    with transaction.atomic():
        monkeypatch.setitem(connection.settings_dict, "OPTIONS", {"pool": True})
        with pytest.raises(ImproperlyConfigured, match="direct PostgreSQL"):
            SenderLock().take()
        monkeypatch.undo()

    assert sender_locks() == 0


def test_the_sender_lock_is_taken_only_inside_the_transaction_of_the_marker() -> None:
    with pytest.raises(TransactionManagementError):
        SenderLock().take()

    assert sender_locks() == 0


def test_physical_purge_defers_a_transmitting_forecast_without_blocking_other_regions(
    relay: Script,
) -> None:
    from pyracast.regions.models import Region
    from tests.support.domain import make_system

    delivery = ready([REMINDER_ADDRESS])
    region = delivery.schedule.region
    other = make_system(label="expired")
    sender = HeldSender(lambda: process_notification(delivery.pk, SLOT))
    relay.before_reply = sender.hold_at("RCPT")
    due = timezone.now() + trash.RETENTION + timedelta(days=1)
    with sender.running():
        trash_the_region(delivery)
        trash.trash_region(Member(other.member), other.tenant.pk, other.region.pk)
        assert trash.purge_expired(due)["regions"] == 1
        assert not Region.objects.filter(pk=other.region.pk).exists()
        region.refresh_from_db()
        assert region.purge_started_at == due
        delivery.refresh_from_db()
        assert delivery.status == "uncertain"
        assert delivery.lease_token is not None
        assert transmitting_count() == 1
    assert sender.outcome.result(timeout=20)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert len(relay.transactions) == 1
    assert trash.purge_expired(due)["regions"] == 1
    assert not Region.objects.filter(pk=region.pk).exists()


def test_physical_purge_scrubs_inflight_purge_warning_and_accepts_original_late_outcome(
    relay: Script,
) -> None:
    from pyracast.purge_warning import warn_before_purge
    from tests.support.domain import make_system

    system = make_system()
    user = system.member
    user.email = ACCOUNT_ADDRESS
    user.save(update_fields=["email"])
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    region = trash.trash_region(Member(user), system.tenant.pk, system.region.pk)
    due = trash.purge_due_of(region)
    warning_time = due - timedelta(days=1)
    assert warn_before_purge(warning_time) == 1
    notice = OutboundMail.objects.get()
    sender = HeldSender(lambda: send_outbound_mail(notice.pk, warning_time))
    relay.before_reply = sender.hold_at("RCPT")
    with sender.running():
        notice.refresh_from_db()
        token = notice.lease_token
        assert token is not None
        assert trash.purge_expired(due)["regions"] == 1
        notice.refresh_from_db()
        assert (notice.status, notice.recipient, notice.context, notice.lease_token) == (
            "uncertain",
            "",
            {},
            token,
        )
        assert (
            notice.recipient_user_id,
            notice.tenant_id,
            notice.plant_id,
            notice.audit_event_id,
        ) == (None,) * 4
    assert sender.outcome.result(timeout=20)
    notice.refresh_from_db()
    assert (notice.status, notice.lease_token) == ("sent", None)
    assert not send_outbound_mail(notice.pk, due)
    assert len(relay.transactions) == 1


def test_purge_settles_an_interrupted_forecast_after_its_sender_session_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = reminder(lease("sending", NOW + SECOND, MARKED))
    trash_the_region(delivery)
    due = timezone.now() + trash.RETENTION + timedelta(days=1)
    with sender_at_work(delivery_id=delivery.pk) as lock:
        with transaction.atomic():
            lock.take()
        connection.close()
    assert sender_locks() == 0
    monkeypatch.setattr(trash, "PURGE_STATEMENT_BUDGET", 1)
    assert trash.purge_expired(due)["regions"] == 0
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error, delivery.lease_token) == (
        "uncertain",
        "interrupted_send",
        None,
    )
    monkeypatch.undo()
    assert trash.purge_expired(due)["regions"] == 1
    assert not NotificationDelivery.objects.filter(pk=delivery.pk).exists()
# Run once beside this change.
