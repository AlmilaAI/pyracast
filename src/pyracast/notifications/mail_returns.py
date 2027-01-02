"""Records by hand that a forecast email came back, and takes such a record back."""

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.contrib.admin.models import CHANGE
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform, lock_live_workspace, lock_platform_operator
from pyracast.accounts.models import Membership, OutboundMail, OutboundMailKind
from pyracast.accounts.operations import log_workspace
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.notifications.models import (
    MailReturn,
    NotificationDelivery,
    ReminderRecipientTie,
    ReturnKind,
    UnreachableAddress,
    UnreachableEnding,
    UnreachableState,
)
from pyracast.notifications.recipients import recipient_key, workspace
from pyracast.notifications.unreachable import (
    MAY_HAVE_ARRIVED,
    RETURN_WINDOW,
    close_entries,
    hold_for_administrator,
    open_entries,
    settle_domain,
    tell_administrator,
)
from pyracast.notifications.unreachable_decisions import plant_lists
from pyracast.notifications.unreachable_rule import domain_of
from pyracast.regions.models import Region, active_region

# A later record may only say something more certain of the same mail.
_CERTAINTY = (ReturnKind.FULL, ReturnKind.REFUSED, ReturnKind.GONE)


@dataclass(frozen=True)
class SentTo:
    """A forecast email of the last days that had the address on it."""

    delivery: NotificationDelivery
    sent_at: datetime
    recorded: str

    @property
    def tenant_id(self) -> int:
        return self.delivery.schedule.region.tenant_id

    def day(self, moment: datetime) -> date:
        return moment.astimezone(ZoneInfo(self.delivery.schedule.region.timezone)).date()

    @property
    def sent_on(self) -> date:
        return self.day(self.sent_at)


def sent_to(address: str, now: datetime) -> list[SentTo]:
    """Across all workspaces: a return names only the address."""
    key = recipient_key(address)
    deliveries = (
        NotificationDelivery.objects.filter(
            active_region("schedule__region__"),
            status__in=MAY_HAVE_ARRIVED,
            transmit_started_at__gt=now - RETURN_WINDOW,
            recipient_rows__key=key,
            recipient_rows__paused=False,
        )
        .select_related("schedule__region__tenant")
        .order_by("-transmit_started_at", "-pk")
    )
    found = list(deliveries)
    recorded = dict(
        MailReturn.objects.filter(key=key, delivery__in=found).values_list("delivery_id", "kind")
    )
    return [
        SentTo(row, row.transmit_started_at, recorded.get(row.pk, ""))
        for row in found
        if row.transmit_started_at is not None
    ]


def _lock_operator(access: Platform) -> User:
    operator = lock_platform_operator(access.user.pk)
    if operator is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    if has_live_support_visit(operator.pk):
        raise DomainError(
            ErrorCode.SUPPORT_READ_ONLY,
            _("End the active support visit before recording returned emails."),
        )
    return operator


@transaction.atomic
def record_return(
    access: Platform,
    delivery_id: int,
    address: str,
    *,
    kind: ReturnKind,
    returned_on: date,
    now: datetime,
) -> None:
    operator = _lock_operator(access)
    key = recipient_key(address)
    sent = next((row for row in sent_to(address, now) if row.delivery.pk == delivery_id), None)
    if sent is None:
        raise DomainError(
            ErrorCode.NOT_FOUND, _("This address was not on that email of the last seven days.")
        )
    tenant = lock_live_workspace(sent.tenant_id)
    # Its purge deletes the email.
    get_object_or_404(
        Region.objects.active().select_for_update(no_key=True),
        pk=sent.delivery.schedule.region_id,
    )
    if not sent.sent_on <= returned_on <= sent.day(now):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a day between the email and today."),
            field="returned_on",
        )
    known = MailReturn.objects.filter(delivery=sent.delivery, key=key).first()
    if known is not None and _CERTAINTY.index(ReturnKind(known.kind)) >= _CERTAINTY.index(kind):
        return
    entry = _entry(sent, key, kind, returned_on, now)
    MailReturn.objects.update_or_create(
        delivery=sent.delivery,
        key=key,
        defaults={"kind": kind, "returned_on": returned_on, "recorded_at": now, "entry": entry},
    )
    log_workspace(operator, tenant, CHANGE, f"Recorded a returned forecast email: {kind.value}.")
    if entry is not None:
        hold_for_administrator(tenant.pk)
        settle_domain(tenant.pk, domain_of(key), now)
        tell_administrator(tenant.pk, now)


