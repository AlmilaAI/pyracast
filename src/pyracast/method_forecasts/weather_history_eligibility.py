from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial, reduce
from operator import or_
from threading import Lock
from typing import cast
from zoneinfo import ZoneInfo

from django.db import connection, transaction
from django.db.models import Max, OuterRef, Q, QuerySet, Subquery

from pyracast.errors import DomainError
from pyracast.hosted_weather.points import rounded_point
from pyracast.incidents.evidence import select_incidents
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    READING_ROWS,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasSourceKind,
    MeterWithdrawal,
)
from pyracast.metering.subscriptions import DeliveryWindow, batched_expected_meter_delivery_days
from pyracast.openmeteo.series import Point
from pyracast.plants.capacity import Row, check_rows, local_day, plant_capacity
from pyracast.plants.layout import forecast_rows, method_serves_plant, method_serves_rows
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
    PlantSubmission,
)
from pyracast.plants.observations import manual_observation_scope, observation_heads
from pyracast.plants.past_start import back_to_learning, learning_start
from pyracast.regions.models import Region
from pyracast.regions.review import update_start
from pyracast.update_clock import qualified_zone

from .inputs import facts_that_begin_too_late, latest_site_facts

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


@dataclass(frozen=True, slots=True)
class MeterEvidence:
    expected: frozenset[date]
    connection_revision: int | None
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
        and region.is_approved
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
    if not method_serves_rows(forecast_rows(rows, today), record.measurement_basis):
        return None
    return revision, rows


def initial_history_start(plant: Plant, now: datetime, zone: ZoneInfo) -> date:
    approved = max(plant.region.approved_at or now, plant.created_at)
    return back_to_learning(approved.astimezone(zone).date() - ANNUAL_WINDOW)


def first_learnt_day(plant: Plant, today: date) -> date | None:
    region = plant.region
    start = update_start(region)
    record = plant.current_configuration
    if (
        start is None
        or record is None
        or record.region_revision != region.revision
        or record.timezone != region.timezone
    ):
        return None
    capacity = history_capacity(plant, today, record)
    if capacity is None:
        return None
    _, rows = capacity
    approved = local_day(max(start, plant.created_at), region.timezone)
    return max(
        back_to_learning(approved - ANNUAL_WINDOW), record.production_start, rows[0].first_day
    )


def earlier_start(plant: Plant, facts: PlantMethodFacts, today: date) -> date | None:
    """From when the plant can learn, where its facts begin later than they have to."""
    if not facts_that_begin_too_late(learning_start()).filter(pk=facts.pk).exists():
        return None
    first = first_learnt_day(plant, today)
    return first if first is not None and first < facts.history_from else None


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
    )


