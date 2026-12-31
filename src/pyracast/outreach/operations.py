"""What the platform operator does with these mails; every step takes the operator's lock and is
refused during a support visit."""

import hashlib
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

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
from pyracast.outreach import departure, mailbox, offers, register
from pyracast.outreach.comparisons import committed_mails, lost_a_day
from pyracast.outreach.composition import Composed
from pyracast.outreach.last_mail_operations import follow_offer, lock_plants
from pyracast.outreach.models import (
    COMMITTED,
    TRANSMITTED,
    Comparison,
    Contact,
    ContactReason,
    HeldBack,
    MailRefusal,
    OutreachFile,
    OutreachKind,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
    RegisterEvent,
    RegisterEventKind,
    SenderDetails,
)
from pyracast.outreach.offer_mail import compose_mail, seller_of
from pyracast.outreach.people import (
    MAX_RECIPIENTS,
    ROLE_ORDER,
    Addressee,
    Firm,
    firm_of,
    has_company_to,
    own_address,
    own_addresses,
    recipient_signature,
    recipients_of,
    save_recipients,
    team,
    unfamiliar_domain,
)
from pyracast.outreach.queue import (
    day_ended,
    invalid_recipients,
    lock_day,
    refused_recipients,
    return_to_draft,
)
from pyracast.outreach.refusals import (
    address_digest,
    lock_addresses,
    newest_in_register,
    record_told_refusals,
    told_to_us,
)
from pyracast.outreach.shared_text import refuse_names_of_one
from pyracast.outreach.wording import one_line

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
    address: str
    name: str = ""
    reason: ContactReason | Literal[""] = ""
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
    if known := firm.contacts().filter(address=address).first():
        if entry.name.strip() and not known.name:
            known.name = entry.name.strip()
            known.save(update_fields=["name"])
        return known
    if unfamiliar_domain(firm, address) and not entry.domain_confirmed:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("The company's other addresses end differently. Check it and tick the box below."),
            field="domain_confirmed",
        )
    contact = Contact.objects.create(
        tenant_id=firm.tenant_id,
        firm_name="" if firm.tenant_id is not None else firm.name,
        address=address,
        name=entry.name.strip(),
        reason=entry.reason,
        request=entry.request,
        source=entry.source,
        created_by=operator,
        created_at=timezone.now(),
    )
    _log(operator, contact, ADDITION, "Added a contact.")
    return contact


@dataclass(frozen=True)
class ContactCard:
    """What we know about a contact besides the address."""

    name: str = ""
    request: str = ""
    requested_on: date | None = None
    source: str = ""


def _refuse_a_coming_day(day: date | None, field: str) -> None:
    if day is not None and day > departure.local(timezone.now()).date():
        raise DomainError(ErrorCode.INVALID_REQUEST, _("This day has not come yet."), field=field)


@transaction.atomic
def save_contact(access: Platform, contact_id: int, card: ContactCard) -> None:
    """A request stands for İYS only with its words and its day."""
    operator = _operator(access)
    if card.request and card.requested_on is None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Say when they asked."), field="requested_on"
        )
    if card.requested_on is not None and not card.request:
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Write what they asked."), field="request")
    _refuse_a_coming_day(card.requested_on, "requested_on")
    contact = Contact.objects.select_for_update().get(pk=contact_id)
    if card.request:
        contact.reason = ContactReason.ASKED
    elif contact.reason == ContactReason.ASKED:
        contact.reason = ""
    contact.name, contact.source = card.name, card.source
    contact.request, contact.requested_on = card.request, card.requested_on
    contact.save(update_fields=["name", "reason", "request", "requested_on", "source"])
    _log(operator, contact, CHANGE, "Changed a contact.")


@transaction.atomic
def delete_contact(access: Platform, contact_id: int) -> None:
    operator = _operator(access)
    contact = Contact.objects.select_for_update().get(pk=contact_id)
    _log(operator, contact, DELETION, "Deleted a contact.")
    contact.delete()


