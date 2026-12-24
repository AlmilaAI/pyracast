"""What a mail to a company does when something happens between its steps."""

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import SupportVisit
from pyracast.background.retry_policy import MAIL
from pyracast.errors import ConflictError, DomainError
from pyracast.mail.errors import MailFailure, NotSentError
from pyracast.outreach import operations, queue, runtime
from pyracast.outreach.models import (
    Contact,
    ContactReason,
    HeldBack,
    MailRefusal,
    OutreachMail,
    OutreachOutcome,
    OutreachStatus,
    SenderDetails,
)
from pyracast.outreach.operations import NewContact, When
from pyracast.outreach.people import Firm
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    add_contact,
    draft,
    firm_with_team,
    plan,
    platform_operator,
    seen,
    sender,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
LEAVES = NOON + timedelta(minutes=5)


@pytest.fixture(autouse=True)
def mailbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[Mailbox]]:
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    Mailbox.reset()
    with override_settings(**CONNECTED):
        yield Mailbox
    Mailbox.reset()


@pytest.fixture
def operator() -> User:
    user = platform_operator()
    sender(user)
    return user


def planned(operator: User) -> OutreachMail:
    return plan(operator, draft(operator, firm_with_team()[0]), NOON)[0]


def state(row: OutreachMail) -> tuple[str, str]:
    row.refresh_from_db()
    return row.status, row.held_back


def raising(error: Exception, before: Callable[[], object] = lambda: None) -> Callable[[], None]:
    def fail() -> None:
        before()
        raise error

    return fail


@pytest.mark.parametrize("transmitting", [False, True])
def test_an_unknown_failure_is_uncertain_only_after_the_marker(
    operator: User, mailbox: type[Mailbox], transmitting: bool
) -> None:
    row = planned(operator)
    setattr(mailbox, "on_send" if transmitting else "on_open", raising(RuntimeError()))
    queue.send_outreach_mail(row.pk, LEAVES)
    assert state(row) == (("uncertain", "") if transmitting else ("planned", HeldBack.NOT_SENT))


def test_a_mail_that_never_got_through_returns_to_its_draft(
    operator: User, mailbox: type[Mailbox]
) -> None:
    row = planned(operator)
    OutreachMail.objects.filter(pk=row.pk).update(attempts=MAIL.max_attempts - 1)
    mailbox.on_open = raising(NotSentError())
    queue.send_outreach_mail(row.pk, LEAVES)
    assert state(row) == ("draft", HeldBack.NOT_SENT)


def test_a_connection_that_took_longer_than_the_lease_sends_nothing(
    operator: User, mailbox: type[Mailbox]
) -> None:
    row = planned(operator)

    def outlast_the_lease() -> None:
        OutreachMail.objects.filter(pk=row.pk).update(
            lease_expires_at=LEAVES - timedelta(seconds=1)
        )

    mailbox.on_open = outlast_the_lease
    queue.send_outreach_mail(row.pk, LEAVES)
    assert mailbox.sent == []
    assert state(row) == ("planned", HeldBack.NOT_SENT)


def _recovered(row: OutreachMail) -> None:
    queue.send_outreach_mail(row.pk, LEAVES + queue.LEASE_DURATION + timedelta(minutes=1))
    assert state(row) == ("uncertain", "")


@pytest.mark.parametrize(
    ("error", "result"),
    [
        (None, ("sent", "")),
        (NotSentError(), ("draft", HeldBack.NOT_SENT)),
        (NotSentError(code=MailFailure.RATE_LIMITED), ("draft", HeldBack.DAILY_LIMIT)),
    ],
)
def test_a_late_answer_corrects_an_uncertain_mail(
    operator: User,
    mailbox: type[Mailbox],
    error: Exception | None,
    result: tuple[str, str],
) -> None:
    row = planned(operator)

    def answer_late() -> None:
        _recovered(row)
        if error is not None:
            raise error

    mailbox.on_send = answer_late
    queue.send_outreach_mail(row.pk, LEAVES)
    assert state(row) == result


@pytest.mark.parametrize("error", [None, NotSentError(), RuntimeError()])
def test_an_answer_for_a_deleted_mail_changes_nothing(
    operator: User, mailbox: type[Mailbox], error: Exception | None
) -> None:
    row = planned(operator)

    def erase() -> None:
        OutreachMail.objects.filter(pk=row.pk).delete()
        if error is not None:
            raise error

    mailbox.on_send = erase
    queue.send_outreach_mail(row.pk, LEAVES)
    queue.send_outreach_mail(row.pk, LEAVES)
    assert not OutreachMail.objects.exists()
    assert not SenderDetails.objects.exclude(mailbox_refused_at=None).exists()


def test_nothing_happens_before_the_time_or_to_a_draft(
    operator: User, mailbox: type[Mailbox]
) -> None:
    row = planned(operator)
    queue.send_outreach_mail(row.pk, NOON)
    assert state(row) == ("planned", "")
    for _press in range(2):
        assert operations.stop(Platform(operator), [row.pk])[1] == 0
    queue.send_outreach_mail(row.pk, LEAVES)
    assert state(row) == ("draft", HeldBack.STOPPED)
    assert mailbox.sent == []


