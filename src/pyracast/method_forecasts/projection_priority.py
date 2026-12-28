from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from operator import itemgetter
from typing import cast

from django.db.models import Case, Q, QuerySet, When, Window
from django.db.models.functions import RowNumber

from pyracast.epias import TIMEZONE
from pyracast.metering.jobs import ProjectionPriority, day_readings_complete, readings_equal
from pyracast.metering.market_calendar import istanbul_nightly_window
from pyracast.metering.meter_periods import meter_identities_at
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterEdition,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterSubscription,
    MeterWithdrawal,
    carries_hours,
)
from pyracast.metering.subscriptions import private_start, replacement_floors
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import latest_capacity
from pyracast.plants.measurements import (
    meter_configurations_at,
    meter_snapshot_candidates,
    published_meter_snapshots,
    select_configuration_provider_hours,
    winning_meter_snapshots,
)
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from pyracast.update_clock import MORNING_UTC, grid_passed

from .inputs import MeterWindow, WeatherSite, latest_site_facts, meter_window, undated_plant_facts

DAY = timedelta(days=1)
REALTIME = EpiasSourceKind.REALTIME_GENERATION
SETTLEMENT = EpiasSourceKind.SETTLEMENT_INJECTION


@dataclass(frozen=True, slots=True)
class _Incoming:
    publication_id: int
    edition_id: int
    collected_at: datetime
    day_completeness: Mapping[str, Mapping[str, object]]


@dataclass(frozen=True, slots=True)
class KnownDay:
    complete: bool
    publication_id: int | None
    collected_at: datetime
    readings: Sequence[Mapping[str, object]]
    withdrawn: bool


@dataclass(frozen=True, slots=True)
class IncomingDay:
    complete: bool
    has_readings: bool
    publication_id: int | None
    collected_at: datetime
    readings: Sequence[Mapping[str, object]]


def _forecast_slot(today: date, now: datetime) -> datetime:
    slot = datetime.combine(today, MORNING_UTC)
    return slot + DAY if grid_passed(slot, now) else slot


def _plant_meter_window(
    plant: Plant, measurement_basis: str, slot: datetime, now: datetime
) -> MeterWindow | None:
    facts = latest_site_facts(plant.pk, plant.region, as_of=slot, withdrawal_as_of=now)
    if facts is None or (capacity := latest_capacity(plant.pk, as_of=max(slot, now))) is None:
        return None
    site = WeatherSite(
        undated_plant_facts(
            plant.region.latitude, plant.region.longitude, plant.region.timezone, facts
        ),
        facts,
        capacity,
        slot,
        Mode.PAID,
        measurement_basis,
    )
    return meter_window(site, None)


def _receipt_id(job: EpiasCollectionJob) -> int | None:
    if job.receipt_id is not None:
        return job.receipt_id
    return job.requirement.receipt_id if job.requirement is not None else None


def _load_incoming(jobs: Sequence[EpiasCollectionJob], now: datetime) -> dict[int, _Incoming]:
    receipt_ids = {rid for job in jobs if (rid := _receipt_id(job)) is not None}
    by_receipt: dict[int, _Incoming] = {}
    for (
        receipt_id,
        acquired_at,
        publication_id,
        day_completeness,
        edition_id,
    ) in MeterReceipt.objects.filter(
        pk__in=receipt_ids,
        outcome=MeterReceiptOutcome.ADMITTED,
        edition_id__isnull=False,
        edition__publication__available_at__lte=now,
    ).values_list(
        "pk",
        "acquired_at",
        "edition__publication__pk",
        "edition__day_completeness",
        "edition_id",
    ):
        by_receipt[receipt_id] = _Incoming(
            publication_id=publication_id,
            edition_id=edition_id,
            collected_at=acquired_at,
            day_completeness=day_completeness if isinstance(day_completeness, Mapping) else {},
        )
    return {
        job.pk: found
        for job in jobs
        if (held := _receipt_id(job)) is not None and (found := by_receipt.get(held))
    }


def _incoming_source_readings(
    incoming: _Incoming,
    edition_cache: dict[int, list[dict[str, object]]],
) -> list[dict[str, object]]:
    edition_id = incoming.edition_id
    if edition_id not in edition_cache:
        raw = MeterEdition.objects.filter(pk=edition_id).values_list("readings", flat=True).first()
        edition_cache[edition_id] = list(raw) if raw else []
    return edition_cache[edition_id]