@dataclass(frozen=True)
class Letter:
    """What one company is to read, and who there gets it in To, Cc and Bcc."""

    firm: Firm
    addressees: tuple[Addressee, ...]
    subject: str
    message: str
    closing: str = ""
    comparison: Comparison | None = None


def validate_addressees(
    firm: Firm,
    addressees: Sequence[Addressee],
    *,
    comparison: Comparison | None = None,
) -> list[Addressee]:
    if not addressees:
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Choose at least one person."))
    if len(addressees) > MAX_RECIPIENTS:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("At most %(limit)s recipients can stand in one email.") % {"limit": MAX_RECIPIENTS},
        )
    seen: set[str] = set()
    normalized: list[Addressee] = []
    for item in addressees:
        if item.person.firm != firm:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("People of two companies cannot stand in one email."),
            )
        address = plain_address(item.person.address.strip().lower())
        if address in seen:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("%(address)s is listed more than once.") % {"address": address},
            )
        seen.add(address)
        if own_address(address) and item.role == RecipientRole.TO:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("Our own addresses can only be in Cc or Bcc."),
            )
        normalized.append(item)
    if not has_company_to(normalized):
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Choose at least one recipient in To."))
    if comparison is not None:
        _refuse_foreign_figures(comparison, firm, normalized)
    return sorted(normalized, key=lambda item: ROLE_ORDER[item.role])


def write_drafts(
    access: Platform,
    submission: uuid.UUID,
    addressees: Sequence[Addressee],
    subject: str,
    message: str,
    *,
    kind: OutreachKind = OutreachKind.OWN_TEXT,
    closing: str = "",
    comparison: Comparison | None = None,
) -> uuid.UUID:
    """One mail per company, with the same text for each."""
    by_firm: dict[Firm, list[Addressee]] = {}
    for item in addressees:
        by_firm.setdefault(item.person.firm, []).append(item)
    letters = [
        Letter(firm, tuple(group), subject, message, closing, comparison)
        for firm, group in by_firm.items()
    ]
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
    """One mail for each company; the same form sent again only changes the text of its drafts.
    A new form takes the place of what still waits of the form it `replaces`."""
    operator = _operator(access)
    lock_day()
    if not letters:
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Choose at least one person."))
    ordered: list[tuple[Letter, list[Addressee]]] = []
    seen_firms: set[Firm] = set()
    for letter in letters:
        if letter.firm in seen_firms:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, _("Each company gets one email in a batch.")
            )
        seen_firms.add(letter.firm)
        validated = validate_addressees(
            letter.firm, letter.addressees, comparison=letter.comparison
        )
        ordered.append((letter, validated))
    if kind == OutreachKind.OWN_TEXT:
        _refuse_names(
            [letter.firm for letter, _ in ordered],
            [item.person.name for _, group in ordered for item in group if not item.person.own],
            letters[0].subject,
            letters[0].message,
        )
    if written := list(_batch(submission).prefetch_related("recipients")):
        if {(firm_of(m), recipient_signature(recipients_of(m))) for m in written} != {
            (letter.firm, recipient_signature(group)) for letter, group in ordered
        }:
            raise ConflictError(
                ErrorCode.CONFLICT, _("This page already wrote to other people. Start a new email.")
            )
        present = {firm_of(mail): mail for mail in written}
        return _rewrite(
            submission,
            {
                present[letter.firm].pk: {
                    "subject": letter.subject,
                    "message": letter.message,
                    "closing": letter.closing,
                    "comparison": _saved(letter.comparison, present[letter.firm].comparison),
                }
                for letter, _ in ordered
            },
        )
    if replaces is not None:
        delete_drafts(access, replaces)
    now = timezone.now()
    for letter, group in ordered:
        mail = OutreachMail.objects.create(
            kind=kind,
            submission=submission,
            tenant_id=letter.firm.tenant_id,
            of_workspace=letter.firm.tenant_id is not None,
            firm_name=letter.firm.name,
            subject=letter.subject,
            message=letter.message,
            closing=letter.closing,
            comparison=_saved(letter.comparison, None),
            author=operator,
            created_at=now,
        )
        save_recipients(mail, group)
        _log(operator, mail, ADDITION, "Wrote a draft.")
    return submission


