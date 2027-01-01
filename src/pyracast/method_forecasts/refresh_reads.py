import json
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256

from django.contrib.postgres.expressions import ArraySubquery
from django.db import connection
from django.db import models as db
from django.db.models import F, OuterRef, Q, QuerySet
from django.db.models.aggregates import BitXor
from django.db.models.functions import JSONObject
from psycopg import sql

from pyracast.forecast_method.contract import Member, Site
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.weather_selection import RunSummary, daylight_starts, hours_on
from pyracast.hosted_weather.models import HostedRun, HostedRunWithdrawal
from pyracast.hosted_weather.points import coordinate_decimal, rounded_point
from pyracast.hosted_weather.selection import admissible_runs, summaries, summary
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    READING_ROWS,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    EpiasSourceKind,
    MeterWithdrawal,
)
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.plants.capacity import (
    capacity_rows,
    capacity_rows_subquery,
    usable_history_start,
)
from pyracast.plants.measurements import (
    current_meter_publications,
    rank_meter_snapshots,
    resolve_withdrawn_partitions,
)
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantRegime,
    PlantRegimeRow,
    ProductionObservation,
)
from pyracast.plants.morning_work import (
    SlotStatus,
    at_a_refresh_slot,
    issuable_plant,
    morning_phase,
)
from pyracast.plants.plan_source import MARKET_ZONE, MarketGate, files_plan, gate_window
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.regions.review import beginning
from pyracast.stored_data import log_fault
from pyracast.update_clock import bid_finish_end, is_refresh_slot, morning_of
from pyracast.weather_centres.damaged_runs import EMPTIED
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import SAME_DAY_ONLY, covers
from pyracast.weather_centres.runs import Source, bid_run

from . import provisional_clock
from .assemble import CoverageIndex, canonical_json
from .centre_weather import sources_of
from .first_rounds import first_inputs, shown_forecasts, without_a_morning
from .gate import target_candidates
from .inputs import valid_site_facts_queryset
from .issue import no_correction_for_dcac
from .models import MethodSlotJob
from .refresh import (
    CLOCK_KEY,
    DAY,
    RefreshPlan,
    Run,
    Shown,
    dcac_withheld,
    newer_for_day,
    refresh_paused,
)

OPEN_STATUSES = (SlotStatus.PENDING, SlotStatus.RETRY, SlotStatus.RUNNING)
# The market corrects a reading within days. An older one that comes by itself waits for the next
# weather run or morning; a new plant's past would otherwise forecast it again with every day read.
MARKET_READINGS_KEPT_CURRENT = 7 * DAY


def withdrawn_runs(ids: Collection[int], now: datetime) -> set[int]:
    rows = HostedRunWithdrawal.objects.filter(run_id__in=ids, withdrawn_at__lte=now)
    return set(rows.values_list("run_id", flat=True))


def lost_centres(shown: Shown) -> set[str]:
    """Those whose run the forecast read for its day and whose numbers are no longer stored."""
    pins = (shown.inputs.get("centre_runs") or {}).get("target") or {}
    whole = CentreRun.objects.filter(~EMPTIED, pk__in=[pin["id"] for pin in pins.values()])
    stored = set(whole.values_list("pk", flat=True))
    return {source for source, pin in pins.items() if pin["id"] not in stored}