def _overlaps_any(
    start_utc: datetime, end_utc: datetime, spans: Sequence[tuple[datetime, datetime]]
) -> bool:
    return any(w_start < end_utc and w_end > start_utc for w_start, w_end in spans)


def filter_incoming_day_readings(
    source: Sequence[Mapping[str, object]],
    day: date,
    start_bound: datetime,
    day_spans: Sequence[tuple[datetime, datetime]] = (),
) -> list[Mapping[str, object]]:
    result: list[Mapping[str, object]] = []
    for row in source:
        start = datetime.fromisoformat(str(row["period_start"]))
        if start.astimezone(TIMEZONE).date() != day:
            continue
        start_utc = start.astimezone(UTC)
        if start_utc < start_bound:
            continue
        end_utc = datetime.fromisoformat(str(row["period_end"])).astimezone(UTC)
        if day_spans and _overlaps_any(start_utc, end_utc, day_spans):
            continue
        result.append(row)
    return result


def _row_has_reading(row: Mapping[str, object]) -> bool:
    return row.get("total_mwh") is not None and row.get("reported", True) is not False


def incoming_day_from_readings(
    day: date,
    start_bound: datetime,
    source: Sequence[Mapping[str, object]],
    *,
    publication_id: int | None,
    collected_at: datetime,
    day_spans: Sequence[tuple[datetime, datetime]] = (),
) -> IncomingDay:
    rows = filter_incoming_day_readings(source, day, start_bound, day_spans)
    eligible = [row for row in rows if _row_has_reading(row)]
    complete = day_readings_complete(
        day,
        [
            (
                str(row["hour"])
                if row.get("hour") is not None
                else datetime.fromisoformat(str(row["period_start"]))
                .astimezone(TIMEZONE)
                .strftime("%H:%M"),
                row.get("total_mwh") if row.get("reported", True) is not False else None,
            )
            for row in rows
        ],
        start_bound,
    )
    return IncomingDay(
        complete=complete,
        has_readings=bool(eligible),
        publication_id=publication_id,
        collected_at=collected_at,
        readings=rows,
    )


def _incoming_day(
    incoming: _Incoming,
    day: date,
    start_bound: datetime,
    notices: Mapping[int, list[MeterWithdrawal]],
    edition_cache: dict[int, list[dict[str, object]]],
    *,
    known: KnownDay | None = None,
) -> IncomingDay:
    day_spans = [
        (w.starts_at, w.ends_at)
        for w in notices.get(incoming.publication_id, ())
        if w.overlaps_day(day)
    ]
    day_start_utc = datetime.combine(day, time.min, TIMEZONE).astimezone(UTC)
    clipped = start_bound > day_start_utc
    if not clipped and not day_spans:
        info = incoming.day_completeness.get(day.isoformat())
        complete = bool(info.get("complete", False)) if isinstance(info, Mapping) else False
        reported_raw = info.get("reported_hours", 0) if isinstance(info, Mapping) else 0
        has_readings = isinstance(reported_raw, int) and reported_raw > 0
        needs_readings = (
            known is not None
            and has_readings
            and not known.withdrawn
            and known.complete == complete
            and incoming.publication_id != known.publication_id
            and incoming.collected_at >= known.collected_at
        )
        rows = (
            filter_incoming_day_readings(
                _incoming_source_readings(incoming, edition_cache), day, start_bound, day_spans
            )
            if needs_readings
            else []
        )
        return IncomingDay(
            complete=complete,
            has_readings=has_readings,
            publication_id=incoming.publication_id,
            collected_at=incoming.collected_at,
            readings=rows,
        )
    return incoming_day_from_readings(
        day,
        start_bound,
        _incoming_source_readings(incoming, edition_cache),
        publication_id=incoming.publication_id,
        collected_at=incoming.collected_at,
        day_spans=day_spans,
    )


def restores_settlement(
    effective_hour_kinds: Mapping[datetime, str],
    incoming_eligible_hours: Collection[datetime],
) -> bool:
    return any(effective_hour_kinds.get(hour) == REALTIME for hour in incoming_eligible_hours)


