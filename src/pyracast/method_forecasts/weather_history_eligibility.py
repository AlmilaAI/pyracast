from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial, reduce
from operator import or_
from threading import Lock
from typing import cast
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q

from pyracast.errors import DomainError
from pyracast.hosted_weather.points import rounded_point
from pyracast.incidents.evidence import select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.metering.jobs import job_collects_current_meter
from pyracast.metering.meter_periods import meter_period_jobs
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.openmeteo.series import Point
from pyracast.plants.capacity import check_rows, plant_capacity
from pyracast.plants.layout import method_serves_rows
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantSubmission,
)
from pyracast.plants.observations import manual_observation_scope, observation_heads
from pyracast.update_clock import qualified_zone

from .inputs import recorded_in_cell
from .operator import latest_recorded_facts, method_served_at_approved_location

DAY = timedelta(days=1)
ANNUAL_WINDOW = 365 * DAY
MAX_CACHED_METER_WINDOWS = 128


@dataclass(frozen=True, slots=True)
class HistorySite:
    revision: int
    point: Point
    zone: ZoneInfo
    capacity_revision: int
    facts_revision: int | None
    configuration_id: int | None
    first: date
    today: date
    measurement_basis: str
    code_run: int = 0


@dataclass(frozen=True, slots=True)
class MeterEvidence:
    expected: frozenset[date]
    connection_revision: int | None
    source_identity: tuple[int, int | None, str] | None
    observation_id: int | None
    incident_revisions: tuple[int, ...]


type ManualWindow = tuple[int, HistorySite, int, tuple[int, ...]]
_manual_day_cache: OrderedDict[ManualWindow, frozenset[date]] = OrderedDict()
_manual_day_cache_lock = Lock()


def history_site(
    plant: Plant,
    now: datetime,
    *,
    approval: PlantSubmission | PlantConfiguration | None = None,
    through: datetime | None = None,
) -> HistorySite | None:
    region = plant.region
    if region.deleted_at is not None or not qualified_zone(region.timezone):
        return None
    if approval is not None:
        record: PlantSubmission | PlantConfiguration = approval
    else:
        if not method_served_at_approved_location(plant, region):
            return None
        record = cast(PlantConfiguration, plant.current_configuration)
    if isinstance(record, PlantConfiguration) and record.timezone != region.timezone:
        return None
    zone = ZoneInfo(region.timezone)
    today = now.astimezone(zone).date()
    try:
        revision, rows = plant_capacity(plant)
        check_rows(rows, today, record.production_start)
    except PlantCapacity.DoesNotExist, DomainError:
        return None
    if not method_serves_rows(rows, record.measurement_basis):
        return None
    horizon_day = through.astimezone(zone).date() if through is not None else today
    first = max(horizon_day - ANNUAL_WINDOW, record.production_start, rows[0].first_day)
    facts = latest_recorded_facts(plant)
    if facts is not None and recorded_in_cell(facts, region.latitude, region.longitude):
        first = max(first, facts.history_from)
    code_run = (
        record.code_run
        if isinstance(record, PlantConfiguration)
        else (
            plant.current_configuration.code_run if plant.current_configuration is not None else 0
        )
    )
    return HistorySite(
        region.revision,
        rounded_point(region.latitude, region.longitude),
        zone,
        revision,
        facts.revision if facts is not None else None,
        record.pk if isinstance(record, PlantConfiguration) else plant.current_configuration_id,
        first,
        today,
        record.measurement_basis,
        code_run,
    )


def _connection(plant: Plant) -> EpiasConnection | None:
    result = EpiasConnection.objects.filter(plant=plant, enabled=True).first()
    if result is not None:
        result.plant = plant
    return result