_NEWEST_SHOWN_SQL = sql.SQL(
    """
    WITH chosen AS MATERIALIZED (
        {latest}
    )
    SELECT
        m.plant_id,
        m.target_date,
        m.reference_at,
        (CASE WHEN v.issue_id IS NOT NULL THEN v.diagnostics ELSE m.diagnostics END)
            ->> 'correction_withheld',
        jsonb_build_object(
            'meter_state',
            CASE WHEN v.issue_id IS NOT NULL THEN m.inputs -> 'meter_state' ELSE p.meter_state END,
            'target_runs', p.target_runs,
            'centre_runs', jsonb_build_object('target', p.centre_runs -> 'target'),
            'daylight', p.daylight,
            'calculation', p.calculation,
            'incident_revision_ids', p.incident_revision_ids,
            'capacity_id',
            CASE WHEN v.issue_id IS NOT NULL THEN v.capacity_id ELSE m.capacity_id END,
            'meter_sha256', p.meter_sha256,
            'age_hours_sha256', p.age_hours_sha256,
            'provisional_clock', jsonb_build_object(
                'applied', p.provisional_clock -> 'applied',
                'mapping', p.provisional_clock -> 'mapping',
                'days', p.provisional_clock -> 'days'
            )
        )
    FROM chosen
    JOIN plants_methodissue m ON m.id = chosen.pk
    LEFT JOIN LATERAL (
        SELECT v.issue_id, v.capacity_id, v.inputs, v.diagnostics
        FROM plants_methodissueversion v
        WHERE v.issue_id = m.id
        ORDER BY v.version_number DESC
        LIMIT 1
    ) v ON TRUE
    CROSS JOIN LATERAL jsonb_to_record(
        jsonb_path_query_first(
            CASE WHEN v.issue_id IS NOT NULL THEN v.inputs ELSE m.inputs END,
            'strict $ ? (@.type() == "object")'
        )
    ) AS p(
        meter_state jsonb,
        target_runs jsonb,
        centre_runs jsonb,
        daylight jsonb,
        calculation jsonb,
        incident_revision_ids jsonb,
        meter_sha256 jsonb,
        age_hours_sha256 jsonb,
        provisional_clock jsonb
    )
    ORDER BY m.plant_id, m.target_date
    """
)


def newest_shown_issues(
    plant_ids: Collection[int], days: Collection[date], morning: datetime | None = None
) -> dict[tuple[int, date], Shown]:
    """The forecasts that the plants see: an outage or capacity change shows as a version."""
    if not plant_ids or not days:
        return {}
    live = shown_forecasts()
    rows = live.filter(plant_id__in=plant_ids, target_date__in=days)
    if morning:
        opened = live.filter(
            reference_at=morning, plant_id=OuterRef("plant_id"), target_date=OuterRef("target_date")
        )
        rows = rows.filter(db.Exists(opened))
    latest = rows.order_by(
        "plant_id", "target_date", "-reference_at", "-slot_at", "-issued_at", "-pk"
    ).distinct("plant_id", "target_date")
    latest_sql, params = latest.values("pk").query.sql_with_params()
    # Chosen first and parsed once per winning row: repeated JSONB key lookups detoast `inputs`
    # every time, while versions retain the issue's meter state and replace every other pin.
    query = _NEWEST_SHOWN_SQL.format(latest=sql.SQL(latest_sql)).as_string()
    with connection.cursor() as cursor:
        cursor.execute(query, params)
        fetched = cursor.fetchall()
    return {
        (plant_id, target_date): Shown(reference_at, json.loads(pins), withheld)
        for plant_id, target_date, reference_at, withheld, pins in fetched
    }


def _hosted_coverage_by_point(
    points: Collection[Point], candidate_hours: set[datetime], pinned: set[int], now: datetime
) -> tuple[dict[Point, CoverageIndex], set[int]]:
    point_filter = Q()
    for point in points:
        point_filter |= Q(
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
        )
    rows = summaries(
        admissible_runs(Mode.PAID, now).filter(
            point_filter,
            kind="single_run",
            first_hour__in=candidate_hours,
        )
    )
    # Read candidate runs and withdrawals of shown runs in one database snapshot.
    removed = summaries(HostedRun.objects.filter(pk__in=pinned, withdrawal__withdrawn_at__lte=now))
    withdrawn: set[int] = set()
    grouped: dict[Point, list[RunSummary]] = defaultdict(list)
    for row in rows.union(removed, all=True):
        if (withdrawal := getattr(row, "withdrawal", None)) and withdrawal.withdrawn_at <= now:
            withdrawn.add(row.pk)
            continue
        key = Point(float(row.latitude), float(row.longitude))
        grouped[key].append(summary(row))
    return {key: CoverageIndex(items) for key, items in grouped.items()}, withdrawn


@dataclass
class Meter:
    values: dict[str, int]
    arrivals: dict[str, datetime]

    def through(self, day: date) -> dict[str, int]:
        return {k: v for k, v in self.values.items() if k == CLOCK_KEY or k <= day.isoformat()}


def _digest(value: object) -> int:
    return int(sha256(canonical_json(value).encode()).hexdigest()[:16], 16)


