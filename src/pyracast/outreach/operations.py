"""What the platform operator does with these mails; every step takes the operator's lock and is
refused during a support visit."""

import hashlib
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.accounts.models import Tenant
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.outreach import departure, mailbox, offers
from pyracast.outreach.comparisons import committed_mails
from pyracast.outreach.composition import Composed
from pyracast.outreach.last_mail_operations import follow_offer, lock_plants
from pyracast.outreach.models import (
    COMMITTED,
    TRANSMITTED,
    Comparison,
    Contact,
    ContactReason,
    HeldBack,
    OutreachFile,
    OutreachKind,
    OutreachMail,
    OutreachOutcome,
    OutreachStatus,
    RefusalSource,
    SenderDetails,
)
from pyracast.outreach.offer_mail import compose_mail, seller_of
from pyracast.outreach.people import Firm, Person, firm_of, own_address, team, unfamiliar_domain
from pyracast.outreach.queue import day_ended, lock_day, return_to_draft
from pyracast.outreach.refusals import record_mail_refusal, refused
from pyracast.outreach.shared_text import refuse_names_of_one

DAILY_MAILS = 10


class When(models.TextChoices):
    SOON = "soon"
    WORKDAY = "workday"


def _operator(access: Platform) -> User:
    operator = lock_platform_operator(access.user.pk)
    if operator is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    if has_live_support_visit(operator.pk):
        raise DomainError(
            ErrorCode.SUPPORT_READ_ONLY, _("End the active support visit before writing emails.")
        )
    return operator


def _log(operator: User, subject: models.Model, flag: int, message: str) -> None:
    LogEntry.objects.create(
        user=operator,
        content_type=ContentType.objects.get_for_model(type(subject)),
        object_id=str(subject.pk),
        object_repr=str(subject),
        action_flag=flag,
        change_message=message,
    )


@dataclass(frozen=True)
class NewContact:
    name: str
    address: str
    reason: ContactReason
    request: str = ""
    source: str = ""
    domain_confirmed: bool = False


@transaction.atomic
def add_contact(access: Platform, firm: Firm, entry: NewContact) -> Contact:
    operator = _operator(access)
    if firm.tenant_id is not None:
        Tenant.objects.select_for_update(no_key=True).get(pk=firm.tenant_id)
    address = plain_address(entry.address.strip().lower())
    if own_address(address):
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("This is one of our own addresses."), field="address"
        )
    if address in {member.address for member in team(firm)}:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("This person is already in the team."), field="address"
        )
    if unfamiliar_domain(firm, address) and not entry.domain_confirmed:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("The company's other addresses end differently. Check it and tick the box below."),
            field="domain_confirmed",
        )
    if known := firm.contacts().filter(address=address).first():
        return known
    contact = Contact.objects.create(
        tenant_id=firm.tenant_id,
        firm_name="" if firm.tenant_id is not None else firm.name,
        address=address,
        name=entry.name,
        reason=entry.reason,
        request=entry.request,
        source=entry.source,
        created_by=operator,
        created_at=timezone.now(),
    )
    _log(operator, contact, ADDITION, "Added a contact.")
    return contact


@transaction.atomic
def record_iys_check(access: Platform, contact_id: int) -> None:
    operator = _operator(access)
    contact = Contact.objects.select_for_update().get(pk=contact_id)
    contact.iys_checked_at = timezone.now()
    contact.save(update_fields=["iys_checked_at"])
    _log(operator, contact, CHANGE, "Checked the address in the consent register.")


@transaction.atomic
def delete_contact(access: Platform, contact_id: int) -> None:
    operator = _operator(access)
    contact = Contact.objects.select_for_update().get(pk=contact_id)
    _log(operator, contact, DELETION, "Deleted a contact.")
    contact.delete()


@dataclass(frozen=True)
class Letter:
    """What one person is to read."""

    person: Person
    subject: str
    message: str
    closing: str = ""
    comparison: Comparison | None = None


def write_drafts(
    access: Platform,
    submission: uuid.UUID,
    people: Sequence[Person],
    subject: str,
    message: str,
    *,
    kind: OutreachKind = OutreachKind.OWN_TEXT,
    closing: str = "",
    comparison: Comparison | None = None,
) -> uuid.UUID:
    """The same text for each person."""
    letters = [Letter(person, subject, message, closing, comparison) for person in people]
    return write_letters(access, submission, letters, kind=kind)


