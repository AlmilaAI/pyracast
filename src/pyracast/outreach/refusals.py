import hashlib
import secrets
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime

from django.db import connection, transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.invitations import invitation_digest
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach.mailbox import own_addresses
from pyracast.outreach.models import (
    REFUSED_IN_REGISTER,
    TRANSMITTED,
    MailRefusal,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
    RefusalSource,
    RegisterEvent,
)

# Two-key advisory lock ("PYOR", address): a refusal and a transmission to one address take turns.
_REFUSAL_LOCK = 0x50594F52


def address_digest(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode()).hexdigest()


def lock_addresses(addresses: Iterable[str]) -> None:
    """Lock digests in sorted order so concurrent mails sharing two addresses cannot deadlock."""
    digests = sorted({address_digest(address) for address in addresses})
    with connection.cursor() as cursor:
        for digest in digests:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s, hashtext(%s))", [_REFUSAL_LOCK, digest]
            )


def told_to_us() -> QuerySet[MailRefusal]:
    return MailRefusal.objects.filter(withdrawn_at__isnull=True)


def newest_in_register() -> QuerySet[RegisterEvent]:
    """How each address stands in İYS."""
    later = RegisterEvent.objects.filter(address=OuterRef("address"), pk__gt=OuterRef("pk"))
    return RegisterEvent.objects.filter(~Exists(later))


def refused_in_register() -> QuerySet[RegisterEvent]:
    return newest_in_register().filter(event__in=REFUSED_IN_REGISTER)


def refused(address: str) -> bool:
    return bool(refused_among([address]))


def refused_among(addresses: Collection[str]) -> set[str]:
    """Those that refused our mails, here or in İYS."""
    digests = {address: address_digest(address) for address in addresses}
    refusals = set(
        told_to_us()
        .filter(address_digest__in=digests.values())
        .values_list("address_digest", flat=True)
    )
    there = refused_in_register().filter(
        address__in={address.strip().lower() for address in addresses}
    )
    refusals |= {address_digest(address) for address in there.values_list("address", flat=True)}
    return {address for address, digest in digests.items() if digest in refusals}


def refused_count() -> int:
    there = refused_in_register().values_list("address", flat=True)
    here = told_to_us().values_list("address_digest", flat=True)
    return len({*here, *map(address_digest, there)})


@transaction.atomic
def record_recipient_refusals(
    recipients: Sequence[OutreachRecipient],
    source: RefusalSource,
    now: datetime,
    *,
    recorded_by: int | None = None,
) -> int:
    """Record refusal for each non-own recipient (reopening withdrawn rows), returning new count."""
    ours = own_addresses([row.address for row in recipients])
    eligible = [row for row in recipients if row.address not in ours]
    if not eligible:
        return 0
    lock_addresses(row.address for row in eligible)
    recorded_count = 0
    for row in eligible:
        digest = address_digest(row.address)
        existing = MailRefusal.objects.select_for_update().filter(address_digest=digest).first()
        if existing is None:
            MailRefusal.objects.create(
                address_digest=digest,
                recipient=row,
                source=source,
                recorded_by_id=recorded_by,
                refused_at=now,
            )
            recorded_count += 1
        elif existing.withdrawn_at is not None:
            existing.recipient = row
            existing.source = source
            existing.recorded_by_id = recorded_by
            existing.refused_at = now
            existing.withdrawn_at = None
            existing.withdrawn_by = None
            existing.withdrawal_note = ""
            existing.save(
                update_fields=[
                    "recipient",
                    "source",
                    "recorded_by",
                    "refused_at",
                    "withdrawn_at",
                    "withdrawn_by",
                    "withdrawal_note",
                ]
            )
            recorded_count += 1
    return recorded_count


def company_recipients(
    mail: OutreachMail, *, ours: Collection[str] | None = None
) -> list[OutreachRecipient]:
    rows = list(mail.recipients.all())
    if ours is None:
        ours = own_addresses([row.address for row in rows])
    return [row for row in rows if row.address not in ours]


