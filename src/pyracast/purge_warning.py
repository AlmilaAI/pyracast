import logging
from datetime import datetime
from functools import partial

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.accounts.event_mail import reachable_members, recipient_language
from pyracast.accounts.mail_intents import PlantNotice, enqueue_mail
from pyracast.accounts.models import Membership, OutboundMailKind, WorkspaceRole
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.plants.approval import locked_plant_id
from pyracast.regions.models import AuditAction, AuditEvent, Region
from pyracast.trash import PURGE_WARNING_LEAD, purge_due_of, trashed_within_retention

WARNING_BATCH_SIZE = 100

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)


def _warnable(now: datetime) -> Q:
    """Trashed regions inside the week before their purge that were never warned; once the
    purge is due the purge runs, never a late warning."""
    return trashed_within_retention(now, PURGE_WARNING_LEAD) & Q(
        purge_started_at__isnull=True,
        purge_warning_sent_at__isnull=True,
    )


def _reachable_administrators(tenant_id: int | OuterRef) -> QuerySet[Membership]:
    return reachable_members(tenant_id).filter(role=WorkspaceRole.ADMIN)


def warn_before_purge(now: datetime) -> int:
    """Writes one warning per workspace administrator for each region due a warning, in the
    transaction that marks the region warned. The purge never reads the mark."""
    if now.utcoffset() is None:
        raise ValidationError("An aware timestamp is required.")
    due = list(
        Region.objects.filter(
            _warnable(now), Exists(_reachable_administrators(OuterRef("tenant_id")))
        )
        .exclude(pk__in=_deferrals.active(now))
        .order_by("deleted_at", "pk")
        .values_list("pk", flat=True)[:WARNING_BATCH_SIZE]
    )
    warned = isolate(
        due,
        partial(_warn, now=now),
        logger=logger,
        event="purge_warning_failed",
        name=lambda region_id: f"region:{region_id}",
        back_off=lambda region_id: _deferrals.defer(region_id, now),
    )
    return sum(warned)


def _warn(region_id: int, now: datetime) -> bool:
    with transaction.atomic():
        region = Region.objects.select_for_update().filter(_warnable(now), pk=region_id).first()
        if region is None:
            return False
        plant_id = locked_plant_id(region)
        event = (
            AuditEvent.objects.filter(region=region, action=AuditAction.REGION_TRASHED)
            .order_by("-pk")
            .first()
        )
        if event is None:
            return False
        administrators = list(_reachable_administrators(region.tenant_id))
        if not administrators:
            return False
        region.purge_warning_sent_at = now
        region.save(update_fields=("purge_warning_sent_at",))
        for membership in administrators:
            enqueue_mail(
                OutboundMailKind.PURGE_WARNING,
                membership.user.email,
                language=recipient_language(membership.user),
                # The warning ends when the purge is due; the mail states this time.
                expires_at=purge_due_of(region),
                now=now,
                notice=PlantNotice(region.tenant_id, event.pk, plant_id, membership.user_id),
            )
        return True