@transaction.atomic
def write_letters(
    access: Platform,
    submission: uuid.UUID,
    letters: Sequence[Letter],
    *,
    kind: OutreachKind,
    replaces: uuid.UUID | None = None,
) -> uuid.UUID:
    """One mail for each person; the same form sent again only changes the text of its drafts.
    A new form takes the place of what still waits of the form it `replaces`."""
    operator = _operator(access)
    lock_day()
    people = [letter.person for letter in letters]
    for letter in letters:
        if letter.comparison is not None:
            _refuse_foreign_figures(letter.comparison, letter.person)
    if kind == OutreachKind.OWN_TEXT:
        _refuse_names(
            {p.firm for p in people},
            [p.name for p in people],
            letters[0].subject,
            letters[0].message,
        )
    if written := list(_batch(submission)):
        # The same address can be a contact first and a member later, with other rights.
        if {(firm_of(m), m.address, m.member_id, m.contact_id) for m in written} != {
            (p.firm, p.address, p.member_id, p.contact.pk if p.contact else None) for p in people
        }:
            raise ConflictError(
                ErrorCode.CONFLICT, _("This page already wrote to other people. Start a new email.")
            )
        present = {mail.address: mail for mail in written}
        return _rewrite(
            submission,
            {
                present[letter.person.address].pk: {
                    "subject": letter.subject,
                    "message": letter.message,
                    "closing": letter.closing,
                    "comparison": _saved(
                        letter.comparison, present[letter.person.address].comparison
                    ),
                }
                for letter in letters
            },
        )
    if replaces is not None:
        delete_drafts(access, replaces)
    now = timezone.now()
    for letter in letters:
        person = letter.person
        mail = OutreachMail.objects.create(
            kind=kind,
            submission=submission,
            tenant_id=person.firm.tenant_id,
            of_workspace=person.firm.tenant_id is not None,
            firm_name=person.firm.name,
            contact=person.contact,
            member_id=person.member_id,
            recipient_name=person.name,
            address=person.address,
            subject=letter.subject,
            message=letter.message,
            closing=letter.closing,
            comparison=_saved(letter.comparison, None),
            author=operator,
            created_at=now,
        )
        _log(operator, mail, ADDITION, "Wrote a draft.")
    return submission


def _refuse_names(
    firms: Collection[Firm], people: Collection[str], subject: str, message: str
) -> None:
    if len(firms) > 1:
        refuse_names_of_one({"subject": subject, "message": message}, firms=firms, people=people)


def _refuse_foreign_figures(comparison: Comparison, person: Person) -> None:
    """The plant is one of the firm's, and production nobody else can read stays in its team."""
    if not comparison.belongs_to(person.firm.tenant_id):
        raise DomainError(ErrorCode.INVALID_REQUEST, _("This plant is not one of the company's."))
    if not comparison.public and person.member_id is None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("This plant's production is not public. Only people of the team may get it."),
        )


def _saved(new: Comparison | None, present: Comparison | None) -> Comparison | None:
    """The same figures again keep the ones that are frozen already."""
    if new is None or not new._state.adding:
        return new
    if present is not None and present.says_the_same_as(new):
        return present
    new.save()
    return new


def _batch(submission: uuid.UUID) -> models.QuerySet[OutreachMail]:
    return OutreachMail.objects.filter(submission=submission, copy_of=None).order_by("pk")


def drafts(submission: uuid.UUID) -> models.QuerySet[OutreachMail]:
    return _batch(submission).filter(status=OutreachStatus.DRAFT)


def still_waiting(submissions: Collection[str]) -> set[str]:
    waiting = OutreachMail.objects.filter(
        submission__in=submissions, copy_of=None, status=OutreachStatus.DRAFT
    )
    return {str(submission) for submission in waiting.values_list("submission", flat=True)}


type _Content = Mapping[str, str | Comparison | None]


def _rewrite(submission: uuid.UUID, contents: Mapping[int, _Content]) -> uuid.UUID:
    """Beside mails that keep their old text, the rewritten drafts move to a submission of their
    own, which this returns: one look at a shared text must hold for all its drafts."""
    mails = list(_batch(submission).select_for_update())
    changed = [
        mail
        for mail in mails
        if mail.status == OutreachStatus.DRAFT
        and any(getattr(mail, field) != value for field, value in contents.get(mail.pk, {}).items())
    ]
    if changed and any(mail.status != OutreachStatus.DRAFT for mail in mails):
        submission = uuid.uuid4()
    for mail in changed:
        mail.submission = submission
        for field, value in contents[mail.pk].items():
            setattr(mail, field, value)
        mail.revision += 1
        mail.save(update_fields=["submission", "revision", *contents[mail.pk]])
    return submission


