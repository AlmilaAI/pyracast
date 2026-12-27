from collections import defaultdict
from collections.abc import Sequence

from django.contrib.auth.models import User

from pyracast.accounts.models import Membership, Tenant
from pyracast.notifications.models import (
    RecipientRole,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.notifications.operations import record_schedule_update
from pyracast.notifications.recipients import (
    DeleteUnmarked,
    recipient_key,
    resolve,
    withdraw_open_candidates,
    workspaces,
)
from pyracast.regions.models import Region


def lock_email_replacement_scope(account_id: int) -> list[int]:
    memberships = Membership.objects.filter(user_id=account_id).values("tenant_id")
    tenants = list(
        Tenant.objects.select_for_update(no_key=True)
        .filter(pk__in=memberships)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    return list(
        Region.objects.select_for_update(no_key=True)
        .filter(tenant_id__in=tenants)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def _replace_destination(
    previous: ReminderRecipient, survivor: ReminderRecipient | None, address: str, key: str
) -> None:
    if survivor is None:
        previous.address = address
        previous.key = key
        previous.save(update_fields=["address", "key"])
        return
    if not survivor.role and previous.role == RecipientRole.BCC:
        survivor.role = RecipientRole.BCC
        survivor.address_only_bcc = True
        survivor.save(update_fields=["role", "address_only_bcc"])
    previous.delete()


def _move_stop(
    schedule: ReminderSchedule,
    old_key: str,
    new_key: str,
    *,
    listed_old: bool,
    listed_new: bool,
    old_still_held: bool,
) -> bool:
    """A stop is its person's and follows them. What the new address already does on this plant
    stays: whoever also received there keeps receiving. A stop left there by an earlier reader
    ends when someone who receives takes the address over. Members whose addresses differ only in
    case share a stop: it also stays for the one who keeps the old spelling."""
    stopped = schedule.stopped_recipients
    if old_key in stopped:
        kept = [key for key in stopped if old_still_held or key != old_key]
        if not listed_new and new_key not in kept:
            kept.append(new_key)
    elif listed_old and new_key in stopped:
        kept = [key for key in stopped if key != new_key]
    else:
        return False
    schedule.stopped_recipients = kept
    return True


def replace_confirmed_email(
    actor: User, old: str, new: str, region_ids: Sequence[int], *, included_old_primary: bool
) -> None:
    old_key, new_key = recipient_key(old), recipient_key(new)
    schedules = ReminderSchedule.objects.filter(region_id__in=region_ids)
    matching = list(
        ReminderRecipient.objects.select_for_update()
        .filter(schedule__in=schedules, key__in=[old_key, new_key])
        .order_by("pk")
    )
    list(
        ReminderRecipientTie.objects.select_for_update()
        .filter(recipient_id__in=[row.pk for row in matching])
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    destinations: dict[int, dict[str, ReminderRecipient]] = defaultdict(dict)
    for row in matching:
        destinations[row.schedule_id][row.key] = row
    changed: list[ReminderSchedule] = []
    affected: dict[int, set[str]] = {}
    ordered = list(schedules.select_related("region").order_by("region_id"))
    others = workspaces(
        {schedule.region.tenant_id for schedule in ordered},
        leaving=list(Membership.objects.filter(user=actor).values_list("pk", flat=True)),
    )
    for schedule in ordered:
        rows = destinations.get(schedule.pk, {})
        previous = rows.get(old_key)
        listed_old = previous is not None or (
            included_old_primary and schedule.include_workspace_members
        )
        members = others[schedule.region.tenant_id]
        includes = schedule.include_workspace_members
        stop_moved = _move_stop(
            schedule,
            old_key,
            new_key,
            listed_old=listed_old,
            listed_new=new_key in rows or (includes and members.member(new) is not None),
            old_still_held=members.member(old) is not None,
        )
        if previous is not None:
            _replace_destination(previous, rows.get(new_key), new, new_key)
        if previous is not None or stop_moved:
            schedule.revision += 1
            schedule.save(update_fields=["revision", "stopped_recipients"])
            changed.append(schedule)
        if listed_old or stop_moved:
            affected[schedule.pk] = {old_key, new_key}
    withdraw_open_candidates(affected, mode=DeleteUnmarked())
    for schedule in changed:
        record_schedule_update(actor, schedule, resolve(schedule))
