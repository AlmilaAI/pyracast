import re
from collections.abc import Mapping
from dataclasses import dataclass
from email.headerregistry import Address

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import translation

from pyracast.outreach import mailbox
from pyracast.outreach.models import SenderDetails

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


def refusal_address() -> str:
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}{REFUSAL_PATH}"


def compose(
    subject: str,
    message: str,
    sender: SenderDetails | None,
    *,
    template: str = "outreach",
    facts: Mapping[str, object] | None = None,
) -> Composed:
    """The mail as it is read. Its refusal link carries no token yet, so previews, test copies
    and the stored text can refuse nothing."""
    context = {
        "subject": subject,
        "message": message,
        "paragraphs": [part.splitlines() for part in re.split(r"\n\s*\n", message.strip())],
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


def with_refusal_token(content: str, token: str) -> str:
    return content.replace(refusal_address(), f"{refusal_address()}#token={token}")


def from_address(name: str) -> str:
    return str(Address(display_name=name, addr_spec=mailbox.address()))
