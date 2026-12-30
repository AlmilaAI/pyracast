"""Deletes a workspace with all its plants in one act, and brings it back in one act within the
retention. Locks: the operator, the open support visits, the workspace, its plants' locations,
their plants."""

import logging
from collections.abc import Iterable
from datetime import datetime
from functools import partial

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Value
from django.utils import timezone

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.authorization import ActedBy, Platform, lock_platform_operator
from pyracast.accounts.feed_tokens import revoke_membership_feed_tokens
from pyracast.accounts.models import (
    InvitationRevocation,
    Membership,
    ServiceCursor,
    SupportClosing,
    SupportVisit,
    Tenant,
    WorkspaceAdminChange,
    WorkspaceInvitation,
    WorkspaceMemberRemoval,
    active_workspace,
)
from pyracast.accounts.operations import log_workspace
from pyracast.accounts.support import close
from pyracast.background.failures import BACK_OFF, Deferrals, isolate, run_steps
from pyracast.deletion_record import Counted, Deleted, Deletion, record_deletion
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.outreach.models import Offer, WorkspaceCallRecord
from pyracast.outreach.offers import (
    accepted_offers_of_company,
    close_offers_of_company,
    istanbul_day,
    wait_for_answers,
)
from pyracast.regions.models import Region, purge_due_of
from pyracast.trash import (
    begin_purge,
    due_regions,
    keep_for_offer,
    purge_regions,
    purgeable,
    put_in_bin,
    refuse_running_offer,
    running_offer,
    take_from_bin,
)

DELETED = "Deleted with its plants. "

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)


def _operator(access: Platform) -> User:
    operator = lock_platform_operator(access.user.pk)
    if operator is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    return operator


def _end_visits(tenant_id: int) -> None:
    visits = SupportVisit.objects.select_for_update()
    for visit in visits.filter(tenant_id=tenant_id, closed_at__isnull=True).order_by("pk"):
        close(visit, SupportClosing.REVOKED)


def _regions(tenant: Tenant) -> list[Region]:
    return list(
        Region.objects.select_for_update(of=("self",))
        .select_related("tenant")
        .filter(tenant=tenant)
        .order_by("pk")
    )


def _together(tenant: Tenant, regions: Iterable[Region]) -> list[Region]:
    return [region for region in regions if region.deleted_at == tenant.deleted_at]


def running_company_offer(tenant_id: int, regions: Iterable[Region]) -> Offer | None:
    """Of the workspace or of one of its plants, the accepted offer that ends last."""
    offers = accepted_offers_of_company(tenant_id, istanbul_day(timezone.now()))
    offers += [offer for region in regions if (offer := running_offer(region)) is not None]
    return max(offers, key=lambda offer: offer.covered_until, default=None)


def delete_workspace(access: Platform, tenant_id: int, *, asked_by: str = "") -> bool:
    """False when it is deleted already. Its members keep their memberships and lose the
    workspace at once; open invitations, feed tokens and support visits end for good."""
    with transaction.atomic():
        operator = _operator(access)
        _end_visits(tenant_id)
        tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        if tenant.deleted_at is not None:
            return False
        regions = _regions(tenant)
        refuse_running_offer(running_company_offer(tenant_id, regions))
        now = timezone.now()
        tenant.deleted_at = now
        tenant.save(update_fields=("deleted_at",))
        for region in regions:
            if region.deleted_at is None:
                put_in_bin(region, operator, ActedBy.of(access), now, asked_by=asked_by)
        WorkspaceInvitation.objects.filter(tenant=tenant).revoke(
            now, InvitationRevocation.CANCELLED
        )
        for membership in Membership.objects.filter(tenant=tenant).order_by("pk"):
            revoke_membership_feed_tokens(
                membership, actor_id=operator.pk, now=now, reason="workspace_deleted"
            )
        log_workspace(operator, tenant, CHANGE, DELETED + asked_by)
        record_security_event(
            SecurityEvent.WORKSPACE_DELETED,
            user_id=operator.pk,
            tenant_id=tenant_id,
            count=len(regions),
        )
        return True


def restore_workspace(access: Platform, tenant_id: int) -> bool:
    """Brings back the plants deleted with the workspace; one deleted before stays in the bin
    with its own date. False when the workspace is not deleted."""
    with transaction.atomic():
        operator = _operator(access)
        if Tenant.objects.filter(active_workspace(), pk=tenant_id).exists():
            return False
        # Those the deletion did not see; no new one opens while the workspace is deleted.
        _end_visits(tenant_id)
        tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        if tenant.deleted_at is None:
            return False
        now = timezone.now()
        if tenant.purge_started_at is not None or now >= purge_due_of(tenant):
            raise DomainError(ErrorCode.TRASH_RETENTION_EXPIRED)
        together = _together(tenant, _regions(tenant))
        tenant.deleted_at = tenant.purge_not_before = None
        tenant.save(update_fields=("deleted_at", "purge_not_before"))
        for region in together:
            take_from_bin(region, operator, ActedBy.of(access), now)
        log_workspace(operator, tenant, CHANGE, "Restored with its plants.")
        record_security_event(
            SecurityEvent.WORKSPACE_RESTORED,
            user_id=operator.pk,
            tenant_id=tenant_id,
            count=len(together),
        )
        return True


