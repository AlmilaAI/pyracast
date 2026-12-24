import hashlib
import secrets
from collections.abc import Collection
from datetime import datetime

from django.db import connection, transaction
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.invitations import invitation_digest
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach.models import MailRefusal, OutreachMail, OutreachOutcome, RefusalSource

# Two-key advisory lock ("PYOR", address): a refusal and a transmission to one address take turns.
_REFUSAL_LOCK = 0x50594F52


def address_digest(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode()).hexdigest()


def lock_address(address: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            [_REFUSAL_LOCK, address_digest(address)],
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


def record_mail_refusal(
    mail: OutreachMail, source: RefusalSource, now: datetime, *, recorded_by: int | None = None
) -> bool:
    """False when the address had refused before."""
    lock_address(mail.address)
    _, created = MailRefusal.objects.get_or_create(
        address_digest=address_digest(mail.address),
        defaults={
            "mail": mail,
            "source": source,
            "recorded_by_id": recorded_by,
            "refused_at": now,
        },
    )
    return created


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
def refusal_preview(token: str) -> tuple[str, bool]:
    """The masked address, and whether it has refused already."""
    mail = _mail_of(token)
    return masked(mail.address), refused(mail.address)


@sensitive_variables("token")
@transaction.atomic
def refuse_by_link(token: str, now: datetime) -> str:
    # The mail before its address, as the worker and the operator lock them.
    mail = _mail_of(token, locked=True)
    record_mail_refusal(mail, RefusalSource.LINK, now)
    if not mail.outcome:
        mail.outcome = OutreachOutcome.NO_MORE_MAIL
        mail.revision += 1
        mail.save(update_fields=["outcome", "revision"])
    return masked(mail.address)