def _job_days(link: EpiasConnection, site: HistorySite) -> frozenset[date]:
    """Days the meter period measured completely, and the days open work of the current
    activation is collecting."""
    if site.configuration_id is None or site.measurement_basis != MeasurementBasis.NET_EXPORT:
        return frozenset()
    period = EpiasCollectionJob.objects.filter(
        meter_period_jobs(link), configuration_id=site.configuration_id
    )
    provider_ids = {EpiasSourceKind.REALTIME_GENERATION: link.provider_plant_id}
    if link.settlement_plant_id is not None:
        provider_ids[EpiasSourceKind.SETTLEMENT_INJECTION] = link.settlement_plant_id
    measured = EpiasSnapshot.objects.filter(
        reduce(
            or_,
            (
                Q(
                    source_kind=kind,
                    provider_plant__id=provider_id,
                    job__provider_plant__id=provider_id,
                )
                for kind, provider_id in provider_ids.items()
            ),
        ),
        job__in=period.values("pk"),
        complete=True,
        provider_plant__eic=link.eic,
        job__provider_plant__eic=link.eic,
        target_date__gte=site.first,
        target_date__lte=site.today,
    ).values_list("target_date", flat=True)
    jobs = period.filter(
        Q(target_date__gte=site.first) | Q(period_end_day__gte=site.first),
        connection_revision=link.revision,
        target_date__lte=site.today,
        status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING),
    ).only(
        "source_kind",
        "provider_plant",
        "target_date",
        "period_end_day",
        "connection_revision",
        "configuration_id",
    )
    days: set[date] = set(measured)
    for job in jobs:
        if job_collects_current_meter(job, link):
            first = max(site.first, job.target_date)
            period_end = (
                job.period_end_day
                if job.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
                else None
            )
            last = min(site.today, period_end or job.target_date)
            days.update(first + offset * DAY for offset in range((last - first).days + 1))
    return frozenset(days)


def _meter_bounds(site: HistorySite) -> tuple[datetime, datetime]:
    start, _ = local_day_bounds(site.first, site.zone.key)
    _, end = local_day_bounds(site.today, site.zone.key)
    return start.astimezone(UTC), end.astimezone(UTC)


def meter_evidence(plant: Plant, site: HistorySite, now: datetime) -> MeterEvidence:
    start, end = _meter_bounds(site)
    observation = (
        observation_heads(cutoff=now)
        .filter(
            manual_observation_scope(plant.pk, site.measurement_basis, site.code_run),
            starts_at__lt=end,
            ends_at__gt=start,
            ends_at__lte=now,
        )
        .order_by("-pk")
        .values_list("pk", flat=True)
        .first()
    )
    incidents = (
        tuple(
            sorted(revision.revision_id for revision in select_incidents(plant.pk, start, end, now))
        )
        if observation is not None
        else ()
    )
    link = _connection(plant)
    if link is None:
        return MeterEvidence(frozenset(), None, None, observation, incidents)
    return MeterEvidence(
        _job_days(link, site),
        link.revision,
        (link.provider_plant_id, link.settlement_plant_id, link.eic),
        observation,
        incidents,
    )


def manual_days(
    plant: Plant, site: HistorySite, evidence: MeterEvidence, now: datetime
) -> frozenset[date]:
    if evidence.observation_id is None:
        return frozenset()
    start, end = _meter_bounds(site)
    rows, _ = select_plant_meter(
        plant,
        start,
        end,
        now,
        measurement_basis=site.measurement_basis,
        snapshot_ids=[],
    )
    return frozenset(row.starts_at.astimezone(site.zone).date() for row in rows)


def _remember_manual_days(window: ManualWindow, days: frozenset[date]) -> None:
    with _manual_day_cache_lock:
        _manual_day_cache[window] = days
        _manual_day_cache.move_to_end(window)
        if len(_manual_day_cache) > MAX_CACHED_METER_WINDOWS:
            _manual_day_cache.popitem(last=False)


def memoized_manual_days(
    plant: Plant, site: HistorySite, evidence: MeterEvidence, now: datetime, *, remember: bool
) -> frozenset[date]:
    if evidence.observation_id is None:
        return frozenset()
    window = (plant.pk, site, evidence.observation_id, evidence.incident_revisions)
    with _manual_day_cache_lock:
        if (days := _manual_day_cache.get(window)) is not None:
            _manual_day_cache.move_to_end(window)
            return days
    days = manual_days(plant, site, evidence, now)
    if remember:
        transaction.on_commit(partial(_remember_manual_days, window, days))
    return days
