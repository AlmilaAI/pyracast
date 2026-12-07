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


def replace_confirmed_email(
    actor: User, old: str, new: str, region_ids: Sequence[int], *, included_old_primary: bool
) -> None:
    old_key, new_key = recipient_key(old), recipient_key(new)
    schedules = ReminderSchedule.objects.filter(region_id__in=region_ids)
    changing = ReminderRecipient.objects.filter(schedule__in=schedules, key=old_key).values(
        "schedule_id"
    )
    matching = list(
        ReminderRecipient.objects.select_for_update()
        .filter(schedule_id__in=changing, key__in=[old_key, new_key])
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
    for schedule in schedules.select_related("region").order_by("region_id"):
        rows = destinations.get(schedule.pk, {})
        previous = rows.get(old_key)
        if previous is not None:
            _replace_destination(previous, rows.get(new_key), new, new_key)
            schedule.revision += 1
            schedule.save(update_fields=["revision"])
            changed.append(schedule)
        if previous is not None or (included_old_primary and schedule.include_workspace_members):
            affected[schedule.pk] = {old_key}
    withdraw_open_candidates(affected, mode=DeleteUnmarked())
    for schedule in changed:
        record_schedule_update(actor, schedule, resolve(schedule))
