import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db import connections
from django.test import Client, override_settings
from django.utils import timezone

from pyracast import settings as project_settings
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.accounts.operations import remove_workspace_member
from pyracast.background.lease import holding
from pyracast.erasure import erase_account
from pyracast.errors import ConflictError, DomainError, ForbiddenError
from pyracast.mail.errors import DeliveryUncertainError, MailFailure, NotSentError
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.transmitting import transmitting_mail
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.models import RestoreHold
from pyracast.orchestration.restore_hold import hold_after_restore
from pyracast.outreach import departure, operations, queue
from pyracast.outreach.models import (
    Contact,
    ContactReason,
    HeldBack,
    MailRefusal,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
    RefusalSource,
    SenderDetails,
)
from pyracast.outreach.operations import When
from pyracast.outreach.people import Firm, find_firms, outsiders, picked_with_roles, team
from pyracast.outreach.refusals import address_digest, mail_outcome, masked, refuse_by_link, refused
from pyracast.outreach.runtime import deliver_outreach_mail
from pyracast.outreach.wording import hints, refuse_figures_and_verdicts
from tests.support.concurrency import behind_open_transaction
from tests.support.delivery_health import alarm_count
from tests.support.notifications import SLOT, ready
from tests.support.outreach import (
    CONNECTED,
    LOCAL_MAIL,
    MAILBOX,
    NOON,
    Mailbox,
    add_contact,
    draft,
    firm_with_team,
    local,
    plan,
    platform_operator,
    seen,
    sender,
    token_of,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
MINUTE = timedelta(minutes=1)
LEAVES = NOON + 5 * MINUTE


class WorkerCrash(BaseException):
    pass


@pytest.fixture(autouse=True)
def mailbox() -> Iterator[type[Mailbox]]:
    Mailbox.reset()
    with override_settings(**CONNECTED):
        yield Mailbox
    Mailbox.reset()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    def set_clock(now: datetime) -> None:
        monkeypatch.setattr(timezone, "now", lambda: now)

    set_clock(NOON)
    return set_clock


@pytest.fixture
def operator(clock: Callable[[datetime], None]) -> User:
    user = platform_operator()
    sender(user)
    return user


def planned(operator: User, when: When = When.SOON) -> OutreachMail:
    firm, _user = firm_with_team()
    return plan(operator, draft(operator, firm), NOON, when)[0]


def status(row: OutreachMail) -> tuple[str, str]:
    row.refresh_from_db()
    return row.status, row.held_back


def fails(error: BaseException) -> Callable[[], None]:
    def fail() -> None:
        raise error

    return fail


def test_a_mail_leaves_once_from_the_separate_mailbox(
    operator: User, mailbox: type[Mailbox]
) -> None:
    row = planned(operator)
    assert row.planned_at == LEAVES
    published: list[int] = []

    assert queue.publish_due_outreach(published.append, NOON) == 0
    assert queue.publish_due_outreach(published.append, LEAVES) == 1
    assert queue.publish_due_outreach(published.append, LEAVES) == 0
    queue.send_outreach_mail(row.pk, LEAVES)
    queue.send_outreach_mail(row.pk, LEAVES)

    assert status(row) == ("sent", "")
    (message,) = mailbox.sent
    assert isinstance(message, EmailMultiAlternatives)
    assert message.to == [row.recipients.get().address]
    assert message.from_email == f"Deniz Örnek - Pyracast <{MAILBOX}>"
    assert message.extra_headers["Message-ID"].endswith("@posta.example>")
    assert message.subject == "Örnek GES: 30 günlük deneme"
    assert "Örnek Mah. No: 1" in str(message.body)
    assert token_of(message) not in row.html + row.text
    assert mail.outbox == []


def test_a_mail_that_nobody_could_stop_stays_here(operator: User, mailbox: type[Mailbox]) -> None:
    # The site got another address after the mail was planned.
    with override_settings(PYRACAST_PUBLIC_ORIGIN="https://before.example"):
        row = planned(operator)
    queue.send_outreach_mail(row.pk, LEAVES)
    assert mailbox.sent == []
    assert status(row) == ("draft", HeldBack.NO_REFUSAL_LINK)

    copy = plan(operator, row.submission, NOON)[0]
    for part in ("text", "html"):
        whole = getattr(copy, part)
        OutreachMail.objects.filter(pk=copy.pk).update(**{part: "Merhaba"})
        queue.send_outreach_mail(copy.pk, LEAVES)
        assert status(copy) == ("draft", HeldBack.NO_REFUSAL_LINK)
        copy = plan(operator, row.submission, NOON)[0]
        assert getattr(copy, part) == whole
    queue.send_outreach_mail(copy.pk, LEAVES)
    assert len(mailbox.sent) == 1


def test_the_typed_text_is_escaped(operator: User) -> None:
    firm, _user = firm_with_team()
    submission = draft(operator, firm)
    operations.rewrite_drafts(
        Platform(operator), submission, "Deneme", "Merhaba,\n\n<b>5 & 6</b>\nikinci"
    )
    row = plan(operator, submission, NOON)[0]
    assert "&lt;b&gt;5 &amp; 6&lt;/b&gt;<br>ikinci" in row.html
    assert "<b>5 & 6</b>" in row.text


def test_a_stop_before_the_marker_wins(operator: User, mailbox: type[Mailbox]) -> None:
    row = planned(operator)

    def stop() -> None:
        stopped, late = operations.stop(Platform(operator), [row.pk])
        assert ([item.pk for item in stopped], late) == ([row.pk], 0)

    mailbox.on_open = stop
    queue.send_outreach_mail(row.pk, LEAVES)

    assert mailbox.sent == []
    assert status(row) == ("draft", HeldBack.STOPPED)


def test_a_stop_after_the_marker_is_too_late(operator: User, mailbox: type[Mailbox]) -> None:
    row = planned(operator)
    answers: list[tuple[list[OutreachMail], int]] = []
    mailbox.on_send = lambda: answers.append(operations.stop(Platform(operator), [row.pk]))

    queue.send_outreach_mail(row.pk, LEAVES)

    assert answers == [([], 1)]
    assert len(mailbox.sent) == 1
    assert status(row) == ("sent", "")


def test_the_marker_and_the_stop_wait_for_one_row_lock(
    operator: User, mailbox: type[Mailbox]
) -> None:
    row = planned(operator)
    with ThreadPoolExecutor(1) as pool:
        opened, stopped = Event(), Event()

        def wait_open() -> None:
            opened.set()
            assert stopped.wait(timeout=10)

        def send() -> None:
            try:
                queue.send_outreach_mail(row.pk, LEAVES)
            finally:
                connections.close_all()

        mailbox.on_open = wait_open
        sending = pool.submit(send)
        assert opened.wait(timeout=10)
        assert operations.stop(Platform(operator), [row.pk])[1] == 0
        stopped.set()
        sending.result(timeout=10)
    assert mailbox.sent == []
    assert status(row) == ("draft", HeldBack.STOPPED)


def test_the_same_form_plans_its_mails_once(operator: User) -> None:
    firm, _user = firm_with_team()
    submission = draft(operator, firm)
    form = seen(submission, NOON)

    def press() -> list[OutreachMail]:
        return operations.plan_mails(Platform(operator), submission, form, When.SOON)

    first, second = behind_open_transaction(press, press, expect_waiter="blocks")

    assert (len(first), second) == (1, [])
    # Stopped, and sent again from the page that was open before: the old form plans nothing.
    operations.stop(Platform(operator), [first[0].pk])
    with pytest.raises(ConflictError):
        press()


def test_a_form_opened_before_a_change_sends_nothing(operator: User) -> None:
    firm, _user = firm_with_team()
    submission = draft(operator, firm)
    form = seen(submission, NOON)
    operations.rewrite_drafts(Platform(operator), submission, "Yeni konu", "Merhaba,\n\nYeni.")
    with pytest.raises(ConflictError):
        operations.plan_mails(Platform(operator), submission, form, When.SOON)
    assert not OutreachMail.objects.exclude(status=OutreachStatus.DRAFT).exists()


def test_ten_mails_leave_on_one_day(operator: User) -> None:
    for index in range(9):
        firm = Firm(f"Göl Örnek {index}")
        add_contact(operator, firm, f"kisi{index}@kiyi.example")
        plan(operator, draft(operator, firm), NOON)
    presses = [draft(operator, firm_with_team(f"Firma {index}")[0]) for index in range(2)]

    def press(submission: uuid.UUID) -> Callable[[], bool]:
        def attempt() -> bool:
            try:
                return bool(plan(operator, submission, NOON))
            except DomainError:
                return False

        return attempt

    taken = behind_open_transaction(press(presses[0]), press(presses[1]), expect_waiter="blocks")

    assert taken == (True, False)
    # Another day has places of its own, and a stopped mail gives its place back.
    assert plan(operator, presses[1], NOON, When.WORKDAY)
    operations.stop(Platform(operator), [OutreachMail.objects.filter(status="planned")[0].pk])
    assert operations.places_left(NOON) == 1


def _remove_member(operator: User, row: OutreachMail) -> None:
    assert row.tenant_id is not None
    recipient = row.recipients.get()
    assert recipient.member_id is not None
    successor = User.objects.create_user("halef", "halef@firma.example")
    Membership.objects.filter(user_id=recipient.member_id).update(role=WorkspaceRole.VIEWER)
    Membership.objects.create(tenant_id=row.tenant_id, user=successor, role=WorkspaceRole.ADMIN)
    assert remove_workspace_member(Platform(operator), row.tenant_id, recipient.member_id)


def _refuse(_operator: User, row: OutreachMail) -> None:
    address = row.recipients.get().address
    other = OutreachMail.objects.create(
        submission=uuid.uuid4(),
        firm_name="Başka",
        subject="s",
        message="m",
        author_id=row.author_id,
        created_at=NOON,
    )
    other_recipient = OutreachRecipient.objects.create(
        mail=other, role=RecipientRole.TO, name="", address=address.lower()
    )
    MailRefusal.objects.create(
        address_digest=address_digest(address.upper()),
        address=address.lower(),
        recipient=other_recipient,
        source=RefusalSource.LINK,
        refused_at=NOON,
    )


def _close_workspace(_operator: User, row: OutreachMail) -> None:
    Tenant.objects.filter(pk=row.tenant_id or 0).delete()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_remove_member, HeldBack.NOT_OF_THE_FIRM),
        (_refuse, HeldBack.REFUSED),
        (_close_workspace, HeldBack.NOT_OF_THE_FIRM),
    ],
)
@pytest.mark.parametrize("connected_first", [False, True])
def test_a_change_before_departure_holds_the_mail_back(
    operator: User,
    mailbox: type[Mailbox],
    change: Callable[[User, OutreachMail], None],
    reason: HeldBack,
    connected_first: bool,
) -> None:
    row = planned(operator)
    if connected_first:
        mailbox.on_open = lambda: change(operator, row)
    else:
        change(operator, row)

    queue.send_outreach_mail(row.pk, LEAVES)

    assert mailbox.sent == []
    assert status(row) == ("draft", reason)