def _meters(
    ids: Collection[int], history: Mapping[int, date], before: date, now: datetime, key: str
) -> dict[int, Meter]:
    """Which meter a plant has, and which readings of days before `before` a person withdrew."""
    revision = EpiasConnectionRevision.objects.filter(
        connection_id=OuterRef("pk"), revision=OuterRef("revision")
    )
    withdrawn = MeterWithdrawal.objects.filter(
        effective_at__lte=now,
        starts_at__lt=local_day_bounds(before, "Europe/Istanbul")[0],
        edition__publication__epiassnapshot__connection_id=OuterRef("pk"),
    )
    facts = EpiasMeterEvidence.objects.filter(
        connection_id=OuterRef("pk"), effective_at__lte=now, known_at__lte=now
    ).order_by("-effective_at", "-known_at", "-pk")
    capacity = PlantCapacity.objects.filter(
        plant_id=OuterRef("plant_id"), recorded_at__lte=now
    ).order_by("-revision")
    solar = capacity.annotate(
        first=db.Min(
            "rows__first_day",
            filter=Q(rows__storage_present=False, rows__other_generation_present=False),
        )
    )
    rows = EpiasConnection.objects.filter(plant__in=ids, enabled=True).values_list(
        "plant_id",
        db.Subquery(solar.values("first")[:1]),
        "plant__current_configuration__revision",
        "plant__region__latitude",
        "plant__region__longitude",
        db.Subquery(
            facts.values(
                identity=JSONObject(
                    revision="connection_revision__revision",
                    outcome="outcome",
                    settlement="settlement_plant_id",
                )
            )[:1]
        ),
        db.Subquery(capacity.values("revision")[:1]),
        "eic",
        "provider_plant_id",
        "settlement_plant_id",
        db.Subquery(revision.values("meter_period_start")[:1]),
        ArraySubquery(withdrawn.order_by("pk").values("pk").distinct()),
    )
    result = {pk: Meter({key: _digest((first, None))}, {}) for pk, first in history.items()}
    starts: dict[int, date] = {}
    for pk, since, configuration, lat, lon, evidence, cap, *identity in rows:
        result[pk].values[key] = _digest((history[pk], identity))
        if since and max(since, history[pk]) < before:
            starts[pk] = max(since, history[pk])
            result[pk].values[CLOCK_KEY] = _digest(
                (
                    provisional_clock.RULE,
                    sorted(provisional_clock.PROVEN_OFFSETS),
                    configuration,
                    lat,
                    lon,
                    evidence,
                    cap,
                )
            )
    if starts:
        _clock_state(result, starts, before, now)
    return result


