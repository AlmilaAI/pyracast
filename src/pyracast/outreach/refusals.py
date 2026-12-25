import hashlib
import secrets
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime

from django.db import connection, transaction
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.invitations import invitation_digest
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach.mailbox import own_address, own_addresses
from pyracast.outreach.models import (
    MailRefusal,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
    RefusalSource,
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


def refused(address: str) -> bool:
    return MailRefusal.objects.filter(address_digest=address_digest(address)).exists()


def refused_among(addresses: Collection[str]) -> set[str]:
    digests = {address: address_digest(address) for address in addresses}
    refusals = set(
        MailRefusal.objects.filter(address_digest__in=digests.values()).values_list(
            "address_digest", flat=True
        )
    )
    return {address for address, digest in digests.items() if digest in refusals}


def record_recipient_refusals(
    recipients: Sequence[OutreachRecipient],
    source: RefusalSource,
    now: datetime,
    *,
    recorded_by: int | None = None,
) -> int:
    """Record refusal for each non-own recipient, returning how many are new."""
    ours = own_addresses([row.address for row in recipients])
    eligible = [row for row in recipients if row.address not in ours]
    if not eligible:
        return 0
    lock_addresses(row.address for row in eligible)
    created_count = 0
    for row in eligible:
        _, created = MailRefusal.objects.get_or_create(
            address_digest=address_digest(row.address),
            defaults={
                "recipient": row,
                "source": source,
                "recorded_by_id": recorded_by,
                "refused_at": now,
            },
        )
        if created:
            created_count += 1
    return created_count


def company_recipients(mail: OutreachMail) -> list[OutreachRecipient]:
    rows = list(mail.recipients.order_by("pk"))
    ours = own_addresses([row.address for row in rows])
    return [row for row in rows if row.address not in ours]


def all_company_recipients_refused(mail: OutreachMail) -> bool:
    recipients = company_recipients(mail)
    return bool(recipients) and len(refused_among([row.address for row in recipients])) == len(
        recipients
    )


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


@sensitive_variables("token")
def refusal_preview(token: str) -> None:
    """Confirm only that the link belongs to a mail; never reveal any recipient address."""
    _mail_of(token)


@sensitive_variables("token")
@transaction.atomic
def refuse_by_link(token: str, address: str, now: datetime) -> None:
    """Record refusal only if `address` stood among the non-own recipients of this mail, without
    revealing to the caller whether it did."""
    mail = _mail_of(token, locked=True)
    cleaned = plain_address(address.strip().lower())
    recipient = mail.recipients.filter(address__iexact=cleaned).first()
    if recipient is None or own_address(recipient.address):
        return
    record_recipient_refusals([recipient], RefusalSource.LINK, now)
    if not mail.outcome and all_company_recipients_refused(mail):
        mail.outcome = OutreachOutcome.NO_MORE_MAIL
        mail.revision += 1
        mail.save(update_fields=["outcome", "revision"])