def test_a_deleted_contact_gets_no_mail(operator: User, mailbox: type[Mailbox]) -> None:
    firm = Firm("Göl Örnek")
    add_contact(operator, firm, "info@kiyi.example")
    row = plan(operator, draft(operator, firm), NOON)[0]
    operations.delete_contact(Platform(operator), Contact.objects.get().pk)
    queue.send_outreach_mail(row.pk, LEAVES)
    assert mailbox.sent == []
    assert status(row) == ("draft", HeldBack.NOT_OF_THE_FIRM)


@pytest.mark.parametrize("marked", [False, True])
def test_a_crash_never_sends_twice(operator: User, mailbox: type[Mailbox], marked: bool) -> None:
    row = planned(operator)
    setattr(mailbox, "on_send" if marked else "on_open", fails(WorkerCrash()))
    with pytest.raises(WorkerCrash):
        queue.send_outreach_mail(row.pk, LEAVES)
    mailbox.on_open = mailbox.on_send = None
    after_lease = LEAVES + queue.LEASE_DURATION + MINUTE
    assert OutreachMail.objects.filter(holding("sending", LEAVES)).exists()

    queue.send_outreach_mail(row.pk, after_lease)

    if marked:
        assert status(row) == ("uncertain", "")
        queue.send_outreach_mail(row.pk, after_lease + MINUTE)
        assert mailbox.sent == []
    else:
        assert status(row) == ("planned", HeldBack.NOT_SENT)
        queue.send_outreach_mail(row.pk, after_lease + MINUTE)
        assert len(mailbox.sent) == 1