def incoming_eligible_hours(
    source: Sequence[Mapping[str, object]],
    overlap_start: datetime,
    overlap_end: datetime,
    own_spans: Sequence[tuple[datetime, datetime]] = (),
) -> set[datetime]:
    hours: set[datetime] = set()
    for row in source:
        if not _row_has_reading(row):
            continue
        start_utc = datetime.fromisoformat(str(row["period_start"])).astimezone(UTC)
        if start_utc < overlap_start or start_utc >= overlap_end:
            continue
        end_utc = datetime.fromisoformat(str(row["period_end"])).astimezone(UTC)
        if own_spans and _overlaps_any(start_utc, end_utc, own_spans):
            continue
        hours.add(start_utc)
    return hours


def _incoming_eligible_hours(
    incoming: _Incoming,
    overlap_start: datetime,
    overlap_end: datetime,
    notices: Mapping[int, list[MeterWithdrawal]],
    edition_cache: dict[int, list[dict[str, object]]],
) -> set[datetime]:
    own_spans = [(w.starts_at, w.ends_at) for w in notices.get(incoming.publication_id, ())]
    return incoming_eligible_hours(
        _incoming_source_readings(incoming, edition_cache),
        overlap_start,
        overlap_end,
        own_spans,
    )


def _day_withdrawn(
    snapshot: EpiasSnapshot, day: date, notices: Mapping[int, list[MeterWithdrawal]]
) -> bool:
    return snapshot.meter_publication_id is not None and any(
        notice.overlaps_day(day) for notice in notices.get(snapshot.meter_publication_id, ())
    )


def _same_kind_correction(known: KnownDay, incoming: IncomingDay) -> bool:
    if not incoming.has_readings:
        return False
    if known.withdrawn:
        return incoming.publication_id is None or incoming.publication_id != known.publication_id
    if known.complete and not incoming.complete:
        return False
    if incoming.publication_id is not None and known.publication_id == incoming.publication_id:
        return False
    if known.complete == incoming.complete and incoming.collected_at < known.collected_at:
        return False
    if not known.complete and incoming.complete:
        return True
    return not readings_equal(known.readings, incoming.readings)


def _known_day(
    snapshot: EpiasSnapshot, day: date, notices: Mapping[int, list[MeterWithdrawal]]
) -> KnownDay:
    return KnownDay(
        complete=snapshot.complete,
        publication_id=snapshot.meter_publication_id,
        collected_at=snapshot.collected_at,
        readings=snapshot.readings,
        withdrawn=_day_withdrawn(snapshot, day, notices),
    )


def _job_is_actionable_correction(
    job: EpiasCollectionJob,
    first_day: date,
    last_day: date,
    start_bound: datetime,
    incoming: _Incoming,
    prior_by_day: Mapping[tuple[date, str], EpiasSnapshot],
    notices: Mapping[int, list[MeterWithdrawal]],
    edition_cache: dict[int, list[dict[str, object]]],
) -> bool:
    current = first_day
    while current <= last_day:
        st_known = prior_by_day.get((current, SETTLEMENT))
        rt_known = prior_by_day.get((current, REALTIME))
        if job.source_kind == REALTIME:
            if (
                st_known is not None
                and st_known.complete
                and not _day_withdrawn(st_known, current, notices)
            ):
                current += DAY
                continue
            if rt_known is not None:
                known = _known_day(rt_known, current, notices)
                incoming_day = _incoming_day(
                    incoming, current, start_bound, notices, edition_cache, known=known
                )
                if _same_kind_correction(known, incoming_day):
                    return True
        else:
            if st_known is not None:
                known = _known_day(st_known, current, notices)
                incoming_day = _incoming_day(
                    incoming, current, start_bound, notices, edition_cache, known=known
                )
                if _same_kind_correction(known, incoming_day):
                    return True
            elif rt_known is not None:
                incoming_day = _incoming_day(incoming, current, start_bound, notices, edition_cache)
                if incoming_day.has_readings:
                    return True
        current += DAY
    return False


def _days(first: date, last: date) -> Iterator[date]:
    for offset in range((last - first).days + 1):
        yield first + offset * DAY


