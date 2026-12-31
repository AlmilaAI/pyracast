import hashlib
import secrets
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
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


def day_and_way(refusal: MailRefusal) -> str:
    """For the console's log."""
    return f"{departure.local(refusal.refused_at):%Y-%m-%d %H:%M} ({refusal.source})"


def _log_earlier(refusal: MailRefusal, recorded_by: int) -> None:
    LogEntry.objects.create(
        user_id=recorded_by,
        content_type=ContentType.objects.get_for_model(MailRefusal),
        object_id=str(refusal.pk),
        object_repr=str(refusal),
        action_flag=CHANGE,
        change_message=f"An earlier no than that of {day_and_way(refusal)} is known.",
    )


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
    """The one row of the address, opened again after a withdrawal. While it waits for İYS an
    earlier no takes its place; None when it stands unchanged."""
    digest = address_digest(address)
    row = MailRefusal.objects.select_for_update().filter(address_digest=digest).first()
    if row is None:
        row = MailRefusal(address_digest=digest)
    elif row.withdrawn_at is not None:
        row.revision += 1
    # A press comes at once: only what the operator was told can be older.
    elif row.to_enter and recorded_by is not None and refused_at < row.refused_at:
        _log_earlier(row, recorded_by)
        row.revision += 1
        recipient = recipient or row.recipient
    else:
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
    """Those that are new or set an earlier day, of refusals that answer no mail we know."""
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
    """Of each recipient that is not ours; how many are new or set an earlier day."""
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


def _offered(mail: OutreachMail) -> dict[int, OutreachRecipient]:
    """The company's recipients by their place in To, then Cc, ours counted: a place means the
    same address when one of them has become ours. Bcc never alters the refusal page's shape."""
    visible = [row for row in mail.recipients.all() if row.role != RecipientRole.BCC]
    visible.sort(key=lambda row: (row.role != RecipientRole.TO, row.pk))
    ours = own_addresses([row.address for row in visible])
    return {place: row for place, row in enumerate(visible) if row.address not in ours}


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


def masked(address: str, *, with_last: bool = False) -> str:
    local, _, domain = address.partition("@")
    # Never the whole name.
    last = local[-1] if with_last and len(local) > 3 else ""
    return f"{local[: max(1, min(2, len(local) - 1))]}…{last}@{domain}"


@dataclass(frozen=True)
class ShownAddress:
    choice: int
    address: str


def _shown(offered: Mapping[int, OutreachRecipient]) -> list[ShownAddress]:
    """Those that look alike get their last letter too, and numbers where that is not enough."""
    addresses = [row.address for row in offered.values()]
    short = [masked(address) for address in addresses]
    masks = [
        masked(address, with_last=short.count(mask) > 1)
        for address, mask in zip(addresses, short, strict=True)
    ]
    return [
        ShownAddress(
            place, f"{mask} ({masks[: at + 1].count(mask)})" if masks.count(mask) > 1 else mask
        )
        for at, (place, mask) in enumerate(zip(offered, masks, strict=True))
    ]


@dataclass(frozen=True)
class RefusalPage:
    """What the holder of a link may see, who need not be a recipient: a forwarded link must not
    tell which of several has refused."""

    addresses: list[ShownAddress]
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
    offered = _offered(_mail_of(token))
    alone = next(iter(offered.values())) if len(offered) == 1 else None
    return RefusalPage(_shown(offered), _refused_on(alone.address) if alone else None)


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
        offered = _offered(mail)
        if choice is None and len(offered) == 1:
            (choice,) = offered
        if choice is None:
            raise DomainError(ErrorCode.INVALID_REQUEST, _("Choose your address."), field="choice")
        if choice not in offered:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("This address can no longer be chosen. Open the link in the email again."),
                field="choice",
            )
        recorded = bool(record_recipient_refusals([offered[choice]], RefusalSource.LINK, now))
        page = RefusalPage(
            [shown for shown in _shown(offered) if shown.choice == choice],
            _refused_on(offered[choice].address)
            if len(offered) == 1
            else departure.local(now).date(),
        )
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
