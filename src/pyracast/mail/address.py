import re
from email.headerregistry import Address
from email.utils import parseaddr

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

BRAND_NAME = "Pyracast"
_BRAND_WORD = re.compile(r"\bpyracast\b", re.IGNORECASE)


def operational_from_email(raw: str) -> str:
    """Attach the Pyracast display name while preserving the exact validated mailbox."""
    if "\r" in raw or "\n" in raw:
        return raw
    _, mailbox = parseaddr(raw)
    try:
        validate_email(mailbox)
    except ValidationError:
        return raw
    return f"{BRAND_NAME} <{mailbox}>"


def outreach_from_email(name: str, mailbox: str) -> str:
    """Keep personal attribution while ensuring Pyracast appears once in the From display name."""
    cleaned = " ".join(name.split())
    if not cleaned or cleaned.casefold() == BRAND_NAME.casefold():
        display = BRAND_NAME
    elif _BRAND_WORD.search(cleaned):
        display = cleaned
    else:
        display = f"{cleaned} - {BRAND_NAME}"
    return str(Address(display_name=display, addr_spec=mailbox))
