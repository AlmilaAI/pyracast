import re
from email.headerregistry import Address, AddressHeader
from typing import Any

BRAND_NAME = "Pyracast"
_BRAND_WORD = re.compile(r"\bpyracast\b", re.IGNORECASE)


def operational_from_email(raw: str) -> str:
    """Attach the Pyracast display name to a valid single operational mailbox."""
    parsed: dict[str, Any] = {}
    AddressHeader.parse(raw, parsed)
    groups = parsed["groups"]
    if (
        "\r" in raw
        or "\n" in raw
        or parsed["defects"]
        or len(groups) != 1
        or groups[0].display_name is not None
        or len(groups[0].addresses) != 1
    ):
        return raw
    address = groups[0].addresses[0]
    if not address.username or not address.domain:
        return raw
    return str(Address(display_name=BRAND_NAME, username=address.username, domain=address.domain))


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