def _compact_winners(
    jobs: Sequence[EpiasCollectionJob], now: datetime, source: str
) -> QuerySet[EpiasSnapshot]:
    # Keep each connection's dates and revision bounds together. In particular a monthly
    # settlement must not make us read the intervening months of realtime production.
    periods: dict[tuple[int, int, int, int], set[date]] = defaultdict(set)
    for job in jobs:
        sub = cast(MeterSubscription, job.subscription)
        periods[
            sub.meter_period_start,
            job.connection_revision,
            job.configuration.revision,
            job.connection_id,
        ].update(_days(job.target_date, job.period_end_day or job.target_date))
    groups: dict[tuple[int, int, int, frozenset[date]], set[int]] = defaultdict(set)
    for (start, end, revision, connection), days in periods.items():
        groups[start, end, revision, frozenset(days)].add(connection)
    scope = Q()
    for (start, end, revision, dates), connections in groups.items():
        scope |= Q(
            connection_id__in=connections,
            job__connection_revision__range=(start, end),
            configuration__revision__lte=revision,
            target_date__in=sorted(dates),
        )
    # For settlement, rank before opening the readings. If the first candidate
    # lacks even one reported hour we fall back, never promote a runner-up here.
    candidates = meter_snapshot_candidates if source == SETTLEMENT else published_meter_snapshots
    snapshots = candidates(now).filter(
        scope, source_kind=source, configuration__measurement_basis=MeasurementBasis.NET_EXPORT
    )
    if source == SETTLEMENT:
        # A missing complete winner in this configuration always requires the exact reader.
        snapshots = snapshots.filter(
            complete=True, configuration_id__in={j.configuration_id for j in jobs}
        )
    return winning_meter_snapshots(
        snapshots,
        min(j.target_date for j in jobs),
        max(j.period_end_day or j.target_date for j in jobs),
    )


def _repeated_realtime(
    jobs: Sequence[EpiasCollectionJob], publications: Mapping[int, int], now: datetime
) -> set[int]:
    winners = _compact_winners(jobs, now, REALTIME).values_list(
        "connection_id", "target_date", "configuration__revision", "meter_publication_id"
    )
    prior = {
        (connection, day): publication
        for connection, day, _, publication in sorted(winners, key=itemgetter(2))
    }
    return {
        job.pk
        for job in jobs
        if all(
            prior.get((job.connection_id, day), publications[job.pk]) == publications[job.pk]
            for day in _days(job.target_date, job.period_end_day or job.target_date)
        )
    }


def _repeated_settlements(
    jobs: Sequence[EpiasCollectionJob], publications: Mapping[int, int], now: datetime
) -> set[int]:
    plants = {job.plant_id for job in jobs}
    identities = meter_identities_at(plants, effective_at=now, known_at=now, through_hold=True)
    latest = dict(
        PlantConfiguration.objects.filter(
            plant_id__in=plants, created_at__lte=now, measurement_basis=MeasurementBasis.NET_EXPORT
        )
        .order_by("plant_id", "-revision")
        .distinct("plant_id")
        .values_list("plant_id", "pk")
    )
    readers = {
        job.pk: identity
        for job in jobs
        if (identity := identities.get(job.plant_id)) is not None
        and identity.settlement_id is not None
        and identity.connection_id == job.connection_id
        and identity.revision == job.connection_revision
        and job.subscription is not None
        and identity.period_start == job.subscription.meter_period_start
        and latest.get(job.plant_id) == job.configuration_id
    }
    eligible = [job for job in jobs if job.pk in readers]
    if not eligible:
        return set()
    notices = MeterWithdrawal.by_publication({publications[job.pk] for job in eligible}, now)
    covered = set()
    # Check identity after ranking. Filtering first could expose a losing publication.
    for (
        connection,
        config,
        day,
        publication,
        plant,
        identifier,
        code,
        job_identifier,
        job_code,
        whole,
    ) in (
        EpiasSnapshot.objects.filter(
            pk__in=_compact_winners(eligible, now, SETTLEMENT).values("pk")
        )
        # One write attempt uses a single private start. Only its earliest winning
        # day can be clipped, even if the first days of the month have no snapshot.
        .alias(
            ordinal=Window(RowNumber(), partition_by=["job_id", "attempt"], order_by="target_date")
        )
        .annotate(whole=Case(When(ordinal=1, then=carries_hours(24)), default=True))
        .values_list(
            "connection_id",
            "configuration_id",
            "target_date",
            "meter_publication_id",
            "job__plant_id",
            "provider_plant__id",
            "provider_plant__eic",
            "job__provider_plant__id",
            "job__provider_plant__eic",
            "whole",
        )
    ):
        identity = identities.get(plant)
        if (
            identity
            and identity.connection_id == connection
            and whole
            and identifier == job_identifier == identity.settlement_id
            and code == job_code == identity.eic
            and not any(w.overlaps_day(day) for w in notices.get(publication, ()))
        ):
            covered.add((connection, config, day, publication))
    return {
        job.pk
        for job in eligible
        if all(
            (job.connection_id, job.configuration_id, day, publications[job.pk]) in covered
            for day in _days(job.target_date, job.period_end_day or job.target_date)
        )
    }