def test_an_unclear_answer_is_never_sent_again(operator: User, mailbox: type[Mailbox]) -> None:
    row = planned(operator)
    mailbox.on_send = fails(DeliveryUncertainError())
    queue.send_outreach_mail(row.pk, LEAVES)
    assert status(row) == ("uncertain", "")
    assert queue.publish_due_outreach(lambda _pk: None, LEAVES + timedelta(hours=1)) == 0


def test_a_quota_refusal_ends_the_day(operator: User, mailbox: type[Mailbox]) -> None:
    first, second = planned(operator), planned(operator)
    tomorrow = planned(operator, When.WORKDAY)
    mailbox.on_send = fails(NotSentError(code=MailFailure.RATE_LIMITED))

    queue.send_outreach_mail(first.pk, LEAVES)

    assert status(first) == status(second) == ("draft", HeldBack.DAILY_LIMIT)
    assert status(tomorrow) == ("planned", "")
    with pytest.raises(DomainError, match="no more emails"):
        plan(operator, second.submission, NOON)
    assert plan(operator, second.submission, NOON, When.WORKDAY)


def test_a_refused_credential_alarms_until_a_mail_leaves(
    operator: User, mailbox: type[Mailbox]
) -> None:
    row = planned(operator)
    mailbox.on_open = fails(NotSentError(code=MailFailure.CREDENTIALS_REJECTED))
    queue.send_outreach_mail(row.pk, LEAVES)
    assert status(row) == ("draft", HeldBack.CREDENTIAL_REFUSED)
    assert alarm_count("outreach_mailbox_refused", LEAVES) == 1

    mailbox.on_open = None
    queue.send_outreach_mail(plan(operator, row.submission, NOON)[0].pk, LEAVES)
    assert "outreach_mailbox_refused" not in delivery_health(LEAVES).alarms