@transaction.atomic
def rewrite_drafts(
    access: Platform,
    submission: uuid.UUID,
    subject: str,
    message: str,
    *,
    closing: str = "",
    mail_id: int | None = None,
) -> uuid.UUID:
    """All drafts that share a text, or one of those with texts of their own."""
    _operator(access)
    lock_day()
    waiting = list(_chosen_drafts(submission, mail_id))
    if waiting and waiting[0].kind == OutreachKind.OWN_TEXT:
        firms, people = {firm_of(m) for m in waiting}, [m.recipient_name for m in waiting]
        _refuse_names(firms, people, subject, message)
    content: _Content = {"subject": subject, "message": message, "closing": closing}
    return _rewrite(submission, {mail.pk: content for mail in waiting})


def _chosen_drafts(submission: uuid.UUID, mail_id: int | None) -> models.QuerySet[OutreachMail]:
    waiting = drafts(submission)
    return waiting if mail_id is None else waiting.filter(pk=mail_id)


@transaction.atomic
def delete_drafts(access: Platform, submission: uuid.UUID, mail_id: int | None = None) -> int:
    operator = _operator(access)
    waiting = list(_chosen_drafts(submission, mail_id).select_for_update())
    for mail in waiting:
        _log(operator, mail, DELETION, "Deleted a draft.")
        mail.delete()
    return len(waiting)


@dataclass(frozen=True)
class Offer:
    """What the operator looks at before sending; `seen` names exactly this."""

    mails: tuple[OutreachMail, ...]
    # One for each mail.
    compositions: tuple[Composed, ...]
    workday: datetime
    seen: str

    @property
    def composed(self) -> Composed:
        return self.compositions[0]

    @property
    def unopened(self) -> list[OutreachMail]:
        """Texts that differ are each opened alone; a shared one stands on the page that sends."""
        if not texts_differ(self.mails):
            return []
        return [
            mail
            for mail, composed in zip(self.mails, self.compositions, strict=True)
            if mail.opened_digest != composed.digest
        ]


def texts_differ(mails: Sequence[OutreachMail]) -> bool:
    texts = {(mail.subject, mail.message, mail.closing, mail.comparison_id) for mail in mails}
    return len(texts) > 1


def offer(mails: Sequence[OutreachMail], sender: SenderDetails | None, now: datetime) -> Offer:
    compositions = tuple(compose_mail(mail, sender, now) for mail in mails)
    workday = departure.next_workday(now)
    shown = (
        *((mail.pk, mail.revision) for mail in mails),
        *(composed.html for composed in compositions),
        *(
            (file.name, hashlib.sha256(file.content).hexdigest())
            for composed in compositions
            for file in composed.files
        ),
        workday.isoformat(),
    )
    seen = hashlib.sha256(repr(shown).encode()).hexdigest()
    return Offer(tuple(mails), compositions, workday, seen)


@transaction.atomic
def open_draft(access: Platform, submission: uuid.UUID, mail_id: int) -> Composed | None:
    """The mail as it would leave now, recorded as opened."""
    _operator(access)
    mail = _chosen_drafts(submission, mail_id).select_for_update().first()
    if mail is None:
        return None
    composed = compose_mail(mail, SenderDetails.objects.filter(pk=1).first(), timezone.now())
    mail.opened_digest = composed.digest
    mail.save(update_fields=["opened_digest"])
    return composed


def places_left(moment: datetime) -> int:
    start = departure.day_start(moment)
    taken = OutreachMail.objects.filter(
        copy_of=None,
        status__in=COMMITTED,
        planned_at__gte=start,
        planned_at__lt=start + timedelta(days=1),
    ).count()
    return max(DAILY_MAILS - taken, 0)


def _sender_for_sending() -> SenderDetails:
    sender = SenderDetails.objects.filter(pk=1).first()
    if sender is None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Complete the sender's details first."), status=409
        )
    if not mailbox.connected():
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("The mailbox is not connected. Emails are prepared but not sent."),
            status=409,
        )
    return sender