def _complete_snapshot_days(
    requested: Mapping[int, DeliveryWindow],
    links: Mapping[int, tuple[EpiasConnection, int]],
    now: datetime,
) -> list[tuple[int, date, int | None]]:
    plant_ids: list[int] = []
    connection_ids: list[int] = []
    configuration_ids: list[int] = []
    first_revisions: list[int] = []
    last_revisions: list[int] = []
    first_days: list[date] = []
    last_days: list[date] = []
    for plant_id, window in requested.items():
        link, period_start = links[plant_id]
        plant_ids.append(link.plant_id)
        connection_ids.append(link.pk)
        configuration_ids.append(window.configuration_id)
        first_revisions.append(period_start)
        last_revisions.append(link.revision)
        first_days.append(window.first)
        last_days.append(window.last)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH scoped_windows AS MATERIALIZED (
                SELECT
                    w.plant_id,
                    w.connection_id,
                    w.configuration_id,
                    GREATEST(
                        w.first_revision, COALESCE(r.meter_period_start, c.revision)
                    ) AS period_start,
                    LEAST(w.last_revision, c.revision) AS period_end,
                    w.first_day,
                    w.last_day,
                    to_jsonb(c.eic) AS expected_eic,
                    to_jsonb(c.provider_plant_id) AS realtime_id,
                    CASE WHEN c.settlement_plant_id IS NOT NULL
                         THEN to_jsonb(c.settlement_plant_id)
                    END AS settlement_id
                FROM unnest(
                    %s::bigint[],
                    %s::bigint[],
                    %s::bigint[],
                    %s::integer[],
                    %s::integer[],
                    %s::date[],
                    %s::date[]
                ) AS w(
                    plant_id,
                    connection_id,
                    configuration_id,
                    first_revision,
                    last_revision,
                    first_day,
                    last_day
                )
                JOIN metering_epiasconnection c
                  ON c.id = w.connection_id AND c.enabled
                LEFT JOIN metering_epiasconnectionrevision r
                  ON r.connection_id = c.id AND r.revision = c.revision
            )
            SELECT DISTINCT s.connection_id, s.target_date, s.meter_publication_id
            FROM scoped_windows w
            JOIN metering_epiassnapshot s
              ON s.connection_id = w.connection_id
             AND s.configuration_id = w.configuration_id
             AND s.target_date BETWEEN w.first_day AND w.last_day
             AND s.available_at <= %s
            JOIN metering_epiascollectionjob j
              ON j.id = s.job_id
            WHERE s.complete
              AND s.collected_at <= %s
              AND s.normalization_policy = %s
              AND j.plant_id = w.plant_id
              AND j.connection_id = s.connection_id
              AND j.configuration_id = s.configuration_id
              AND j.source_kind = s.source_kind
              AND j.connection_revision BETWEEN w.period_start AND w.period_end
              AND s.provider_plant -> 'eic' = w.expected_eic
              AND j.provider_plant -> 'eic' = w.expected_eic
              AND (
                  (
                      s.source_kind = %s
                      AND s.provider_plant -> 'id' = w.realtime_id
                      AND j.provider_plant -> 'id' = w.realtime_id
                  )
                  OR (
                      s.source_kind = %s
                      AND w.settlement_id IS NOT NULL
                      AND s.provider_plant -> 'id' = w.settlement_id
                      AND j.provider_plant -> 'id' = w.settlement_id
                  )
              )
              AND jsonb_path_exists(s.readings, %s::jsonpath, '{}', true)
            """,
            (
                plant_ids,
                connection_ids,
                configuration_ids,
                first_revisions,
                last_revisions,
                first_days,
                last_days,
                now,
                now,
                "hour-start-istanbul-v1",
                EpiasSourceKind.REALTIME_GENERATION,
                EpiasSourceKind.SETTLEMENT_INJECTION,
                READING_ROWS,
            ),
        )
        return cast(list[tuple[int, date, int | None]], cursor.fetchall())


def _job_days(
    windows: Mapping[int, MeterEvidenceWindow],
    links: Mapping[int, tuple[EpiasConnection, int]],
    now: datetime,
) -> dict[int, set[date]]:
    requested: dict[int, DeliveryWindow] = {}
    for plant_id, (_, _) in links.items():
        site = windows[plant_id]
        if site.configuration_id is None or site.measurement_basis != MeasurementBasis.NET_EXPORT:
            continue
        requested[plant_id] = DeliveryWindow(site.configuration_id, site.first, site.today)
    days = batched_expected_meter_delivery_days(requested, links, now)
    if not days:
        return days
    complete = _complete_snapshot_days(requested, links, now)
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
    scope = reduce(
        or_,
        (
            manual_observation_scope(pk, w.measurement_basis)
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
            expected=frozenset(days.get(link.pk, ())) if link else frozenset(),
            connection_revision=link.revision if link else None,
            observation_id=observation,
            incident_revisions=(),
            has_live_observation=live,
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
        site.first,
        site.today,
        start,
        end,
    )
    source = with_meter_period(Plant.objects.all()).get(pk=plant.pk)
    evidence = batched_meter_evidence({plant.pk: window}, now, {plant.pk: source})[plant.pk]
    if evidence.observation_id is None:
        return evidence
    incidents = select_incidents(plant.pk, start, end, now, learning=True)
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