def test_a_rejected_address_rings_no_alarm(operator: User, mailbox: type[Mailbox]) -> None:
    before = delivery_health(LEAVES).alarms
    row = planned(operator)
    mailbox.on_send = fails(NotSentError(code=MailFailure.REJECTED))
    queue.send_outreach_mail(row.pk, LEAVES)
    assert status(row) == ("draft", HeldBack.ADDRESS_REJECTED)
    assert delivery_health(LEAVES).alarms == before


def test_an_unreachable_server_is_tried_again_the_same_day_only(
    operator: User, mailbox: type[Mailbox]
) -> None:
    row = planned(operator)
    mailbox.on_open = fails(NotSentError())
    queue.send_outreach_mail(row.pk, LEAVES)
    row.refresh_from_db()
    assert status(row) == ("planned", HeldBack.NOT_SENT)
    assert row.planned_at is not None
    assert row.planned_at > LEAVES
    queue.send_outreach_mail(row.pk, row.planned_at + timedelta(days=1))
    assert status(row) == ("draft", HeldBack.DAY_OVER)


@pytest.mark.parametrize(
    "missing",
    [
        {"MAILERS": {"default": LOCAL_MAIL}},
        {"DEFAULT_FROM_EMAIL": f"Pyracast <{MAILBOX}>"},
        {"PYRACAST_OUTREACH_FROM_EMAIL": ""},
    ],
    ids=["no credential", "the operational mailbox", "no address"],
)
def test_without_a_separate_mailbox_only_drafts_exist(
    operator: User, mailbox: type[Mailbox], missing: dict[str, object]
) -> None:
    row = planned(operator)
    firm, _user = firm_with_team()
    submission = draft(operator, firm)
    with override_settings(**missing):
        with pytest.raises(DomainError, match="not connected"):
            plan(operator, submission, NOON)
        with pytest.raises(DomainError, match="not connected"):
            operations.send_copy(Platform(operator), submission, seen(submission, NOON))
        queue.send_outreach_mail(row.pk, LEAVES)
    assert status(row) == ("draft", HeldBack.NOT_CONNECTED)
    assert mailbox.sent == []
    assert mail.outbox == []


def test_nothing_is_sent_before_the_sender_is_complete(clock: Callable[[datetime], None]) -> None:
    operator = platform_operator()
    firm, _user = firm_with_team()
    with pytest.raises(DomainError, match="sender's details"):
        plan(operator, draft(operator, firm), NOON)


@pytest.mark.parametrize("partial", ["CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN", "FROM_EMAIL"])
def test_a_missing_value_leaves_the_mailer_out(
    monkeypatch: pytest.MonkeyPatch, partial: str
) -> None:
    from runpy import run_path

    for name in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN", "FROM_EMAIL"):
        monkeypatch.setenv(f"PYRACAST_OUTREACH_{name}", "" if name == partial else "x@y.example")
    assert "outreach" not in run_path(str(project_settings.__file__))["MAILERS"]
    monkeypatch.setenv(f"PYRACAST_OUTREACH_{partial}", "x@y.example")
    outreach = run_path(str(project_settings.__file__))["MAILERS"]["outreach"]
    assert outreach["OPTIONS"]["sender"] == "x@y.example"