def _possible_corrections(
    jobs: Sequence[EpiasCollectionJob], now: datetime
) -> list[EpiasCollectionJob]:
    receipts = dict(
        MeterReceipt.objects.filter(
            pk__in={rid for job in jobs if (rid := _receipt_id(job)) is not None},
            outcome=MeterReceiptOutcome.ADMITTED,
            edition__publication__available_at__lte=now,
        ).values_list("pk", "edition__publication__pk")
    )
    publications: dict[int, int] = {}
    groups: dict[str, list[EpiasCollectionJob]] = defaultdict(list)
    bounds: dict[int, tuple[int, int, int]] = {}
    for job in jobs:
        sub = job.subscription
        receipt = _receipt_id(job)
        if sub is None or receipt is None or receipt not in receipts:
            continue
        publications[job.pk] = receipts[receipt]
        interval = sub.meter_period_start, job.connection_revision, job.configuration.revision
        # Never let two different windows of one connection compete in a shared partition.
        if bounds.setdefault(job.connection_id, interval) == interval:
            groups[job.source_kind].append(job)
    repeated: set[int] = set()
    if realtime := groups[REALTIME]:
        repeated.update(_repeated_realtime(realtime, publications, now))
    if settlement := groups[SETTLEMENT]:
        repeated.update(_repeated_settlements(settlement, publications, now))
    return [job for job in jobs if job.pk in publications and job.pk not in repeated]


