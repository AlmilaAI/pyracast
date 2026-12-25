"""What the platform operator does with an offer; its mail is planned, stopped and sent as any
other (operations.py, queue.py)."""

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.contrib.admin.models import ADDITION, CHANGE, DELETION
from django.db import models, transaction
from django.utils import formats, timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.outreach.forecast_delivery import turn_on_for_accepted
from pyracast.outreach.models import (
    HOLDING,
    TRANSMITTED,
    Offer,
    OfferState,
    OutreachKind,
    OutreachMail,
    OutreachOutcome,
    OutreachStatus,
    RefusalSource,
)
from pyracast.outreach.offer_document import VAT_RATE, total_with_vat
from pyracast.outreach.offer_mail import document_of
from pyracast.outreach.offer_terms import TERMS_VERSION
from pyracast.outreach.offers import istanbul_day, refuse_second_offer, take_number
from pyracast.outreach.operations import _log, _operator
from pyracast.outreach.people import Person, firm_of
from pyracast.outreach.queue import lock_day
from pyracast.outreach.refusals import record_mail_refusal, refused
from pyracast.outreach.wording import name_key, one_line
from pyracast.plants.models import Plant
from pyracast.regions.models import active_region

REMIND_AFTER = timedelta(days=7)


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
def write_offer(access: Platform, submission: uuid.UUID, person: Person, terms: OfferTerms) -> None:
    """The same form sent again only changes its draft."""
    operator = _operator(access)
    lock_day()
    mail = OutreachMail.objects.select_for_update().filter(submission=submission, copy_of=None)
    if written := mail.first():
        if (firm_of(written), written.address) != (person.firm, person.address):
            raise ConflictError(
                ErrorCode.CONFLICT, _("This page already wrote to other people. Start a new email.")
            )
        _rewrite(written, terms)
        return
    draft = OutreachMail(
        kind=OutreachKind.OFFER,
        submission=submission,
        tenant_id=person.firm.tenant_id,
        of_workspace=person.firm.tenant_id is not None,
        firm_name=person.firm.name,
        contact=person.contact,
        member_id=person.member_id,
        recipient_name=person.name,
        address=person.address,
        author=operator,
        created_at=timezone.now(),
    )
    year, counter = take_number()
    offer = Offer(year=year, counter=counter)
    _fill(offer, draft, terms)
    draft.save()
    offer.mail = draft
    offer.save()
    _log(operator, draft, ADDITION, f"Wrote offer {offer.number}.")


def _rewrite(mail: OutreachMail, terms: OfferTerms) -> None:
    if mail.status != OutreachStatus.DRAFT or mail.kind != OutreachKind.OFFER:
        raise ConflictError(
            ErrorCode.CONFLICT, _("This offer was sent; it can no longer be changed.")
        )
    offer = Offer.objects.select_for_update().get(mail=mail)
    _fill(offer, mail, terms)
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
    DECLINED = "declined"
    NEW_TERMS = "new_terms"
    UNDELIVERED = "undelivered"
    NO_MORE_MAIL = "no_more_mail"


# Whoever wants no more mail may still accept: the offer keeps its state.
_RESULTS: dict[OfferAnswer, tuple[OfferState | None, str]] = {
    OfferAnswer.NONE: (OfferState.OPEN, ""),
    OfferAnswer.TALKING: (OfferState.TALKING, OutreachOutcome.ANSWERED),
    OfferAnswer.ACCEPTED: (OfferState.ACCEPTED, OutreachOutcome.ANSWERED),
    OfferAnswer.DECLINED: (OfferState.DECLINED, OutreachOutcome.ANSWERED),
    OfferAnswer.NEW_TERMS: (OfferState.NEW_TERMS, OutreachOutcome.ANSWERED),
    OfferAnswer.UNDELIVERED: (OfferState.UNDELIVERED, OutreachOutcome.NOT_DELIVERED),
    OfferAnswer.NO_MORE_MAIL: (None, OutreachOutcome.NO_MORE_MAIL),
}


def answer_of(offer: Offer) -> OfferAnswer:
    if offer.state != OfferState.OPEN:
        return OfferAnswer(offer.state)
    refuses = offer.mail.outcome == OutreachOutcome.NO_MORE_MAIL
    return OfferAnswer.NO_MORE_MAIL if refuses else OfferAnswer.NONE


@dataclass(frozen=True)
class Acceptance:
    by: str
    role: str
    on: date
    sentence: str