@pytest.mark.parametrize(
    ("pressed", "when", "leaves"),
    [
        ("2026-12-24 08:59", When.SOON, "2026-12-24 09:45"),
        ("2026-12-24 07:56", When.SOON, "2026-12-24 09:45"),
        ("2026-12-24 07:54", When.SOON, "2026-12-24 07:59"),
        ("2026-12-24 09:41", When.SOON, "2026-12-24 09:46"),
        ("2026-12-25 11:00", When.WORKDAY, "2026-12-28 10:00"),
        ("2026-12-31 11:00", When.WORKDAY, "2027-01-04 10:00"),
    ],
)
def test_the_time_of_departure(
    operator: User, clock: Callable[[datetime], None], pressed: str, when: When, leaves: str
) -> None:
    clock(now := local(pressed))
    firm, _user = firm_with_team()
    assert plan(operator, draft(operator, firm), now, when)[0].planned_at == local(leaves)


def test_nothing_leaves_while_the_morning_forecast_is_made(
    operator: User, mailbox: type[Mailbox], clock: Callable[[datetime], None]
) -> None:
    clock(early := local("2026-12-24 07:54"))
    firm, _user = firm_with_team()
    row = plan(operator, draft(operator, firm), early)[0]
    assert queue.publish_due_outreach(lambda _pk: None, local("2026-12-24 08:00")) == 0
    queue.send_outreach_mail(row.pk, local("2026-12-24 08:30"))
    assert status(row) == ("planned", "")
    # The connection opens before eight and the marker would fall after it.
    checks = iter([False, True])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(departure, "in_the_morning", lambda _moment: next(checks))
        queue.send_outreach_mail(row.pk, local("2026-12-24 07:59"))
    assert mailbox.sent == []
    assert status(row) == ("planned", HeldBack.NOT_SENT)


def test_a_reader_stops_the_mails_with_the_link(operator: User, mailbox: type[Mailbox]) -> None:
    row = planned(operator)
    queue.send_outreach_mail(row.pk, LEAVES)
    message = mailbox.sent[0]
    assert isinstance(message, EmailMultiAlternatives)
    token = token_of(message)
    client = Client(headers={"accept-language": "tr"})

    address = row.recipients.get().address
    shown = {"choice": 0, "address": masked(address)}
    preview = client.post(
        "/api/email-refusals/preview/", {"token": token}, content_type="application/json"
    )
    assert preview.json() == {"addresses": [shown], "refused_on": None}
    # Mail scanners open links too: opening alone records nothing.
    assert not MailRefusal.objects.exists()
    for _press in range(2):
        answer = client.post(
            "/api/email-refusals/",
            {"token": token},
            content_type="application/json",
        )
        assert (answer.status_code, answer.json()) == (
            200,
            {"addresses": [shown], "refused_on": "2026-12-24"},
        )
    again = client.post(
        "/api/email-refusals/preview/", {"token": token}, content_type="application/json"
    )
    assert again.json() == {"addresses": [shown], "refused_on": "2026-12-24"}
    assert refused(address.upper())
    row.refresh_from_db()
    assert mail_outcome(row) == OutreachOutcome.NO_MORE_MAIL
    # From any firm: the refused person can no longer be chosen.
    assert row.tenant_id is not None
    assert [person.refused for person in team(Firm(row.firm_name, row.tenant_id))] == [True]
    assert (
        client.post(
            "/api/email-refusals/",
            {"token": "x" * 43},
            content_type="application/json",
        ).status_code
        == 404
    )


def test_a_refusal_and_a_transmission_take_turns(operator: User, mailbox: type[Mailbox]) -> None:
    first = planned(operator)
    queue.send_outreach_mail(first.pk, LEAVES)
    message = mailbox.sent.pop()
    assert isinstance(message, EmailMultiAlternatives)
    token = token_of(message)
    assert first.tenant_id is not None
    address = first.recipients.get().address
    second = plan(operator, draft(operator, Firm(first.firm_name, first.tenant_id)), NOON)[0]

    behind_open_transaction(
        lambda: refuse_by_link(token, address, LEAVES),
        lambda: queue.send_outreach_mail(second.pk, LEAVES),
        expect_waiter="blocks",
    )

    assert mailbox.sent == []
    assert status(second) == ("draft", HeldBack.REFUSED)


