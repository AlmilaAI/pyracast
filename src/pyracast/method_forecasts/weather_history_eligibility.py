from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial, reduce
from operator import or_
from threading import Lock
from typing import cast
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Max, OuterRef, Q, QuerySet, Subquery

from pyracast.errors import DomainError
from pyracast.hosted_weather.points import rounded_point
from pyracast.incidents.evidence import select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.metering.jobs import job_collects_current_meter
from pyracast.metering.meter_periods import settlement_connections
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    EpiasSourceKind,
    MeterWithdrawal,
)
from pyracast.openmeteo.series import Point
from pyracast.plants.capacity import Row, check_rows, plant_capacity
from pyracast.plants.layout import method_serves_plant, method_serves_rows
from pyracast.plants.measurements import (
    current_meter_publications,
    select_plant_meter,
    unbound_observation_floors,
)
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantSubmission,
)
from pyracast.plants.observations import manual_observation_scope, observation_heads
from pyracast.regions.models import Region, RegionStatus
from pyracast.update_clock import qualified_zone

from .inputs import latest_site_facts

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
    has_live_observation: bool = False

    @property
    def has_evidence(self) -> bool:
        return self.has_live_observation or bool(self.expected)


@dataclass(frozen=True, slots=True)
class MeterEvidenceWindow:
    configuration_id: int | None
    measurement_basis: str
    code_run: int
    first: date
    today: date
    start: datetime
    end: datetime


type ManualWindow = tuple[int, HistorySite, int, tuple[int, ...]]
_manual_day_cache: OrderedDict[ManualWindow, frozenset[date]] = OrderedDict()
_manual_day_cache_lock = Lock()


def method_served_at_approved_location(plant: Plant, region: Region) -> bool:
    configuration = plant.current_configuration
    return bool(
        configuration
        and region.status == RegionStatus.APPROVED
        and region.approved_revision == region.revision
        and configuration.region_revision == region.revision
        and method_serves_plant(plant)
    )


def history_capacity(
    plant: Plant, today: date, record: PlantSubmission | PlantConfiguration
) -> tuple[int, tuple[Row, ...]] | None:
    try:
        revision, rows = plant_capacity(plant)
        check_rows(rows, today, record.production_start)
    except PlantCapacity.DoesNotExist, DomainError:
        return None
    if not method_serves_rows(rows, record.measurement_basis):
        return None
    return revision, rows


def initial_history_start(plant: Plant, now: datetime, zone: ZoneInfo) -> date:
    approved = max(plant.region.approved_at or now, plant.created_at)
    return approved.astimezone(zone).date() - ANNUAL_WINDOW