def projection_priorities(  # noqa: C901
    jobs: Sequence[EpiasCollectionJob], now: datetime
) -> dict[int, ProjectionPriority]:
    if not jobs:
        return {}
    today = now.astimezone(TIMEZONE).date()
    yesterday = today - DAY
    window = istanbul_nightly_window(now)
    present_deadline = window[1] if window is not None else None
    result: dict[int, ProjectionPriority] = {}
    remaining: list[EpiasCollectionJob] = []
    for job in jobs:
        end_day = job.period_end_day or job.target_date
        if job.target_date <= yesterday <= end_day:
            result[job.pk] = ProjectionPriority(foreground=True, deadline=present_deadline)
        else:
            result[job.pk] = ProjectionPriority(foreground=False, deadline=None)
            remaining.append(job)
    remaining = _possible_corrections(remaining, now)
    if not remaining:
        return result

    slot = _forecast_slot(today, now)
    plant_windows: dict[int, MeterWindow | None] = {}
    subs = [job.subscription for job in remaining if job.subscription is not None]
    floors = replacement_floors(subs)

    in_window: list[tuple[EpiasCollectionJob, int, date, date, datetime, datetime, datetime]] = []
    for job in remaining:
        sub = job.subscription
        if sub is None:
            continue
        plant_id = job.plant_id
        if plant_id not in plant_windows:
            plant_windows[plant_id] = _plant_meter_window(
                job.plant, job.configuration.measurement_basis, slot, now
            )
        meter_win = plant_windows[plant_id]
        if meter_win is None:
            continue
        start_bound = private_start(sub, job.configuration, replacement_at=floors.get(sub.pk))
        period_start = max(
            datetime.combine(job.target_date, time.min, TIMEZONE).astimezone(UTC), start_bound
        )
        period_end = datetime.combine(
            (job.period_end_day or job.target_date) + DAY, time.min, TIMEZONE
        ).astimezone(UTC)
        overlap_start = max(period_start, meter_win.start)
        overlap_end = min(period_end, meter_win.end)
        if overlap_start >= overlap_end:
            continue
        first_day = overlap_start.astimezone(TIMEZONE).date()
        last_day = (overlap_end - timedelta(microseconds=1)).astimezone(TIMEZONE).date()
        in_window.append(
            (
                job,
                sub.meter_period_start,
                first_day,
                last_day,
                start_bound,
                overlap_start,
                overlap_end,
            )
        )
    if not in_window:
        return result

    incoming_by_job = _load_incoming([job for job, _, _, _, _, _, _ in in_window], now)
    grouped: dict[
        tuple[int, int, int, int, int],
        list[tuple[EpiasCollectionJob, date, date, datetime, datetime, datetime]],
    ] = defaultdict(list)
    for (
        job,
        period_start_rev,
        first_day,
        last_day,
        start_bound,
        overlap_start,
        overlap_end,
    ) in in_window:
        if job.pk not in incoming_by_job:
            continue
        key = (
            job.plant_id,
            job.connection_id,
            period_start_rev,
            job.connection_revision,
            job.configuration.revision,
        )
        grouped[key].append((job, first_day, last_day, start_bound, overlap_start, overlap_end))

    edition_cache: dict[int, list[dict[str, object]]] = {}
    for (_, conn_id, period_start_rev, conn_rev, cfg_rev), items in grouped.items():
        min_day = min(first for _, first, _, _, _, _ in items)
        max_day = max(last for _, _, last, _, _, _ in items)
        base_snapshots = published_meter_snapshots(now).filter(
            target_date__in={day for _, first, last, *_ in items for day in _days(first, last)},
            connection_id=conn_id,
            configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
            configuration__revision__lte=cfg_rev,
            job__connection_revision__gte=period_start_rev,
            job__connection_revision__lte=conn_rev,
        )
        prior_rows = list(
            winning_meter_snapshots(base_snapshots, min_day, max_day).select_related(
                "configuration"
            )
        )
        if not prior_rows:
            continue
        pub_ids = {
            row.meter_publication_id for row in prior_rows if row.meter_publication_id is not None
        } | {incoming_by_job[job.pk].publication_id for job, _, _, _, _, _ in items}
        notices = MeterWithdrawal.by_publication(pub_ids, now)
        effective_hour_kinds: dict[datetime, str] = {}
        settlement_periods = {
            (first, last) for job, first, last, *_ in items if job.source_kind == SETTLEMENT
        }
        if settlement_periods:
            configurations = meter_configurations_at(items[0][0].plant, now)
            for first, last in settlement_periods:
                provider_rows = select_configuration_provider_hours(
                    configurations,
                    datetime.combine(first, time.min, TIMEZONE),
                    datetime.combine(last + DAY, time.min, TIMEZONE),
                    now,
                )
                effective_hour_kinds.update(
                    (row.starts_at.astimezone(UTC), row.source) for row in provider_rows
                )
        prior_by_day = {
            (row.target_date, row.source_kind): row
            for row in sorted(prior_rows, key=lambda snap: snap.configuration.revision)
        }
        for job, first_day, last_day, start_bound, overlap_start, overlap_end in items:
            incoming = incoming_by_job[job.pk]
            if (
                job.source_kind == SETTLEMENT
                and any(
                    overlap_start <= hour < overlap_end and kind == REALTIME
                    for hour, kind in effective_hour_kinds.items()
                )
                and restores_settlement(
                    effective_hour_kinds,
                    _incoming_eligible_hours(
                        incoming, overlap_start, overlap_end, notices, edition_cache
                    ),
                )
            ):
                result[job.pk] = ProjectionPriority(foreground=True, deadline=present_deadline)
                continue
            if _job_is_actionable_correction(
                job,
                first_day,
                last_day,
                start_bound,
                incoming,
                prior_by_day,
                notices,
                edition_cache,
            ):
                result[job.pk] = ProjectionPriority(foreground=True, deadline=present_deadline)
    return result
