import re
from functools import cache

from django.core.exceptions import ValidationError
from django.core.mail.backends.smtp import EmailBackend
from django.core.validators import validate_email

ADDRESS_MAX_OCTETS = 254
LOCAL_MAX_OCTETS = 64
PUBLIC_MAILBOX_FAMILIES = frozenset(
    {"hotmail", "live", "outlook", "yahoo", "ymail", "yandex", "gmx", "windowslive", "mynet"}
)
PUBLIC_MAILBOXES = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "protonmail.com",
        "proton.me",
        "mail.com",
        "aol.com",
    }
)
_LOCAL = re.compile(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


@cache
def _smtp() -> EmailBackend:
    return EmailBackend(alias="addresses", host="localhost")


def is_plain(text: str) -> bool:
    if not text.isascii() or len(text) > ADDRESS_MAX_OCTETS or text.count("@") != 1:
        return False
    local, domain = text.split("@")
    labels = domain.split(".")
    if not (
        len(local) <= LOCAL_MAX_OCTETS
        and _LOCAL.fullmatch(local)
        and len(labels) >= 2
        and all(_LABEL.fullmatch(label) for label in labels)
        and not labels[-1].isdigit()
    ):
        return False
    try:
        validate_email(text)
        return bool(_smtp().prep_address(text) == text)
    except ValidationError, ValueError:
        return False


def plain_address(text: str) -> str:
    if not is_plain(text):
        raise ValidationError(validate_email.message, code=validate_email.code)
    return text


def is_public_mailbox(domain: str) -> bool:
    """A provider where anybody holds a mailbox, so its addresses say nothing about a company."""
    return domain in PUBLIC_MAILBOXES or domain.partition(".")[0] in PUBLIC_MAILBOX_FAMILIES
