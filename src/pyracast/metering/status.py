from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.db.models import (
    Count,
    DateField,
    Exists,
    ExpressionWrapper,
    Max,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Value,
)
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from pyracast.accounts.authorization import Platform, WorkspaceAccess, authorize, platform_actor
from pyracast.epias import TIMEZONE
from pyracast.metering.market_priority import eligible_meter_jobs
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasHealth,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    EpiasState,
    MeterWithdrawal,
    OfficialScheduleJob,
)
from pyracast.metering.official_schedule_precedence import preferred_schedule_mappings
from pyracast.metering.official_schedule_scheduler import eligible_collection_mappings
from pyracast.plants.models import Plant
from pyracast.plants.operations import configuration_is_current
from pyracast.provider_readings import decode_provider_reading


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
    previous_market_day = ExpressionWrapper(
        TruncDate("scheduled_for", tzinfo=TIMEZONE) - Value(1), output_field=DateField()
    )
    status = (
        EpiasCollectionJob.objects.filter(
            connection=connection,
            configuration=configuration,
            connection_revision=connection.revision,
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            provider_plant__id=connection.provider_plant_id,
            provider_plant__eic=connection.eic,
            target_date=previous_market_day,
        )
        .exclude(status=EpiasJobStatus.SUPERSEDED)
        .order_by("-target_date", "-scheduled_for", "-pk")
        .values_list("status", flat=True)
        .first()
    )
    return ProductionSource(connected=True, update_failed=status == EpiasJobStatus.FAILED)


@dataclass(frozen=True)
class EpiasStatus:
    state: EpiasState
    connected: bool
    disconnected_at: datetime | None
    health: EpiasHealth | None
    complete_through: date | None
    failed_days: int
    provider_plant_id: int | None
    settlement_plant_id: int | None
    first_settlement_date: date | None
    last_settlement_date: date | None
    eic: str
    name: str
    last_success_at: datetime | None
    last_error: str
    pending_jobs: int
    archived_days: int


NEVER_CONNECTED = EpiasStatus(
    EpiasState.NEVER_CONNECTED,
    False,
    None,
    None,
    None,
    0,
    None,
    None,
    None,
    None,
    "",
    "",
    None,
    "",
    0,
    0,
)


def get_epias_status(plant_id: int, *, access: Platform) -> EpiasStatus:
    platform_actor(access)
    plant = Plant.objects.active().get(pk=plant_id)
    connection = EpiasConnection.objects.filter(plant=plant).first()
    return epias_connection_status(connection)


def _health(
    connection: EpiasConnection, jobs: QuerySet[EpiasCollectionJob], pending: int
) -> tuple[EpiasHealth | None, int]:
    """The newest nightly batch decides once nothing waits for a worker."""
    if not connection.enabled:
        return None, 0
    batch = jobs.aggregate(scheduled=Max("scheduled_for"))["scheduled"]
    if pending or batch is None:
        return EpiasHealth.COLLECTING, 0
    outcome = jobs.filter(scheduled_for=batch).aggregate(
        failed=Count("target_date", filter=Q(status=EpiasJobStatus.FAILED), distinct=True),
        waiting=Count("pk", filter=Q(status=EpiasJobStatus.AWAITING_PUBLICATION)),
    )
    if outcome["failed"]:
        return EpiasHealth.NEEDS_ATTENTION, outcome["failed"]
    if outcome["waiting"]:
        return EpiasHealth.WAITING_FOR_PUBLICATION, 0
    return EpiasHealth.UP_TO_DATE, 0


