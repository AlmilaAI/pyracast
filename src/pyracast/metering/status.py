from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import (
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.epias import TIMEZONE
from pyracast.metering.collection_models import (
    RESPONSE_FAULTS,
    MeterIncident,
    MeterRequirement,
    MeterSubscription,
)
from pyracast.metering.market_calendar import (
    GIVEN_DAY_HOURS,
    SILENT_METER_DAYS,
    newest_due_meter_day,
    prior_day,
)
from pyracast.metering.market_priority import connected_plants, eligible_meter_jobs
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    OfficialScheduleJob,
    carries_hours,
)
from pyracast.metering.official_schedule_precedence import preferred_schedule_mappings
from pyracast.metering.official_schedule_scheduler import eligible_collection_mappings
from pyracast.metering.subscriptions import matches, private_start
from pyracast.plants.measurements import effective_connection_snapshots
from pyracast.plants.models import MeasurementBasis, Plant, PlantCapacity
from pyracast.plants.operations import configuration_is_current
from pyracast.provider_readings import decode_provider_hour
from pyracast.regions.models import RegionStatus


@dataclass(frozen=True, slots=True)
class ProductionSource:
    connected: bool
    update_failed: bool = False


def production_source(plant_id: int, *, access: WorkspaceAccess) -> ProductionSource:
    plant = (
        Plant.objects.active().select_related("region", "current_configuration").get(pk=plant_id)
    )
    authorize(access, plant.region.tenant_id)
    connection = EpiasConnection.objects.filter(plant=plant, enabled=True).first()
    if connection is None:
        return ProductionSource(connected=False)
    configuration = plant.current_configuration
    if configuration is None or not configuration_is_current(configuration):
        return ProductionSource(connected=True)
    now = timezone.now()
    yesterday = now.astimezone(TIMEZONE).date() - timedelta(days=1)
    sub = (
        MeterSubscription.objects.select_related("collection")
        .filter(
            connection=connection,
            active=True,
            entered_at__lte=now,
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
        )
        .first()
    )
    if (
        configuration.measurement_basis != MeasurementBasis.NET_EXPORT
        or sub is None
        or not matches(sub, connection)
        or yesterday < private_start(sub, configuration).astimezone(TIMEZONE).date()
    ):
        return ProductionSource(connected=True)
    latest = (
        MeterRequirement.objects.filter(
            period__collection=sub.collection,
            period__period_start=yesterday,
            scheduled_for__gte=datetime.combine(
                sub.entry_market_day, datetime.min.time(), TIMEZONE
            ),
            scheduled_for__lte=now,
        )
        .exclude(status="superseded")
        .order_by("-scheduled_for", "-pk")
        .first()
    )
    private = (
        EpiasCollectionJob.objects.filter(
            subscription=sub,
            connection=connection,
            configuration=configuration,
            connection_revision=connection.revision,
            source_kind=sub.source_kind,
            target_date=yesterday,
            provider_plant__id=connection.provider_plant_id,
            provider_plant__eic=connection.eic,
        )
        .exclude(status=EpiasJobStatus.SUPERSEDED)
        .order_by("-scheduled_for", "-pk")
        .first()
    )
    return ProductionSource(
        connected=True,
        update_failed=bool(
            (latest and latest.status == "failed")
            or (private and private.status == EpiasJobStatus.FAILED)
        ),
    )


def connection_reading_days(connection: EpiasConnection, now: datetime) -> set[date]:
    configuration = connection.plant.current_configuration
    if configuration is None:
        return set()
    snapshots = effective_connection_snapshots(connection, configuration, now)
    zone = ZoneInfo(configuration.timezone)
    days: set[date] = set()
    for snapshot in snapshots:
        for row in snapshot.readings:
            reading = decode_provider_hour(row, snapshot.target_date, TIMEZONE)
            if reading is not None and reading.end <= now:
                day = reading.start.astimezone(zone).date()
                if day >= configuration.production_start:
                    days.add(day)
    return days


def failed_meter_jobs() -> QuerySet[EpiasCollectionJob]:
    """A plant's own meter readings that ended without an answer and were not read since."""
    period_end = Coalesce("period_end_day", "target_date")
    later_success = EpiasCollectionJob.objects.annotate(period_end=period_end).filter(
        status=EpiasJobStatus.SUCCEEDED,
        connection_id=OuterRef("connection_id"),
        source_kind=OuterRef("source_kind"),
        target_date=OuterRef("target_date"),
        period_end=OuterRef("period_end"),
        attempt_ended_at__gt=OuterRef("attempt_ended_at"),
    )
    return (
        eligible_meter_jobs()
        .annotate(period_end=period_end)
        .filter(status=EpiasJobStatus.FAILED)
        .exclude(Exists(later_success))
    )


