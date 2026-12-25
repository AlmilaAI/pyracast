from datetime import timedelta

from django.apps import apps
from django.db.models import Q

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import OutboundMail
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import RequestAttempt
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Values
from pyracast.plants.models import CalibrationRun, Plant, PlantConfiguration, ProductionObservation
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.domain import NOW, System
from tests.support.production_changes import edit, write
from tests.support.provider_rows import ProviderSystem

# Deleted by name in `pyracast.trash`.
PURGED = frozenset(
    {
        "change_requests.ChangeRequest",
        "change_requests.IncidentChange",
        "change_requests.ProductionChangeItem",
        "connections.SiteBinding",
        "forecasts.CollectionJob",
        "forecasts.ForecastResult",
        "forecasts.ForecastSnapshot",
        "forecasts.HistoricalReferenceImport",
        "forecasts.ReferenceCapacityNormalization",
        "incidents.IncidentRevision",
        "incidents.OpenLossAnswer",
        "incidents.OutageCandidate",
        "incidents.OutageCandidateEvidence",
        "incidents.OutageDetectionScan",
        "incidents.OutageReferenceDecision",
        "incidents.PlantIncident",
        "incidents.StopDecision",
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
        "method_forecasts.MethodCheck",
        "method_forecasts.MethodSlotJob",
        "method_forecasts.RetrospectiveRequest",
        "method_forecasts.RetrospectiveUnit",
        "notifications.DeliveryRecipient",
        "notifications.NotificationDelivery",
        "notifications.ReminderMemberRole",
        "notifications.ReminderRecipient",
        "notifications.ReminderRecipientTie",
        "notifications.ReminderSchedule",
        "plants.CalibrationActivation",
        "plants.CalibrationRun",
        "plants.ForecastIssuance",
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
        "plants.PlantConsumptionSite",
        "plants.PlantEvent",
        "plants.PlantMethodFacts",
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
        "plants.PublishedSeries",
        "regions.AuditEvent",
        "regions.Region",
        "regions.RegionLocationChangeRequest",
    }
)
# Retain quota, delivery outcomes and what companies were sent after clearing private references.
DETACHED = frozenset(
    {
        "forecasts.RequestAttempt",
        "notifications.OutboundMail",
        "outreach.Comparison",
        "outreach.Offer",
        "outreach.Invoice",
        # They reach the plant only through the comparison, which stays without its hourly values.
        "outreach.OutreachMail",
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


def provider_sibling(system: ProviderSystem) -> tuple[Region, SiteBinding]:
    region = sibling(system)
    binding = SiteBinding.objects.get(pk=system.binding.pk)
    binding.pk = None
    binding.region = region
    binding.region_revision = region.revision
    binding.latitude = region.latitude
    binding.longitude = region.longitude
    binding.timezone = region.timezone
    binding.save()
    region.approved_binding = binding
    region.save(update_fields=("approved_binding",))
    return region, binding


def _plant_in(system: System, region: Region) -> Plant:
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
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        created_at=NOW - timedelta(days=100)
    )
    return Plant.objects.get(pk=plant.pk)


def sibling_plant(system: System) -> Plant:
    return _plant_in(system, sibling(system))


def provider_sibling_plant(system: ProviderSystem) -> Plant:
    region, binding = provider_sibling(system)
    plant = _plant_in(system, region)
    PlantConfiguration.objects.filter(plant=plant).update(binding=binding)
    plant.refresh_from_db()
    return plant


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
        RequestAttempt.objects.filter(Q(binding__isnull=False) | Q(job__isnull=False)).count()
        + OutboundMail.objects.filter(Q(audit_event__isnull=False) | Q(plant__isnull=False)).count()
        + Plant.objects.filter(current_configuration__isnull=False).count()
        + Region.objects.filter(approved_binding__isnull=False).count()
        + CalibrationRun.objects.filter(comparison_activation__isnull=False).count()
    )
    return rows + links