def _entry(
    sent: SentTo, key: str, kind: ReturnKind, returned_on: date, now: datetime
) -> UnreachableAddress | None:
    """The address's open entry with this return on it; `None` where nothing is to be decided: a
    full mailbox, an address nobody mails any more, or a mail from before the last decision."""
    decided = _last_decision(sent.tenant_id, key)
    if kind == ReturnKind.FULL or (
        decided is not None and decided.closed_at is not None and sent.sent_at <= decided.closed_at
    ):
        return None
    vouched = decided is not None and decided.closed_as == UnreachableEnding.WORKS
    entry = open_entries(sent.tenant_id).filter(key=key).first() or _opened(
        sent, key, returned_on, now, vouched=vouched
    )
    if entry is None:
        return None
    sent_on = sent.sent_on
    if kind == ReturnKind.GONE:
        if entry.last_gone_on is None:
            entry.state, entry.returned_on = UnreachableState.TOLD, returned_on
        entry.first_gone_on = min(entry.first_gone_on or sent_on, sent_on)
        entry.last_gone_on = max(entry.last_gone_on or sent_on, sent_on)
    if kind == ReturnKind.GONE or entry.last_gone_on is None:
        entry.returned_on = max(entry.returned_on, returned_on)
    entry.save()
    return entry


def _last_decision(tenant_id: int, key: str) -> UnreachableAddress | None:
    return (
        UnreachableAddress.objects.filter(tenant_id=tenant_id, key=key, closed_at__isnull=False)
        .exclude(closed_as=UnreachableEnding.MISTAKE)
        .order_by("-closed_at")
        .first()
    )


def _opened(
    sent: SentTo, key: str, returned_on: date, now: datetime, *, vouched: bool
) -> UnreachableAddress | None:
    tenant_id = sent.tenant_id
    membership = _person(tenant_id, key)
    if membership is None and not any(key in plant.keys for plant in plant_lists(tenant_id)):
        return None
    return UnreachableAddress(
        tenant_id=tenant_id,
        membership=membership,
        address=sent.delivery.recipient_rows.get(key=key).address,
        key=key,
        state=UnreachableState.REFUSED,
        returned_on=returned_on,
        vouched=vouched,
        opened_at=now,
    )


def _person(tenant_id: int, key: str) -> Membership | None:
    """The member behind the address: who holds it, whose typed row it is, or who changed it to
    another one after the email left."""
    tied = ReminderRecipientTie.objects.filter(
        recipient__schedule__region__tenant_id=tenant_id, recipient__key=key
    ).values("membership_id")
    changes = OutboundMail.objects.filter(
        kind=OutboundMailKind.EMAIL_CHANGED, context__from_email__iexact=key
    )
    moved_to = changes.order_by("-pk").values_list("context__to_email", flat=True)[:1]
    holders = workspace(tenant_id).holders(key)
    members = Membership.objects.filter(tenant_id=tenant_id).order_by("pk")
    return (
        members.filter(Q(pk__in=holders) | Q(pk__in=tied)).first()
        or members.filter(user__email__in=list(moved_to)).first()
    )


@transaction.atomic
def close_as_mistake(access: Platform, entry_id: int, reason: str, now: datetime) -> None:
    """Takes the record back with its returns: the emails did arrive after all."""
    operator = _lock_operator(access)
    entry = get_object_or_404(UnreachableAddress, pk=entry_id)
    tenant = lock_live_workspace(entry.tenant_id)
    entry.refresh_from_db()
    if entry.closed_at is not None:
        raise ConflictError(
            ErrorCode.CONFLICT, _("This address was decided on meanwhile. Nothing was changed.")
        )
    if not reason.strip():
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Enter a reason."), field="reason")
    MailReturn.objects.filter(entry=entry).delete()
    close_entries([entry], UnreachableEnding.MISTAKE, now, reason=reason.strip())
    tell_administrator(tenant.pk, now)
    log_workspace(
        operator, tenant, CHANGE, "Closed a returned forecast email as recorded by mistake."
    )