def test_a_test_copy_goes_to_the_operator_and_can_refuse_nothing(
    operator: User, mailbox: type[Mailbox]
) -> None:
    firm, _user = firm_with_team()
    submission = draft(operator, firm)
    copy = operations.send_copy(Platform(operator), submission, seen(submission, NOON))
    assert copy is not None
    again = operations.send_copy(Platform(operator), submission, seen(submission, NOON))
    assert again == copy

    queue.send_outreach_mail(copy.pk, NOON)

    (message,) = mailbox.sent
    assert message.to == [operator.email]
    assert "/app/stop-emails/" in str(message.body)
    assert "token=" not in str(message.body)
    copy.refresh_from_db()
    assert (copy.status, copy.refusal_token_hash) == ("sent", None)
    assert operations.places_left(NOON) == operations.DAILY_MAILS
    assert plan(operator, submission, NOON)


def test_a_hanging_mailbox_delays_no_forecast_mail(
    operator: User, mailbox: type[Mailbox], clock: Callable[[datetime], None]
) -> None:
    row = planned(operator)
    hanging, answered = Event(), Event()

    def hang() -> None:
        hanging.set()
        assert answered.wait(timeout=20)

    def send() -> None:
        try:
            queue.send_outreach_mail(row.pk, LEAVES)
        finally:
            connections.close_all()

    mailbox.on_send = hang
    with ThreadPoolExecutor(1) as pool:
        sending = pool.submit(send)
        try:
            assert hanging.wait(timeout=10)
            assert transmitting_mail().count == 1
            delivery = ready()
            assert process_notification(delivery.pk, SLOT)
            assert len(mail.outbox) == 1
        finally:
            answered.set()
        sending.result(timeout=10)
    assert status(row) == ("sent", "")


def test_a_claim_before_its_marker_counts_as_mail_a_restart_could_cut(
    operator: User, mailbox: type[Mailbox], clock: Callable[[datetime], None]
) -> None:
    row = planned(operator)
    counts: list[int] = []
    mailbox.on_open = lambda: counts.append(transmitting_mail().count)
    queue.send_outreach_mail(row.pk, LEAVES)
    assert counts == [1]
    assert transmitting_mail().count == 0


def test_after_a_restore_nothing_leaves_without_a_new_press(
    operator: User, mailbox: type[Mailbox]
) -> None:
    waiting, marked = planned(operator), planned(operator)
    mailbox.on_send = fails(WorkerCrash())
    with pytest.raises(WorkerCrash):
        queue.send_outreach_mail(marked.pk, LEAVES)
    mailbox.on_send = None

    hold = hold_after_restore("recovery", LEAVES).hold

    assert status(waiting) == ("draft", HeldBack.RESTORED)
    assert status(marked) == ("uncertain", "")
    again = plan(operator, waiting.submission, NOON)[0]
    deliver_outreach_mail(again.pk)
    assert status(again) == ("planned", "")
    RestoreHold.objects.filter(pk=hold.pk).update(
        lifted_at=LEAVES, lifted_by=operator, suppress_through=LEAVES
    )
    queue.send_outreach_mail(again.pk, LEAVES)
    assert len(mailbox.sent) == 1


def test_our_own_people_get_no_mail(operator: User, mailbox: type[Mailbox]) -> None:
    firm = Firm("Göl Örnek")
    for address in (operator.email.upper(), "biri@posta.example"):
        with pytest.raises(ValidationError, match="our own"):
            add_contact(operator, firm, address)
    add_contact(operator, firm, "ela@gol.example")
    row = plan(operator, draft(operator, firm), NOON)[0]
    User.objects.create_user("ela", "Ela@gol.example", is_staff=True)
    assert outsiders(firm, []) == []
    assert [
        item
        for item in picked_with_roles(
            firm, dict.fromkeys([person.key for person in outsiders(firm, [])], RecipientRole.TO)
        )
        if not item.person.own
    ] == []
    queue.send_outreach_mail(row.pk, LEAVES)
    assert mailbox.sent == []
    assert status(row) == ("draft", HeldBack.NOT_OF_THE_FIRM)


