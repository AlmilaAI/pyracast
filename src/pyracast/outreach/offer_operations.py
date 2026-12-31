"""What the platform operator does with an offer; its mail is planned, stopped and sent as any
other (operations.py, queue.py)."""

import re
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.contrib.admin.models import ADDITION, CHANGE, DELETION
from django.db import models, transaction
from django.utils import formats, timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.outreach.forecast_delivery import turn_on_for_accepted, turn_on_for_later_end
from pyracast.outreach.invoices import valid_invoice
from pyracast.outreach.last_mail_operations import follow_offer, lock_plants
from pyracast.outreach.models import (
    HOLDING,
    TRANSMITTED,
    Offer,
    OfferState,
    OutreachKind,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
    RefusalSource,
)
from pyracast.outreach.offer_document import VAT_RATE, total_with_vat
from pyracast.outreach.offer_mail import document_of
from pyracast.outreach.offer_terms import TERMS_VERSION
from pyracast.outreach.offers import istanbul_day, matching_plants, refuse_second_offer, take_number
from pyracast.outreach.operations import _log, _operator, validate_addressees
from pyracast.outreach.people import (
    Addressee,
    firm_of,
    recipient_signature,
    recipients_of,
    save_recipients,
)
from pyracast.outreach.queue import invalid_recipient_ids, lock_day
from pyracast.outreach.refusals import mail_outcome, record_told_refusals, refused_among
from pyracast.outreach.wording import name_key, one_line, readable
from pyracast.plants.models import Plant
from pyracast.regions.models import active_region

REMIND_AFTER = timedelta(days=7)
# Year and counter of an offer number, avoiding dates like 2026-04-15.
_OFFER_NUMBER = re.compile(r"(?<![\d-])(\d{4})-([1-9]\d{0,8})(?![\d-])")


def plants_of(tenant_id: int) -> models.QuerySet[Plant]:
    return Plant.objects.filter(active_region("region__"), region__tenant_id=tenant_id).order_by(
        "name", "pk"
    )


@dataclass(frozen=True)
class OfferTerms:
    """What the operator types; everything else on the offer follows from it."""

    plant: Plant | None
    plant_name: str
    legal_name: str
    net_price: Decimal
    starts_on: date
    ends_on: date
    valid_until: date
    opening: str = ""


def _fill(offer: Offer, mail: OutreachMail, terms: OfferTerms) -> None:
    offer.plant = terms.plant
    offer.typed_firm_key = "" if mail.of_workspace else name_key(mail.firm_name)
    offer.plant_name = one_line(terms.plant.name if terms.plant else terms.plant_name)
    offer.plant_key = name_key(offer.plant_name)
    offer.legal_name = terms.legal_name
    offer.net_price, offer.vat_rate = terms.net_price, VAT_RATE
    offer.total_price = total_with_vat(terms.net_price, VAT_RATE)
    offer.starts_on, offer.ends_on = terms.starts_on, terms.ends_on
    offer.valid_until, offer.terms_version = terms.valid_until, TERMS_VERSION
    mail.subject = document_of(offer, None, timezone.now()).subject
    mail.message = terms.opening


@transaction.atomic
def write_offer(
    access: Platform,
    submission: uuid.UUID,
    addressees: Sequence[Addressee],
    terms: OfferTerms,
) -> None:
    """The same form sent again only changes its draft."""
    operator = _operator(access)
    lock_day()
    if not addressees:
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Choose at least one person."))
    firm = addressees[0].person.firm
    validated = validate_addressees(firm, addressees)
    mail = OutreachMail.objects.select_for_update().filter(submission=submission, copy_of=None)
    if written := mail.first():
        if (firm_of(written), recipient_signature(recipients_of(written))) != (
            firm,
            recipient_signature(validated),
        ):
            raise ConflictError(
                ErrorCode.CONFLICT, _("This page already wrote to other people. Start a new email.")
            )
        _rewrite(written, terms)
        return
    draft = OutreachMail(
        kind=OutreachKind.OFFER,
        submission=submission,
        tenant_id=firm.tenant_id,
        of_workspace=firm.tenant_id is not None,
        firm_name=firm.name,
        author=operator,
        created_at=timezone.now(),
    )
    year, counter = take_number()
    offer = Offer(year=year, counter=counter, mail=draft)
    _fill(offer, draft, terms)
    draft.save()
    save_recipients(draft, validated)
    offer.save()
    _log(operator, draft, ADDITION, f"Wrote offer {offer.number}.")


def _rewrite(mail: OutreachMail, terms: OfferTerms) -> None:
    if mail.status != OutreachStatus.DRAFT or mail.kind != OutreachKind.OFFER:
        raise ConflictError(
            ErrorCode.CONFLICT, _("This offer was sent; it can no longer be changed.")
        )
    if mail.workspace_deleted:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("This workspace was deleted. Delete the draft instead.")
        )
    offer = Offer.objects.select_for_update().get(mail=mail)
    _fill(offer, mail, terms)
    mail.held_back = ""
    mail.held_back_detail = ""
    mail.revision += 1
    mail.save()
    offer.save()


