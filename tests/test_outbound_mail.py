import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from django.contrib.auth.models import User
from django.core.mail import EmailMessage
from django.core.mail.backends.base import BaseEmailBackend
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.db.models import F
from django.test import Client, override_settings
from django.utils import timezone
from psycopg import sql
from psycopg.errors import CheckViolation

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import (
    accept_workspace_invitation,
    invitation_digest,
    invite_workspace_member,
    revoke_workspace_invitation,
)
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.background.clock import Clock
from pyracast.background.retry_policy import MAIL
from pyracast.errors import DomainError
from pyracast.mail.errors import NotSentError, PermanentlyNotSentError, SendCancelledError
from pyracast.orchestration.delivery_health import delivery_health
from tests.support.api import verified_admin
from tests.support.delivery_health import health_count
from tests.support.outbox import after_the_lease, deliver_mail

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
MAX_ATTEMPTS = MAIL.max_attempts


class WorkerCrash(BaseException):
    pass


class Transport(BaseEmailBackend):
    sent: ClassVar[list[EmailMessage]] = []
    open_failure: ClassVar[BaseException | None] = None
    send_failure: ClassVar[BaseException | None] = None
    failure_after_acceptance: ClassVar[BaseException | None] = None
    delay: ClassVar[float] = 0.0
    on_open: ClassVar[Callable[[], None] | None] = None

    def open(self) -> bool:
        if self.open_failure is not None:
            raise self.open_failure
        if Transport.on_open is not None:
            Transport.on_open()
        return True

    def send_messages(self, email_messages: Sequence[EmailMessage] | None) -> int:
        assert email_messages is not None
        if self.send_failure is not None:
            raise self.send_failure
        time.sleep(self.delay)
        self.sent.extend(email_messages)
        if self.failure_after_acceptance is not None:
            raise self.failure_after_acceptance
        return len(email_messages)


@pytest.fixture(autouse=True)
def transport() -> Iterator[type[Transport]]:
    Transport.sent = []
    Transport.open_failure = Transport.send_failure = Transport.failure_after_acceptance = None
    Transport.delay = 0.0
    Transport.on_open = None
    with override_settings(MAILERS={"default": {"BACKEND": "tests.test_outbound_mail.Transport"}}):
        yield Transport


@pytest.fixture
def workspace() -> tuple[Tenant, User]:
    tenant = Tenant.objects.create(name="Solar workspace")
    administrator = User.objects.create_user(username="workspace-admin", email="admin@example.com")
    Membership.objects.create(tenant=tenant, user=administrator, role=WorkspaceRole.ADMIN)
    return tenant, administrator


def invite(workspace: tuple[Tenant, User]) -> WorkspaceInvitation:
    tenant, administrator = workspace
    return invite_workspace_member(Member(administrator), tenant.pk, "guest@example.com")


def mailed_token(message: EmailMessage) -> str:
    match = re.search(r"token=([A-Za-z0-9_-]+)", str(message.body))
    assert match is not None
    return match.group(1)


def tables_holding(text: str) -> list[str]:
    found = []
    with connection.cursor() as cursor:
        for table in connection.introspection.table_names():
            cursor.execute(
                sql.SQL(
                    "SELECT count(*) FROM {} AS stored"
                    " WHERE strpos(row_to_json(stored)::text, %s) > 0"
                ).format(sql.Identifier(table)),
                [text],
            )
            if cursor.fetchone() != (0,):
                found.append(table)
    return found


def outbound_state() -> list[tuple[str, int, str]]:
    from pyracast.accounts.models import OutboundMail

    return list(OutboundMail.objects.order_by("pk").values_list("status", "attempts", "last_error"))