def visible_company_recipients(mail: OutreachMail) -> list[OutreachRecipient]:
    """Non-own To and Cc recipients only; Bcc never alters the refusal page's shape."""
    return [row for row in company_recipients(mail) if row.role != RecipientRole.BCC]


def record_told_refusals(
    mail: OutreachMail, refused_ids: Collection[int], now: datetime, recorded_by: int
) -> None:
    candidates = company_recipients(mail)
    targets = [row for row in candidates if row.pk in refused_ids] if refused_ids else candidates
    if refused_ids and not targets:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Choose who does not want our emails."),
            field="refused_recipients",
        )
    record_recipient_refusals(targets, RefusalSource.TOLD, now, recorded_by=recorded_by)
    if all_company_recipients_refused(mail):
        mail.outcome = OutreachOutcome.NO_MORE_MAIL


def all_company_recipients_refused(
    mail: OutreachMail,
    *,
    ours: Collection[str] | None = None,
    refusing: Collection[str] | None = None,
) -> bool:
    addresses = {row.address for row in company_recipients(mail, ours=ours)}
    if refusing is None:
        refusing = refused_among(addresses)
    return bool(addresses) and addresses.issubset(refusing)


def mail_outcome(
    mail: OutreachMail,
    *,
    ours: Collection[str] | None = None,
    refusing: Collection[str] | None = None,
) -> str:
    if (
        mail.outcome
        or mail.copy_of_id is not None
        or mail.status
        not in (
            OutreachStatus.SENDING,
            *TRANSMITTED,
        )
    ):
        return mail.outcome
    if all_company_recipients_refused(mail, ours=ours, refusing=refusing):
        return OutreachOutcome.NO_MORE_MAIL
    return ""


@sensitive_variables("token")
def issue_token(mail: OutreachMail) -> str:
    token = secrets.token_urlsafe(32)
    mail.refusal_token_hash = invitation_digest(token)
    return token


@sensitive_variables("token")
def _mail_of(token: str, *, locked: bool = False) -> OutreachMail:
    mails = OutreachMail.objects.select_for_update() if locked else OutreachMail.objects
    mail = mails.filter(refusal_token_hash=invitation_digest(token)).first()
    if mail is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    return mail


def masked(address: str) -> str:
    local, _, domain = address.partition("@")
    return f"{local[:1]}•••••@{domain}"


@sensitive_variables("token")
def refusal_preview(token: str) -> tuple[str | None, bool]:
    """Decide solely by visible company recipients (To, Cc) so Bcc stays hidden; mask any
    returned address because a link may be opened by someone the email was forwarded to."""
    visible = visible_company_recipients(_mail_of(token))
    if len(visible) == 1:
        address = visible[0].address
        return masked(address), refused(address)
    return None, False


@sensitive_variables("token")
@transaction.atomic
def refuse_by_link(token: str, address: str, now: datetime) -> tuple[str | None, bool]:
    """One press refuses the sole visible company recipient; a typed address works on any mail
    (including for Bcc recipients), returning the same neutral answer for a hit and a miss."""
    mail = _mail_of(token, locked=True)
    company = company_recipients(mail)
    visible = [row for row in company if row.role != RecipientRole.BCC]
    cleaned = plain_address(address.strip().lower()) if address.strip() else ""
    recipient: OutreachRecipient | None
    if not cleaned:
        if len(visible) != 1:
            raise DomainError(ErrorCode.INVALID_REQUEST, field="address")
        recipient = visible[0]
    else:
        recipient = next((row for row in company if row.address.lower() == cleaned), None)
    if recipient is not None:
        recorded = record_recipient_refusals([recipient], RefusalSource.LINK, now)
        if recorded and not mail.outcome and all_company_recipients_refused(mail):
            mail.revision += 1
            mail.save(update_fields=["revision"])
        if not cleaned:
            return masked(recipient.address), True
    return None, False