def _clock_state(
    result: Mapping[int, Meter], starts: Mapping[int, date], recent: date, now: datetime
) -> None:
    # Bound each eligible plant separately. Equal stamps and out-of-order commits
    # make a latest timestamp or ID alone insufficient. With no older settlement
    # the seven recent days cannot prove a shift and leave a later day to exclude.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT f.plant_id, count(*),
                   bit_xor(hash_record_extended(
                       ROW(s.target_date, s.source_kind, s.content_sha256, s.complete,
                           s.available_at, s.collected_at), f.revision)),
                   max(greatest(s.available_at, s.collected_at))
            FROM metering_epiassnapshot s
            JOIN plants_plantconfiguration f ON f.id = s.configuration_id
            JOIN unnest(%s::bigint[], %s::date[]) AS h(plant, first_day) ON h.plant = f.plant_id
            WHERE s.target_date >= h.first_day AND s.target_date < %s
                AND f.measurement_basis = %s AND s.available_at <= %s AND s.collected_at <= %s
            GROUP BY f.plant_id
            HAVING bool_or(s.source_kind = 'settlement_injection')
            """,
            (list(starts), list(starts.values()), recent, MeasurementBasis.NET_EXPORT, now, now),
        )
        for plant, count, value, arrival in cursor.fetchall():
            meter = result[plant]
            meter.values[CLOCK_KEY] ^= _digest((count, value))
            meter.arrivals[CLOCK_KEY] = arrival


@dataclass(frozen=True, slots=True)
class _MeterWinner:
    pk: int
    configuration_id: int
    target_date: date
    source_kind: str
    meter_publication_id: int | None
    content_sha256: str
    collected_at: datetime
    available_at: datetime
    plant_id: int
    configuration_revision: int


def _current_meter_winners(
    plant_ids: Collection[int], first_day: date, last_day: date, cutoff: datetime
) -> list[_MeterWinner]:
    # Materializing the few active connections and bounded snapshots first prevents JSONB
    # selectivity underestimates from turning the configuration join into a repeated full scan.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH scoped_connections AS MATERIALIZED (
                SELECT
                    c.id AS connection_id,
                    COALESCE(r.meter_period_start, c.revision) AS period_start,
                    c.revision AS period_end,
                    to_jsonb(c.eic) AS expected_eic,
                    to_jsonb(c.provider_plant_id) AS realtime_id,
                    CASE WHEN c.settlement_plant_id IS NOT NULL
                         THEN to_jsonb(c.settlement_plant_id)
                    END AS settlement_id
                FROM metering_epiasconnection c
                LEFT JOIN metering_epiasconnectionrevision r
                  ON r.connection_id = c.id AND r.revision = c.revision
                WHERE c.enabled
                  AND c.plant_id = ANY(%s::bigint[])
            ),
            candidate_snapshots AS MATERIALIZED (
                SELECT
                    s.id,
                    s.job_id,
                    s.connection_id,
                    s.configuration_id,
                    s.target_date,
                    s.source_kind,
                    s.complete,
                    s.meter_publication_id,
                    s.content_sha256,
                    s.collected_at,
                    s.available_at
                FROM scoped_connections c
                JOIN metering_epiassnapshot s
                  ON s.connection_id = c.connection_id
                 AND s.target_date BETWEEN %s AND %s
                 AND s.available_at <= %s
                WHERE s.collected_at <= %s
                  AND s.normalization_policy = %s
                  AND s.provider_plant -> 'eic' = c.expected_eic
                  AND (
                      (s.source_kind = %s AND s.provider_plant -> 'id' = c.realtime_id)
                      OR (
                          s.source_kind = %s
                          AND c.settlement_id IS NOT NULL
                          AND s.provider_plant -> 'id' = c.settlement_id
                      )
                  )
                  AND jsonb_path_exists(s.readings, %s::jsonpath, '{}', true)
            )
            SELECT DISTINCT ON (s.configuration_id, s.target_date, s.source_kind)
                s.id,
                s.configuration_id,
                s.target_date,
                s.source_kind,
                s.meter_publication_id,
                s.content_sha256,
                s.collected_at,
                s.available_at,
                f.plant_id,
                f.revision
            FROM candidate_snapshots s
            JOIN scoped_connections c
              ON c.connection_id = s.connection_id
            JOIN plants_plantconfiguration f
              ON f.id = s.configuration_id
            JOIN metering_epiascollectionjob j
              ON j.id = s.job_id
            WHERE f.plant_id = ANY(%s::bigint[])
              AND f.measurement_basis = %s
              AND j.connection_id = s.connection_id
              AND j.configuration_id = s.configuration_id
              AND j.source_kind = s.source_kind
              AND j.connection_revision BETWEEN c.period_start AND c.period_end
              AND j.provider_plant -> 'eic' = c.expected_eic
              AND (
                  (s.source_kind = %s AND j.provider_plant -> 'id' = c.realtime_id)
                  OR (
                      s.source_kind = %s
                      AND c.settlement_id IS NOT NULL
                      AND j.provider_plant -> 'id' = c.settlement_id
                  )
              )
            ORDER BY
                s.configuration_id,
                s.target_date,
                s.source_kind,
                s.complete DESC,
                s.collected_at DESC,
                s.available_at DESC,
                s.id DESC
            """,
            (
                list(plant_ids),
                first_day,
                last_day,
                cutoff,
                cutoff,
                "hour-start-istanbul-v1",
                EpiasSourceKind.REALTIME_GENERATION,
                EpiasSourceKind.SETTLEMENT_INJECTION,
                READING_ROWS,
                list(plant_ids),
                MeasurementBasis.NET_EXPORT,
                EpiasSourceKind.REALTIME_GENERATION,
                EpiasSourceKind.SETTLEMENT_INJECTION,
            ),
        )
        return [_MeterWinner(*row) for row in cursor.fetchall()]


def _fold_meter_snapshot(
    meter: Meter,
    day: date,
    kind: str,
    digest: str,
    configuration_revision: int,
    collected_at: datetime,
    available_at: datetime,
) -> None:
    arrival = max(available_at, collected_at)
    key = day.isoformat()
    token = (
        (kind, digest, configuration_revision, collected_at, available_at)
        if CLOCK_KEY in meter.values
        else (kind, digest)
    )
    meter.values[key] = meter.values.get(key, 0) ^ _digest(token)
    meter.arrivals[key] = max(meter.arrivals.get(key, arrival), arrival)