def _unread_meter_jobs() -> QuerySet[EpiasCollectionJob]:
    """Those that got an answer nobody could use."""
    return failed_meter_jobs().filter(last_error=EpiasJobError.RESPONSE_CHANGED)


def _response_fault_plants() -> QuerySet[MeterSubscription]:
    """The plants of shared feeds whose open incident is an unusable answer."""
    return MeterSubscription.objects.filter(
        active=True,
        connection__enabled=True,
        collection__meterincident__resolved_at__isnull=True,
        collection__meterincident__fault_kind__in=RESPONSE_FAULTS,
    )


def regions_with_changed_market_responses() -> QuerySet[EpiasCollectionJob, int]:
    meters = _unread_meter_jobs().values_list("plant__region_id", flat=True)
    return meters.union(_response_fault_plants().values_list("plant__region_id", flat=True))


def unread_market_days(plant_id: int) -> list[tuple[date, date]]:
    """The periods whose answer could not be used, of the plant's own readings and
    of its shared feeds' open incidents."""
    own = _unread_meter_jobs().filter(plant_id=plant_id)
    # One filter call, so that every condition holds for the same subscription and incident.
    shared = MeterIncident.objects.filter(
        resolved_at=None,
        fault_kind__in=RESPONSE_FAULTS,
        period__isnull=False,
        collection__metersubscription__plant_id=plant_id,
        collection__metersubscription__active=True,
        collection__metersubscription__connection__enabled=True,
    )
    days = {
        (first, last or first) for first, last in own.values_list("target_date", "period_end_day")
    }
    days.update(shared.values_list("period__period_start", "period__period_end"))
    return sorted(days)


def _first_awaited_day(now: datetime) -> date:
    return prior_day(newest_due_meter_day(now), SILENT_METER_DAYS - 1)


def _awaited_meters(first_day: date) -> QuerySet[EpiasConnection]:
    connected_before = EpiasConnectionRevision.objects.filter(
        connection_id=OuterRef("pk"),
        revision=OuterRef("revision"),
        connected_at__lt=datetime.combine(first_day, time.min, TIMEZONE),
    )
    return connected_plants().filter(
        Exists(connected_before),
        plant__region__status=RegionStatus.APPROVED,
        plant__current_configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
        plant__current_configuration__production_start__lte=first_day,
    )


def _given_days() -> QuerySet[EpiasSnapshot]:
    return EpiasSnapshot.objects.filter(
        Q(complete=True) | carries_hours(GIVEN_DAY_HOURS),
        connection_id=OuterRef("pk"),
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
    )


def _silent_meters(now: datetime) -> QuerySet[EpiasConnection]:
    first_day = _first_awaited_day(now)
    return _awaited_meters(first_day).filter(
        ~Exists(_given_days().filter(target_date__gte=first_day))
    )


def regions_with_silent_meters(now: datetime) -> QuerySet[EpiasConnection, int]:
    """Connected plants for which none of the last days that are due came."""
    return _silent_meters(now).values_list("plant__region_id", flat=True)


@dataclass(frozen=True, slots=True)
class MeterSilence:
    """The last day each silent plant's region got, beside the plants whose days still come."""

    last_days: Mapping[int, date | None]
    giving: int


def meter_silence(now: datetime) -> MeterSilence:
    last_day = _given_days().order_by("-target_date").values("target_date")[:1]
    last_days = dict(
        _silent_meters(now)
        .annotate(last_day=Subquery(last_day))
        .values_list("plant__region_id", "last_day")
    )
    awaited = _awaited_meters(_first_awaited_day(now)).count()
    return MeterSilence(last_days, giving=awaited - len(last_days))


def regions_with_capacity_refused_official_schedules() -> QuerySet[OfficialScheduleJob, int]:
    preferred = preferred_schedule_mappings(eligible_collection_mappings(), OuterRef("target_date"))
    latest = PlantCapacity.objects.filter(plant_id=OuterRef("mapping__plant_id")).order_by(
        "-revision"
    )
    return OfficialScheduleJob.objects.filter(
        Exists(preferred.filter(pk=OuterRef("mapping_id"))),
        capacity_refused_at__isnull=False,
        capacity_refused_configuration_id=F("mapping__plant__current_configuration_id"),
        capacity_refused_capacity_id=latest.values("pk")[:1],
    ).values_list("mapping__plant__region_id", flat=True)