def history_site(
    plant: Plant,
    now: datetime,
    *,
    first_floor: date | None = None,
    approval: PlantSubmission | PlantConfiguration | None = None,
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
    capacity = history_capacity(plant, today, record)
    if capacity is None:
        return None
    revision, rows = capacity
    facts = latest_site_facts(plant.pk, region)
    if facts is not None and (facts.latitude, facts.longitude) != (
        region.latitude,
        region.longitude,
    ):
        facts = None
    boundary = facts.history_from if facts else initial_history_start(plant, now, zone)
    first = max(boundary, record.production_start, rows[0].first_day, first_floor or date.min)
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


def _job_days(
    windows: Mapping[int, MeterEvidenceWindow],
    links: Mapping[int, tuple[EpiasConnection, int]],
    now: datetime,
) -> dict[int, set[date]]:
    measured = Q()
    collecting = Q()
    days: dict[int, set[date]] = {}
    for plant_id, (link, period_start) in links.items():
        site = windows[plant_id]
        if site.configuration_id is None or site.measurement_basis != MeasurementBasis.NET_EXPORT:
            continue
        days[link.pk] = set()
        measured |= Q(
            connection=link,
            job__plant_id=link.plant_id,
            configuration_id=site.configuration_id,
            job__connection_revision__range=(period_start, link.revision),
            target_date__range=(site.first, site.today),
        )
        eligible = Q(
            Q(target_date__gte=site.first) | Q(period_end_day__gte=site.first),
            connection=link,
            connection_revision=link.revision,
            configuration_id=site.configuration_id,
            target_date__lte=site.today,
        )
        if link.settlement_plant_id is None:
            eligible &= Q(source_kind=EpiasSourceKind.REALTIME_GENERATION)
        collecting |= eligible
    if not days:
        return days
    # Publication closes the job atomically. Read open jobs first so a commit between
    # these two statements cannot hide both the delivery and its complete publication.
    jobs = EpiasCollectionJob.objects.filter(
        collecting, status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
    )
    by_connection = {link.pk: link for link, _ in links.values()}
    eligible_settlements = set(
        settlement_connections().filter(pk__in=by_connection).values_list("pk", flat=True)
    )
    for job in jobs:
        link = by_connection[job.connection_id]
        site = windows[link.plant_id]
        if job_collects_current_meter(job, link, eligible_settlements=eligible_settlements):
            first = max(site.first, job.target_date)
            end = (
                job.period_end_day
                if job.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
                else None
            )
            last = min(site.today, end or job.target_date)
            days[link.pk].update(first + offset * DAY for offset in range((last - first).days + 1))
    complete = list(
        current_meter_publications(now)
        .filter(measured, complete=True)
        .values_list("connection_id", "target_date", "meter_publication_id")
        .distinct()
    )
    notices = MeterWithdrawal.by_publication({pk for _, _, pk in complete if pk is not None}, now)
    for connection_id, day, publication in complete:
        if not any(w.overlaps_day(day) for w in notices.get(publication or 0, [])):
            days[connection_id].add(day)
    return days


def with_meter_period(plants: QuerySet[Plant]) -> QuerySet[Plant]:
    revision = EpiasConnectionRevision.objects.filter(
        connection_id=OuterRef("epiasconnection__pk"),
        revision=OuterRef("epiasconnection__revision"),
    )
    return plants.select_related("epiasconnection").annotate(
        period_start=Subquery(revision.values("meter_period_start")[:1])
    )


def batched_meter_evidence(
    windows: Mapping[int, MeterEvidenceWindow], now: datetime, plants: Mapping[int, Plant]
) -> dict[int, MeterEvidence]:
    if not windows:
        return {}
    floors = unbound_observation_floors([pk for pk, w in windows.items() if w.code_run > 1], now)
    scope = reduce(
        or_,
        (
            manual_observation_scope(
                pk, w.measurement_basis, w.code_run, unbound_floor=floors.get(pk)
            )
            & Q(starts_at__lt=w.end, ends_at__gt=w.start)
            for pk, w in windows.items()
        ),
    )
    heads = (
        observation_heads(cutoff=now)
        .filter(scope, ends_at__lte=now)
        .values("plant_id")
        .annotate(latest=Max("pk"), live=Max("pk", filter=Q(is_reverted=False)))
    )
    observations = {row["plant_id"]: (row["latest"], row["live"] is not None) for row in heads}
    links: dict[int, tuple[EpiasConnection, int]] = {}
    for pk in windows:
        plant = plants[pk]
        link = getattr(plant, "epiasconnection", None)
        if link is not None and link.enabled:
            links[pk] = link, getattr(plant, "period_start", None) or link.revision
    days = _job_days(windows, links, now)
    result = {}
    for pk in windows:
        observation, live = observations.get(pk, (None, False))
        link = links[pk][0] if pk in links else None
        result[pk] = MeterEvidence(
            frozenset(days.get(link.pk, ())) if link else frozenset(),
            link.revision if link else None,
            (link.provider_plant_id, link.settlement_plant_id, link.eic) if link else None,
            observation,
            (),
            live,
        )
    return result


def _meter_bounds(site: HistorySite) -> tuple[datetime, datetime]:
    start, _ = local_day_bounds(site.first, site.zone.key)
    _, end = local_day_bounds(site.today, site.zone.key)
    return start.astimezone(UTC), end.astimezone(UTC)


def meter_evidence(plant: Plant, site: HistorySite, now: datetime) -> MeterEvidence:
    start, end = _meter_bounds(site)
    window = MeterEvidenceWindow(
        site.configuration_id,
        site.measurement_basis,
        site.code_run,
        site.first,
        site.today,
        start,
        end,
    )
    source = with_meter_period(Plant.objects.all()).get(pk=plant.pk)
    evidence = batched_meter_evidence({plant.pk: window}, now, {plant.pk: source})[plant.pk]
    if evidence.observation_id is None:
        return evidence
    incidents = select_incidents(plant.pk, start, end, now)
    return replace(evidence, incident_revisions=tuple(sorted(row.revision_id for row in incidents)))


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
