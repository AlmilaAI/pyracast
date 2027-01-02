import logging
import sys
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from itertools import takewhile
from typing import Any, cast

import structlog
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import (
    BooleanField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    QuerySet,
)
from django.db.models.lookups import GreaterThan, LessThan, LessThanOrEqual
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import (
    ActedBy,
    Platform,
    WorkspaceAccess,
    authorize_change,
    lock_platform_operator,
)
from pyracast.accounts.event_mail import REVIEW_MAIL
from pyracast.accounts.models import OutboundMail, OutboundMailKind, Tenant, WorkspaceRole
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.deletion_record import (
    Counted,
    Deleted,
    Deletion,
    LiveScore,
    record_deletion,
)
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.incidents.models import (
    ONLY_SEEN,
    IncidentAcknowledgement,
    IncidentRevision,
    OpenLossAnswer,
    OutageCandidate,
    OutageCandidateEvidence,
    PartialLossContradiction,
    PlantIncident,
    PriceStopSetting,
    StopDecision,
)
from pyracast.links.accounts import revoke_grants
from pyracast.links.models import (
    Device,
    DeviceDay,
    HourUse,
    LinkedHour,
    SourceAccount,
    SourceGrant,
    SourceInvite,
    SourceReply,
)
from pyracast.metering.code_state import acceptance_matches, is_bin_reservation
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    EpiasSnapshot,
    MeterSubscription,
    OfficialInput,
    OfficialScheduleBasis,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleUnit,
    OfficialSubscription,
    PlantCodeProposal,
    ProposalResolution,
    ScheduleDiscoveryJob,
    ScheduleKnowledge,
    ScheduleReceipt,
    ScheduleState,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge
from pyracast.metering.official_subscriptions import reconcile_subscriptions
from pyracast.metering.operations import (
    locked_connection,
    locked_open_proposal,
)
from pyracast.metering.plant_codes import (
    propose_restored_code,
    recheck_carried_acceptance,
    recheck_local_consent_root,
)
from pyracast.method_forecasts.as_issued_reads import live_score
from pyracast.method_forecasts.models import (
    KeptPast,
    MethodCheck,
    MethodSlotJob,
    RetrospectiveRequest,
    RetrospectiveUnit,
    SettledTermsMonth,
)
from pyracast.notifications.cancellation import cancel_open_deliveries
from pyracast.notifications.models import (
    DeliveryRecipient,
    MailReturn,
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.notifications.outbox import cancel_plant_notices, notice_cancellation
from pyracast.notifications.transmitting import try_lock_delivery_sender
from pyracast.orchestration.models import HealthFault
from pyracast.outreach.models import Comparison, LastMailDay, Offer, ProofRequest
from pyracast.outreach.offers import (
    accepted_offers_from,
    close_offers_of,
    ends_at,
    istanbul_day,
    running_offer_text,
    wait_for_answers,
)
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import (
    FiledPlanConfirmation,
    FiledPlanConfirmationHour,
    ForecastUpdateState,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantCapacityStation,
    PlantConfiguration,
    PlantEvent,
    PlantFactsValidity,
    PlantMethodFacts,
    PlantProductionPlan,
    PlantProductionPlanHour,
    PlantRegime,
    PlantRegimeEvidence,
    PlantRegimeRow,
    PlantSensorReading,
    PlantSubmission,
    ProductionImport,
    ProductionImportJob,
    ProductionObservation,
    WithdrawalIssueImpact,
    wake_forecast_updates,
)
from pyracast.plants.production_import_jobs import cancel_region_imports
from pyracast.regions.audit import record_audit
from pyracast.regions.models import (
    PURGE_WARNING_LEAD as PURGE_WARNING_LEAD,
)
from pyracast.regions.models import (
    RETENTION as RETENTION,
)
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    Region,
    RegionLocationChangeRequest,
    location_coordinate,
)
from pyracast.regions.models import (
    purge_due as purge_due,
)
from pyracast.regions.models import (
    purge_due_of as purge_due_of,
)

IN_BIN = "Deleted. "
PURGE_BATCH_SIZE = 100
PURGE_CHUNK_SIZE = 500
PURGE_STATEMENT_BUDGET = 200

logger = logging.getLogger(__name__)
structured_logger = structlog.stdlib.get_logger(__name__)
_deferrals = Deferrals(BACK_OFF)


