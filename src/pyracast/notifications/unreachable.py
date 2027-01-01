"""Addresses that forecast emails do not reach. Every writer holds the workspace's lock."""

import logging
from collections import defaultdict
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta

from django.db.models import Exists, Max, OuterRef, Q, QuerySet

from pyracast.accounts.event_mail import (
    EVENT_MAIL_LIFETIME,
    reachable_administrators,
    recipient_language,
)
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import (
    OPEN_MAIL,
    OutboundMail,
    OutboundMailKind,
    OutboundMailStatus,
    Tenant,
    WorkspaceRole,
)
from pyracast.notifications.models import (
    DeliveryRecipient,
    ReminderRecipient,
    UnreachableAddress,
    UnreachableEnding,
    UnreachableState,
)
from pyracast.notifications.unreachable_rule import address_state, domain_of, is_silent
from pyracast.outreach import departure

logger = logging.getLogger(__name__)

# How long after a mail its return still counts.
RETURN_WINDOW = timedelta(days=7)
# The returns of one morning are recorded one after another and told in one mail.
TOLD_TOGETHER = timedelta(minutes=10)
OF_ADMINISTRATOR = Q(membership__role=WorkspaceRole.ADMIN)
GONE = ~Q(state=UnreachableState.REFUSED)


def open_entries(tenant_id: int) -> QuerySet[UnreachableAddress]:
    return UnreachableAddress.objects.filter(tenant_id=tenant_id, closed_at=None).order_by("pk")


def paused_keys(tenant_ids: Iterable[int]) -> dict[int, frozenset[str]]:
    found: dict[int, set[str]] = defaultdict(set)
    for tenant_id, key in UnreachableAddress.objects.filter(
        tenant_id__in=set(tenant_ids), closed_at=None, state=UnreachableState.PAUSED
    ).values_list("tenant_id", "key"):
        found[tenant_id].add(key)
    return {tenant_id: frozenset(keys) for tenant_id, keys in found.items()}


def _mailed(tenant_id: int, domain: str, now: datetime) -> set[str]:
    """The domain's addresses the workspace mailed lately, without those taken off since."""
    mailed = {
        key: sent_at
        for key, sent_at in DeliveryRecipient.objects.filter(
            delivery__schedule__region__tenant_id=tenant_id,
            delivery__transmit_started_at__gt=now - RETURN_WINDOW,
            key__iendswith=f"@{domain}",
        )
        .values("key")
        .annotate(sent_at=Max("delivery__transmit_started_at"))
        .values_list("key", "sent_at")
    }
    removed = UnreachableAddress.objects.filter(
        tenant_id=tenant_id, key__in=mailed, closed_as=UnreachableEnding.REMOVED
    ).values_list("key", "closed_at")
    return mailed.keys() - {key for key, closed_at in removed if mailed[key] <= closed_at}


def settle_domain(tenant_id: int, domain: str, now: datetime) -> None:
    """Writes what the recorded returns say now of every open entry of the domain."""
    entries = [entry for entry in open_entries(tenant_id) if domain_of(entry.key) == domain]
    gone = {entry.key for entry in entries if entry.last_gone_on}
    silent = bool(gone) and is_silent(domain, _mailed(tenant_id, domain, now), gone)
    for entry in entries:
        days = [day for day in (entry.first_gone_on, entry.last_gone_on) if day]
        state = address_state(days, vouched=entry.vouched, domain_silent=silent)
        if state != entry.state:
            entry.state = state
            entry.save(update_fields=["state"])


def close_entries(
    entries: Collection[UnreachableAddress],
    ending: UnreachableEnding,
    now: datetime,
    *,
    reason: str = "",
) -> None:
    for entry in entries:
        entry.closed_at, entry.closed_as, entry.reason = now, ending, reason
        entry.save(update_fields=["closed_at", "closed_as", "reason"])
        logger.info("unreachable_address_closed entry_id=%s ending=%s", entry.pk, ending)
    for tenant_id, domain in {(entry.tenant_id, domain_of(entry.key)) for entry in entries}:
        settle_domain(tenant_id, domain, now)


def close_departed(tenant_id: int, membership_id: int, now: datetime) -> None:
    close_entries(
        open_entries(tenant_id).filter(membership_id=membership_id), UnreachableEnding.REMOVED, now
    )


def unlisted() -> QuerySet[UnreachableAddress]:
    """Open entries of typed addresses that stand on no plant's list any more. A plant in the bin
    still counts: it may come back with its list."""
    listed = ReminderRecipient.objects.filter(
        schedule__region__tenant_id=OuterRef("tenant_id"), key=OuterRef("key")
    )
    return UnreachableAddress.objects.filter(~Exists(listed), closed_at=None, membership=None)


def close_unlisted(tenant_id: int, now: datetime) -> None:
    """Nobody is left to decide on, however the addresses left the lists."""
    close_entries(
        unlisted().filter(tenant_id=tenant_id).order_by("pk"), UnreachableEnding.REMOVED, now
    )


def untold(tenant_id: int) -> QuerySet[UnreachableAddress]:
    return open_entries(tenant_id).filter(GONE, told_at=None).exclude(OF_ADMINISTRATOR)


def record_told(mail: OutboundMail, now: datetime) -> None:
    if mail.status in (OutboundMailStatus.SENT, OutboundMailStatus.UNCERTAIN):
        told = map(int, mail.context["told"].split())
        UnreachableAddress.objects.filter(pk__in=told).update(told_at=now)


def administrator_is_gone(tenant_id: int) -> bool:
    return open_entries(tenant_id).filter(OF_ADMINISTRATOR).exists()


def tell_administrator(tenant_id: int, now: datetime) -> None:
    """One mail a day at most, which names every address not told of when it leaves. Where the
    administrator's own address is gone we are told instead, and nobody of the workspace."""
    if not untold(tenant_id).exists() or administrator_is_gone(tenant_id):
        return
    if Tenant.objects.filter(pk=tenant_id, is_internal=True).exists():
        return
    administrator = reachable_administrators(tenant_id).first()
    mails = OutboundMail.objects.filter(
        kind=OutboundMailKind.ADDRESS_UNREACHABLE, context__subject_id=str(tenant_id)
    )
    waiting = mails.filter(status__in=OPEN_MAIL, transmit_started_at=None)
    if administrator is None or waiting.exists():
        return
    leaves_at = now + TOLD_TOGETHER
    if mails.filter(transmit_started_at__gte=departure.day_start(now)).exists():
        leaves_at = departure.day_start(now) + timedelta(days=1, hours=departure.WORKDAY_TIME.hour)
    enqueue_mail(
        OutboundMailKind.ADDRESS_UNREACHABLE,
        "",
        language=recipient_language(administrator.user),
        now=now,
        available_at=leaves_at,
        expires_at=leaves_at + EVENT_MAIL_LIFETIME,
        context={"subject_id": str(tenant_id), "told": ""},
    )