def meter_states(
    history: Mapping[int, date], today: date, now: datetime, basis: Mapping[int, str | None]
) -> dict[int, Meter]:
    """What of the production makes a forecast due: all that a person entered or withdrew, which
    meter it is, where the history starts, and the market's readings of the last days."""
    if not history:
        return {}
    recent = today - MARKET_READINGS_KEPT_CURRENT
    net = [pk for pk in history if basis[pk] == MeasurementBasis.NET_EXPORT]
    before_yesterday = (today - 2 * DAY).isoformat()
    # Qualified sites share Istanbul's day boundary. Today learns one day less than tomorrow.
    start, end = local_day_bounds(today - DAY, "Europe/Istanbul")
    scopes: dict[tuple[date, str | None], list[int]] = defaultdict(list)
    for pk, first in history.items():
        scopes[first, basis[pk]].append(pk)
    scope = Q()
    for (first, kind), ids in scopes.items():
        begin = local_day_bounds(first, "Europe/Istanbul")[0]
        scope |= Q(plant_id__in=ids, measurement_basis=kind, starts_at__gte=begin)
    observations = ProductionObservation.objects.filter(
        scope,
        is_current=True,
        is_reverted=False,
        created_at__lte=now,
        starts_at__lt=end,
    )
    # Seed each field with the last hash, avoiding a composite record per interval.
    bigint = db.BigIntegerField()
    signature = db.Func("quality", "code_run", function="hashtextextended", output_field=bigint)
    for stamp in ("starts_at", "ends_at"):
        signature = db.Func(
            stamp, signature, function="timestamptz_hash_extended", output_field=bigint
        )
    signature = db.Func(
        "energy_mwh", signature, function="hash_numeric_extended", output_field=bigint
    )
    groups = observations.values("plant_id", recent=Q(starts_at__gte=start)).annotate(
        value=BitXor(signature), arrival=db.Max("created_at")
    )
    # A manual-only plant needs neither connection details nor market snapshots.
    connected = EpiasConnection.objects.filter(plant_id=OuterRef("plant_id"), enabled=True)
    groups = groups.annotate(connected=db.Exists(connected))
    offline = {group["plant_id"] for group in groups if not group["connected"]}
    net = [pk for pk in net if pk not in offline]
    result = _meters(net, history, recent, now, before_yesterday)
    for group in groups:
        meter = result[group["plant_id"]]
        key = (today - DAY).isoformat() if group["recent"] else before_yesterday
        meter.values[key] = meter.values.get(key, 0) ^ group["value"]
        meter.arrivals[key] = group["arrival"]
    if not net:
        return result
    first_day = max(recent, min(history[pk] for pk in net))
    last_day = today - DAY
    winners = [
        winner
        for winner in (
            _current_meter_winners(net, first_day, last_day, now) if first_day <= last_day else []
        )
        if winner.target_date >= history[winner.plant_id]
    ]
    publications = {w.meter_publication_id for w in winners if w.meter_publication_id is not None}
    notices = MeterWithdrawal.by_publication(publications, now) if publications else {}
    affected: dict[tuple[int, date, str], list[MeterWithdrawal]] = {}
    for winner in winners:
        if winner.meter_publication_id is None:
            continue
        windows = [
            w
            for w in notices.get(winner.meter_publication_id, [])
            if w.overlaps_day(winner.target_date)
        ]
        if windows:
            affected[(winner.configuration_id, winner.target_date, winner.source_kind)] = windows
    for winner in winners:
        if (winner.configuration_id, winner.target_date, winner.source_kind) in affected:
            continue
        _fold_meter_snapshot(
            result[winner.plant_id],
            winner.target_date,
            winner.source_kind,
            winner.content_sha256,
            winner.configuration_revision,
            winner.collected_at,
            winner.available_at,
        )
    if affected:
        published = current_meter_publications(now).filter(
            configuration__plant_id__in=net,
            configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
        )
        ranked = rank_meter_snapshots(published, first_day, last_day).select_related(
            "configuration"
        )
        for row in resolve_withdrawn_partitions(
            ranked, affected, notices, {w.pk for w in winners}, publications, now
        ):
            _fold_meter_snapshot(
                result[row.configuration.plant_id],
                row.target_date,
                row.source_kind,
                canonical_json(row.readings),
                row.configuration.revision,
                row.collected_at,
                row.available_at,
            )
    return result