def _accept(offer: Offer, acceptance: Acceptance, today: date) -> None:
    if acceptance.on > offer.valid_until:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("The offer ended on %(day)s, before this answer. Send a new offer.")
            % {"day": formats.date_format(offer.valid_until, "j F Y")},
            field="accepted_on",
        )
    if offer.issued_on is None or not offer.issued_on <= acceptance.on <= today:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("The answer came between the day of the offer and today."),
            field="accepted_on",
        )
    offer.accepted_by, offer.accepted_role = acceptance.by, acceptance.role
    offer.accepted_on, offer.acceptance = acceptance.on, acceptance.sentence


@transaction.atomic
def record_answer(
    access: Platform,
    mail_id: int,
    revision: int,
    answer: OfferAnswer,
    acceptance: Acceptance | None,
    note: str,
) -> None:
    """Every answer ends a reminder that has not left, and a yes turns the forecasts on again."""
    operator = _operator(access)
    if answer == OfferAnswer.ACCEPTED:
        accepted = Offer.objects.select_related("mail", "plant").get(mail_id=mail_id)
        turn_on_for_accepted(operator, accepted)
    lock_day()
    # Mails before their offer, as the worker locks them.
    mails = OutreachMail.objects.select_for_update(of=("self",)).order_by("pk")
    pair = {
        mail.pk: mail
        for mail in mails.filter(models.Q(pk=mail_id) | models.Q(reminded_offer__mail_id=mail_id))
    }
    mail = pair.pop(mail_id)
    offer = Offer.objects.select_for_update().get(mail_id=mail_id, mail__status__in=TRANSMITTED)
    if mail.revision != revision:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("The answer changed after you opened this page. Open it again."),
        )
    mail.revision += 1
    now = timezone.now()
    state, mail.outcome = _RESULTS[answer]
    if state is not None:
        offer.state = state
        offer.accepted_by = offer.accepted_role = offer.acceptance = ""
        offer.accepted_on = None
    if acceptance is not None and answer == OfferAnswer.ACCEPTED:
        _accept(offer, acceptance, istanbul_day(now))
    if offer.state in HOLDING:
        refuse_second_offer(offer)
    mail.note = note
    mail.save(update_fields=["revision", "outcome", "note"])
    offer.save(update_fields=["state", "accepted_by", "accepted_role", "accepted_on", "acceptance"])
    if answer == OfferAnswer.NO_MORE_MAIL:
        record_mail_refusal(mail, RefusalSource.TOLD, now, recorded_by=operator.pk)
    evidence = (
        f" {offer.accepted_by}, {offer.accepted_role}, {offer.accepted_on}: {offer.acceptance}"
        if answer == OfferAnswer.ACCEPTED
        else ""
    )
    _log(operator, mail, CHANGE, f"Offer {offer.number}: {answer or 'no answer'}.{evidence}")
    for reminder in pair.values():
        if answer != OfferAnswer.NONE and reminder.transmit_started_at is None:
            _log(operator, reminder, DELETION, "Deleted the reminder of an answered offer.")
            reminder.delete()


def reminder_due(offer: Offer, now: datetime) -> bool:
    mail = offer.mail
    return (
        offer.reminder_id is None
        and mail.status == OutreachStatus.SENT
        and offer.state == OfferState.OPEN
        and mail.outcome == ""
        and mail.finished_at is not None
        and mail.finished_at + REMIND_AFTER <= now
        and offer.valid_until >= istanbul_day(now)
    )


@transaction.atomic
def write_reminder(access: Platform, mail_id: int) -> uuid.UUID:
    operator = _operator(access)
    sent = OutreachMail.objects.select_for_update().get(pk=mail_id)
    offer = Offer.objects.select_for_update().select_related("mail").get(mail=sent)
    if offer.reminder is not None:
        return offer.reminder.submission
    now = timezone.now()
    if not reminder_due(offer, now) or refused(sent.address):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("A reminder is written once, seven days after an offer without an answer."),
            status=409,
        )
    offer.reminder = OutreachMail.objects.create(
        kind=OutreachKind.REMINDER,
        submission=uuid.uuid4(),
        tenant_id=sent.tenant_id,
        of_workspace=sent.of_workspace,
        firm_name=sent.firm_name,
        contact_id=sent.contact_id,
        member_id=sent.member_id,
        recipient_name=sent.recipient_name,
        address=sent.address,
        subject=f"Re: {sent.subject}"[:120],
        author=operator,
        created_at=now,
    )
    offer.save(update_fields=["reminder"])
    _log(operator, offer.reminder, ADDITION, f"Wrote a reminder of offer {offer.number}.")
    return offer.reminder.submission