def with_restore_facts(regions: QuerySet[Region]) -> QuerySet[Region]:
    """Annotates `location_taken`, which `restore_blocker` reads; restore holds the tenant lock
    while it reads it, so no location writer can interleave."""
    located = regions.annotate(
        location_latitude=location_coordinate("latitude"),
        location_longitude=location_coordinate("longitude"),
    )
    occupants = (
        Region.objects.active()
        .filter(tenant_id=OuterRef("tenant_id"))
        .exclude(pk=OuterRef("pk"))
        .annotate(
            location_latitude=location_coordinate("latitude"),
            location_longitude=location_coordinate("longitude"),
        )
        .filter(
            location_latitude=OuterRef("location_latitude"),
            location_longitude=OuterRef("location_longitude"),
        )
    )
    return located.annotate(location_taken=Exists(occupants))


def postpone_purges(now: datetime) -> list[int]:
    """After a restore hold is lifted, keeps each trashed region due before the end of a fresh
    warning period until then and warns again: a warning sent after the dump may be lost. A
    deleted workspace stays with its plants. Returns the regions."""
    kept_until = now + PURGE_WARNING_LEAD
    near = Q(purge_started_at__isnull=True, deleted_at__isnull=False) & Q(
        LessThan(purge_due(), kept_until)
    )
    Tenant.objects.filter(near).update(purge_not_before=kept_until)
    ids = list(
        Region.objects.select_for_update().filter(near).order_by("pk").values_list("pk", flat=True)
    )
    Region.objects.filter(near, pk__in=ids).update(
        purge_not_before=kept_until, purge_warning_sent_at=None
    )
    return ids


def restore_blocker(region: Region, now: datetime) -> ErrorCode | None:
    if region.purge_started_at is not None or (
        region.deleted_at is not None and now >= purge_due_of(region)
    ):
        return ErrorCode.TRASH_RETENTION_EXPIRED
    if region.__dict__["location_taken"]:
        return ErrorCode.LOCATION_ALREADY_EXISTS
    return None


def trash_region(
    access: WorkspaceAccess, tenant_id: int, region_id: int, *, asked_by: str = ""
) -> Region:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        region: Region = Region.objects.select_for_update().get(pk=region_id, tenant_id=tenant_id)
        if region.deleted_at is not None:
            return region
        if isinstance(access, Platform):
            refuse_running_offer(running_offer(region))
        put_in_bin(region, actor, ActedBy.of(access), timezone.now(), asked_by=asked_by)
        return region


def put_in_bin(
    region: Region, actor: User, by: ActedBy, now: datetime, *, asked_by: str = ""
) -> None:
    """Call it under the locks of the workspace and the location."""
    plants = list(Plant.objects.select_for_update().filter(region=region).order_by("pk"))
    region.deleted_at = now
    region.save(update_fields=("deleted_at",))
    interrupted: int | None = None
    source: int | None = None
    if plants:
        OfficialSubscription.objects.filter(mapping__plant=plants[0], active=True).update(
            active=False, deactivated_at=now
        )
        interrupted, source = _disable_plant_meter(plants[0], by)
    cancel_region_imports(region.pk, now)
    cancel_plant_notices(
        OutboundMail.objects.filter(audit_event__region=region, kind__in=REVIEW_MAIL.values()), now
    )
    cancel_open_deliveries(
        NotificationDelivery.objects.filter(schedule__region=region),
        NotificationDeliveryError.DEFINITION_TRASHED,
        now,
    )
    record_audit(
        actor=actor,
        region=region,
        action=AuditAction.REGION_TRASHED,
        revision=region.revision,
        details={"interrupted_proposal_id": interrupted, "acceptance_source_id": source},
    )
    if by.role is ActingRole.PLATFORM:
        # Who asked is ours to know: no page of the workspace reads the console's own history.
        for plant in plants:
            LogEntry.objects.create(
                user=actor,
                content_type=ContentType.objects.get_for_model(Plant),
                object_id=str(plant.pk),
                object_repr=plant.name,
                action_flag=CHANGE,
                change_message=IN_BIN + asked_by,
            )


def running_offer(region: Region) -> Offer | None:
    """The accepted offer that covers today or a later day; of several the one that ends last."""
    offers = accepted_offers_from(region, istanbul_day(timezone.now()))
    return max(offers, key=lambda offer: offer.covered_until, default=None)


def refuse_running_offer(offer: Offer | None) -> None:
    """Only for ourselves: we owe the firm these forecasts, while the firm may leave its own."""
    if offer is not None:
        raise ConflictError(ErrorCode.CONFLICT, running_offer_text(offer))