@transaction.atomic
def rewrite_offer(access: Platform, submission: uuid.UUID, terms: OfferTerms) -> None:
    _operator(access)
    lock_day()
    _rewrite(
        OutreachMail.objects.select_for_update().get(submission=submission, copy_of=None), terms
    )


class OfferAnswer(models.TextChoices):
    NONE = ""
    TALKING = "talking"
    ACCEPTED = "accepted"
    # Accepted and left early; the offer stays accepted.
    ENDED = "ended"
    DECLINED = "declined"
    NEW_TERMS = "new_terms"
    UNDELIVERED = "undelivered"
    NO_MORE_MAIL = "no_more_mail"


# Whoever wants no more mail may still accept: the offer keeps its state.
_RESULTS: dict[OfferAnswer, tuple[OfferState | None, str]] = {
    OfferAnswer.NONE: (OfferState.OPEN, ""),
    OfferAnswer.TALKING: (OfferState.TALKING, OutreachOutcome.ANSWERED),
    OfferAnswer.ACCEPTED: (OfferState.ACCEPTED, OutreachOutcome.ANSWERED),
    OfferAnswer.ENDED: (None, OutreachOutcome.ANSWERED),
    OfferAnswer.DECLINED: (OfferState.DECLINED, OutreachOutcome.ANSWERED),
    OfferAnswer.NEW_TERMS: (OfferState.NEW_TERMS, OutreachOutcome.ANSWERED),
    OfferAnswer.UNDELIVERED: (OfferState.UNDELIVERED, OutreachOutcome.NOT_DELIVERED),
    OfferAnswer.NO_MORE_MAIL: (None, OutreachOutcome.NO_MORE_MAIL),
}


def answer_of(offer: Offer) -> OfferAnswer:
    if offer.ended_on is not None:
        return OfferAnswer.ENDED
    if offer.state not in (OfferState.OPEN, OfferState.CLOSED):
        return OfferAnswer(offer.state)
    refuses = mail_outcome(offer.mail) == OutreachOutcome.NO_MORE_MAIL
    return OfferAnswer.NO_MORE_MAIL if refuses else OfferAnswer.NONE


@dataclass(frozen=True)
class Acceptance:
    by: str
    role: str
    on: date
    sentence: str


@dataclass(frozen=True)
class EarlyEnd:
    """The last day the offer covers, and who of the firm asked for it and when."""

    on: date
    asked_by: str


def _keep_open(offer: Offer, until: date, today: date) -> None:
    """An earlier day than the promised one corrects a typing error of ours; the paper's day is
    never taken back."""
    if until == offer.last_day:
        return
    if until == offer.valid_until:
        offer.extended_until = None
        return
    if until > offer.ends_on:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("The period ends on %(day)s; the offer cannot stay open longer.")
            % {"day": formats.date_format(offer.ends_on, "j F Y")},
            field="open_until",
        )
    if until < (first := max(offer.valid_until, today)):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Choose %(day)s or a later day.") % {"day": formats.date_format(first, "j F Y")},
            field="open_until",
        )
    offer.extended_until = until


def _refuse_other_offer_number(offer: Offer, sentence: str) -> None:
    named = [
        (int(year), int(counter)) for year, counter in _OFFER_NUMBER.findall(readable(sentence))
    ]
    if not named or (offer.year, offer.counter) in named:
        return
    match = models.Q()
    for year, counter in dict.fromkeys(named):
        match |= models.Q(year=year, counter=counter)
    existing = set(Offer.objects.filter(match).exclude(pk=offer.pk).values_list("year", "counter"))
    if other := next((pair for pair in named if pair in existing), None):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("This sentence names offer %(named)s, not %(this)s.")
            % {"named": f"{other[0]}-{other[1]}", "this": offer.number},
            field="acceptance",
        )


def _accept(offer: Offer, acceptance: Acceptance, today: date) -> None:
    if acceptance.on > offer.ends_on:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("The period ended on %(day)s, before this answer. Send a new offer.")
            % {"day": formats.date_format(offer.ends_on, "j F Y")},
            field="accepted_on",
        )
    if offer.issued_on is None or not offer.issued_on <= acceptance.on <= today:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("The answer came between the day of the offer and today."),
            field="accepted_on",
        )
    _refuse_other_offer_number(offer, acceptance.sentence)
    offer.accepted_by, offer.accepted_role = acceptance.by, acceptance.role
    offer.accepted_on, offer.acceptance = acceptance.on, acceptance.sentence


