from email.utils import parseaddr

from django.conf import settings

MAILER = "outreach"


def address() -> str:
    return parseaddr(settings.PYRACAST_OUTREACH_FROM_EMAIL)[1].lower()


def connected() -> bool:
    """The operational mailbox never stands in for the separate one."""
    operational = parseaddr(settings.DEFAULT_FROM_EMAIL)[1].lower()
    return MAILER in settings.MAILERS and address() not in ("", operational)
