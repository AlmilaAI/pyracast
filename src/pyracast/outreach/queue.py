import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from email.utils import make_msgid
from functools import partial

from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db import connection, transaction
from django.db.models import Q

from pyracast import provider_retry
from pyracast.accounts.authorization import is_platform_admin
from pyracast.accounts.event_mail import reachable_members
from pyracast.accounts.models import Tenant
from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, PUBLISH_BATCH
from pyracast.background.lease import carries, claimable, expired, release, take
from pyracast.background.retry_policy import MAIL
from pyracast.mail.errors import (
    SENDER_FAILURES,
    DeliveryUncertainError,
    MailFailure,
    NotSentError,
    PermanentlyNotSentError,
    SendCancelledError,
)
from pyracast.mail.send import send, sending_domain
from pyracast.notifications.transmitting import sender_at_work
from pyracast.outreach import departure, mailbox, offers
from pyracast.outreach.composition import from_address, with_refusal_token
from pyracast.outreach.models import (
    TRANSMITTED,
    Contact,
    HeldBack,
    OutreachKind,
    OutreachMail,
    OutreachStatus,
    SenderDetails,
)
from pyracast.outreach.people import own_address
from pyracast.outreach.refusals import issue_token, lock_address, refused
from pyracast.plants.comparison_workbook import XLSX_MIME

logger = logging.getLogger(__name__)

ACTOR = "send_outreach_mail"
LEASE_DURATION = ACTORS[ACTOR].lease
REPUBLISH_AFTER = timedelta(minutes=1)
# Two-key advisory lock ("PYOU", 1): whoever counts or ends the day's mails holds it, and takes it
# before any mail row.
_DAY_LOCK = (0x50594F55, 1)
_UNUSABLE_MAILBOX = (*SENDER_FAILURES, MailFailure.CONFIGURATION_INVALID)


def lock_day() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", _DAY_LOCK)


def day_ended(sender: SenderDetails, moment: datetime) -> bool:
    """The mail service refused more mail on the day of `moment`."""
    return sender.daily_limit_at is not None and departure.same_day(sender.daily_limit_at, moment)


def _due(now: datetime) -> Q:
    return Q(status=OutreachStatus.PLANNED, planned_at__lte=now) | claimable(
        OutreachStatus.SENDING, now
    )


def publish_due_outreach(
    publish: Callable[[int], object], now: datetime, limit: int = PUBLISH_BATCH
) -> int:
    if departure.in_the_morning(now):
        return 0
    with transaction.atomic():
        ids = list(
            OutreachMail.objects.select_for_update(skip_locked=True)
            .filter(_due(now))
            .filter(Q(published_at__isnull=True) | Q(published_at__lte=now - REPUBLISH_AFTER))
            .order_by("planned_at", "pk")
            .values_list("pk", flat=True)[:limit]
        )
        OutreachMail.objects.filter(pk__in=ids).update(published_at=now)
    for mail_id in ids:
        publish(mail_id)
    return len(ids)


def return_to_draft(mail: OutreachMail, reason: HeldBack) -> None:
    """Only for a mail that certainly did not leave: it goes out after a new decision alone."""
    mail.status, mail.held_back = OutreachStatus.DRAFT, reason
    mail.revision += 1
    mail.sender_name = mail.text = mail.html = mail.message_id = ""
    mail.planned_at = mail.published_at = mail.transmit_started_at = mail.finished_at = None
    mail.refusal_token_hash = None
    mail.attempts = 0
    release(mail)
    mail.save()
    mail.files.all().delete()
    offers.withdraw_unsent(mail)
    logger.info("outreach_mail_held_back mail_id=%s reason=%s", mail.pk, reason)


def _finish(mail: OutreachMail, status: OutreachStatus, now: datetime) -> None:
    mail.status, mail.held_back, mail.finished_at = status, "", now
    if status != OutreachStatus.UNCERTAIN:
        release(mail)
    mail.save()
    logger.info("outreach_mail_finished mail_id=%s status=%s", mail.pk, status)


def _try_again(mail: OutreachMail, now: datetime, delay: timedelta) -> None:
    again = departure.after_the_morning(now + delay)
    if (
        MAIL.exhausted(mail.attempts)
        or mail.planned_at is None
        or not departure.same_day(again, mail.planned_at)
    ):
        return_to_draft(mail, HeldBack.NOT_SENT)
        return
    mail.status, mail.held_back, mail.planned_at = OutreachStatus.PLANNED, HeldBack.NOT_SENT, again
    mail.published_at = mail.transmit_started_at = None
    release(mail)
    mail.save()


def _recover(mail: OutreachMail, now: datetime) -> None:
    # The worker that held the lease is gone: after the transmit marker the mail may have left.
    if mail.transmit_started_at is not None:
        _finish(mail, OutreachStatus.UNCERTAIN, now)
    else:
        _try_again(mail, now, timedelta())


