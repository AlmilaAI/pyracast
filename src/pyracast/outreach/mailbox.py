from collections.abc import Collection
from email.utils import parseaddr

from django.conf import settings

from pyracast.accounts.authorization import platform_accounts

MAILER = "outreach"


def address() -> str:
    return parseaddr(settings.PYRACAST_OUTREACH_FROM_EMAIL)[1].lower()


def connected() -> bool:
    """The operational mailbox never stands in for the separate one."""
    operational = parseaddr(settings.DEFAULT_FROM_EMAIL)[1].lower()
    return MAILER in settings.MAILERS and address() not in ("", operational)


def _domain(email: str) -> str:
    return email.rpartition("@")[2].lower()


def own_addresses(addresses: Collection[str]) -> set[str]:
    """Ours: the sending domains and every platform account, also in a firm's workspace."""
    domains = {_domain(parseaddr(settings.DEFAULT_FROM_EMAIL)[1]), _domain(address())}
    accounts = {email.lower() for email in platform_accounts().values_list("email", flat=True)}
    return {email for email in addresses if _domain(email) in domains or email.lower() in accounts}


def own_address(email: str) -> bool:
    return bool(own_addresses([email]))
