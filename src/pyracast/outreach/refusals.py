import hashlib
import secrets
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time

from django.db import connection, transaction
from django.db.models import Q
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.invitations import invitation_digest
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach import departure
from pyracast.outreach.mailbox import own_addresses
from pyracast.outreach.models import (
    TRANSMITTED,
    MailRefusal,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
    RefusalSource,
)

# Two-key advisory lock ("PYOR", address): a refusal and a transmission to one address take turns.
_REFUSAL_LOCK = 0x50594F52
# İYS hears of a refusal within three working days (docs/flows/commercial-message-register.md).
ENTER_WITHIN_WORKDAYS = 3
TO_ENTER = Q(withdrawn_at__isnull=True, entered_at__isnull=True) & ~Q(source=RefusalSource.REGISTER)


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


def refused(address: str) -> bool:
    return MailRefusal.objects.filter(
        address_digest=address_digest(address), withdrawn_at__isnull=True
    ).exists()


def refused_among(addresses: Collection[str]) -> set[str]:
    digests = {address: address_digest(address) for address in addresses}
    refusals = set(
        MailRefusal.objects.filter(
            address_digest__in=digests.values(), withdrawn_at__isnull=True
        ).values_list("address_digest", flat=True)
    )
    return {address for address, digest in digests.items() if digest in refusals}


def last_day_to_enter(refused_at: datetime) -> date:
    return departure.workday_after(departure.local(refused_at).date(), ENTER_WITHIN_WORKDAYS)


def entered_too_late(now: datetime) -> Q:
    """Those whose last day is over."""
    in_time = departure.workday_before(departure.local(now).date(), ENTER_WITHIN_WORKDAYS)
    return TO_ENTER & Q(refused_at__lt=datetime.combine(in_time, time(), departure.ZONE))


def _refuse(
    address: str,
    source: RefusalSource,
    refused_at: datetime,
    *,
    firm_name: str,
    recipient: OutreachRecipient | None = None,
    recorded_by: int | None = None,
    note: str = "",
) -> MailRefusal | None:
    """The one row of the address, opened again after a withdrawal; None when it stands already."""
    digest = address_digest(address)
    row = MailRefusal.objects.select_for_update().filter(address_digest=digest).first()
    if row is None:
        row = MailRefusal(address_digest=digest)
    elif row.withdrawn_at is None:
        return None
    row.address, row.firm_name, row.recipient = address.strip().lower(), firm_name, recipient
    row.source, row.refused_at = source, refused_at
    row.recorded_by_id, row.note = recorded_by, note
    row.entered_at = row.entered_by = None
    row.withdrawn_at = row.withdrawn_by = None
    row.withdrawal_note = ""
    row.save()
    return row


@transaction.atomic
def record_refusals(
    addresses: Collection[str],
    source: RefusalSource,
    refused_at: datetime,
    *,
    firm_name: str,
    recorded_by: int,
    note: str,
) -> list[MailRefusal]:
    """Those that did not stand yet, of refusals that answer no mail we know."""
    lock_addresses(addresses)
    recorded = [
        _refuse(
            address, source, refused_at, firm_name=firm_name, recorded_by=recorded_by, note=note
        )
        for address in addresses
    ]
    return [refusal for refusal in recorded if refusal is not None]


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
    recorded = [
        _refuse(
            row.address,
            source,
            now,
            firm_name=row.mail.firm_name,
            recipient=row,
            recorded_by=recorded_by,
        )
        for row in eligible
    ]
    return sum(refusal is not None for refusal in recorded)


def company_recipients(
    mail: OutreachMail, *, ours: Collection[str] | None = None
) -> list[OutreachRecipient]:
    rows = list(mail.recipients.all())
    if ours is None:
        ours = own_addresses([row.address for row in rows])
    return [row for row in rows if row.address not in ours]


def visible_company_recipients(mail: OutreachMail) -> list[OutreachRecipient]:
    """Non-own recipients in To, then Cc; Bcc never alters the refusal page's shape."""
    rows = [row for row in company_recipients(mail) if row.role != RecipientRole.BCC]
    return sorted(rows, key=lambda row: (row.role != RecipientRole.TO, row.pk))


def record_told_refusals(
    mail: OutreachMail,
    refused_ids: Collection[int],
    now: datetime,
    recorded_by: int,
    source: RefusalSource = RefusalSource.TOLD,
) -> None:
    candidates = company_recipients(mail)
    targets = [row for row in candidates if row.pk in refused_ids] if refused_ids else candidates
    if refused_ids and not targets:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Choose who does not want our emails."),
            field="refused_recipients",
        )
    record_recipient_refusals(targets, source, now, recorded_by=recorded_by)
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


def masked(address: str, shown: int = 2) -> str:
    local, _, domain = address.partition("@")
    return f"{local[: max(1, min(shown, len(local) - 1))]}…@{domain}"


def _masked_apart(addresses: Sequence[str]) -> list[str]:
    """With as many letters as tell them apart; whole when only the last letter does."""
    for shown in range(2, max(map(len, addresses), default=0)):
        masks = [masked(address, shown) for address in addresses]
        if len(set(masks)) == len(masks):
            return masks
    return list(addresses)


@dataclass(frozen=True)
class RefusalPage:
    """What the holder of a link may see, who need not be a recipient: a forwarded link must not
    tell which of several has refused."""

    addresses: list[str]
    refused_on: date | None = None


def _refused_on(address: str) -> date | None:
    standing = MailRefusal.objects.filter(
        address_digest=address_digest(address), withdrawn_at__isnull=True
    )
    refused_at = standing.values_list("refused_at", flat=True).first()
    return departure.local(refused_at).date() if refused_at else None


@sensitive_variables("token")
def refusal_page(token: str) -> RefusalPage:
    """Changes nothing: mail scanners open links too."""
    addresses = [row.address for row in visible_company_recipients(_mail_of(token))]
    return RefusalPage(
        _masked_apart(addresses), _refused_on(addresses[0]) if len(addresses) == 1 else None
    )


@sensitive_variables("token")
@transaction.atomic
def refuse_by_link(
    token: str, address: str, now: datetime, *, choice: int | None = None
) -> RefusalPage:
    """The chosen recipient, or an address typed by its owner, which is refused as typed. The
    answer never says whether a typed address stood on the mail or was refused before."""
    mail = _mail_of(token, locked=True)
    if typed := address.strip().lower():
        recorded = _refuse_typed(mail, plain_address(typed), now)
        page = RefusalPage([])
    else:
        visible = visible_company_recipients(mail)
        if choice is None and len(visible) == 1:
            choice = 0
        if choice is None or choice >= len(visible):
            raise DomainError(ErrorCode.INVALID_REQUEST, _("Choose your address."), field="choice")
        recorded = bool(record_recipient_refusals([visible[choice]], RefusalSource.LINK, now))
        masks = _masked_apart([row.address for row in visible])
        page = RefusalPage([masks[choice]], _refused_on(visible[choice].address))
    if recorded and not mail.outcome and all_company_recipients_refused(mail):
        mail.revision += 1
        mail.save(update_fields=["revision"])
    return page


def _refuse_typed(mail: OutreachMail, address: str, now: datetime) -> bool:
    if own_addresses([address]):
        return False
    lock_addresses([address])
    stood = (row for row in company_recipients(mail) if row.address.lower() == address)
    refusal = _refuse(
        address, RefusalSource.TYPED, now, firm_name=mail.firm_name, recipient=next(stood, None)
    )
    return refusal is not None