def _end_early(offer: Offer, end: EarlyEnd) -> None:
    if offer.state != OfferState.ACCEPTED or offer.accepted_on is None:
        raise ConflictError(ErrorCode.CONFLICT, _("Only an accepted offer can end early."))
    if not offer.accepted_on <= end.on <= offer.ends_on:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Choose a day between %(first)s and %(last)s.")
            % {
                "first": formats.date_format(offer.accepted_on, "j F Y"),
                "last": formats.date_format(offer.ends_on, "j F Y"),
            },
            field="ended_on",
        )
    offer.ended_on, offer.end_asked_by = end.on, end.asked_by


def refuse_old_page(mail: OutreachMail, revision: int) -> None:
    if mail.revision != revision:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("The answer changed after you opened this page. Open it again."),
        )


def _confirmed_facts(offer: Offer) -> tuple[object, ...]:
    return offer.state, offer.accepted_by, offer.accepted_role, offer.accepted_on


@transaction.atomic
def record_answer(  # noqa: C901
    access: Platform,
    mail_id: int,
    revision: int,
    answer: OfferAnswer,
    acceptance: Acceptance | None,
    note: str,
    open_until: date | None = None,
    end: EarlyEnd | None = None,
    *,
    refused_ids: Collection[int] = (),
    refused_by: RefusalSource = RefusalSource.TOLD,
    refused_at: datetime | None = None,
) -> None:
    """Every answer ends a reminder that has not left, and a yes turns the forecasts on again."""
    operator = _operator(access)
    answered = Offer.objects.select_related("mail", "plant").get(mail_id=mail_id)
    lock_plants([answered])
    if answer == OfferAnswer.ACCEPTED:
        turn_on_for_accepted(operator, answered)
    lock_day()
    # Mails before their offer, as the worker locks them.
    mails = OutreachMail.objects.select_for_update(of=("self",)).order_by("pk")
    pair = {
        mail.pk: mail
        for mail in mails.filter(models.Q(pk=mail_id) | models.Q(reminded_offer__mail_id=mail_id))
    }
    mail = pair.pop(mail_id)
    offer = (
        Offer.objects.select_for_update(of=("self",))
        .select_related("mail", "plant")
        .get(mail_id=mail_id, mail__status__in=TRANSMITTED)
    )
    refuse_old_page(mail, revision)
    if offer.state == OfferState.CLOSED and answer != OfferAnswer.NO_MORE_MAIL:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("This plant was deleted for good, so its offer is closed. No answer is recorded."),
        )
    mail.revision += 1
    now = timezone.now()
    last_day, confirmed = offer.last_day, _confirmed_facts(offer)
    state, outcome = _RESULTS[answer]
    if answer == OfferAnswer.NO_MORE_MAIL:
        record_told_refusals(mail, refused_ids, refused_at or now, operator.pk, refused_by)
    else:
        mail.outcome = outcome
    if state is not None:
        if state != OfferState.ACCEPTED and (invoice := valid_invoice(offer)) is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("An invoice stands for this offer. Cancel the invoice first.")
                if invoice.paid_on is None
                else _(
                    "This plant has an accepted offer until %(day)s and its invoice is paid. If "
                    "the company leaves earlier, choose that the offer ended."
                )
                % {"day": formats.date_format(offer.ends_on, "j F Y")},
                field="answer",
            )
        offer.state = state
        if state != OfferState.ACCEPTED and not mail.of_workspace:
            offer.plant = None
            offer.typed_firm_key = name_key(mail.firm_name)
        offer.accepted_by = offer.accepted_role = offer.acceptance = ""
        offer.accepted_on = None
        offer.ended_on, offer.end_asked_by = None, ""
    if end is not None and answer == OfferAnswer.ENDED:
        _end_early(offer, end)
    if acceptance is not None and answer == OfferAnswer.ACCEPTED:
        _accept(offer, acceptance, istanbul_day(now))
        if offer.plant_id is None and offer.typed_firm_key:
            matched = matching_plants(offer)
            if len(matched) == 1:
                offer.plant = matched[0]
                offer.typed_firm_key = ""
    if open_until is not None and answer == OfferAnswer.TALKING:
        _keep_open(offer, open_until, istanbul_day(now))
    if _confirmed_facts(offer) != confirmed:
        offer.confirmed_on = None
    if offer.state in HOLDING:
        refuse_second_offer(offer)
    mail.note = note
    mail.save(update_fields=["revision", "outcome", "note"])
    offer.save(
        update_fields=[
            "plant",
            "typed_firm_key",
            "state",
            "extended_until",
            "accepted_by",
            "accepted_role",
            "accepted_on",
            "acceptance",
            "confirmed_on",
            "ended_on",
            "end_asked_by",
        ]
    )
    if answer == OfferAnswer.ENDED:
        turn_on_for_later_end(operator, offer)
    follow_offer(operator, offer, open_longer=offer.last_day > last_day)
    evidence = {
        OfferAnswer.ACCEPTED: f" {offer.accepted_by}, {offer.accepted_role}, "
        f"{offer.accepted_on}: {offer.acceptance}",
        OfferAnswer.ENDED: f" Last covered day {offer.ended_on}, {offer.end_asked_by}.",
    }.get(answer, "")
    extended = f" Open until {offer.last_day}." if offer.last_day != last_day else ""
    message = f"Offer {offer.number}: {answer or 'no answer'}.{extended}{evidence}"
    _log(operator, mail, CHANGE, message)
    ends_reminder = answer not in (OfferAnswer.NONE, OfferAnswer.NO_MORE_MAIL) or (
        answer == OfferAnswer.NO_MORE_MAIL and mail.outcome == OutreachOutcome.NO_MORE_MAIL
    )
    for reminder in pair.values():
        if ends_reminder and reminder.transmit_started_at is None:
            _log(operator, reminder, DELETION, "Deleted the reminder of an answered offer.")
            reminder.delete()


