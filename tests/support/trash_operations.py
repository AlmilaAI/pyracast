from datetime import timedelta

from django.apps import apps
from django.db.models import Q

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import OutboundMail
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantConfiguration, ProductionObservation
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.domain import NOW, System
from tests.support.immutable_rows import replace_rows
from tests.support.production_changes import edit, write

# Deleted by name in `pyracast.trash`.
PURGED = frozenset(
    {
        "change_requests.ChangeRequest",
        "change_requests.IncidentChange",
        "change_requests.ProductionChangeItem",
        "incidents.IncidentRevision",
        "incidents.IncidentAcknowledgement",
        "incidents.OpenLossAnswer",
        "incidents.OutageCandidate",
        "incidents.OutageCandidateEvidence",
        "incidents.PartialLossContradiction",
        "incidents.PlantIncident",
        "incidents.PriceStopSetting",
        "incidents.StopDecision",
        "links.Device",
        "links.DeviceDay",
        "links.HourUse",
        "links.LinkedHour",
        "links.SourceAccount",
        "links.SourceGrant",
        "links.SourceInvite",
        "links.SourceReply",
        "metering.EpiasCollectionJob",
        "metering.MeterSubscription",
        "metering.PlantCodeProposal",
        "metering.EicVerification",
        "metering.EpiasConnection",
        "metering.EpiasConnectionRevision",
        "metering.EpiasMeterEvidence",
        "metering.EpiasSnapshot",
        "metering.OfficialInput",
        "metering.OfficialSubscription",
        "metering.ScheduleKnowledge",
        "metering.ScheduleReceipt",
        "metering.ScheduleState",
        "metering.OfficialScheduleBasis",
        "metering.OfficialScheduleHour",
        "metering.ScheduleDiscoveryJob",
        "metering.OfficialScheduleJob",
        "metering.OfficialScheduleMapping",
        "metering.OfficialScheduleSnapshot",
        "metering.OfficialScheduleUnit",
        "method_forecasts.KeptPast",
        "method_forecasts.MethodCheck",
        "method_forecasts.MethodSlotJob",
        "method_forecasts.RetrospectiveRequest",
        "method_forecasts.RetrospectiveUnit",
        "method_forecasts.SettledTermsMonth",
        "notifications.DeliveryRecipient",
        "notifications.MailReturn",
        "notifications.NotificationDelivery",
        "notifications.ReminderMemberRole",
        "notifications.ReminderRecipient",
        "notifications.ReminderRecipientTie",
        "notifications.ReminderSchedule",
        "orchestration.HealthFault",
        "outreach.LastMailDay",
        "plants.ForecastUpdateState",
        "plants.MethodIssue",
        "plants.MethodIssueRefusal",
        "plants.MethodIssueVersion",
        "plants.PlantFactsValidity",
        "plants.WithdrawalIssueImpact",
        "plants.Plant",
        "plants.PlantCapacity",
        "plants.PlantCapacityArray",
        "plants.PlantCapacityRow",
        "plants.PlantCapacityStation",
        "plants.PlantConfiguration",
        "plants.PlantEvent",
        "plants.PlantMethodFacts",
        "plants.FiledPlanConfirmation",
        "plants.FiledPlanConfirmationHour",
        "plants.PlantProductionPlan",
        "plants.PlantProductionPlanHour",
        "plants.PlantRegime",
        "plants.PlantRegimeEvidence",
        "plants.PlantRegimeRow",
        "plants.PlantSensorReading",
        "plants.PlantSubmission",
        "plants.ProductionImportJob",
        "plants.ProductionImport",
        "plants.ProductionObservation",
        "regions.AuditEvent",
        "regions.Region",
        "regions.RegionLocationChangeRequest",
    }
)
# Retain quota, delivery outcomes and what companies were sent after clearing private references.
DETACHED = frozenset(
    {
        "notifications.OutboundMail",
        "outreach.Comparison",
        "outreach.Offer",
        "outreach.ProofRequest",
        "outreach.Invoice",
        # They reach the plant only through the comparison, which stays without its hourly values.
        "outreach.OutreachMail",
        "outreach.OutreachRecipient",
        "outreach.OutreachFile",
        "outreach.MailRefusal",
    }
)


def sibling(system: System) -> Region:
    region = Region.objects.create(
        tenant=system.tenant,
        name="Other region",
        latitude=39.7 + Region.objects.filter(tenant=system.tenant).count() / 1000,
        longitude=29,
        timezone=system.region.timezone,
    )
    set_review_status(region, RegionStatus.APPROVED, now=NOW)
    return region


def sibling_plant(system: System) -> Plant:
    region = sibling(system)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        region.pk,
        PlantParameters(
            production_start=(NOW - timedelta(days=100)).date(),
            name="Second plant",
        ),
        Values(2, 2, (NOW - timedelta(days=100)).date(), mounting_type="fixed"),
    )
    assert plant.current_configuration_id is not None
    replace_rows(
        PlantConfiguration.objects.filter(pk=plant.current_configuration_id),
        created_at=NOW - timedelta(days=100),
    )
    return Plant.objects.get(pk=plant.pk)


def revised_observation(system: System, plant: Plant, revisions: int) -> list[int]:
    """One observed interval and its revisions, oldest first; each supersedes the one before."""
    start = local_day_bounds(NOW.date() - timedelta(days=2), system.region.timezone)[0]
    write(system, plant, [edit(start, 1)])
    chain = [ProductionObservation.objects.get(plant=plant, starts_at=start).pk]
    for energy in range(2, revisions + 2):
        write(system, plant, [edit(start, energy, revision_id=chain[-1])])
        chain.append(ProductionObservation.objects.get(supersedes_id=chain[-1]).pk)
    return chain


def remaining_purge_work() -> int:
    """Purged rows plus the references the purge clears; every purge statement lowers it."""
    rows: int = sum(apps.get_model(label)._default_manager.count() for label in PURGED)
    links = (
        OutboundMail.objects.filter(Q(audit_event__isnull=False) | Q(plant__isnull=False)).count()
        + Plant.objects.filter(current_configuration__isnull=False).count()
    )
    return rows + links