@transaction.atomic
def update_recipients(
    access: Platform,
    submission: uuid.UUID,
    mail_id: int,
    addressees: Sequence[Addressee],
) -> None:
    """Change the recipients and roles of one draft, invalidating its previous preview."""
    operator = _operator(access)
    lock_day()
    mail = _chosen_drafts(submission, mail_id).select_for_update().get()
    if mail.workspace_deleted:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("This workspace was deleted. Delete the draft instead.")
        )
    validated = validate_addressees(firm_of(mail), addressees, comparison=mail.comparison)
    if mail.kind == OutreachKind.REMINDER:
        offers.refuse_foreign_reminder_recipients(mail, validated)
    mail.recipients.all().delete()
    save_recipients(mail, validated)
    mail.held_back = ""
    mail.held_back_detail = ""
    mail.opened_digest = ""
    mail.revision += 1
    mail.save(update_fields=["held_back", "held_back_detail", "opened_digest", "revision"])
    _log(operator, mail, CHANGE, "Changed the recipients of a draft.")


def _refuse_names(
    firms: Collection[Firm], people: Collection[str], subject: str, message: str
) -> None:
    if len(firms) > 1:
        refuse_names_of_one({"subject": subject, "message": message}, firms=firms, people=people)


def _refuse_foreign_figures(
    comparison: Comparison, firm: Firm, addressees: Sequence[Addressee]
) -> None:
    """The plant is one of the firm's, and production nobody else can read stays in its team."""
    if not comparison.belongs_to(firm.tenant_id):
        raise DomainError(ErrorCode.INVALID_REQUEST, _("This plant is not one of the company's."))
    if not comparison.public and any(not item.person.is_team_member for item in addressees):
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
    waiting = list(_chosen_drafts(submission, mail_id).prefetch_related("recipients"))
    if waiting and waiting[0].kind == OutreachKind.OWN_TEXT:
        firms = {firm_of(m) for m in waiting}
        people = [
            row.name for m in waiting for row in recipients_of(m) if not own_address(row.address)
        ]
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


def _opened_digest(mail: OutreachMail, composed: Composed) -> str:
    payload = (composed.digest, recipient_signature(recipients_of(mail)))
    return hashlib.sha256(repr(payload).encode()).hexdigest()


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
            if mail.opened_digest != _opened_digest(mail, composed)
        ]


def texts_differ(mails: Sequence[OutreachMail]) -> bool:
    texts = {(mail.subject, mail.message, mail.closing, mail.comparison_id) for mail in mails}
    return len(texts) > 1