@transaction.atomic
def record_confirmation(access: Platform, mail_id: int, revision: int) -> None:
    operator = _operator(access)
    mail = OutreachMail.objects.select_for_update().get(pk=mail_id)
    offer = Offer.objects.select_for_update().get(mail=mail)
    refuse_old_page(mail, revision)
    if offer.confirmed_on is not None:
        return
    offer.confirmed_on = istanbul_day(timezone.now())
    offer.save(update_fields=["confirmed_on"])
    _log(operator, mail, CHANGE, f"Confirmed the acceptance of offer {offer.number}.")


def _reminder_recipients(
    mail: OutreachMail, *, refusing: Collection[str] | None = None
) -> list[OutreachRecipient]:
    rows = recipients_of(mail)
    blocked = refused_among([row.address for row in rows]) if refusing is None else refusing
    invalid = invalid_recipient_ids(mail)
    return [row for row in rows if row.address not in blocked and row.pk not in invalid]


def _reminder_window_open(offer: Offer, now: datetime) -> bool:
    mail = offer.mail
    return (
        offer.reminder_id is None
        and mail.status == OutreachStatus.SENT
        and offer.state == OfferState.OPEN
        and mail.outcome == ""
        and mail.finished_at is not None
        and mail.finished_at + REMIND_AFTER <= now
        and offer.last_day >= istanbul_day(now)
    )


def reminder_due(offer: Offer, now: datetime, *, refusing: Collection[str] | None = None) -> bool:
    if not _reminder_window_open(offer, now):
        return False
    return any(
        row.role == RecipientRole.TO for row in _reminder_recipients(offer.mail, refusing=refusing)
    )


def reminder_blocked_reason(offer: Offer, now: datetime) -> str:
    """Why an open offer past day 7 cannot be reminded of, or empty when due or not in window."""
    if not _reminder_window_open(offer, now):
        return ""
    rows = recipients_of(offer.mail)
    to_rows = [row for row in rows if row.role == RecipientRole.TO]
    blocked = refused_among([row.address for row in to_rows])
    invalid = invalid_recipient_ids(offer.mail)
    if any(row.address not in blocked and row.pk not in invalid for row in to_rows):
        return ""
    if to_rows and all(row.address in blocked for row in to_rows):
        return _("No reminder can be sent: everyone in To does not want our emails.")
    return _(
        "No reminder can be sent: nobody in To still belongs to the company's people. "
        "Write a new email if someone else should hear from us."
    )


@transaction.atomic
def write_reminder(access: Platform, mail_id: int) -> uuid.UUID:
    operator = _operator(access)
    sent = OutreachMail.objects.select_for_update().get(pk=mail_id)
    offer = Offer.objects.select_for_update().select_related("mail").get(mail=sent)
    if offer.reminder is not None:
        return offer.reminder.submission
    now = timezone.now()
    remaining = _reminder_recipients(sent)
    if not _reminder_window_open(offer, now):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("A reminder is written once, seven days after an offer without an answer."),
            status=409,
        )
    if not any(row.role == RecipientRole.TO for row in remaining):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            reminder_blocked_reason(offer, now),
            status=409,
        )
    offer.reminder = OutreachMail.objects.create(
        kind=OutreachKind.REMINDER,
        submission=uuid.uuid4(),
        tenant_id=sent.tenant_id,
        of_workspace=sent.of_workspace,
        firm_name=sent.firm_name,
        subject=f"Re: {sent.subject}"[:120],
        author=operator,
        created_at=now,
    )
    save_recipients(offer.reminder, remaining)
    offer.save(update_fields=["reminder"])
    _log(operator, offer.reminder, ADDITION, f"Wrote a reminder of offer {offer.number}.")
    return offer.reminder.submission