def _lock_with_recipient(mail_id: int) -> OutreachMail | None:
    """The workspace, then the contact, then the mail: the order in which either is removed."""
    rows = OutreachMail.objects.filter(pk=mail_id)
    links = rows.values("tenant_id", "contact_id").first()
    if links is None:
        return None
    Tenant.objects.select_for_update(no_key=True).filter(pk=links["tenant_id"]).first()
    Contact.objects.select_for_update().filter(pk=links["contact_id"]).first()
    return rows.select_for_update().first()


def _still_of_the_firm(mail: OutreachMail) -> bool:
    if mail.copy_of_id is not None:
        author = User.objects.get(pk=mail.author_id)
        return is_platform_admin(author) and author.email.lower() == mail.address
    if own_address(mail.address):
        return False
    if mail.member_id is not None and mail.tenant_id is not None:
        return (
            reachable_members(mail.tenant_id)
            .filter(user_id=mail.member_id, user__email__iexact=mail.address)
            .exists()
        )
    return mail.contact_id is not None


def _obstacle(mail: OutreachMail, sender: SenderDetails | None, now: datetime) -> HeldBack | None:
    if mail.planned_at is None or not departure.same_day(mail.planned_at, now):
        return HeldBack.DAY_OVER
    if sender is None:
        return HeldBack.SENDER_INCOMPLETE
    if not mailbox.connected():
        return HeldBack.NOT_CONNECTED
    if day_ended(sender, now):
        return HeldBack.DAILY_LIMIT
    if mail.copy_of_id is None and refused(mail.address):
        return HeldBack.REFUSED
    if not _still_of_the_firm(mail) or (mail.for_the_team_only and mail.member_id is None):
        return HeldBack.NOT_OF_THE_FIRM
    if (
        mail.copy_of_id is None
        and mail.comparison is not None
        and not mail.comparison.belongs_to(mail.tenant_id)
    ):
        return HeldBack.PLANT_GONE
    return offers.obstacle(mail, now)


def _sender() -> SenderDetails | None:
    return SenderDetails.objects.filter(pk=1).first()


def _claim(mail_id: int, now: datetime) -> tuple[OutreachMail, uuid.UUID] | None:
    with transaction.atomic():
        mail = _lock_with_recipient(mail_id)
        if mail is None or departure.in_the_morning(now):
            return None
        if mail.status == OutreachStatus.SENDING and expired(mail, now):
            _recover(mail, now)
            return None
        if mail.status != OutreachStatus.PLANNED or mail.planned_at is None:
            return None
        if mail.planned_at > now:
            return None
        if obstacle := _obstacle(mail, _sender(), now):
            return_to_draft(mail, obstacle)
            return None
        token = take(mail, OutreachStatus.SENDING, now, LEASE_DURATION)
        mail.save()
        return mail, token


def _authorize(
    mail_id: int, token: uuid.UUID, clock: Callable[[], datetime], message: EmailMultiAlternatives
) -> bool:
    """Runs on the open connection, just before the mail transaction. The row lock decides
    between this marker and the operator's stop."""
    with transaction.atomic():
        mail = _lock_with_recipient(mail_id)
        if mail is None or not carries(mail, token, OutreachStatus.SENDING):
            return False
        lock_address(mail.address)
        offers.offer_of(mail)
        # Read after the last lock: the day or the hours of departure may end during the wait.
        now = clock()
        if expired(mail, now):
            _recover(mail, now)
            return False
        if departure.in_the_morning(now):
            _try_again(mail, now, timedelta())
            return False
        if obstacle := _obstacle(mail, _sender(), now):
            return_to_draft(mail, obstacle)
            return False
        text, html = mail.text, mail.html
        if mail.copy_of_id is None:
            refusal = issue_token(mail)
            text, html = with_refusal_token(text, refusal), with_refusal_token(html, refusal)
        message.subject, message.body, message.to = mail.subject, text, [mail.address]
        message.from_email = from_address(mail.sender_name)
        message.attach_alternative(html, "text/html")
        for file in mail.files.order_by("pk"):
            message.attach(file.name, bytes(file.content), "application/pdf")
        _address_thread(mail, message)
        if mail.kind == OutreachKind.TABLE and mail.comparison is not None:
            table = mail.comparison
            message.attach(table.table_name, bytes(table.table), XLSX_MIME)
        mail.transmit_started_at = now
        mail.save()
        return True


def _address_thread(mail: OutreachMail, message: EmailMultiAlternatives) -> None:
    mail.message_id = make_msgid(domain=sending_domain(message.from_email))
    message.extra_headers["Message-ID"] = mail.message_id
    if (offer := offers.offer_of(mail)) and mail.kind == OutreachKind.REMINDER:
        message.extra_headers["In-Reply-To"] = offer.mail.message_id
        message.extra_headers["References"] = offer.mail.message_id


def _transmitted(mail_id: int, token: uuid.UUID) -> OutreachMail | None:
    return (
        OutreachMail.objects.select_for_update()
        .filter(
            pk=mail_id,
            lease_token=token,
            status__in=(OutreachStatus.SENDING, OutreachStatus.UNCERTAIN),
        )
        .first()
    )