def jobs(morning: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(
        morning_phase(), slot_at__gt=morning, slot_at__lt=morning + DAY
    )


def attempts(plans: dict[int, RefreshPlan], morning: datetime, now: datetime) -> None:
    rows = jobs(morning).filter(plant_id__in=list(plans))
    for pk, status, record, slot, began in rows.values_list(
        "plant_id", "status", "check_retry", "slot_at", beginning("plant__region__", now)
    ):
        # Preserve ordering across a clock step. The slot never decides freshness.
        plans[pk].slot = max(plans[pk].slot, slot + timedelta(microseconds=1))
        if slot < began:
            continue
        if status in OPEN_STATUSES:
            plans[pk].active = True
        elif record:
            for digest in record["outcomes"].values():
                plans[pk].tried[digest] = status


def _weather(
    plant: Plant,
    day: date,
    candidates: dict[Member, tuple[datetime, ...]],
    daylight: frozenset[datetime],
    runs: list[CentreRun],
    coverage: CoverageIndex | None,
) -> dict[str, Run]:
    region = plant.region
    point = Point(region.latitude, region.longitude)
    weather = {
        Source(r.source).name.lower(): Run(r.starts_at, r.pk, r.read_at)
        for r in runs
        if covers(r, point)
    }
    if coverage:
        for member, cycles in candidates.items():
            if best := next(coverage.complete(member, cycles, daylight), None):
                weather[member.value] = Run(best.first_hour, best.id, best.available_at)
    return weather


# Intraday trading closes an hour before delivery, plan changes half an hour before.
_GATE_LEADS = (timedelta(hours=1), timedelta(minutes=30))


def _next_gate(shown: Shown, now: datetime) -> datetime | None:
    starts = shown.inputs.get("daylight")
    if starts is None:
        return None
    return min(
        (
            gate
            for stamp in starts
            for lead in _GATE_LEADS
            if (gate := datetime.fromisoformat(stamp) - lead) > now
        ),
        default=None,
    )


def refresh_open(
    day: date,
    now: datetime,
    daylight: frozenset[datetime],
    meter_changed: bool,
    *,
    first: bool = False,
) -> bool:
    """`first` for a day without a forecast: any day ahead, and today while it has light."""
    local_day = now.astimezone(MARKET_ZONE).date()
    if not first and local_day > morning_of(now).date() and day != local_day:
        return False
    return day > local_day or (
        day == local_day
        and (
            (meter_changed and not first)
            or any(start > now + _GATE_LEADS[-1] for start in daylight)
        )
    )


def _first_days(
    plants: Mapping[int, Plant],
    since: Mapping[int, datetime],
    ahead: tuple[date, ...],
    local_day: date,
    now: datetime,
) -> tuple[dict[tuple[int, date], Shown], dict[tuple[int, date], tuple[int, ...]]]:
    """Of plants without a morning: what the rounds gave them `since` then or since they began, and
    the days that still lack a forecast and can have one, with what it would be calculated from."""
    shown = {
        key: row
        for key, row in newest_shown_issues(list(plants), ahead).items()
        if row.reference >= since[key[0]]
    }
    lacking = {pk: [day for day in ahead if (pk, day) not in shown] for pk in plants}
    inputs = first_inputs([p for pk, p in plants.items() if lacking[pk]], local_day, now)
    return shown, {(pk, day): known for pk, known in inputs.items() for day in lacking[pk]}


def refresh_plans(
    morning: datetime,
    now: datetime,
    ids: Collection[int] | None = None,
    exclude: Collection[int] = (),
) -> dict[int, RefreshPlan]:
    if morning != morning_of(now):
        return {}
    plants = Plant.objects.filter(issuable_plant()).exclude(pk__in=exclude)
    if ids is not None:
        plants = plants.filter(pk__in=ids)
    today, tomorrow = morning.date(), morning.date() + DAY
    local_day = now.astimezone(MARKET_ZONE).date()
    latest = PlantCapacity.objects.filter(plant_id=OuterRef("pk"), recorded_at__lte=now).order_by(
        "-revision"
    )
    facts = valid_site_facts_queryset(now).filter(plant_id=OuterRef("pk")).order_by("-revision")
    sites = {
        p.pk: p
        for p in plants.select_related("region").annotate(
            cap=db.Subquery(latest.values("pk")[:1]),
            altitude=db.Subquery(facts.values("altitude_m")[:1]),
            facts_from=db.Subquery(facts.values("history_from")[:1]),
            capacity_from=db.Subquery(
                latest.order_by("-revision", "rows__first_day").values("rows__first_day")[:1]
            ),
            basis=F("current_configuration__measurement_basis"),
            began=beginning("region__", now),
            without_morning=db.ExpressionWrapper(
                without_a_morning(morning, local_day), output_field=db.BooleanField()
            ),
        )
        if p.facts_from and p.capacity_from
    }
    ahead = tuple(d for d in (today, tomorrow, tomorrow + DAY) if d >= local_day)
    days = ahead[:1] if local_day > today else ahead
    shown = newest_shown_issues(list(sites), days, morning)
    first: dict[tuple[int, date], tuple[int, ...]] = {}
    if new := {pk: p for pk, p in sites.items() if p.without_morning}:
        since = {pk: max(morning, p.began) for pk, p in new.items()}
        of_the_day, first = _first_days(new, since, ahead, local_day, now)
        shown |= {key: row for key, row in of_the_day.items() if key[1] in days}
        shown |= dict.fromkeys(first, Shown(morning, {"target_runs": {}}))
        days = tuple(d for d in ahead if d in days or any(day == d for _, day in first))
    plans = {pk: RefreshPlan(now) for pk, _ in shown}
    if not shown:
        return plans
    attempts(plans, morning, now)
    history = {
        pk: usable_history_start(p.facts_from, p.capacity_from)
        for pk, p in sites.items()
        if pk in plans
    }
    meters = meter_states(history, today, now, {pk: sites[pk].basis for pk in history})
    points = {
        pk: rounded_point(p.region.latitude, p.region.longitude)
        for pk, p in sites.items()
        if pk in plans
    }
    candidate_slot = now if is_refresh_slot(now) else morning
    candidates = {
        d: {m: target_candidates(m, candidate_slot, d).ordered for m in Member} for d in days
    }
    hours = {h for runs in candidates.values() for cycles in runs.values() for h in cycles}
    pinned = {
        pin["id"]
        for row in shown.values()
        for pin in (row.inputs["target_runs"] or {}).values()
        if pin.get("id") is not None
    }
    hosted, withdrawn = _hosted_coverage_by_point(set(points.values()), hours, pinned, now)
    centres: dict[date, list[CentreRun]] = defaultdict(list)
    sources = sources_of(PRESENT_VERSION)
    bid_known = False
    stored = CentreRun.objects.filter(~EMPTIED, source__in=sources, day__in=days).exclude(
        ~Q(day=local_day) & SAME_DAY_ONLY
    )
    for run in stored.defer("content").order_by("starts_at", "-part"):
        held = run.published_at and run.published_at <= now and run.read_at <= now
        if (
            run.source == Source.WEATHERNEXT
            and run.day == tomorrow
            and run.starts_at == bid_run(tomorrow).starts_at
        ):
            bid_known = bool(run.gap or held)
        if not run.gap and held:
            centres[run.day].append(run)
    refused = {pk for (pk, _), row in shown.items() if dcac_withheld(row.correction_withheld)}
    capacities = {
        capacity.plant_id: capacity
        for capacity in PlantCapacity.objects.filter(
            pk__in=[sites[pk].cap for pk in refused]
        ).annotate(snapshot_rows=capacity_rows_subquery(OuterRef("pk")))
    }
    for (pk, day), row in shown.items():
        p, point, plan, meter = sites[pk], points[pk], plans[pk], meters[pk]
        try:
            if dcac_withheld(row.correction_withheld) and not no_correction_for_dcac(
                day, capacity_rows(capacities[pk]), p.basis
            ):
                row = replace(row, correction_withheld=None)
            stored_hours = row.inputs.get("daylight")
            daylight = (
                frozenset(map(datetime.fromisoformat, stored_hours))
                if stored_hours is not None
                else daylight_starts(
                    Site(p.region.latitude, p.region.longitude, p.altitude),
                    hours_on(day, p.region.timezone),
                )
            )
            weather = _weather(p, day, candidates[day], daylight, centres[day], hosted.get(point))
            change = newer_for_day(
                day,
                tomorrow,
                row,
                weather,
                meter.through(day - METER_LAG_DAYS * DAY),
                arrivals=meter.arrivals,
                bid_known=bid_known,
                withdrawn=withdrawn,
                revisions=(
                    p.forecast_incident_revision_id or 0,
                    p.cap or 0,
                    *first.get((pk, day), ()),
                ),
            )
            begins = (pk, day) in first
            if refresh_open(
                day, now, daylight, change.meter_changed or change.check_clock, first=begins
            ):
                plan.days[day] = change
                if begins:
                    plan.first.add(day)
        except (LookupError, AttributeError, TypeError, ValueError, ArithmeticError) as error:
            log_fault("plant", pk, day, "refresh", error)
    return plans


def due_refreshes(
    morning: datetime, now: datetime, *, exclude_plant_ids: Collection[int] = ()
) -> dict[int, RefreshPlan]:
    return {
        pk: p
        for pk, p in refresh_plans(morning, now, exclude=exclude_plant_ids).items()
        if p.ready(morning, now)
    }


def _night_rank(morning: datetime, today: date, now: datetime) -> db.Case:
    pending = jobs(morning).filter(status__in=OPEN_STATUSES).values_list("plant_id", flat=True)
    gates: dict[datetime, list[int]] = defaultdict(list)
    for (pk, day), shown in newest_shown_issues(list(pending), (today,)).items():
        try:
            if gate := _next_gate(shown, now):
                gates[gate].append(pk)
        except (TypeError, ValueError, ArithmeticError) as error:
            log_fault("plant", pk, day, "refresh", error)
    return db.Case(
        db.When(~at_a_refresh_slot(), then=0),
        *(
            db.When(plant_id__in=gates[gate], then=rank)
            for rank, gate in enumerate(sorted(gates), 1)
        ),
        default=len(gates) + 1,
    )


def _regimes(plant_ids: Collection[int], day: date) -> dict[int, PlantRegimeRow]:
    latest = PlantRegime.objects.filter(plant_id=OuterRef("plant_id")).order_by("-revision")
    rows = (
        PlantRegimeRow.objects.filter(
            plant_id__in=plant_ids,
            regime_id=db.Subquery(latest.values("pk")[:1]),
            first_day__lte=day,
        )
        .order_by("plant_id", "-first_day")
        .distinct("plant_id")
    )
    return {row.plant_id: row for row in rows}


def round_rank(morning: datetime, now: datetime) -> db.Case:
    today = now.astimezone(MARKET_ZONE).date()
    if today > morning.date() and not refresh_paused(now):
        return _night_rank(morning, today, now)
    bid: set[int] = set()
    filing: set[int] = set()
    new: set[int] = set()
    tomorrow = morning.date() + DAY
    sale, plan, last = (gate_window(gate, tomorrow).deadline for gate in MarketGate)
    if now < last:
        pending = jobs(morning).filter(status__in=OPEN_STATUSES)
        zones = dict(pending.values_list("plant_id", "plant__region__timezone"))
        # A plant without a forecast has nothing to lose at a gate, those that run have.
        begun = shown_forecasts().filter(
            plant_id__in=zones,
            target_date__gte=today,
            reference_at__gte=beginning("plant__region__", now),
        )
        new = zones.keys() - set(begun.values_list("plant_id", flat=True))
        # Only the bid's run makes a plan a bid's; the plans read every meter history.
        if (
            zones
            and now < bid_finish_end(morning)
            and CentreRun.objects.filter(
                source=Source.WEATHERNEXT, starts_at=bid_run(tomorrow).starts_at, day=tomorrow
            ).exists()
        ):
            bid = {
                pk
                for pk, p in refresh_plans(morning, now, zones.keys()).items()
                if any(c.bid for day, c in p.pending.items() if day not in p.first)
            }
        if now < plan:
            # Who files a plan goes first: until the sale with the bid, then with any forecast.
            waiting = bid if now < sale else zones.keys() - new
            regimes = _regimes(waiting, tomorrow)
            filing = {pk for pk in waiting if files_plan(zones[pk], regimes.get(pk))}
    return db.Case(
        db.When(~at_a_refresh_slot(), then=0),
        db.When(plant_id__in=filing, then=1),
        db.When(plant_id__in=bid, then=2),
        db.When(plant_id__in=new, then=4),
        default=3,
    )
