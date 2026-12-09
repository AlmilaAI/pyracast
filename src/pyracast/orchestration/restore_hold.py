"""The hold a database restore sets, and the lift a platform administrator decides.

A restore brings back an archive whose open mail and slots may already have gone out after it
was dumped; nothing records whether they did. The hold keeps every such item, and all scheduled
work, waiting until a person confirms one cutoff: what an older writer could have sent at or
before it is recorded as possibly sent, never sent again."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from allauth.usersessions.models import UserSession
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import F, Max, Value
from django.db.models.functions import Least

from pyracast.accounts.authorization import is_platform_admin, lock_platform_operator
from pyracast.accounts.models import OPEN_MAIL, OutboundMail
from pyracast.accounts.support import end_open_visits
from pyracast.connections.models import ProviderAccount
from pyracast.forecasts.models import DispatcherPhase, RestoreHold
from pyracast.notifications.jobs import (
    WAITING,
    settle_archive_deliveries,
    settle_interrupted_deliveries,
)
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.outbox import settle_archive_mail, settle_interrupted_mail
from pyracast.notifications.scheduler import due_slots
from pyracast.regions.models import Region, active_region
from pyracast.trash import PURGE_WARNING_LEAD, postpone_purges, purge_due_of


def standing_hold() -> RestoreHold | None:
    return RestoreHold.objects.filter(lifted_at__isnull=True).first()


@dataclass(frozen=True)
class Held:
    hold: RestoreHold
    inherited: bool


def hold_after_restore(archive: str, now: datetime) -> Held:
    """Run once the archive is back and before any process starts, so `now` follows every
    writer of the replaced database and every id up to the archive's last mail came with it."""
    with transaction.atomic():
        last_mail = OutboundMail.objects.aggregate(last=Max("pk"))["last"] or 0
        standing = RestoreHold.objects.select_for_update().filter(lifted_at__isnull=True).first()
        fields = {
            "archive": archive,
            "recovery": uuid.uuid4(),
            "restored_at": now,
            "archive_last_mail_id": last_mail,
        }
        if standing is None:
            hold = RestoreHold.objects.create(held_since=now, **fields)
        else:
            # A backup taken during a hold: its boundary is the earliest still unresolved.
            RestoreHold.objects.filter(pk=standing.pk).update(
                held_since=Least(F("held_since"), Value(now)), **fields
            )
            hold = RestoreHold.objects.get(pk=standing.pk)
        settle_interrupted_deliveries(now)
        settle_interrupted_mail(now)
        Session.objects.all().delete()
        UserSession.objects.all().delete()
        end_open_visits(now)
    return Held(hold, inherited=standing is not None)


def describe_hold(hold: RestoreHold) -> list[str]:
    inherited = " (inherited from the archive)" if hold.held_since < hold.restored_at else ""
    return [
        f"Archive: {hold.archive}",
        f"Recovery id: {hold.recovery}",
        f"Held since: {hold.held_since.isoformat()}{inherited}",
        f"Restored at: {hold.restored_at.isoformat()}",
    ]


def operator(username: str) -> User:
    user = User.objects.filter(username=username).first()
    if user is None or not is_platform_admin(user):
        raise CommandError("An active platform administrator is required.", returncode=2)
    return user


def require_cutoff(hold: RestoreHold, suppress_through: datetime) -> None:
    if suppress_through.utcoffset() is None:
        raise CommandError("The cutoff needs a time zone offset.", returncode=2)
    if suppress_through > hold.restored_at:
        raise CommandError(
            f"The cutoff is after the restore ({hold.restored_at.isoformat()}); nothing an older "
            "writer sent can be later.",
            returncode=2,
        )


