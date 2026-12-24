import logging
from datetime import datetime, timedelta
from functools import partial
from itertools import takewhile
from typing import Any, cast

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

from pyracast.accounts.authorization import ActedBy, WorkspaceAccess, authorize_change
from pyracast.accounts.event_mail import REVIEW_MAIL
from pyracast.accounts.models import OutboundMail, OutboundMailKind, WorkspaceRole
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecasts.models import (
    CollectionJob,
    CollectionJobStatus,
    ForecastResult,
    ForecastSnapshot,
    HistoricalReferenceImport,
    ReferenceCapacityNormalization,
    RequestAttempt,
)
from pyracast.forecasts.revalidation import queue_revalidation
from pyracast.incidents.detection_state import OutageDetectionScan, OutageReferenceDecision
from pyracast.incidents.models import (
    IncidentRevision,
    OpenLossAnswer,
    OutageCandidate,
    OutageCandidateEvidence,
    PlantIncident,
    StopDecision,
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
from pyracast.method_forecasts.models import (
    MethodCheck,
    MethodSlotJob,
    RetrospectiveRequest,
    RetrospectiveUnit,
)
from pyracast.notifications.cancellation import cancel_open_deliveries
from pyracast.notifications.models import (
    DeliveryRecipient,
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
from pyracast.outreach.models import Comparison
from pyracast.plants.calibration_runs import SupersedeReason, supersede_open_runs
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    ForecastIssuance,
    ForecastUpdateState,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantCapacityStation,
    PlantConfiguration,
    PlantConsumptionSite,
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
    PublishedSeries,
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
    RegionStatus,
    location_coordinate,
)
from pyracast.regions.models import (
    purge_due as purge_due,
)
from pyracast.regions.models import (
    purge_due_of as purge_due_of,
)

PURGE_BATCH_SIZE = 100
PURGE_CHUNK_SIZE = 500
PURGE_STATEMENT_BUDGET = 200

logger = logging.getLogger(__name__)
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
    warning period until then and warns again: a warning sent after the dump may be lost."""
    kept_until = now + PURGE_WARNING_LEAD
    near = Q(purge_started_at__isnull=True, deleted_at__isnull=False) & Q(
        LessThan(purge_due(), kept_until)
    )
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


def _cancel_calibrations(plants: list[int], now: datetime) -> None:
    supersede_open_runs(plants, SupersedeReason.TRASHED, now)


def trash_region(access: WorkspaceAccess, tenant_id: int, region_id: int) -> Region:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        region: Region = Region.objects.select_for_update().get(pk=region_id, tenant_id=tenant_id)
        if region.deleted_at is not None:
            return region
        plants = list(Plant.objects.select_for_update().filter(region=region).order_by("pk"))
        now = timezone.now()
        region.deleted_at = now
        region.save(update_fields=("deleted_at",))
        interrupted: int | None = None
        source: int | None = None
        if plants:
            OfficialSubscription.objects.filter(mapping__plant=plants[0], active=True).update(
                active=False, deactivated_at=now
            )
            interrupted, source = _disable_plant_meter(plants[0], ActedBy.of(access))
        # Without its earlier refusal, a job ended here is never taken for a planned skip.
        CollectionJob.objects.filter(
            binding__region=region,
            status__in=(
                CollectionJobStatus.PENDING,
                CollectionJobStatus.RETRY,
                CollectionJobStatus.RUNNING,
            ),
        ).update(
            status=CollectionJobStatus.STALE, last_error="", lease_token=None, lease_expires_at=None
        )
        cancel_region_imports(region_id, now)
        _cancel_calibrations([plant.pk for plant in plants], now)
        cancel_plant_notices(
            OutboundMail.objects.filter(audit_event__region=region, kind__in=REVIEW_MAIL.values()),
            now,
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
        return region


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
        region.deleted_at = region.purge_warning_sent_at = region.purge_not_before = None
        region.save(update_fields=("deleted_at", "purge_warning_sent_at", "purge_not_before"))
        by = ActedBy.of(access)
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
        if region.approved_binding_id is not None:
            queue_revalidation(region.approved_binding_id, now)
        ReminderSchedule.objects.filter(region=region).update(
            effective_from=now, revision=F("revision") + 1
        )
        record_audit(
            actor=actor, region=region, action=AuditAction.REGION_RESTORED, revision=region.revision
        )
        return region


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
    list(
        EpiasConnection.objects.select_for_update()
        .filter(plant=plant)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    _delete(EicVerification.objects.filter(lookup__plant=plant), budget)
    _delete_leaves_first(PlantCodeProposal.objects.filter(plant=plant), "restored_from", budget)
    _delete(EpiasSnapshot.objects.filter(connection__plant=plant), budget)
    _delete(EpiasCollectionJob.objects.filter(connection__plant=plant), budget)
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


def _purge_plant(plant: Plant, budget: _Budget) -> None:
    from pyracast.change_requests.models import ChangeRequest, IncidentChange, ProductionChangeItem

    # What was mailed stays; the hourly production leaves with the plant.
    _detach(Comparison.objects.filter(plant=plant), budget, plant=None, table=b"")
    _delete(ProductionChangeItem.objects.filter(request__plant=plant), budget)
    _delete(IncidentChange.objects.filter(request__plant=plant), budget)
    _delete(ChangeRequest.objects.filter(plant=plant), budget)
    _delete(StopDecision.objects.filter(plant=plant), budget)
    _delete(OutageCandidateEvidence.objects.filter(candidate__plant=plant), budget)
    _delete(OutageCandidate.objects.filter(plant=plant), budget)
    _delete(OutageDetectionScan.objects.filter(plant=plant), budget)
    _delete(OutageReferenceDecision.objects.filter(configuration__plant=plant), budget)
    _delete(OpenLossAnswer.objects.filter(revision__incident__plant=plant), budget)
    _delete(IncidentRevision.objects.filter(incident__plant=plant), budget)
    _delete(PlantIncident.objects.filter(plant=plant), budget)
    _delete(ForecastIssuance.objects.filter(plant=plant), budget)
    _delete(WithdrawalIssueImpact.objects.filter(plant=plant), budget)
    _delete(ForecastUpdateState.objects.filter(plant=plant), budget)
    _delete(MethodIssueRefusal.objects.filter(plant=plant), budget)
    _delete(MethodIssueVersion.objects.filter(plant=plant), budget)
    _delete(MethodIssue.objects.filter(plant=plant), budget)
    _delete(MethodCheck.objects.filter(job__plant=plant), budget)
    _delete(MethodSlotJob.objects.filter(plant=plant), budget)
    _delete(RetrospectiveUnit.objects.filter(request__plant=plant), budget)
    _delete(RetrospectiveRequest.objects.filter(plant=plant), budget)
    _delete(PublishedSeries.objects.filter(plant=plant), budget)
    _delete(PlantFactsValidity.objects.filter(plant=plant), budget)
    _delete(PlantMethodFacts.objects.filter(plant=plant), budget)
    _detach(
        CalibrationRun.objects.filter(plant=plant, comparison_activation__isnull=False),
        budget,
        comparison_activation=None,
    )
    _delete(CalibrationActivation.objects.filter(plant=plant), budget)
    _delete(CalibrationRun.objects.filter(plant=plant), budget)
    _delete(OfficialScheduleJob.objects.filter(mapping__plant=plant), budget)
    _delete(PlantCapacityArray.objects.filter(row__capacity__plant=plant), budget)
    _delete(PlantCapacityStation.objects.filter(row__capacity__plant=plant), budget)
    _delete(PlantCapacityRow.objects.filter(capacity__plant=plant), budget)
    _delete(PlantCapacity.objects.filter(plant=plant), budget)
    _delete(PlantConsumptionSite.objects.filter(plant=plant), budget)
    _delete(PlantRegimeRow.objects.filter(plant=plant), budget)
    _delete(PlantRegime.objects.filter(plant=plant), budget)
    _delete(PlantRegimeEvidence.objects.filter(plant=plant), budget)
    _delete_leaves_first(ProductionObservation.objects.filter(plant=plant), "supersedes", budget)
    _delete(PlantSensorReading.objects.filter(plant=plant), budget)
    _delete(ProductionImportJob.objects.filter(plant=plant), budget)
    _delete(ProductionImport.objects.filter(plant=plant), budget)
    _delete(PlantProductionPlanHour.objects.filter(plan__plant=plant), budget)
    _delete(PlantProductionPlan.objects.filter(plant=plant), budget)
    _purge_epias_history(plant, budget)
    _delete(PlantEvent.objects.filter(plant=plant), budget)
    _detach(
        Plant.objects.filter(pk=plant.pk, current_configuration__isnull=False),
        budget,
        current_configuration=None,
    )
    _delete(PlantSubmission.objects.filter(plant=plant), budget)
    _delete(PlantConfiguration.objects.filter(plant=plant), budget)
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


def _purge_region(region: Region, plants: list[Plant], budget: _Budget) -> None:
    """Delete children before parents, so every committed prefix of the purge is consistent."""
    _settle_transmissions(region, budget)
    accounts = ProviderAccount.objects.filter(sitebinding__region=region).order_by("pk").distinct()
    list(
        ProviderAccount.objects.select_for_update()
        .filter(pk__in=accounts.values("pk"))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    _delete(DeliveryRecipient.objects.filter(delivery__schedule__region=region), budget)
    _delete_leaves_first(
        NotificationDelivery.objects.filter(schedule__region=region), "predecessor", budget
    )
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
    _detach(
        RequestAttempt.objects.filter(Q(binding__region=region) | Q(job__binding__region=region)),
        budget,
        job=None,
        binding=None,
    )
    _delete(ReferenceCapacityNormalization.objects.filter(target_binding__region=region), budget)
    _delete(ForecastResult.objects.filter(snapshot__job__binding__region=region), budget)
    _delete(ForecastSnapshot.objects.filter(job__binding__region=region), budget)
    _delete(CollectionJob.objects.filter(binding__region=region), budget)
    _delete(HistoricalReferenceImport.objects.filter(binding__region=region), budget)
    _detach(
        Region.objects.filter(pk=region.pk, approved_binding__isnull=False),
        budget,
        status=RegionStatus.PENDING,
        approved_binding=None,
        approved_revision=None,
        approved_at=None,
    )
    _delete(SiteBinding.objects.filter(region=region), budget)
    _delete(AuditEvent.objects.filter(region=region), budget)
    _delete(RegionLocationChangeRequest.objects.filter(region=region), budget)
    _delete(Region.objects.filter(pk=region.pk), budget)


def trashed_within_retention(now: datetime, remaining: timedelta) -> Q:
    return Q(LessThanOrEqual(purge_due(), now + remaining), GreaterThan(purge_due(), now))


def _purgeable(now: datetime) -> Q:
    return Q(LessThanOrEqual(purge_due(), now)) | Q(purge_started_at__isnull=False)


def purge_expired(now: datetime | None = None) -> dict[str, int]:
    """Purge expired regions within one statement budget; a region that exceeds it resumes
    on the next call before any region that has not started."""
    moment = timezone.now() if now is None else now
    if moment.utcoffset() is None:
        raise ValidationError("An aware timestamp is required.")
    waiting = ExpressionWrapper(Q(purge_started_at__isnull=True), output_field=BooleanField())
    regions = list(
        Region.objects.filter(_purgeable(moment))
        .exclude(pk__in=_deferrals.active(moment))
        .order_by(waiting, "pk")
        .values_list("pk", flat=True)[:PURGE_BATCH_SIZE]
    )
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
        region = Region.objects.select_for_update().filter(_purgeable(moment), pk=region_id).first()
        if region is None:
            return None
        plants = list(
            Plant.objects.select_for_update().filter(region=region).order_by("pk").only("pk")
        )
        if region.purge_started_at is None:
            region.purge_started_at = moment
            region.purge_plant_ids = [plant.pk for plant in plants]
            region.purge_bindings = _bindings(region)
            region.save(update_fields=("purge_started_at", "purge_plant_ids", "purge_bindings"))
        record = _purge_record(region)
        try:
            _purge_region(region, plants, budget)
        except _BudgetSpentError, _DeliveryBusyError:
            return None
        transaction.on_commit(lambda: logger.info(record))
        return len(cast(list[int], region.purge_plant_ids))


def _bindings(region: Region) -> list[str]:
    """Names what the purge removes for the operator's runbook, never a name, place or key."""
    return [
        f"{provider}:{account}:{site}"
        for provider, account, site in SiteBinding.objects.filter(region=region)
        .order_by("pk")
        .values_list("provider_account__provider", "provider_account_id", "site_id")
    ]


def _purge_record(region: Region) -> str:
    deleted_at = cast(datetime, region.deleted_at).isoformat()
    plant_ids = ",".join(str(plant_id) for plant_id in cast(list[int], region.purge_plant_ids))
    bindings = ",".join(cast(list[str], region.purge_bindings))
    return (
        f"trash_purged kind=region region_id={region.pk} tenant_id={region.tenant_id} "
        f"deleted_at={deleted_at} plant_ids=[{plant_ids}] bindings=[{bindings}]"
    )