def epias_connection_status(connection: EpiasConnection | None) -> EpiasStatus:
    if connection is None:
        return NEVER_CONNECTED
    jobs = EpiasCollectionJob.objects.filter(connection=connection)
    snapshots = EpiasSnapshot.objects.filter(_source_identity(connection), connection=connection)
    populated = snapshots.exclude(readings=[])
    notices = MeterWithdrawal.by_publication(
        populated.values_list("meter_publication_id", flat=True), timezone.now()
    )
    incomplete = set()
    empty = set()
    for snapshot in populated.filter(meter_publication_id__in=notices).only(
        "meter_publication_id", "readings", "target_date"
    ):
        excluded = notices[snapshot.meter_publication_id or 0]
        if any(w.overlaps_day(snapshot.target_date) for w in excluded):
            incomplete.add(snapshot.pk)
            if not any(
                (hour := decode_provider_reading(row))
                and not any(w.overlaps(hour.start, hour.end) for w in excluded)
                for row in snapshot.readings
            ):
                empty.add(snapshot.pk)
    populated = populated.exclude(pk__in=empty)
    dates = populated.aggregate(
        first=Min("target_date", filter=Q(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION)),
        last=Max("target_date", filter=Q(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION)),
        complete_through=Max(
            "target_date",
            filter=Q(source_kind=EpiasSourceKind.REALTIME_GENERATION, complete=True)
            & ~Q(pk__in=incomplete),
        ),
    )
    latest = populated.order_by("-available_at", "-pk").first()
    last_job = jobs.order_by("-scheduled_for", "-pk").first()
    pending = jobs.filter(status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)).count()
    health, failed_days = _health(connection, jobs, pending)
    return EpiasStatus(
        state=EpiasState.CONNECTED if connection.enabled else EpiasState.DISCONNECTED,
        connected=connection.enabled,
        disconnected_at=None if connection.enabled else connection.updated_at,
        health=health,
        complete_through=dates["complete_through"],
        failed_days=failed_days,
        provider_plant_id=connection.provider_plant_id,
        settlement_plant_id=connection.settlement_plant_id,
        first_settlement_date=dates["first"],
        last_settlement_date=dates["last"],
        eic=connection.eic,
        name=connection.name,
        last_success_at=latest.available_at if latest else None,
        last_error=last_job.last_error if last_job else "",
        pending_jobs=pending,
        archived_days=populated.values("target_date").distinct().count(),
    )


def _source_identity(connection: EpiasConnection) -> Q:
    sources = Q(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        job__provider_plant__id=connection.provider_plant_id,
    )
    if connection.settlement_plant_id is not None:
        sources |= Q(
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            job__provider_plant__id=connection.settlement_plant_id,
        )
    return sources & Q(job__provider_plant__eic=connection.eic)


def connection_reading_days(connection: EpiasConnection, now: datetime) -> set[date]:
    configuration = connection.plant.current_configuration
    if configuration is None:
        return set()
    snapshots = EpiasSnapshot.objects.filter(
        _source_identity(connection),
        connection=connection,
        configuration=configuration,
        collected_at__lte=now,
        available_at__lte=now,
    ).exclude(Q(job__status=EpiasJobStatus.SUPERSEDED) | Q(readings=[]))
    notices = MeterWithdrawal.by_publication(
        snapshots.values_list("meter_publication_id", flat=True), now
    )
    zone = ZoneInfo(configuration.timezone)
    days: set[date] = set()
    for readings, publication in snapshots.values_list("readings", "meter_publication_id").iterator(
        chunk_size=100
    ):
        for row in readings:
            reading = decode_provider_reading(row)
            if (
                reading is not None
                and reading.start.tzinfo is not None
                and reading.end.tzinfo is not None
                and reading.start < reading.end <= now
                and not any(
                    w.overlaps(reading.start, reading.end)
                    for w in notices.get(publication or 0, [])
                )
            ):
                day = reading.start.astimezone(zone).date()
                if day >= configuration.production_start:
                    days.add(day)
    return days


def regions_with_changed_market_responses(since: datetime) -> QuerySet[EpiasCollectionJob, int]:
    """A meter period counts until a later attempt collects it; a plan day, in any job state,
    until it is stored (which clears `response_changed_at`) or another link takes the day over."""
    period_end = Coalesce("period_end_day", "target_date")
    later_success = EpiasCollectionJob.objects.annotate(period_end=period_end).filter(
        status=EpiasJobStatus.SUCCEEDED,
        connection_id=OuterRef("connection_id"),
        source_kind=OuterRef("source_kind"),
        target_date=OuterRef("target_date"),
        period_end=OuterRef("period_end"),
        attempt_ended_at__gt=OuterRef("attempt_ended_at"),
    )
    meters = (
        eligible_meter_jobs()
        .annotate(period_end=period_end)
        .filter(
            status=EpiasJobStatus.FAILED,
            last_error=EpiasJobError.RESPONSE_CHANGED,
            attempt_ended_at__gte=since,
        )
        .exclude(Exists(later_success))
        .values_list("plant__region_id", flat=True)
    )
    preferred = preferred_schedule_mappings(eligible_collection_mappings(), OuterRef("target_date"))
    plans = OfficialScheduleJob.objects.filter(
        Exists(preferred.filter(pk=OuterRef("mapping_id"))),
        response_changed_at__gte=since,
    ).values_list("mapping__plant__region_id", flat=True)
    return meters.union(plans)