def test_the_sender_and_the_day_are_checked_at_departure(
    operator: User, mailbox: type[Mailbox]
) -> None:
    first, second = planned(operator), planned(operator)
    SenderDetails.objects.update(daily_limit_at=NOON)
    queue.send_outreach_mail(first.pk, LEAVES)
    assert state(first) == ("draft", HeldBack.DAILY_LIMIT)
    SenderDetails.objects.all().delete()
    queue.send_outreach_mail(second.pk, LEAVES)
    assert state(second) == ("draft", HeldBack.SENDER_INCOMPLETE)
    assert mailbox.sent == []


def test_a_copy_leaves_only_to_the_address_its_writer_still_has(
    operator: User, mailbox: type[Mailbox]
) -> None:
    submission = draft(operator, firm_with_team()[0])
    copy = operations.send_copy(Platform(operator), submission, seen(submission, NOON))
    assert copy is not None
    User.objects.filter(pk=operator.pk).update(email="new@operator.example")
    queue.send_outreach_mail(copy.pk, NOON)
    assert state(copy) == ("draft", HeldBack.NOT_OF_THE_FIRM)
    assert mailbox.sent == []


def test_a_copy_is_refused_like_the_mail_itself(operator: User) -> None:
    access = Platform(operator)
    submission = draft(operator, firm_with_team()[0])
    form = seen(submission, NOON)
    assert operations.send_copy(access, uuid4(), form) is None
    with pytest.raises(ConflictError):
        operations.send_copy(access, submission, "another page")
    SenderDetails.objects.update(daily_limit_at=NOON)
    with pytest.raises(DomainError, match="no more emails"):
        operations.send_copy(access, submission, form)
    User.objects.filter(pk=operator.pk).update(email="")
    with pytest.raises(DomainError, match="no email address"):
        operations.send_copy(access, submission, form)


def test_a_refused_address_cannot_be_planned(operator: User, mailbox: type[Mailbox]) -> None:
    firm = Firm("Göl Örnek")
    add_contact(operator, firm, "info@gol.example")
    sent = plan(operator, draft(operator, firm), NOON)[0]
    waiting = draft(operator, firm)
    queue.send_outreach_mail(sent.pk, LEAVES)
    operations.record_outcome(Platform(operator), sent.pk, OutreachOutcome.NO_MORE_MAIL, "")
    with pytest.raises(DomainError, match="does not want our emails"):
        plan(operator, waiting, NOON)
    # Taking the outcome back does not take the refusal back.
    operations.record_outcome(Platform(operator), sent.pk, None, "")
    refusal = MailRefusal.objects.get()
    assert "gol.example" not in str(refusal) + refusal.address_digest


def test_a_contact_is_added_once_and_never_beside_a_member(operator: User) -> None:
    firm, user = firm_with_team()
    with pytest.raises(DomainError, match="already in the team"):
        add_contact(operator, firm, user.email.upper())
    for _press in range(2):
        add_contact(operator, firm, "info@gol.example")
    assert Contact.objects.count() == 1


def test_the_registration_is_recorded_once_and_needs_a_sender(operator: User) -> None:
    access = Platform(operator)
    operations.record_iys_registration(access)
    first = SenderDetails.objects.get().iys_registered_on
    SenderDetails.objects.update(iys_registered_on=first - timedelta(days=9) if first else None)
    operations.record_iys_registration(access)
    kept = SenderDetails.objects.get().iys_registered_on
    assert first is not None
    assert kept == first - timedelta(days=9)
    SenderDetails.objects.all().delete()
    with pytest.raises(DomainError, match="sender's details"):
        operations.record_iys_registration(access)


def test_a_support_visit_writes_no_mail(operator: User) -> None:
    firm, _user = firm_with_team()
    assert firm.tenant_id is not None
    SupportVisit.objects.create(
        user=operator,
        tenant_id=firm.tenant_id,
        workspace=firm.name,
        reason="Checking a screen",
        session_digest="a" * 64,
        started_at=NOON,
        ends_at=NOON + timedelta(minutes=30),
    )
    with pytest.raises(DomainError, match="support visit"):
        operations.add_contact(
            Platform(operator),
            firm,
            NewContact("Mehmet Demir", "mehmet@baska.example", ContactReason.ASKED, "Telefonda"),
        )


@pytest.mark.parametrize("full", [False, True])
def test_a_full_queue_leaves_the_mail_for_later(
    operator: User, monkeypatch: pytest.MonkeyPatch, full: bool
) -> None:
    row = planned(operator)
    published: list[int] = []
    actor: Any = SimpleNamespace(send=published.append)
    monkeypatch.setattr(runtime, "queue_full", lambda *_arguments: full)

    class Later(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return LEAVES.astimezone(tz)

    monkeypatch.setattr(runtime, "datetime", Later)
    assert runtime.publish_outreach_mail(actor) == (0 if full else 1)
    assert published == ([] if full else [row.pk])
    runtime.deliver_outreach_mail(row.pk)
    assert state(row) == (OutreachStatus.SENT, "")


def test_a_second_plan_of_a_day_that_ended_waits_for_the_next(operator: User) -> None:
    submission = draft(operator, firm_with_team()[0])
    SenderDetails.objects.update(daily_limit_at=NOON)
    with pytest.raises(DomainError, match="no more emails"):
        plan(operator, submission, NOON)
    assert plan(operator, submission, NOON, When.WORKDAY)
