from collections.abc import Collection
from datetime import date

from pyracast.accounts.addresses import is_public_mailbox
from pyracast.notifications.models import UnreachableState


def address_state(
    gone_on: Collection[date], *, vouched: bool, domain_silent: bool
) -> UnreachableState:
    """`gone_on` are the days of the mails that came back with "no such mailbox". One such day may
    be a fault of the other server; a second one, or the first after somebody vouched for the
    address, pauses it."""
    if not gone_on:
        return UnreachableState.REFUSED
    if domain_silent:
        return UnreachableState.DOMAIN
    if vouched or len(set(gone_on)) > 1:
        return UnreachableState.PAUSED
    return UnreachableState.TOLD


def domain_of(key: str) -> str:
    return key.rpartition("@")[2].lower()


def is_silent(domain: str, mailed: Collection[str], gone: Collection[str]) -> bool:
    """Whether a company's whole domain is out of reach, which no removal of a person solves:
    several of its addresses were mailed and every one came back."""
    return len(set(gone)) > 1 and set(mailed) <= set(gone) and not is_public_mailbox(domain)