def restore_region(access: WorkspaceAccess, tenant_id: int, region_id: int) -> Region:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        region = (
            with_restore_facts(Region.objects.filter(tenant_id=tenant_id))
            .select_for_update(of=("self",))
            .get(pk=region_id)
        )
        if region.deleted_at is None:
            return region
        now = timezone.now()
        if (blocker := restore_blocker(region, now)) is not None:
            raise DomainError(blocker)
        take_from_bin(region, actor, ActedBy.of(access), now)
        return region


def take_from_bin(region: Region, actor: User, by: ActedBy, now: datetime) -> None:
    """Call it under the locks of the workspace and the location, once nothing blocks it."""
    region.deleted_at = region.purge_warning_sent_at = region.purge_not_before = None
    region.save(update_fields=("deleted_at", "purge_warning_sent_at", "purge_not_before"))
    plants = (
        Plant.objects.select_for_update(of=("self",))
        .select_related("region", "current_configuration", "submission")
        .filter(region=region)
        .order_by("pk")
    )
    for plant in plants:
        _restore_plant_code(plant, by)
    wake_forecast_updates(region.pk, now)
    reconcile_subscriptions(now, region_id=region.pk)
    cancel_plant_notices(
        OutboundMail.objects.filter(
            audit_event__region=region, kind=OutboundMailKind.PURGE_WARNING
        ),
        now,
    )
    ReminderSchedule.objects.filter(region=region).update(
        effective_from=now, revision=F("revision") + 1
    )
    record_audit(
        actor=actor, region=region, action=AuditAction.REGION_RESTORED, revision=region.revision
    )


def _accepted(plant: Plant, code: str) -> QuerySet[PlantCodeProposal]:
    return PlantCodeProposal.objects.filter(
        plant=plant, eic=code, accepted_by__isnull=False, accepted_at__isnull=False
    ).exclude(accepted_origin="")


def _connected_source(meter: EpiasConnection) -> PlantCodeProposal | None:
    return (
        _accepted(meter.plant, meter.eic)
        .filter(resolution=ProposalResolution.CONNECTED, connected_revision=meter.revision)
        .order_by("-pk")
        .first()
    )


def _restore_plant_code(plant: Plant, by: ActedBy) -> None:
    details = (
        AuditEvent.objects.filter(region_id=plant.region_id, action=AuditAction.REGION_TRASHED)
        .order_by("-pk")
        .values_list("details", flat=True)
        .first()
        or {}
    )
    admitted = ""
    if (interrupted := details.get("interrupted_proposal_id")) is not None:
        candidate = (
            PlantCodeProposal.objects.filter(
                pk=interrupted,
                plant=plant,
                resolution=ProposalResolution.SUPERSEDED,
                manual_only=False,
            )
            .values_list("eic", flat=True)
            .first()
        )
        if candidate is None:
            return
        admitted = candidate
    meter = locked_connection(plant)
    if PlantCodeProposal.objects.open().filter(plant=plant).exists():
        return
    if admitted:
        code = admitted
    elif meter is not None and is_bin_reservation(meter):
        code = meter.eic
    else:
        return
    if meter is not None and "interrupted_proposal_id" not in details:
        # A reservation without bin evidence cannot prove continuity past another proposal.
        source = _connected_source(meter)
        if source and PlantCodeProposal.objects.filter(plant=plant, pk__gt=source.pk).exists():
            source = None
    else:
        source_id = details.get("acceptance_source_id")
        source = _accepted(plant, code).filter(pk=source_id).first() if source_id else None
    if source is not None and not recheck_local_consent_root(plant, meter, source):
        source = None
    propose_restored_code(plant, code, by=by, restored_from=source, admitted_code=admitted)


def _interrupted_acceptance(
    plant: Plant, meter: EpiasConnection | None, proposal: PlantCodeProposal | None
) -> PlantCodeProposal | None:
    if proposal is None:
        source = _connected_source(meter) if meter is not None and meter.enabled else None
        return (
            source
            if source is not None and recheck_local_consent_root(plant, meter, source)
            else None
        )
    if proposal.accepted_at is None:
        if proposal.looked_up_at is not None or proposal.restored_from_id is None:
            return None
        source = _accepted(plant, proposal.eic).filter(pk=proposal.restored_from_id).first()
        if source is not None and recheck_local_consent_root(plant, meter, source):
            return source
        proposal.restored_from = None
        proposal.save(update_fields=("restored_from",))
        return None
    if not recheck_carried_acceptance(plant, meter, proposal):
        return None
    if not acceptance_matches(plant, meter, proposal):
        proposal.clear_acceptance()
        return None
    return proposal