def test_a_foreign_address_needs_the_tick(operator: User) -> None:
    firm, _user = firm_with_team()
    entry = operations.NewContact(
        address="mehmet@baska.example",
        name="Mehmet Demir",
        reason=ContactReason.ASKED,
        request="Telefonda",
    )
    with pytest.raises(DomainError, match="end differently"):
        operations.add_contact(Platform(operator), firm, entry)
    assert not Contact.objects.exists()


def test_firms_are_found_by_name_and_by_person(operator: User) -> None:
    firm, user = firm_with_team()
    typed = Firm("Göl Örnek")
    add_contact(operator, typed, "info@kiyi.example")
    assert find_firms("örnek en") == [firm]
    assert find_firms(user.email[:8]) == [firm]
    assert find_firms("mehmet") == [typed]
    assert find_firms("yok böyle") == []


def test_every_press_is_recorded(operator: User) -> None:
    row = planned(operator)
    operations.stop(Platform(operator), [row.pk])
    recorded = LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(OutreachMail), object_id=str(row.pk)
    ).order_by("pk")
    assert [entry.change_message.split()[0] for entry in recorded] == [
        "Wrote",
        "Planned",
        "Stopped.",
    ]
    address = row.recipients.get().address
    assert not any(address in entry.object_repr for entry in recorded)


def test_only_a_platform_operator_writes(operator: User) -> None:
    firm, user = firm_with_team()
    with pytest.raises(ForbiddenError, match="Only Pyracast"):
        draft(user, firm)
    assert not OutreachMail.objects.exists()
    assert SenderDetails.objects.count() == 1


@pytest.mark.parametrize(
    ("text", "figure"),
    [
        ("Sizden %40 daha az hata", "%40"),
        ("hata 25 % az", "25 %"),
        ("yüzde 25 az", "yüzde 25"),
        ("YÜZDE yirmi", "YÜZDE"),
        ("yuzde 12", "yuzde 12"),
        ("4,2 MWh hata", "4,2 MWh"),
        ("\uff0540 az", "%40"),
        ("4 M\u200bWh", "4 MWh"),
    ],
)
def test_a_figure_cannot_be_typed(text: str, figure: str) -> None:
    with pytest.raises(ValidationError) as refusal:
        refuse_figures_and_verdicts(text)
    assert f"“{figure}”" in refusal.value.messages[0]


@pytest.mark.parametrize(
    ("text", "verdict"),
    [
        ("Hatamız daha az.", "daha az"),  # noqa: RUF001 -- Turkish copy.
        ("KGÜP üretime bizden yakındı.", "bizden yakındı"),  # noqa: RUF001 -- Turkish copy.
        ("Planınızdan isabetli", "Planınızdan isabetli"),  # noqa: RUF001 -- Turkish copy.
        ("DAHA İYİYDİ", "DAHA İYİYDİ"),
        ("Arada belirgin bir fark yok.", "belirgin bir fark"),
    ],
)
def test_a_verdict_cannot_be_typed(text: str, verdict: str) -> None:
    with pytest.raises(ValidationError) as refusal:
        refuse_figures_and_verdicts(text)
    assert f"“{verdict}”" in refusal.value.messages[0]


def test_words_alone_only_get_a_hint() -> None:
    text = "Bu yüzden. En iyi tahmini garanti ederiz, 100 TL. Şimdiden iyi günler."
    refuse_figures_and_verdicts("Bizden yakında haber alırsınız; daha yakından bakarız.")  # noqa: RUF001 -- Turkish copy.
    refuse_figures_and_verdicts(text)
    assert hints(text).promises == ("En iyi", "garanti", "TL")
    assert not hints(text).long
    assert hints("kelime " * 91).long


def test_an_erased_account_keeps_only_what_was_sent(operator: User, mailbox: type[Mailbox]) -> None:
    firm, user = firm_with_team()
    sent_mail = plan(operator, draft(operator, firm), NOON)[0]
    queue.send_outreach_mail(sent_mail.pk, LEAVES)
    waiting = plan(operator, draft(operator, firm), NOON)[0]
    other = Firm("Göl Örnek")
    add_contact(operator, other, user.email)
    Membership.objects.filter(user=user).update(role=WorkspaceRole.VIEWER)
    erase_account(user.pk, execute=True)
    assert list(OutreachMail.objects.all()) == [sent_mail]
    assert not Contact.objects.exists()
    queue.send_outreach_mail(waiting.pk, LEAVES)
    assert len(mailbox.sent) == 1
