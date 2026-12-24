import re
from dataclasses import dataclass
from email.headerregistry import Address

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import translation

from pyracast.outreach import mailbox
from pyracast.outreach.models import OutreachKind, OutreachMail, SenderDetails

REFUSAL_PATH = "/app/stop-emails/"


@dataclass(frozen=True)
class Composed:
    text: str
    html: str


def refusal_address() -> str:
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}{REFUSAL_PATH}"


def _paragraphs(text: str) -> list[list[str]]:
    return [part.splitlines() for part in re.split(r"\n\s*\n", text.strip())]


def compose(mail: OutreachMail, sender: SenderDetails | None) -> Composed:
    """The mail as it is read. Its refusal link carries no token yet, so previews, test copies
    and the stored text can refuse nothing."""
    context = {
        "subject": mail.subject,
        "message": mail.message,
        "paragraphs": _paragraphs(mail.message),
        "comparison": mail.comparison.statement
        if mail.comparison is not None and mail.kind != OutreachKind.TABLE
        else None,
        "closing": mail.closing,
        "sender": sender,
        "sender_mailbox": mailbox.address(),
        "refusal_url": refusal_address(),
        "privacy_url": f"{settings.PYRACAST_PUBLIC_ORIGIN}/tr/privacy/",
    }
    with translation.override("tr"):
        return Composed(
            render_to_string("mail/outreach.txt", context).strip(),
            render_to_string("mail/outreach.html", context),
        )


def with_refusal_token(content: str, token: str) -> str:
    return content.replace(refusal_address(), f"{refusal_address()}#token={token}")


def from_address(name: str) -> str:
    return str(Address(display_name=name, addr_spec=mailbox.address()))