def _disable_plant_meter(plant: Plant, by: ActedBy) -> tuple[int | None, int | None]:
    meter = locked_connection(plant)
    proposal = locked_open_proposal(plant)
    interrupted = proposal if proposal is not None and not proposal.manual_only else None
    source = _interrupted_acceptance(plant, meter, interrupted)
    if meter is not None:
        if meter.disable(by=by, cause=DisconnectCause.BIN, require_reconnect=True):
            record_knowledge(plant.pk)
        else:
            meter.supersede_open_jobs()
    if proposal:
        PlantCodeProposal.cancel_plant_work(plant.pk)
        PlantCodeProposal.objects.filter(pk=proposal.pk).update(
            retired_at=timezone.now(),
            resolution=ProposalResolution.SUPERSEDED,
            operator_verified=False,
        )
    return interrupted.pk if interrupted else None, source.pk if source else None


class _BudgetSpentError(Exception):
    pass


class _DeliveryBusyError(Exception):
    pass


class _Budget:
    def __init__(self, statements: int, moment: datetime) -> None:
        self.moment = moment
        self.statements = statements

    def spend(self) -> None:
        if self.statements <= 0:
            raise _BudgetSpentError
        self.statements -= 1


def _delete(queryset: QuerySet[Any], budget: _Budget) -> None:
    """Delete in primary-key chunks without Django's collector, which reads whole rows.

    Every dependant must be deleted first, including Django-level cascades; the deferred
    foreign keys reject a forgotten one when the purge transaction commits.
    """
    manager = queryset.model._default_manager
    while identifiers := list(queryset.values_list("pk", flat=True)[:PURGE_CHUNK_SIZE]):
        budget.spend()
        manager.filter(pk__in=identifiers)._raw_delete(queryset.db)


def _delete_leaves_first(queryset: QuerySet[Any], reference: str, budget: _Budget) -> None:
    """Delete rows of a self-referencing model that no remaining row references, so a budget
    cut between chunks never leaves a reference to a deleted row. Revisions only point at
    older rows, so the references form chains that always have a leaf."""
    manager = queryset.model._default_manager
    referenced = manager.filter(**{reference: OuterRef("pk")})
    _delete(queryset.filter(~Exists(referenced)), budget)


def _detach(queryset: QuerySet[Any], budget: _Budget, **values: object) -> None:
    """The queryset must stop matching a row once its references are cleared."""
    manager = queryset.model._default_manager
    while identifiers := list(queryset.values_list("pk", flat=True)[:PURGE_CHUNK_SIZE]):
        budget.spend()
        manager.filter(pk__in=identifiers).update(**values)


def _purge_epias_history(plant: Plant, budget: _Budget) -> None:
    _delete(EicVerification.objects.filter(lookup__plant=plant), budget)
    _delete_leaves_first(PlantCodeProposal.objects.filter(plant=plant), "restored_from", budget)
    _delete(MeterSubscription.objects.filter(plant=plant), budget)
    _delete(OfficialInput.objects.filter(receipt__knowledge__plant=plant), budget)
    _delete(OfficialSubscription.objects.filter(mapping__plant=plant), budget)
    _delete(ScheduleReceipt.objects.filter(knowledge__plant=plant), budget)
    _delete(ScheduleState.objects.filter(knowledge__plant=plant), budget)
    _delete(ScheduleKnowledge.objects.filter(plant=plant), budget)
    _delete(OfficialScheduleHour.objects.filter(snapshot__mapping__plant=plant), budget)
    _delete(OfficialScheduleSnapshot.objects.filter(mapping__plant=plant), budget)
    _delete(OfficialScheduleUnit.objects.filter(mapping__plant=plant), budget)
    _delete(OfficialScheduleBasis.objects.filter(mapping__plant=plant), budget)
    _delete(OfficialScheduleMapping.objects.filter(plant=plant), budget)
    _delete(
        ScheduleDiscoveryJob.objects.filter(connection_revision__connection__plant=plant),
        budget,
    )
    _delete_leaves_first(
        EpiasMeterEvidence.objects.filter(connection__plant=plant), "resolves", budget
    )
    _delete(EpiasConnectionRevision.objects.filter(connection__plant=plant), budget)
    _delete(EpiasConnection.objects.filter(plant=plant), budget)


