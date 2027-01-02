"""Addresses that forecast emails do not reach. Every writer holds the workspace's lock."""

import logging
from collections.abc import Collection
from datetime import datetime, timedelta

from django.contrib.auth.models import User
from django.db.models import Exists, F, Max, OuterRef, Q, QuerySet

from pyracast.accounts.event_mail import (
    EVENT_MAIL_LIFETIME,
    reachable_administrators,
    recipient_language,
)
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import (
    OPEN_MAIL,
    Membership,
    OutboundMail,
    OutboundMailKind,
    Tenant,
    WorkspaceRole,
)
from pyracast.notifications.models import (
    DeliveryRecipient,
    MailReturn,
    NotificationDeliveryStatus,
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
# The other emails never reached a mailbox, so they say nothing about one.
MAY_HAVE_ARRIVED = (NotificationDeliveryStatus.SENT, NotificationDeliveryStatus.UNCERTAIN)
OF_ADMINISTRATOR = Q(membership__role=WorkspaceRole.ADMIN)
GONE = ~Q(state=UnreachableState.REFUSED)
# Nobody of the workspace can be told. An administrator who changed the address is reached there.
ADMINISTRATOR_GONE = GONE & OF_ADMINISTRATOR & Q(membership__user__email__iexact=F("key"))
FORMER_ADMINISTRATOR = Q(of_administrator=True) & ~OF_ADMINISTRATOR


def open_entries(tenant_id: int) -> QuerySet[UnreachableAddress]:
    return UnreachableAddress.objects.filter(tenant_id=tenant_id, closed_at=None).order_by("pk")


def unreached() -> Exists:
    """Whether the address of a forecast email's row is paused now."""
    return Exists(
        UnreachableAddress.objects.filter(
            tenant_id=OuterRef("delivery__schedule__region__tenant_id"),
            key=OuterRef("key"),
            closed_at=None,
            state=UnreachableState.PAUSED,
        )
    )


def _mailed(tenant_id: int, domain: str, now: datetime) -> set[str]:
    """The domain's addresses the workspace mailed lately, without those taken off since."""
    mailed = {
        key: sent_at
        for key, sent_at in DeliveryRecipient.objects.filter(
            delivery__schedule__region__tenant_id=tenant_id,
            delivery__status__in=MAY_HAVE_ARRIVED,
            delivery__transmit_started_at__gt=now - RETURN_WINDOW,
            key__iendswith=f"@{domain}",
            paused=False,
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


_TYPED = Q(closed_at=None, membership=None)


def _on_no_list() -> QuerySet[UnreachableAddress]:
    """A plant in the bin still counts: it may come back with its list."""
    listed = ReminderRecipient.objects.filter(
        schedule__region__tenant_id=OuterRef("tenant_id"), key=OuterRef("key")
    )
    return UnreachableAddress.objects.filter(~Exists(listed))


def _forgotten() -> Q:
    """No member uses the address, and the emails that came back from it were deleted."""
    holders = Membership.objects.filter(
        Q(user__email__iexact=OuterRef("key"))
        | Q(user__emailaddress__verified=True, user__emailaddress__email__iexact=OuterRef("key")),
        tenant_id=OuterRef("tenant_id"),
    )
    return Q(~Exists(holders), ~Exists(MailReturn.objects.filter(entry_id=OuterRef("pk"))))


def unlisted_workspaces() -> QuerySet[UnreachableAddress, int]:
    entries = _on_no_list().filter(_TYPED | _forgotten())
    return entries.order_by("tenant_id").values_list("tenant_id", flat=True).distinct()


def close_unlisted(tenant_id: int, now: datetime) -> None:
    """Nobody is left to decide on, however the addresses left the lists."""
    entries = _on_no_list().filter(_TYPED, tenant_id=tenant_id).order_by("pk")
    close_entries(entries, UnreachableEnding.REMOVED, now)


def forget_unlisted(tenant_id: int, now: datetime) -> None:
    """An address on no list and of no member leaves with the last of its emails, decided or not.
    Until then a member who only changed the address stays a question."""
    close_unlisted(tenant_id, now)
    forgotten = _on_no_list().filter(_forgotten(), tenant_id=tenant_id).order_by("pk")
    close_entries(forgotten.filter(closed_at=None), UnreachableEnding.REMOVED, now)
    forgotten.delete()


def untold(tenant_id: int) -> QuerySet[UnreachableAddress]:
    return open_entries(tenant_id).filter(GONE, told_at=None).exclude(OF_ADMINISTRATOR)


def record_told(mail: OutboundMail, now: datetime) -> None:
    """Once the email has left or may have left."""
    told = map(int, mail.context["told"].split())
    UnreachableAddress.objects.filter(pk__in=told).update(told_at=now)


def administrator_is_gone(tenant_id: int) -> bool:
    return open_entries(tenant_id).filter(ADMINISTRATOR_GONE).exists()


def hold_for_administrator(tenant_id: int) -> None:
    """Stays ours until somebody decides, whoever becomes the administrator next."""
    open_entries(tenant_id).filter(ADMINISTRATOR_GONE).update(of_administrator=True)


def administrator_moved(user: User, old_key: str, now: datetime) -> None:
    """What was sent to the old address since it came back never arrived, so it is due again."""
    gone = UnreachableAddress.objects.filter(
        GONE, OF_ADMINISTRATOR, membership__user=user, key=old_key, closed_at=None
    ).order_by("tenant_id")
    for tenant_id, since in gone.values_list("tenant_id", "first_gone_on"):
        open_entries(tenant_id).filter(told_at__date__gte=since).update(told_at=None)
        tell_administrator(tenant_id, now)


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