def test_an_invitation_is_answered_before_its_mail_is_sent(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    tenant, administrator = workspace
    client = Client()
    client.force_login(administrator)

    response = client.post(
        f"/api/tenants/{tenant.pk}/invitations/",
        {"email": "guest@example.com"},
        content_type="application/json",
    )

    assert (response.status_code, response.json()["delivery_status"]) == (201, "pending")
    assert transport.sent == []
    assert deliver_mail() == 1
    (message,) = transport.sent
    assert message.to == ["guest@example.com"]
    invitation = WorkspaceInvitation.objects.get()
    assert invitation.token_hash == invitation_digest(mailed_token(message))
    assert invitation.delivery_status == "sent"


def test_no_row_or_log_line_holds_the_invitation_token_or_link(
    workspace: tuple[Tenant, User],
    transport: type[Transport],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(logging.getLogger("pyracast"), "propagate", True)
    caplog.set_level(logging.DEBUG)
    transport.send_failure = NotSentError("relay refused the message")
    invite(workspace)
    deliver_mail()
    transport.send_failure = None
    deliver_mail(timezone.now() + timedelta(hours=1))

    (message,) = transport.sent
    token = mailed_token(message)
    link = re.search(r"\S*token=\S+", str(message.body))
    assert link is not None
    for secret in (token, link.group(0)):
        assert tables_holding(secret) == []
        assert not [record for record in caplog.records if secret in record.getMessage()]


def test_an_invitation_closed_before_its_mail_is_sent_is_not_mailed(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    tenant, administrator = workspace
    invitation = invite(workspace)
    revoke_workspace_invitation(Member(administrator), tenant.pk, invitation.pk)

    assert deliver_mail() == 0

    assert transport.sent == []
    assert outbound_state() == [("skipped", 1, "invitation_unavailable")]
    assert WorkspaceInvitation.objects.get().token_hash is None


def test_a_definite_non_send_is_retried_with_a_fresh_token(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    invitation = invite(workspace)
    transport.send_failure = NotSentError("relay refused the connection")
    assert deliver_mail() == 0
    assert outbound_state() == [("retry", 1, "mail_not_sent")]
    first_digest = WorkspaceInvitation.objects.get().token_hash

    transport.send_failure = None
    assert deliver_mail(timezone.now() + timedelta(minutes=5)) == 1

    (message,) = transport.sent
    invitation.refresh_from_db()
    assert invitation.token_hash == invitation_digest(mailed_token(message)) != first_digest
    assert outbound_state() == [("sent", 2, "")]


def test_a_transient_non_send_adds_boundary_jitter_to_retry_backoff(
    workspace: tuple[Tenant, User],
    transport: type[Transport],
    monkeypatch: pytest.MonkeyPatch,
    retry_jitter: Callable[[int], None],
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    retry_jitter(30)
    invite(workspace)
    transport.send_failure = NotSentError("relay refused the connection")
    moment = timezone.now()
    assert deliver_mail(moment) == 0
    mail = OutboundMail.objects.get()
    assert (mail.status, mail.attempts, mail.available_at) == (
        "retry",
        1,
        moment + timedelta(seconds=90),
    )


def test_retries_end_after_a_bound_and_the_failure_is_reported(
    workspace: tuple[Tenant, User],
    transport: type[Transport],
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    invite(workspace)
    transport.open_failure = NotSentError("relay unavailable")
    moment = timezone.now()
    for _ in range(MAX_ATTEMPTS + 2):
        deliver_mail(moment)
        moment += timedelta(hours=1)

    assert outbound_state() == [("failed", MAX_ATTEMPTS, "mail_not_sent")]
    assert WorkspaceInvitation.objects.get().delivery_status == "failed"
    (report,) = [
        record
        for record in pyracast_logs.records
        if record.getMessage().startswith("outbound_mail_failed")
    ]
    assert report.levelno == logging.ERROR
    assert "guest@example.com" not in report.getMessage()
    assert "relay unavailable" not in pyracast_logs.text
    assert health_count("failed_outbound_mail", moment, timedelta(minutes=5)) == 1


def test_a_permanent_refusal_fails_at_once(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    invite(workspace)
    transport.send_failure = PermanentlyNotSentError("mailbox unknown")

    deliver_mail()

    assert outbound_state() == [("failed", 1, "mail_rejected")]


def test_a_crash_before_transmission_is_retried_once_the_lease_ends(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    invite(workspace)
    transport.open_failure = WorkerCrash()
    with pytest.raises(WorkerCrash):
        deliver_mail()
    assert outbound_state() == [("sending", 1, "")]
    transport.open_failure = None

    assert deliver_mail() == 0
    assert deliver_mail(after_the_lease()) == 1

    assert len(transport.sent) == 1
    assert outbound_state() == [("sent", 2, "")]


def test_an_intent_its_worker_abandoned_is_reported_once_its_lease_ends(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    invite(workspace)
    transport.open_failure = WorkerCrash()
    with pytest.raises(WorkerCrash):
        deliver_mail()

    assert health_count("overdue_outbound_mail", timezone.now(), timedelta(minutes=5)) == 0
    health = delivery_health(after_the_lease(), timedelta(minutes=5))
    assert health.counts["overdue_outbound_mail"] == 1


@pytest.mark.parametrize(
    ("interruption", "transmitted"), [("send_failure", 0), ("failure_after_acceptance", 1)]
)
def test_an_interruption_after_the_transmit_marker_is_reported_and_never_sent_again(
    workspace: tuple[Tenant, User], transport: type[Transport], interruption: str, transmitted: int
) -> None:
    invite(workspace)
    setattr(transport, interruption, WorkerCrash())
    with pytest.raises(WorkerCrash):
        deliver_mail()
    setattr(transport, interruption, None)

    for moment in (after_the_lease(), after_the_lease() + timedelta(hours=1)):
        assert deliver_mail(moment) == 0

    assert len(transport.sent) == transmitted
    assert outbound_state() == [("uncertain", 1, "interrupted_send")]
    assert WorkspaceInvitation.objects.get().delivery_status == "uncertain"
    health = delivery_health(timezone.now() + timedelta(hours=2), timedelta(minutes=5))
    assert (health.counts["uncertain_outbound_mail"], health.counts["failed_outbound_mail"]) == (
        1,
        0,
    )


def test_an_uncertain_invitation_holds_no_token_and_can_be_sent_again(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    tenant, administrator = workspace
    invite(workspace)
    transport.failure_after_acceptance = WorkerCrash()
    with pytest.raises(WorkerCrash):
        deliver_mail()
    transport.failure_after_acceptance = None
    assert deliver_mail(after_the_lease()) == 0
    (unknown,) = transport.sent
    assert outbound_state() == [("uncertain", 1, "interrupted_send")]
    assert tables_holding(mailed_token(unknown)) == []
    from pyracast.notifications.outbox import LEASE_DURATION

    # The outcome is known once the lease ends, five minutes after the invitation.
    WorkspaceInvitation.objects.update(created_at=F("created_at") - LEASE_DURATION)
    client = Client()
    client.force_login(administrator)

    response = client.post(
        f"/api/tenants/{tenant.pk}/invitations/",
        {"email": "guest@example.com"},
        content_type="application/json",
    )

    assert (response.status_code, response.json()["delivery_status"]) == (201, "pending")
    assert deliver_mail() == 1
    guest = User.objects.create_user(username="guest", email="guest@example.com")
    guest.emailaddress_set.create(email=guest.email, verified=True, primary=True)
    assert accept_workspace_invitation(guest, mailed_token(transport.sent[-1])).tenant_id == (
        tenant.pk
    )


def test_an_invitation_whose_mail_ends_uncertain_at_once_can_be_reissued_at_once(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    tenant, administrator = workspace
    invite(workspace)
    transport.failure_after_acceptance = TimeoutError("relay answer lost")
    assert deliver_mail() == 0
    transport.failure_after_acceptance = None
    assert outbound_state() == [("uncertain", 1, "mail_outcome_uncertain")]
    client = Client()
    client.force_login(administrator)

    response = client.post(
        f"/api/tenants/{tenant.pk}/invitations/",
        {"email": "guest@example.com"},
        content_type="application/json",
    )

    assert response.status_code == 201
    assert response.json()["delivery_status"] == "pending"
    assert deliver_mail() == 1


def test_an_invitation_whose_mail_failed_can_be_sent_again_at_once(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    tenant, administrator = workspace
    invite(workspace)
    transport.send_failure = PermanentlyNotSentError("mailbox refused")
    assert deliver_mail() == 0
    transport.send_failure = None
    assert WorkspaceInvitation.objects.get().delivery_status == "failed"
    client = Client()
    client.force_login(administrator)

    response = client.post(
        f"/api/tenants/{tenant.pk}/invitations/",
        {"email": "guest@example.com"},
        content_type="application/json",
    )

    assert response.status_code == 201
    assert response.json()["delivery_status"] == "pending"
    assert deliver_mail() == 1


def test_an_intent_that_expires_while_its_row_lock_is_awaited_is_skipped(
    workspace: tuple[Tenant, User], transport: type[Transport], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications import outbox

    invite(workspace)
    moment = timezone.now()
    OutboundMail.objects.update(expires_at=moment + timedelta(seconds=10))
    elapsed = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: elapsed[0])
    )
    locked = Event()

    def hold_the_row_past_the_expiry() -> None:
        close_old_connections()
        try:
            with transaction.atomic():
                OutboundMail.objects.select_for_update().get()
                locked.set()
                with connection.cursor() as cursor:
                    for _ in range(200):
                        cursor.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
                        if cursor.fetchone() != (0,):
                            break
                        time.sleep(0.05)
                elapsed[0] = 20.0
        finally:
            connections.close_all()

    holder = Thread(target=hold_the_row_past_the_expiry)

    def lock_the_row() -> None:
        holder.start()
        assert locked.wait(timeout=10)

    transport.on_open = lock_the_row

    assert not outbox.send_outbound_mail(OutboundMail.objects.get().pk, moment)
    holder.join(timeout=10)

    assert transport.sent == []
    assert outbound_state() == [("skipped", 1, "expired")]


def test_uncertain_intents_are_counted_apart_from_failed_ones_and_listed_in_the_console(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail

    tenant, administrator = workspace
    invite(workspace)
    invite_workspace_member(Member(administrator), tenant.pk, "second@example.com")
    unknown, refused = OutboundMail.objects.order_by("pk")
    transport.failure_after_acceptance = WorkerCrash()
    with pytest.raises(WorkerCrash):
        send_outbound_mail(unknown.pk, timezone.now())
    transport.failure_after_acceptance = None
    transport.send_failure = PermanentlyNotSentError("mailbox unknown")
    assert not send_outbound_mail(refused.pk, timezone.now())
    assert not send_outbound_mail(unknown.pk, after_the_lease())

    health = delivery_health(after_the_lease(), timedelta(minutes=5))
    assert (health.counts["uncertain_outbound_mail"], health.counts["failed_outbound_mail"]) == (
        1,
        1,
    )
    console, _ = verified_admin()
    assert not any(
        check.key in {"uncertain_outbound_mail", "failed_outbound_mail"}
        for check in console.get("/admin/").context["health_summary"].checks
    )
    (check,) = [
        check
        for check in console.get("/admin/operations/").context["history_checks"]
        if check.key == "uncertain_outbound_mail"
    ]
    listed = console.get(check.action_url).context["cl"].result_list
    assert [mail.pk for mail in listed] == [unknown.pk]


def test_concurrent_workers_send_one_intent_once(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    from pyracast.notifications.outbox import send_outbound_mail

    invitation = invite(workspace)
    (mail_id,) = invitation.outboundmail_set.values_list("pk", flat=True)
    transport.delay = 0.3
    start = Barrier(4)

    def work() -> bool:
        close_old_connections()
        try:
            start.wait(timeout=10)
            return send_outbound_mail(mail_id, timezone.now())
        finally:
            connections.close_all()

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: work(), range(4)))

    assert sorted(results) == [False, False, False, True]
    assert len(transport.sent) == 1
    assert outbound_state() == [("sent", 1, "")]


def test_an_accepted_invitation_keeps_the_token_of_its_only_send(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    tenant, _ = workspace
    invite(workspace)
    deliver_mail()
    guest = User.objects.create_user(username="guest", email="guest@example.com")
    guest.emailaddress_set.create(email=guest.email, verified=True, primary=True)

    membership = accept_workspace_invitation(guest, mailed_token(transport.sent[0]))

    assert membership.tenant_id == tenant.pk
    with pytest.raises(DomainError):
        accept_workspace_invitation(guest, "not-the-token")


def test_the_dispatcher_publishes_a_due_intent_once_a_minute(
    workspace: tuple[Tenant, User],
) -> None:
    from pyracast.notifications.outbox import publish_due_mail

    invite(workspace)
    published: list[int] = []
    moment = timezone.now()

    counts: list[Any] = [
        publish_due_mail(published.append, moment + timedelta(seconds=offset))
        for offset in (0, 2, 30, 61)
    ]

    assert counts == [1, 0, 0, 1]
    assert len(set(published)) == 1


def test_an_unclassified_failure_before_transmission_is_retried(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    invite(workspace)
    transport.open_failure = RuntimeError("relay socket closed")

    assert deliver_mail() == 0

    assert outbound_state() == [("retry", 1, "mail_not_sent")]


def test_the_worker_ignores_intents_it_may_not_claim(workspace: tuple[Tenant, User]) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail

    invite(workspace)
    mail = OutboundMail.objects.get()
    moment = timezone.now()
    OutboundMail.objects.filter(pk=mail.pk).update(
        status="retry", available_at=moment + timedelta(minutes=1)
    )
    assert not send_outbound_mail(mail.pk, moment)
    OutboundMail.objects.filter(pk=mail.pk).update(status="sent", finished_at=moment)
    assert not send_outbound_mail(mail.pk, moment + timedelta(minutes=2))
    assert not send_outbound_mail(mail.pk + 1, moment)


def test_a_worker_that_loses_its_lease_before_transmission_sends_nothing(
    workspace: tuple[Tenant, User], transport: type[Transport], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications import outbox

    invite(workspace)
    clock = iter([0.0, outbox.LEASE_DURATION.total_seconds() + 1, 400.0, 400.0])
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: next(clock))
    )

    assert not outbox.send_outbound_mail(OutboundMail.objects.get().pk, timezone.now())

    assert transport.sent == []
    assert outbound_state() == [("retry", 1, "interrupted_connection")]


def test_another_worker_taking_the_intent_over_stops_this_one(
    workspace: tuple[Tenant, User], transport: type[Transport], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications import outbox

    invite(workspace)
    taken_over = uuid.uuid4()

    def take_over(message: EmailMessage, *, before_send: Any) -> None:
        OutboundMail.objects.update(lease_token=taken_over)
        if not before_send():
            raise SendCancelledError

    monkeypatch.setattr(outbox, "send", take_over)

    assert not outbox.send_outbound_mail(OutboundMail.objects.get().pk, timezone.now())
    assert OutboundMail.objects.get().lease_token == taken_over


def test_an_outcome_after_a_takeover_is_not_recorded(
    workspace: tuple[Tenant, User], transport: type[Transport], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications import outbox

    invite(workspace)

    def sent_then_taken_over(message: EmailMessage, *, before_send: Any) -> None:
        assert before_send()
        OutboundMail.objects.update(lease_token=uuid.uuid4())

    monkeypatch.setattr(outbox, "send", sent_then_taken_over)

    assert not outbox.send_outbound_mail(OutboundMail.objects.get().pk, timezone.now())
    assert outbound_state() == [("sending", 1, "")]


def test_an_intent_that_expires_while_its_connection_opens_is_skipped(
    workspace: tuple[Tenant, User], transport: type[Transport], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications import outbox

    invite(workspace)
    moment = timezone.now()
    OutboundMail.objects.update(expires_at=moment + timedelta(seconds=10))
    clock = iter([0.0, 20.0, 20.0])
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: next(clock))
    )

    assert not outbox.send_outbound_mail(OutboundMail.objects.get().pk, moment)

    assert transport.sent == []
    assert outbound_state() == [("skipped", 1, "expired")]


def test_the_worker_actor_sends_the_intent_it_is_given(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.runtime import deliver_outbound_mail

    invite(workspace)

    deliver_outbound_mail(OutboundMail.objects.get().pk)

    assert len(transport.sent) == 1


def test_ended_intents_are_purged_after_a_week(
    workspace: tuple[Tenant, User], transport: type[Transport]
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.retention import RETENTION

    finished_mail = next(entry for entry in RETENTION if entry.rows == "finished_mail")
    invite(workspace)
    invite_workspace_member(Member(workspace[1]), workspace[0].pk, "second@example.com")
    finished = timezone.now()
    first, second = OutboundMail.objects.order_by("pk")
    deliver_mail(finished)
    OutboundMail.objects.filter(pk=first.pk).update(finished_at=finished - timedelta(days=7))

    assert finished_mail.run(finished + timedelta(seconds=1)) == 1
    assert list(OutboundMail.objects.values_list("pk", flat=True)) == [second.pk]


def test_an_outbound_mail_names_its_kind_and_status() -> None:
    from pyracast.accounts.models import OutboundMail

    mail = OutboundMail(pk=7, kind="workspace_invitation", status="pending")

    assert str(mail) == "Outbound mail 7 (workspace_invitation): pending"


def test_plant_notice_check_and_sender_guard_scrubbed_and_unbound_rows() -> None:
    from pyracast.accounts.models import OutboundMail, OutboundMailKind
    from pyracast.notifications.outbox import send_outbound_mail
    from tests.support.domain import NOW, make_system

    system = make_system()
    scrubbed = OutboundMail.objects.create(
        kind=OutboundMailKind.PLANT_APPROVED,
        status="skipped",
        recipient="",
        language="en",
        context={},
        created_at=NOW,
        available_at=NOW,
        expires_at=NOW + timedelta(days=1),
        finished_at=NOW,
        last_error="subject_unavailable",
    )
    account = OutboundMail.objects.create(
        kind=OutboundMailKind.PASSWORD_CHANGED,
        status="pending",
        recipient="recipient@example.com",
        language="en",
        context={},
        created_at=NOW,
        available_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )
    assert not send_outbound_mail(scrubbed.pk, NOW)
    for target, values in (
        (scrubbed, {"status": "pending"}),
        (scrubbed, {"tenant_id": system.tenant.pk}),
        (scrubbed, {"context": {"subject_id": "1"}}),
        (scrubbed, {"finished_at": None}),
        (account, {"recipient_user_id": system.member.pk}),
    ):
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            OutboundMail.objects.filter(pk=target.pk).update(**values)
        assert isinstance(error.value.__cause__, CheckViolation)
        assert error.value.__cause__.diag.constraint_name == "outboundmail_plant_notice_chk"