def _begin_purge(tenant: Tenant, now: datetime, *, actor: User, asked_by: str) -> None:
    """Call it under the workspace's lock. Marks the workspace and every plant left in it, so
    the purge cycle removes the plants and then the workspace."""
    regions = _regions(tenant)
    tenant.purge_started_at = now
    tenant.save(update_fields=("purge_started_at",))
    close_offers_of_company(tenant.pk)
    record_deletion(
        actor,
        Deletion(
            kind=Deleted.WORKSPACE,
            tenant_id=tenant.pk,
            workspace=tenant.name,
            object_id=tenant.pk,
            name=tenant.name,
            asked_by=asked_by,
            counts={
                Counted.PLANTS: len(regions),
                Counted.MEMBERS: Membership.objects.filter(tenant=tenant).count(),
            },
            do_not_call=WorkspaceCallRecord.objects.filter(
                tenant=tenant, do_not_call=True
            ).exists(),
        ),
    )
    for region in regions:
        if region.purge_started_at is None:
            begin_purge(region, now, actor=actor, asked_by=asked_by)


def purge_workspace_now(access: Platform, tenant_id: int, *, asked_by: str, seen: datetime) -> bool:
    """False when the workspace is no longer deleted as it was `seen`, by the moment of it."""
    with transaction.atomic():
        operator = _operator(access)
        tenant = (
            Tenant.objects.select_for_update()
            .filter(pk=tenant_id, deleted_at=seen, purge_started_at=None)
            .first()
        )
        if tenant is None:
            return False
        regions = _regions(tenant)
        wait_for_answers(regions, tenant_id)
        refuse_running_offer(running_company_offer(tenant_id, regions))
        _begin_purge(tenant, timezone.now(), actor=operator, asked_by=asked_by)
        return True


def purge_bin(now: datetime) -> None:
    """One cycle of the bin, read in one look. A workspace whose time is over marks its plants
    for the next cycle and leaves once the last of them is gone."""
    workspaces = Tenant.objects.filter(purgeable(now)).exclude(pk__in=_deferrals.active(now))
    due = sorted(
        due_regions(now)
        .values_list(Value(False), "waiting", "pk")
        .union(workspaces.values_list(Value(True), Value(False), "pk"), all=True)
    )
    regions = [pk for is_workspace, _waiting, pk in due if not is_workspace]
    tenants = [pk for is_workspace, _waiting, pk in due if is_workspace]
    run_steps(
        (
            ("plants", partial(purge_regions, regions, now)),
            ("workspaces", partial(_purge_workspaces, tenants, now)),
        ),
        logger=logger,
        phase="bin",
    )


def _purge_workspaces(due: list[int], now: datetime) -> None:
    isolate(
        due,
        partial(_purge_workspace, now=now),
        logger=logger,
        event="workspace_purge_failed",
        name=lambda tenant_id: f"workspace:{tenant_id}",
        back_off=lambda tenant_id: _deferrals.defer(tenant_id, now),
    )


def _purge_workspace(tenant_id: int, now: datetime) -> None:
    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().filter(purgeable(now), pk=tenant_id).first()
        if tenant is None:
            return
        if tenant.purge_started_at is None:
            regions = _regions(tenant)
            wait_for_answers(regions, tenant_id)
            if (offer := running_company_offer(tenant_id, regions)) is not None:
                keep_for_offer(tenant, offer)
                for region in _together(tenant, regions):
                    keep_for_offer(region, offer)
                return
            entry = _deletion_entry(tenant)
            _begin_purge(
                tenant,
                now,
                actor=entry.user,
                asked_by=entry.change_message.removeprefix(DELETED),
            )
        if Region.objects.filter(tenant=tenant).exists():
            return
        # Links that refuse the deletion or no foreign key names; the others follow by their
        # rule: offers, invoices and sent mail stay and name the firm themselves.
        WorkspaceAdminChange.objects.filter(tenant=tenant).delete()
        WorkspaceMemberRemoval.objects.filter(tenant=tenant).delete()
        ServiceCursor.objects.filter(workspace_id=tenant.pk).delete()
        tenant.delete()


def _deletion_entry(tenant: Tenant) -> LogEntry:
    return (
        LogEntry.objects.select_related("user")
        .filter(
            content_type=ContentType.objects.get_for_model(Tenant),
            object_id=str(tenant.pk),
            change_message__startswith=DELETED,
        )
        .latest("pk")
    )