def _refuse_ended_day(sender: SenderDetails, planned_at: datetime) -> None:
    if day_ended(sender, planned_at):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Google accepts no more emails from this mailbox today. Choose the next workday."),
        )


def _issue_offer(
    mail: OutreachMail, sender: SenderDetails, now: datetime, planned_at: datetime
) -> None:
    """Also a reminder leaves only while its offer waits for an answer."""
    messages = {
        HeldBack.OFFER_EXPIRED: _("The offer's last day has passed. Change its dates first."),
        HeldBack.OFFER_ANSWERED: _("An answer to this offer is recorded; no reminder is sent."),
        HeldBack.PLANT_GONE: _("This plant no longer belongs to the company."),
        HeldBack.NOT_CONNECTED: _(
            "The offer left from another mailbox. Connect that one to send the reminder."
        ),
    }
    if found := offers.obstacle(mail, planned_at):
        raise DomainError(ErrorCode.INVALID_REQUEST, messages[found], status=409)
    if mail.kind == OutreachKind.OFFER:
        offers.issue(mail.offer, offers.istanbul_day(now), seller_of(sender))


def _plan(
    mail: OutreachMail, composed: Composed, sender: SenderDetails, planned_at: datetime
) -> None:
    mail.sender_name, mail.text, mail.html = sender.name, composed.text, composed.html
    mail.status, mail.held_back, mail.planned_at = OutreachStatus.PLANNED, "", planned_at
    mail.save()
    OutreachFile.objects.bulk_create(
        OutreachFile(mail=mail, name=file.name, content=file.content) for file in composed.files
    )


@transaction.atomic
def plan_mails(
    access: Platform, submission: uuid.UUID, seen: str, when: When
) -> list[OutreachMail]:
    """Every draft of the form, or none; an empty list when they were sent before."""
    operator = _operator(access)
    lock_plants([mail.offer for mail in drafts(submission) if mail.kind == OutreachKind.OFFER])
    lock_day()
    waiting = list(drafts(submission).select_for_update())
    if not waiting:
        return []
    sender = _sender_for_sending()
    now = timezone.now()
    looked_at = offer(waiting, sender, now)
    if looked_at.seen != seen:
        raise ConflictError(
            ErrorCode.CONFLICT, _("The email changed after you opened this page. Look at it again.")
        )
    if unopened := looked_at.unopened:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Look at every email first: %(count)s left.") % {"count": len(unopened)},
        )
    if when == When.SOON:
        planned_at = departure.soon(now)
        _refuse_ended_day(sender, planned_at)
    else:
        planned_at = looked_at.workday
    for mail in waiting:
        if refused(mail.address):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("%(address)s does not want our emails.") % {"address": mail.address},
            )
    _refuse_repeated_figures(waiting)
    left = places_left(planned_at)
    if len(waiting) > left:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("At most %(limit)s emails leave on one day; %(left)s places are left on this one.")
            % {"limit": DAILY_MAILS, "left": left},
        )
    for mail, composed in zip(waiting, looked_at.compositions, strict=True):
        _issue_offer(mail, sender, now, planned_at)
        if mail.kind == OutreachKind.OFFER:
            follow_offer(operator, mail.offer, open_longer=True)
        _plan(mail, composed, sender, planned_at)
        _log(operator, mail, CHANGE, f"Planned for {planned_at.isoformat()}.")
    return waiting


def _reads_as(mail: OutreachMail, composed: Composed) -> bool:
    files = [bytes(file.content) for file in mail.files.order_by("pk")]
    return mail.html == composed.html and files == [file.content for file in composed.files]


def _refuse_repeated_figures(waiting: Sequence[OutreachMail]) -> None:
    for mail in waiting:
        if (comparison := mail.comparison) is None:
            continue
        table = Q(kind=OutreachKind.TABLE)
        sent = committed_mails(comparison.plant, comparison.first_month, comparison.last_month)
        if sent.filter(
            table if mail.kind == OutreachKind.TABLE else ~table, address=mail.address
        ).exists():
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("%(address)s got this comparison before; it is not sent twice.")
                % {"address": mail.address},
            )