def _delete_plant_records(plant: Plant, budget: _Budget) -> None:
    """What the plant produced, what stopped it and what was forecast for it."""
    from pyracast.change_requests.models import ChangeRequest, IncidentChange, ProductionChangeItem

    # What was mailed stays; the hourly production leaves with the plant.
    _detach(Comparison.objects.filter(plant=plant), budget, plant=None, table=b"")
    _delete(ProductionChangeItem.objects.filter(request__plant=plant), budget)
    _delete(IncidentChange.objects.filter(request__plant=plant), budget)
    _delete(ChangeRequest.objects.filter(plant=plant), budget)
    _delete(StopDecision.objects.filter(plant=plant), budget)
    _delete(OutageCandidateEvidence.objects.filter(candidate__plant=plant), budget)
    _delete(OutageCandidate.objects.filter(plant=plant), budget)
    _delete(PartialLossContradiction.objects.filter(plant=plant), budget)
    _delete(IncidentAcknowledgement.objects.filter(revision__incident__plant=plant), budget)
    _delete(OpenLossAnswer.objects.filter(revision__incident__plant=plant), budget)
    _delete(IncidentRevision.objects.filter(incident__plant=plant), budget)
    _delete(PlantIncident.objects.filter(plant=plant), budget)
    _delete(ForecastUpdateState.objects.filter(plant=plant), budget)
    _delete(MethodIssueRefusal.objects.filter(plant=plant), budget)
    _delete(FiledPlanConfirmationHour.objects.filter(confirmation__plant=plant), budget)
    _delete_leaves_first(FiledPlanConfirmation.objects.filter(plant=plant), "supersedes", budget)
    _delete(MethodIssueVersion.objects.filter(plant=plant), budget)
    _delete(MethodIssue.objects.filter(plant=plant), budget)
    _delete(KeptPast.objects.filter(plant=plant), budget)
    _delete(SettledTermsMonth.objects.filter(plant=plant), budget)
    _delete(MethodCheck.objects.filter(job__plant=plant), budget)
    _delete(MethodSlotJob.objects.filter(plant=plant), budget)
    _delete(RetrospectiveUnit.objects.filter(request__plant=plant), budget)
    _delete(RetrospectiveRequest.objects.filter(plant=plant), budget)
    _delete_leaves_first(ProductionObservation.objects.filter(plant=plant), "supersedes", budget)
    _delete(PlantSensorReading.objects.filter(plant=plant), budget)
    _delete(ProductionImportJob.objects.filter(plant=plant), budget)
    _delete(ProductionImport.objects.filter(plant=plant), budget)
    _delete(PlantProductionPlanHour.objects.filter(plan__plant=plant), budget)
    _delete(PlantProductionPlan.objects.filter(plant=plant), budget)
    list(
        EpiasConnection.objects.select_for_update()
        .filter(plant=plant)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    _delete(EpiasSnapshot.objects.filter(connection__plant=plant), budget)
    _delete(EpiasCollectionJob.objects.filter(connection__plant=plant), budget)


def _purge_plant(plant: Plant, budget: _Budget) -> None:
    grants = SourceGrant.objects.filter(plant=plant)
    # Serialize purges of shared logins even when both grants were already revoked.
    list(
        SourceAccount.objects.filter(pk__in=grants.values("account_id"))
        .select_for_update()
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    revoke_grants(grants)
    _delete(SourceReply.objects.filter(grant__plant=plant), budget)
    _delete(HourUse.objects.filter(plant_id=plant.pk), budget)
    _delete(LinkedHour.objects.filter(grant__plant=plant), budget)
    _delete(DeviceDay.objects.filter(device__grant__plant=plant), budget)
    _delete_leaves_first(Device.objects.filter(grant__plant=plant), "replaces", budget)
    _delete(SourceGrant.objects.filter(plant=plant), budget)
    # A budget cut may have removed the last grant in a previous turn. Keep drafts.
    _delete(
        SourceAccount.objects.filter(workspace=None, secret=b"", sourcegrant__isnull=True)
        .select_for_update(of=("self",))
        .order_by("pk"),
        budget,
    )
    _delete(SourceInvite.objects.filter(plant=plant), budget)
    _delete_plant_records(plant, budget)
    _delete(LastMailDay.objects.filter(plant=plant), budget)
    _delete(WithdrawalIssueImpact.objects.filter(plant=plant), budget)
    _delete(PlantFactsValidity.objects.filter(plant=plant), budget)
    _delete(PlantMethodFacts.objects.filter(plant=plant), budget)
    _delete(OfficialScheduleJob.objects.filter(mapping__plant=plant), budget)
    _delete(PlantCapacityArray.objects.filter(row__capacity__plant=plant), budget)
    _delete(PlantCapacityStation.objects.filter(row__capacity__plant=plant), budget)
    _delete(PlantCapacityRow.objects.filter(capacity__plant=plant), budget)
    _delete(PlantCapacity.objects.filter(plant=plant), budget)
    _delete(PriceStopSetting.objects.filter(plant=plant), budget)
    _delete(PlantRegimeRow.objects.filter(plant=plant), budget)
    _delete(PlantRegime.objects.filter(plant=plant), budget)
    _delete(PlantRegimeEvidence.objects.filter(plant=plant), budget)
    _purge_epias_history(plant, budget)
    _delete(PlantEvent.objects.filter(plant=plant), budget)
    _detach(
        Plant.objects.filter(pk=plant.pk, current_configuration__isnull=False),
        budget,
        current_configuration=None,
    )
    _delete(PlantSubmission.objects.filter(plant=plant), budget)
    _delete(PlantConfiguration.objects.filter(plant=plant), budget)
    # A sent offer outlives its plant; it names the plant itself.
    _detach(Offer.objects.filter(plant=plant), budget, plant=None)
    # An operator may move a request to another plant meanwhile; the lock rereads the filter.
    _detach(
        ProofRequest.objects.select_for_update().filter(plant=plant).order_by("pk"),
        budget,
        plant=None,
    )
    _delete(Plant.objects.filter(pk=plant.pk), budget)


def _settle_transmissions(region: Region, budget: _Budget) -> None:
    marked = (
        NotificationDelivery.objects.filter(
            schedule__region=region, transmit_started_at__isnull=False, lease_token__isnull=False
        )
        .select_for_update(of=("self",))
        .order_by("pk")
    )
    while ids := list(marked.values_list("pk", flat=True)[:PURGE_CHUNK_SIZE]):
        if not all(try_lock_delivery_sender(pk) for pk in ids):
            raise _DeliveryBusyError
        budget.spend()
        NotificationDelivery.objects.filter(pk__in=ids).update(
            status=NotificationDeliveryStatus.UNCERTAIN,
            last_error=NotificationDeliveryError.INTERRUPTED_SEND,
            lease_token=None,
            lease_expires_at=None,
        )


def _delete_forecast_mail(region: Region, budget: _Budget) -> None:
    _settle_transmissions(region, budget)
    _delete(HealthFault.objects.filter(delivery__schedule__region=region), budget)
    _delete(MailReturn.objects.filter(delivery__schedule__region=region), budget)
    _delete(DeliveryRecipient.objects.filter(delivery__schedule__region=region), budget)
    _delete_leaves_first(
        NotificationDelivery.objects.filter(schedule__region=region), "predecessor", budget
    )


@dataclass(frozen=True)
class PlantRecords:
    production_values: int
    files: int
    outages: int
    forecast_days: int
    forecast_emails: int


def plant_records(plant: Plant) -> PlantRecords:
    return PlantRecords(
        ProductionObservation.objects.filter(plant=plant, is_current=True).count(),
        ProductionImport.objects.filter(plant=plant).count(),
        PlantIncident.objects.filter(plant=plant).exclude(ONLY_SEEN).count(),
        MethodIssue.objects.filter(plant=plant).values("target_date").distinct().count(),
        NotificationDelivery.objects.filter(schedule__region=plant.region_id).count(),
    )


def empty_plant(plant: Plant, now: datetime) -> None:
    """Keeps the plant, its facts and its history. Call it under the locks of its workspace,
    location and row."""
    budget = _Budget(sys.maxsize, now)
    try:
        _delete_forecast_mail(plant.region, budget)
    except _DeliveryBusyError as busy:
        raise ConflictError(
            ErrorCode.CONFLICT, _("An email of this plant is being sent. Try again in a minute.")
        ) from busy
    _delete_plant_records(plant, budget)


def _purge_region(region: Region, plants: list[Plant], budget: _Budget) -> None:
    """Delete children before parents, so every committed prefix of the purge is consistent."""
    _delete(HealthFault.objects.filter(region=region), budget)
    _delete_forecast_mail(region, budget)
    _detach(
        OutboundMail.objects.filter(
            Q(plant_id__in=[plant.pk for plant in plants]) | Q(audit_event__region=region)
        )
        .select_for_update(of=("self",))
        .order_by("pk"),
        budget,
        recipient="",
        context={},
        recipient_user=None,
        tenant_id=None,
        plant=None,
        audit_event=None,
        **notice_cancellation(budget.moment),
    )
    for plant in plants:
        _purge_plant(plant, budget)
    _delete(ReminderRecipientTie.objects.filter(recipient__schedule__region=region), budget)
    _delete(ReminderRecipient.objects.filter(schedule__region=region), budget)
    _delete(ReminderMemberRole.objects.filter(schedule__region=region), budget)
    _delete(ReminderSchedule.objects.filter(region=region), budget)
    _delete(AuditEvent.objects.filter(region=region), budget)
    _delete(RegionLocationChangeRequest.objects.filter(region=region), budget)
    _delete(Region.objects.filter(pk=region.pk), budget)


def trashed_within_retention(now: datetime, remaining: timedelta) -> Q:
    return Q(LessThanOrEqual(purge_due(), now + remaining), GreaterThan(purge_due(), now))


def purgeable(now: datetime) -> Q:
    """Regions or workspaces whose time in the bin is over."""
    return Q(LessThanOrEqual(purge_due(), now)) | Q(purge_started_at__isnull=False)


def _purgeable_region(now: datetime) -> Q:
    # A plant that went with its workspace waits for the workspace's own purge to mark it.
    with_workspace = Q(purge_started_at__isnull=True, tenant__deleted_at=F("deleted_at"))
    return purgeable(now) & ~with_workspace


def due_regions(now: datetime) -> QuerySet[Region]:
    """One cycle's regions, `waiting` after those whose purge has begun."""
    waiting = ExpressionWrapper(Q(purge_started_at__isnull=True), output_field=BooleanField())
    due = Region.objects.filter(_purgeable_region(now)).exclude(pk__in=_deferrals.active(now))
    return due.annotate(waiting=waiting).order_by("waiting", "pk")[:PURGE_BATCH_SIZE]


def purge_expired(now: datetime | None = None) -> dict[str, int]:
    moment = timezone.now() if now is None else now
    if moment.utcoffset() is None:
        raise ValidationError("An aware timestamp is required.")
    return purge_regions([region.pk for region in due_regions(moment).only("pk")], moment)


def purge_regions(regions: Iterable[int], moment: datetime) -> dict[str, int]:
    """Purge the `due_regions` within one statement budget; a region that exceeds it resumes
    on the next call before any region that has not started."""
    budget = _Budget(PURGE_STATEMENT_BUDGET, moment)
    purged = isolate(
        takewhile(lambda _: budget.statements > 0, regions),
        partial(_purge_expired_region, moment=moment, budget=budget),
        logger=logger,
        event="retention_purge_failed",
        name=lambda region_id: f"region:{region_id}",
        back_off=lambda region_id: _deferrals.defer(region_id, moment),
    )
    done = [plants for plants in purged if plants is not None]
    return {"regions": len(done), "plants": sum(done)}


def _purge_expired_region(region_id: int, moment: datetime, budget: _Budget) -> int | None:
    with transaction.atomic():
        region = (
            Region.objects.select_for_update(of=("self",))
            .filter(_purgeable_region(moment), pk=region_id)
            .first()
        )
        if region is None:
            return None
        plants = _locked_plants(region)
        if region.purge_started_at is None:
            wait_for_answers([region])
            if (offer := keeping_offer(region)) is not None:
                keep_for_offer(region, offer)
                return None
            _begin_expired(region, moment)
        record = _purge_record(region)
        try:
            _purge_region(region, plants, budget)
        except _BudgetSpentError, _DeliveryBusyError:
            return None
        transaction.on_commit(lambda: structured_logger.info("trash_purged", **record))
        return len(cast(list[int], region.purge_plant_ids))


def _locked_plants(region: Region) -> list[Plant]:
    return list(
        Plant.objects.select_for_update()
        .filter(region=region)
        .order_by("pk")
        .only("pk", "name", "region")
    )


@dataclass(frozen=True)
class ForecastDays:
    live: frozenset[date]
    estimates: frozenset[date]

    @property
    def first(self) -> date | None:
        return min(self.live | self.estimates, default=None)

    @property
    def last(self) -> date | None:
        return max(self.live | self.estimates, default=None)


def forecast_days(plant: Plant) -> ForecastDays:
    def days_of(origin: MethodIssueOrigin) -> frozenset[date]:
        issues = MethodIssue.objects.filter(plant=plant, origin=origin)
        return frozenset(issues.values_list("target_date", flat=True).distinct())

    return ForecastDays(days_of(MethodIssueOrigin.LIVE), days_of(MethodIssueOrigin.RETROSPECTIVE))


def _live_score(plant: Plant, days: Collection[date], now: datetime) -> LiveScore | None:
    try:
        with transaction.atomic():
            return live_score(plant, days, now)
    except Exception:
        # The deletion does not wait for a score; its record then shows none.
        logger.exception("deletion_score_failed plant_id=%s", plant.pk)
        return None


def begin_purge(region: Region, now: datetime, *, actor: User | None, asked_by: str) -> None:
    """From here on the location cannot come back: each plant's record is written with the mark,
    before anything of it is gone. Call it under the locks of `_purge_expired_region`; nothing
    else waits for a plant in the bin, so its score is read under them."""
    plants = _locked_plants(region)
    # The bin stopped the meter, and a stopped meter has no readings to score against.
    before_the_bin = cast(datetime, region.deleted_at) - timedelta(microseconds=1)
    close_offers_of(region)
    region.purge_started_at = now
    region.purge_plant_ids = [plant.pk for plant in plants]
    region.save(update_fields=("purge_started_at", "purge_plant_ids"))
    if actor is None:
        structured_logger.error("purge_without_a_recorded_deletion", region_id=region.pk)
        return
    for plant in plants:
        plant.region = region
        days, records = forecast_days(plant), plant_records(plant)
        record_deletion(
            actor,
            Deletion(
                kind=Deleted.PLANT,
                tenant_id=region.tenant_id,
                workspace=region.tenant.name,
                object_id=plant.pk,
                name=plant.name,
                asked_by=asked_by,
                counts={
                    Counted.LIVE_DAYS: len(days.live),
                    Counted.ESTIMATE_DAYS: len(days.estimates),
                    Counted.PRODUCTION_VALUES: records.production_values,
                    Counted.FILES: records.files,
                    Counted.OUTAGES: records.outages,
                    Counted.FORECAST_EMAILS: records.forecast_emails,
                },
                first_day=days.first,
                last_day=days.last,
                live_score=_live_score(plant, days.live, before_the_bin),
            ),
        )


def _our_deletion(region: Region) -> LogEntry | None:
    """The console's line of the deletion that put the plant in the bin; none when its firm did."""
    plants = Plant.objects.filter(region=region).values_list("pk", flat=True)
    return (
        LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(Plant),
            object_id__in=[str(plant_id) for plant_id in plants],
            action_time__gte=cast(datetime, region.deleted_at),
            change_message__startswith=IN_BIN,
        )
        .select_related("user")
        .order_by("-pk")
        .first()
    )


def keeping_offer(region: Region) -> Offer | None:
    """The accepted offer that keeps a plant we deleted in the bin until it ends."""
    return None if _our_deletion(region) is None else running_offer(region)


def keep_for_offer(deleted: Region | Tenant, offer: Offer) -> None:
    deleted.purge_not_before = ends_at(offer)
    deleted.save(update_fields=("purge_not_before",))
    if isinstance(deleted, Region):
        # Its firm was told an earlier day.
        deleted.purge_warning_sent_at = None
        deleted.save(update_fields=("purge_warning_sent_at",))


def _begin_expired(region: Region, now: datetime) -> None:
    ours = _our_deletion(region)
    if ours is not None:
        asked_by = ours.change_message.removeprefix(IN_BIN)
        begin_purge(region, now, actor=ours.user, asked_by=asked_by)
        return
    actor = User.objects.filter(
        pk__in=AuditEvent.objects.filter(region=region, action=AuditAction.REGION_TRASHED)
        .order_by("-pk")
        .values("actor_id")[:1]
    ).first()
    begin_purge(region, now, actor=actor, asked_by="")


def purge_now(access: Platform, region_id: int, *, asked_by: str, seen: datetime) -> bool:
    """Begins the final deletion of a plant in the bin; the purge cycle does the rest. False when
    it is no longer there as it was `seen`, by the moment it was deleted."""
    with transaction.atomic():
        operator = lock_platform_operator(access.user.pk)
        if operator is None:
            raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
        waiting = Region.objects.filter(pk=region_id, deleted_at=seen, purge_started_at=None)
        tenant_id = waiting.values_list("tenant_id", flat=True).first()
        if tenant_id is None:
            return False
        authorize_change(access, tenant_id)
        region = waiting.select_related("tenant").select_for_update(of=("self",)).first()
        if region is None:
            return False
        _locked_plants(region)
        wait_for_answers([region])
        refuse_running_offer(running_offer(region))
        begin_purge(region, timezone.now(), actor=operator, asked_by=asked_by)
        return True


def _purge_record(region: Region) -> dict[str, object]:
    return {
        "kind": "region",
        "region_id": region.pk,
        "tenant_id": region.tenant_id,
        "deleted_at": cast(datetime, region.deleted_at).isoformat(),
        "plant_ids": list(cast(list[int], region.purge_plant_ids)),
    }
