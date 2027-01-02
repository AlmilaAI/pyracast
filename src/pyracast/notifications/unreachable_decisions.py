"""What a workspace administrator sees of addresses that emails do not reach, and decides."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum

from django.contrib.auth.models import User
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import Tenant, WorkspaceRole
from pyracast.errors import DomainError, ErrorCode
from pyracast.notifications.models import (
    MailReturn,
    NotificationDelivery,
    ReminderRecipient,
    ReminderSchedule,
    ReturnKind,
    UnreachableAddress,
    UnreachableEnding,
    UnreachableState,
)
from pyracast.notifications.operations import record_schedule_update
from pyracast.notifications.recipients import (
    Resolved,
    recipient_key,
    recipient_keys,
    resolve,
    resolve_schedules,
    withdraw_open_candidates,
)
from pyracast.notifications.unreachable import (
    OF_ADMINISTRATOR,
    close_entries,
    close_unlisted,
    open_entries,
    tell_administrator,
)
from pyracast.notifications.unreachable_rule import domain_of
from pyracast.plants.models import Plant
from pyracast.regions.models import Region, active_region


class CardKind(StrEnum):
    MEMBER = "member"
    TYPED = "typed"
    DOMAIN = "domain"


class Decision(StrEnum):
    WORKS = "works"
    UNLIST = "unlist"


@dataclass(frozen=True)
class UnreachableCard:
    """`entries` are all it stands for and `came_back` their addresses. `address` is the domain on
    the card of a whole domain, `changed_to` the address the member uses now, `mailed` whether a
    forecast list still has the person, and `only_reader_of` the plants whose forecast reaches
    nobody."""

    id: int
    entries: tuple[int, ...]
    came_back: tuple[str, ...]
    kind: CardKind
    address: str
    state: UnreachableState
    returned_on: date
    user_id: int | None
    changed_to: str
    mailed: bool
    only_reader_of: list[str]


@dataclass(frozen=True)
class PlantList:
    schedule: ReminderSchedule
    name: str
    resolved: Resolved

    @property
    def keys(self) -> set[str]:
        return recipient_keys(self.resolved.addresses)


def plant_lists(tenant_id: int, *, in_bin: bool = False) -> list[PlantList]:
    """The forecast lists of the workspace's plants, or of those in the bin."""
    active = active_region("region__")
    schedules = list(
        ReminderSchedule.objects.filter(~active if in_bin else active, region__tenant_id=tenant_id)
        .select_related("region")
        .order_by("region_id")
    )
    names = dict(
        Plant.objects.filter(region__in=[schedule.region_id for schedule in schedules])
        .order_by("-pk")
        .values_list("region_id", "name")
    )
    return [
        PlantList(schedule, names.get(schedule.region_id, schedule.region.name), resolved)
        for schedule, resolved in zip(schedules, resolve_schedules(schedules), strict=True)
    ]


def _shown(tenant_id: int) -> Sequence[UnreachableAddress]:
    """Never the administrator's own address: that is ours to solve."""
    return list(
        open_entries(tenant_id).exclude(OF_ADMINISTRATOR).select_related("membership__user")
    )


def _own_keys(entry: UnreachableAddress) -> set[str]:
    """The address that came back and the one its member uses now."""
    now_at = [entry.membership.user.email] if entry.membership else []
    return {entry.key, *recipient_keys(now_at)}


def unreachable_cards(tenant_id: int, only: Collection[int] | None = None) -> list[UnreachableCard]:
    """The latest first, where `only` is given from these entries alone. A typed address on no list
    and a closed account wait for nobody."""
    entries = _shown(tenant_id)
    if not entries:
        return []
    plants = plant_lists(tenant_id)
    gone = {entry.key for entry in entries}
    silent = [plant for plant in plants if plant.schedule.enabled and plant.keys <= gone]
    cards: dict[str, UnreachableCard] = {}
    shown = entries if only is None else [entry for entry in entries if entry.pk in only]
    for entry in sorted(shown, key=lambda entry: (entry.returned_on, entry.pk), reverse=True):
        keys, member = _own_keys(entry), entry.membership
        mailed = any(keys & plant.keys for plant in plants)
        if not (member.user.is_active if member else mailed):
            continue
        domain = domain_of(entry.key) if entry.state == UnreachableState.DOMAIN else ""
        subject = domain or (f"member:{member.pk}" if member else entry.key)
        alone = [plant.name for plant in silent if keys & plant.keys]
        if earlier := cards.get(subject):
            names = dict.fromkeys([*earlier.only_reader_of, *alone])
            cards[subject] = replace(
                earlier,
                entries=(*earlier.entries, entry.pk),
                came_back=(*earlier.came_back, entry.key),
                only_reader_of=list(names),
            )
            continue
        # Where the whole company is out of reach, no removal of a person helps.
        person = None if domain else member
        current = person.user.email if person else entry.address
        cards[subject] = UnreachableCard(
            entry.pk,
            (entry.pk,),
            (entry.key,),
            CardKind.DOMAIN if domain else CardKind.MEMBER if person else CardKind.TYPED,
            domain or entry.address,
            UnreachableState(entry.state),
            entry.returned_on,
            person.user_id if person else None,
            current if recipient_key(current) != entry.key else "",
            mailed,
            alone,
        )
    return list(cards.values())


