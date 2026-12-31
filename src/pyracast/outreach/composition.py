import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import translation

from pyracast.mail.address import outreach_from_email
from pyracast.outreach import mailbox
from pyracast.outreach.models import (
    TRANSMITTED,
    OutreachKind,
    OutreachMail,
    OutreachRecipient,
    RecipientRole,
    SenderDetails,
)
from pyracast.outreach.people import greeting_of_mail, own_addresses, recipients_of

REFUSAL_PATH = "/app/stop-emails/"


@dataclass(frozen=True)
class AttachedFile:
    name: str
    content: bytes


@dataclass(frozen=True)
class Composed:
    text: str
    html: str
    files: tuple[AttachedFile, ...] = ()

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.html.encode()).hexdigest()


def refusal_address() -> str:
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}{REFUSAL_PATH}"


def _paragraphs(text: str) -> list[list[str]]:
    return [part.splitlines() for part in re.split(r"\n\s*\n", text.strip())]


def address_source(mail: OutreachMail) -> str:
    """Told once, in the first mail to an address. Never reads Bcc contacts, and renders only
    when every visible (To/Cc) non-own recipient shares that same first-time source."""
    rows = recipients_of(mail)
    ours = own_addresses([row.address for row in rows])
    visible = [row for row in rows if row.role != RecipientRole.BCC and row.address not in ours]
    sources = {row.contact.source if row.contact is not None else "" for row in visible}
    if len(sources) != 1:
        return ""
    (source,) = sources
    if not source:
        return ""
    addresses = [row.address for row in visible]
    before = OutreachRecipient.objects.filter(
        address__in=addresses,
        mail__copy_of=None,
        mail__status__in=TRANSMITTED,
    ).exclude(mail_id=mail.pk)
    return "" if before.exists() else source


def compose(
    mail: OutreachMail,
    sender: SenderDetails | None,
    *,
    template: str = "outreach",
    facts: Mapping[str, object] | None = None,
) -> Composed:
    """The mail as it is read. Its refusal link carries no token yet, so previews, test copies
    and the stored text can refuse nothing."""
    context = {
        "greeting": greeting_of_mail(mail),
        "subject": mail.subject,
        "message": mail.message,
        "paragraphs": _paragraphs(mail.message),
        "comparison": mail.comparison.statement
        if mail.comparison is not None and mail.kind != OutreachKind.TABLE
        else None,
        "closing": mail.closing,
        "address_source": address_source(mail),
        "sender": sender,
        "sender_mailbox": mailbox.address(),
        "refusal_url": refusal_address(),
        "privacy_url": f"{settings.PYRACAST_PUBLIC_ORIGIN}/tr/privacy/",
        **(facts or {}),
    }
    with translation.override("tr"):
        return Composed(
            render_to_string(f"mail/{template}.txt", context).strip(),
            render_to_string(f"mail/{template}.html", context),
        )


def can_be_refused(mail: OutreachMail) -> bool:
    """Whether both forms of the stored mail hold the address that gets the token: the site may
    have moved since it was planned."""
    return all(refusal_address() in form for form in (mail.text, mail.html))


def with_refusal_token(content: str, token: str) -> str:
    return content.replace(refusal_address(), f"{refusal_address()}#token={token}")


def from_address(name: str) -> str:
    return outreach_from_email(name, mailbox.address())