def offer(mails: Sequence[OutreachMail], sender: SenderDetails | None, now: datetime) -> Offer:
    compositions = tuple(compose_mail(mail, sender, now) for mail in mails)
    workday = departure.next_workday(now)
    shown = (
        *((mail.pk, mail.revision, recipient_signature(recipients_of(mail))) for mail in mails),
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
    mail.opened_digest = _opened_digest(mail, composed)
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
        reason, detail = found
        text = (
            _("This plant is now named %(name)s. Change the offer and save it again.")
            % {"name": detail}
            if reason == HeldBack.PLANT_GONE and detail
            else messages[reason]
        )
        raise DomainError(ErrorCode.INVALID_REQUEST, text, status=409)
    if mail.kind == OutreachKind.OFFER:
        offers.issue(mail.offer, offers.istanbul_day(now), seller_of(sender))


def _plan(
    mail: OutreachMail, composed: Composed, sender: SenderDetails, planned_at: datetime
) -> None:
    mail.sender_name, mail.text, mail.html = sender.name, composed.text, composed.html
    mail.status, mail.held_back, mail.held_back_detail, mail.planned_at = (
        OutreachStatus.PLANNED,
        "",
        "",
        planned_at,
    )
    mail.save()
    OutreachFile.objects.bulk_create(
        OutreachFile(mail=mail, name=file.name, content=file.content) for file in composed.files
    )


def _refuse_recipients(mail: OutreachMail, sender: SenderDetails, planned_at: datetime) -> None:
    if refusing := refused_recipients(mail):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("%(address)s does not want our emails.") % {"address": ", ".join(refusing)},
        )
    if bad := invalid_recipients(mail):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("%(address)s no longer belongs to the company's people.")
            % {"address": ", ".join(bad)},
        )
    if unchecked := register.unchecked(mail, sender, planned_at):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Check %(address)s in İYS first.") % {"address": ", ".join(unchecked)},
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
        if mail.workspace_deleted:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("This workspace was deleted. Delete the draft instead."),
                status=409,
            )
        if mail.comparison is not None and not mail.comparison.belongs_to(mail.tenant_id):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("This plant no longer belongs to the company. Delete the draft."),
                status=409,
            )
        if mail.comparison is not None and lost_a_day(mail.comparison):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("The forecasts of days in this comparison were deleted. Delete the draft."),
                status=409,
            )
        _refuse_recipients(mail, sender, planned_at)
        if mail.kind == OutreachKind.REMINDER:
            offers.refuse_foreign_reminder_recipients(mail, recipients_of(mail))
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
        _keep_grounds(mail)
        _log(operator, mail, CHANGE, f"Planned for {planned_at.isoformat()}.")
    return waiting


def _keep_grounds(mail: OutreachMail) -> None:
    rows = [row for row in recipients_of(mail) if row.contact is not None]
    for row in rows:
        row.grounds = row.contact.grounds if row.contact else ""
    OutreachRecipient.objects.bulk_update(rows, ["grounds"])


def _reads_as(mail: OutreachMail, composed: Composed) -> bool:
    files = [bytes(file.content) for file in mail.files.order_by("pk")]
    return mail.html == composed.html and files == [file.content for file in composed.files]


def _refuse_repeated_figures(waiting: Sequence[OutreachMail]) -> None:
    for mail in waiting:
        if (comparison := mail.comparison) is None:
            continue
        table = Q(kind=OutreachKind.TABLE)
        sent = committed_mails(comparison.plant, comparison.first_month, comparison.last_month)
        rows = recipients_of(mail)
        ours = own_addresses([row.address for row in rows])
        company_addrs = [row.address.lower() for row in rows if row.address not in ours]
        if not company_addrs:
            continue
        already = set(
            sent.filter(
                table if mail.kind == OutreachKind.TABLE else ~table,
                recipients__address__in=company_addrs,
            ).values_list("recipients__address", flat=True)
        )
        if already:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("%(address)s got this comparison before; it is not sent twice.")
                % {"address": ", ".join(sorted(already))},
            )


@transaction.atomic
def send_copy(access: Platform, submission: uuid.UUID, seen: str) -> OutreachMail | None:
    """The mail as it is, to the operator's own address only; its refusal link stays dead."""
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
    original, address = waiting[0], plain_address(operator.email.strip().lower())
    for open_copy in OutreachMail.objects.select_for_update().filter(
        copy_of=original,
        recipients__address=address,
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
        subject=original.subject,
        message=original.message,
        closing=original.closing,
        comparison=original.comparison,
        author=operator,
        created_at=now,
    )
    _plan(copy, looked_at.composed, sender, planned_at)
    OutreachRecipient.objects.create(
        mail=copy,
        role=RecipientRole.TO,
        member=operator,
        name=operator.get_full_name(),
        address=address,
    )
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
    access: Platform,
    mail_id: int,
    outcome: OutreachOutcome | None,
    note: str,
    *,
    refused_ids: Collection[int] = (),
) -> None:
    operator = _operator(access)
    mail = OutreachMail.objects.select_for_update().get(
        pk=mail_id, copy_of=None, status__in=TRANSMITTED
    )
    if outcome == OutreachOutcome.NO_MORE_MAIL:
        record_told_refusals(mail, refused_ids, timezone.now(), operator.pk)
    else:
        mail.outcome = outcome or ""
    mail.note = note
    mail.save(update_fields=["outcome", "note"])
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