def _together(entry: UnreachableAddress) -> list[UnreachableAddress]:
    """What one decision ends: every entry of the person or, of a silent domain, all its own."""
    entries = _shown(entry.tenant_id)
    if entry.state == UnreachableState.DOMAIN:
        domain = domain_of(entry.key)
        return [
            other
            for other in entries
            if other.state == UnreachableState.DOMAIN and domain_of(other.key) == domain
        ]
    if entry.membership_id is not None:
        return [other for other in entries if other.membership_id == entry.membership_id]
    return [entry]


@transaction.atomic
def decide(
    access: WorkspaceAccess, tenant_id: int, entry_id: int, decision: Decision, now: datetime
) -> None:
    """A decision on a matter that has ended meanwhile changes nothing."""
    actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
    entry = get_object_or_404(
        UnreachableAddress.objects.exclude(OF_ADMINISTRATOR).select_related("membership__user"),
        tenant_id=tenant_id,
        pk=entry_id,
    )
    if entry.closed_at is not None:
        return
    if decision == Decision.WORKS:
        close_entries(_together(entry), UnreachableEnding.WORKS, now)
        return
    if entry.state == UnreachableState.DOMAIN:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="decision")
    _take_off_lists(actor, entry)
    close_unlisted(tenant_id, now)


def _reads_only(plant: PlantList, keys: set[str]) -> bool:
    """Whether the plant's forecast would reach nobody without these addresses."""
    return plant.schedule.enabled and plant.keys <= keys


def _take_off_lists(actor: User, entry: UnreachableAddress) -> None:
    """A typed address goes. A member is stopped plant by plant and keeps the access, so the
    card stays: only the person's own removal or "still works here" ends it."""
    keys = _own_keys(entry)
    regions = Region.objects.filter(tenant_id=entry.tenant_id).order_by("pk")
    list(regions.select_for_update(no_key=True).values_list("pk", flat=True))
    plants = [plant for plant in plant_lists(entry.tenant_id) if keys & plant.keys]
    if alone := [plant.name for plant in plants if _reads_only(plant, keys)]:
        raise DomainError(
            ErrorCode.RECIPIENT_REQUIRED,
            _("Add another recipient first: nobody else receives the forecast of %(plants)s.")
            % {"plants": ", ".join(alone)},
        )
    # Nobody can add a recipient to a plant in the bin. It keeps its last one, and the card comes
    # back with it; everywhere else the removal still holds after a restore.
    binned = [plant for plant in plant_lists(entry.tenant_id, in_bin=True) if keys & plant.keys]
    kept = [plant.schedule for plant in binned if _reads_only(plant, keys)]
    plants += [plant for plant in binned if plant.schedule not in kept]
    if entry.membership is None:
        ReminderRecipient.objects.filter(
            schedule__region__tenant_id=entry.tenant_id, key=entry.key
        ).exclude(schedule__in=kept).delete()
    for plant in plants:
        schedule = plant.schedule
        if entry.membership is not None:
            schedule.stopped_recipients = [
                *schedule.stopped_recipients,
                *sorted(keys & plant.keys),
            ]
        schedule.revision += 1
        schedule.save(update_fields=["stopped_recipients", "revision"])
        record_schedule_update(actor, schedule, resolve(schedule))
    withdraw_open_candidates({plant.schedule.pk: keys for plant in plants}, mode="revoke")


def code_typed(address: str, now: datetime) -> None:
    """A code read in the mailbox proves that it works, in every workspace that gave it up."""
    key = recipient_key(address)
    gone = UnreachableAddress.objects.filter(key=key, closed_at=None)
    for tenant_id in list(gone.order_by("tenant_id").values_list("tenant_id", flat=True)):
        with transaction.atomic():
            Tenant.objects.select_for_update().get(pk=tenant_id)
            close_entries(open_entries(tenant_id).filter(key=key), UnreachableEnding.CODE, now)
            tell_administrator(tenant_id, now)


@dataclass(frozen=True)
class ReturnedAddress:
    address: str
    kind: ReturnKind


def returned_addresses(
    tenant_id: int, deliveries: Collection[NotificationDelivery]
) -> dict[int, list[ReturnedAddress]]:
    """The addresses each email came back for, without the administrator's own."""
    own = set(open_entries(tenant_id).filter(OF_ADMINISTRATOR).values_list("key", flat=True))
    found: dict[int, list[ReturnedAddress]] = {}
    for delivery_id, key, kind in (
        MailReturn.objects.filter(delivery__in=deliveries)
        .exclude(key__in=own)
        .order_by("pk")
        .values_list("delivery_id", "key", "kind")
    ):
        found.setdefault(delivery_id, []).append(ReturnedAddress(key, ReturnKind(kind)))
    return found