def preview(hold: RestoreHold, suppress_through: datetime, now: datetime) -> list[str]:
    """What the lift with this cutoff ends, records, postpones and resumes; reads only."""
    lines = [*describe_hold(hold), f"Proposed cutoff: {hold.restored_at.isoformat()}"]
    lines.append(f"Cutoff: {suppress_through.isoformat()}")
    lines.append("Deliveries the lift ends (plant, slot, recipients):")
    for delivery in (
        NotificationDelivery.objects.filter(status__in=WAITING)
        .select_related("schedule")
        .order_by("scheduled_for", "pk")
    ):
        count = delivery.recipient_rows.count()
        lines.append(
            f"  {delivery.schedule.region_id} {delivery.scheduled_for.isoformat()} {count}"
        )
    lines.append("Archive mail the lift ends (id, kind, written):")
    for mail_id, kind, created_at in (
        OutboundMail.objects.filter(status__in=OPEN_MAIL, pk__lte=hold.archive_last_mail_id)
        .order_by("pk")
        .values_list("pk", "kind", "created_at")
    ):
        lines.append(f"  {mail_id} {kind} {created_at.isoformat()}")
    lines.append("Slots the scheduler records as possibly sent (plant, slot):")
    lines.extend(
        f"  {region_id} {slot.isoformat()}"
        for region_id, slot in _missing_slots(suppress_through, now)
    )
    kept_until = now + PURGE_WARNING_LEAD
    lines.append(f"Trashed plants kept until {kept_until.isoformat()} and warned again:")
    for region in Region.objects.trashed().filter(purge_started_at__isnull=True).order_by("pk"):
        due = purge_due_of(region)
        if due < kept_until:
            lines.append(f"  {region.pk} {due.isoformat()} -> {kept_until.isoformat()}")
    lines.append("Mail written during the hold that goes out after the lift (id, kind):")
    for mail_id, kind in (
        OutboundMail.objects.filter(status__in=OPEN_MAIL, pk__gt=hold.archive_last_mail_id)
        .order_by("pk")
        .values_list("pk", "kind")
    ):
        lines.append(f"  {mail_id} {kind}")
    lines.append(
        "Dispatcher phases that resume: " + ", ".join(str(p.label) for p in DispatcherPhase)
    )
    lines.append("Provider accounts in use, whose requests since the dump are unknown:")
    for account_id, provider in (
        ProviderAccount.objects.filter(sitebinding__region__deleted_at__isnull=True)
        .distinct()
        .order_by("pk")
        .values_list("pk", "provider")
    ):
        lines.append(f"  {account_id} {provider}")
    return lines


def _missing_slots(suppress_through: datetime, now: datetime) -> list[tuple[int, datetime]]:
    missing: list[tuple[int, datetime]] = []
    schedules = ReminderSchedule.objects.filter(
        active_region("region__"), enabled=True
    ).select_related("region")
    for schedule in schedules.order_by("pk"):
        slots = [slot for _, slot in due_slots(schedule, now) if slot <= suppress_through]
        existing = set(
            NotificationDelivery.objects.filter(
                schedule=schedule, scheduled_for__in=slots
            ).values_list("scheduled_for", flat=True)
        )
        missing += [(schedule.region_id, slot) for slot in slots if slot not in existing]
    return missing


@dataclass(frozen=True)
class Lifted:
    deliveries: int
    mail: int
    postponed: list[int]


def lift(user: User, recovery: uuid.UUID, suppress_through: datetime, now: datetime) -> Lifted:
    """One transaction in the documented lock order: operator, hold, regions, deliveries, mail,
    invitations. Any failure leaves the hold standing and every row as it was."""
    with transaction.atomic():
        if lock_platform_operator(user.pk) is None:
            raise CommandError("An active platform administrator is required.", returncode=2)
        hold = RestoreHold.objects.select_for_update().filter(lifted_at__isnull=True).first()
        if hold is None:
            raise CommandError("No restore hold stands.", returncode=2)
        if hold.recovery != recovery:
            raise CommandError(
                f"The standing hold has recovery id {hold.recovery}, not {recovery}: preview "
                "again and lift the restore it names.",
                returncode=2,
            )
        require_cutoff(hold, suppress_through)
        postponed = postpone_purges(now)
        deliveries = settle_archive_deliveries()
        mail = settle_archive_mail(hold.archive_last_mail_id, now)
        RestoreHold.objects.filter(pk=hold.pk, lifted_at__isnull=True).update(
            lifted_at=now, lifted_by=user, suppress_through=suppress_through
        )
    return Lifted(deliveries=deliveries, mail=mail, postponed=postponed)