@transaction.atomic
def withdraw_refusal(
    access: Platform, refusal_id: int, note: str, *, refused_at: datetime
) -> MailRefusal:
    """Keep the refusal in history as withdrawn so the person can be written to again."""
    operator = _operator(access)
    cleaned = one_line(note)
    if not cleaned:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Write who asked us to write again and when."),
            field="note",
        )
    address = (
        MailRefusal.objects.select_related("recipient")
        .values_list("recipient__address", flat=True)
        .get(pk=refusal_id)
    )
    lock_addresses([address])
    refusal = (
        MailRefusal.objects.select_for_update().select_related("recipient__mail").get(pk=refusal_id)
    )
    if refusal.refused_at != refused_at:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("The refusal changed after you opened this page. Open it again."),
        )
    if refusal.withdrawn_at is None:
        refusal.withdrawn_at = timezone.now()
        refusal.withdrawn_by = operator
        refusal.withdrawal_note = cleaned[:300]
        refusal.save(update_fields=["withdrawn_at", "withdrawn_by", "withdrawal_note"])
        _log(operator, refusal, CHANGE, f"Withdrew the refusal: {refusal.withdrawal_note}")
    return refusal


@transaction.atomic
def record_in_register(
    access: Platform, address: str, event: RegisterEventKind, *, seen: int, note: str = ""
) -> None:
    """`seen` is the newest event the page showed for the address, or 0."""
    operator = _operator(access)
    address = plain_address(address.strip().lower())
    # A mail to the address is transmitted before or after this, never during it.
    lock_addresses([address])
    newest = newest_in_register().filter(address=address).first()
    if newest is not None and newest.pk > seen and newest.event == event:
        return  # Pressed twice.
    refuses = told_to_us().filter(address_digest=address_digest(address)).exists()
    if refuses and event == RegisterEventKind.ENTERED:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("%(address)s does not want our emails.") % {"address": address},
        )
    shown = newest.pk if newest is not None else 0
    if shown != seen or not register.may_follow(event, newest, refuses=refuses):
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("%(address)s changed after you opened this page. Open it again.")
            % {"address": address},
        )
    note = one_line(note)[:300]
    if newest is not None and newest.refused and not note:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Write who asked us to write again and when."),
            field="note",
        )
    recorded = RegisterEvent.objects.create(
        address=address,
        event=event,
        happened_at=timezone.now(),
        recorded_by=operator,
        note=note,
    )
    _log(operator, recorded, ADDITION, "Recorded in the consent register.")


@dataclass(frozen=True)
class Signature:
    name: str
    phone: str
    address: str
    trade_name: str = ""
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
            "trade_name": signature.trade_name,
            "registration_number": signature.registration_number,
            "updated_by": operator,
            "updated_at": timezone.now(),
        },
    )
    _log(operator, sender, CHANGE, "Changed the sender's details.")


@transaction.atomic
def record_iys_registration(access: Platform, registered_on: date | None) -> None:
    """Without the day no mail asks for İYS."""
    operator = _operator(access)
    _refuse_a_coming_day(registered_on, "registered_on")
    sender = SenderDetails.objects.select_for_update().filter(pk=1).first()
    if sender is None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Complete the sender's details first."), status=409
        )
    sender.iys_registered_on = registered_on
    sender.save(update_fields=["iys_registered_on"])
    _log(operator, sender, CHANGE, f"Registered with the consent register: {registered_on}.")