@transaction.atomic
def _record_accepted(mail_id: int, token: uuid.UUID, now: datetime) -> None:
    if mail := _transmitted(mail_id, token):
        _finish(mail, OutreachStatus.SENT, now)
        SenderDetails.objects.filter(pk=1).update(mailbox_refused_at=None)


@transaction.atomic
def _record_uncertain(mail_id: int, token: uuid.UUID, now: datetime) -> None:
    if mail := _transmitted(mail_id, token):
        _finish(mail, OutreachStatus.UNCERTAIN, now)


@transaction.atomic
def _record_not_sent(mail_id: int, token: uuid.UUID, now: datetime, error: NotSentError) -> None:
    if error.code == MailFailure.RATE_LIMITED:
        lock_day()
    mail = _transmitted(mail_id, token)
    # The state of the mailbox holds for every mail, also when this one was stopped meanwhile.
    if error.code == MailFailure.RATE_LIMITED:
        _end_the_day(now)
    elif error.code in _UNUSABLE_MAILBOX:
        SenderDetails.objects.filter(pk=1).update(mailbox_refused_at=now)
        logger.error("outreach_mailbox_refused mail_id=%s error_code=%s", mail_id, error.code)
    # A recorded answer is newer than what the server says late, so the mail stays as it is.
    if mail is None or mail.outcome:
        return
    if error.code == MailFailure.RATE_LIMITED:
        return_to_draft(mail, HeldBack.DAILY_LIMIT)
    elif error.code in _UNUSABLE_MAILBOX:
        return_to_draft(mail, HeldBack.CREDENTIAL_REFUSED)
    elif error.refuses_message or isinstance(error, PermanentlyNotSentError):
        return_to_draft(mail, HeldBack.ADDRESS_REJECTED)
    elif mail.status in TRANSMITTED:
        # Shown as uncertain meanwhile, so it is not tried again without the operator.
        return_to_draft(mail, HeldBack.NOT_SENT)
    else:
        delay = MAIL.delay(mail.attempts, jitter_seconds=provider_retry.draw_jitter_seconds())
        _try_again(mail, now, delay)


def _end_the_day(now: datetime) -> None:
    SenderDetails.objects.filter(pk=1).update(daily_limit_at=now)
    start = departure.day_start(now)
    for waiting in OutreachMail.objects.select_for_update().filter(
        status=OutreachStatus.PLANNED,
        planned_at__gte=start,
        planned_at__lt=start + timedelta(days=1),
    ):
        return_to_draft(waiting, HeldBack.DAILY_LIMIT)


def send_outreach_mail(mail_id: int, now: datetime) -> None:
    clock = Clock(now).now
    claimed = claim_unless_contended(ACTOR, mail_id, partial(_claim, mail_id, now))
    if claimed is None:
        return
    mail, token = claimed
    message = EmailMultiAlternatives(to=[mail.address])
    transmitting = False

    with sender_at_work() as at_work:

        def before_send() -> bool:
            nonlocal transmitting
            with transaction.atomic():
                at_work.take()
                transmitting = _authorize(mail_id, token, clock, message)
            return transmitting

        try:
            send(message, mailer=mailbox.MAILER, before_send=before_send)
        except SendCancelledError:
            return
        except NotSentError as error:
            _record_not_sent(mail_id, token, clock(), error)
        except DeliveryUncertainError:
            _record_uncertain(mail_id, token, clock())
        except Exception as error:
            logger.warning(
                "outreach_mail_send_failed mail_id=%s error_type=%s transmitting=%s",
                mail_id,
                type(error).__name__,
                transmitting,
            )
            if transmitting:
                _record_uncertain(mail_id, token, clock())
            else:
                _record_not_sent(mail_id, token, clock(), NotSentError())
        else:
            _record_accepted(mail_id, token, clock())


def forget_notes_of_deleted_workspaces(_cutoff: datetime, limit: int) -> int:
    noted = OutreachMail.objects.filter(of_workspace=True, tenant=None).exclude(note="")
    return OutreachMail.objects.filter(pk__in=noted.values("pk")[:limit]).update(note="")


@transaction.atomic
def settle_after_restore(now: datetime) -> None:
    """The archive cannot tell what left after its dump: a marked mail is uncertain, and any
    other open one waits for a new decision that says so. A planned offer counts as sent, since
    it may bind; so may the numbers taken after the dump."""
    mails = list(OutreachMail.objects.select_for_update().exclude(status__in=TRANSMITTED))
    offers.pass_forgotten_numbers(now)
    for mail in mails:
        planned_offer = (
            mail.kind == OutreachKind.OFFER
            and mail.copy_of_id is None
            and mail.status != OutreachStatus.DRAFT
        )
        if mail.transmit_started_at is not None or planned_offer:
            _finish(mail, OutreachStatus.UNCERTAIN, now)
        else:
            return_to_draft(mail, HeldBack.RESTORED)