@transaction.atomic
def send_copy(access: Platform, submission: uuid.UUID, seen: str) -> OutreachMail | None:
    """The mail as it is, to the operator's own address; its refusal link stays dead."""
    operator = _operator(access)
    waiting = list(drafts(submission).select_for_update())
    if not waiting:
        return None
    if waiting[0].for_the_team_only:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("This plant's production is not public. Only people of the team may get it."),
        )
    sender = _sender_for_sending()
    now = timezone.now()
    looked_at = offer(waiting, sender, now)
    if looked_at.seen != seen:
        raise ConflictError(
            ErrorCode.CONFLICT, _("The email changed after you opened this page. Look at it again.")
        )
    if not operator.email:
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Your account has no email address."))
    planned_at = departure.after_the_morning(now)
    _refuse_ended_day(sender, planned_at)
    original, address = waiting[0], operator.email.lower()
    for open_copy in OutreachMail.objects.select_for_update().filter(
        copy_of=original,
        address=address,
        status__in=(OutreachStatus.PLANNED, OutreachStatus.SENDING),
    ):
        if _reads_as(open_copy, looked_at.composed):
            return open_copy
        if open_copy.transmit_started_at is None:
            open_copy.delete()
    copy = OutreachMail(
        kind=original.kind,
        submission=submission,
        copy_of=original,
        firm_name=original.firm_name,
        recipient_name=original.recipient_name,
        address=address,
        subject=original.subject,
        message=original.message,
        closing=original.closing,
        comparison=original.comparison,
        author=operator,
        created_at=now,
    )
    _plan(copy, looked_at.composed, sender, planned_at)
    _log(operator, copy, ADDITION, "Sent a copy to the operator.")
    return copy


@transaction.atomic
def stop(access: Platform, mail_ids: Collection[int]) -> tuple[list[OutreachMail], int]:
    """The mails it stopped, and how many were too late. The mail server is reached only after
    the transmit marker, and the row lock lets either this or the marker come first."""
    operator = _operator(access)
    lock_day()
    stopped, late = [], 0
    for mail in OutreachMail.objects.select_for_update().filter(pk__in=mail_ids).order_by("pk"):
        if mail.status == OutreachStatus.PLANNED or (
            mail.status == OutreachStatus.SENDING and mail.transmit_started_at is None
        ):
            return_to_draft(mail, HeldBack.STOPPED)
            _log(operator, mail, CHANGE, "Stopped.")
            stopped.append(mail)
        elif mail.status != OutreachStatus.DRAFT:
            late += 1
    return stopped, late


@transaction.atomic
def record_outcome(
    access: Platform, mail_id: int, outcome: OutreachOutcome | None, note: str
) -> None:
    operator = _operator(access)
    mail = OutreachMail.objects.select_for_update().get(
        pk=mail_id, copy_of=None, status__in=TRANSMITTED
    )
    mail.outcome, mail.note = outcome or "", note
    mail.save(update_fields=["outcome", "note"])
    if outcome == OutreachOutcome.NO_MORE_MAIL:
        record_mail_refusal(mail, RefusalSource.TOLD, timezone.now(), recorded_by=operator.pk)
    _log(operator, mail, CHANGE, "Recorded the outcome.")


@transaction.atomic
def record_note(access: Platform, mail_id: int, note: str) -> None:
    operator = _operator(access)
    mail = OutreachMail.objects.select_for_update().get(
        pk=mail_id, copy_of=None, status__in=TRANSMITTED
    )
    mail.note = note
    mail.save(update_fields=["note"])
    _log(operator, mail, CHANGE, "Changed the note.")


@dataclass(frozen=True)
class Signature:
    name: str
    phone: str
    address: str
    registration_number: str = ""


@transaction.atomic
def save_sender(access: Platform, signature: Signature) -> None:
    operator = _operator(access)
    sender, _created = SenderDetails.objects.update_or_create(
        pk=1,
        defaults={
            "name": signature.name,
            "phone": signature.phone,
            "address": signature.address,
            "registration_number": signature.registration_number,
            "updated_by": operator,
            "updated_at": timezone.now(),
        },
    )
    _log(operator, sender, CHANGE, "Changed the sender's details.")


@transaction.atomic
def record_iys_registration(access: Platform) -> None:
    operator = _operator(access)
    sender = SenderDetails.objects.select_for_update().filter(pk=1).first()
    if sender is None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Complete the sender's details first."), status=409
        )
    if sender.iys_registered_on is None:
        sender.iys_registered_on = departure.local(timezone.now()).date()
        sender.save(update_fields=["iys_registered_on"])
        _log(operator, sender, CHANGE, "Registered with the consent register.")
