from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from pyracast.epias import TIMEZONE
from pyracast.metering import period_store
from pyracast.metering.jobs import ProjectionPriority, readings_equal
from pyracast.metering.market_calendar import istanbul_nightly_window
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterEdition,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterWithdrawal,
)
from pyracast.metering.subscriptions import private_start, replacement_floors
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import latest_capacity
from pyracast.plants.measurements import published_meter_snapshots, winning_meter_snapshots
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.update_clock import MORNING_UTC, grid_passed

from .inputs import MeterWindow, WeatherSite, latest_site_facts, meter_window, undated_plant_facts

DAY = timedelta(days=1)
REALTIME = EpiasSourceKind.REALTIME_GENERATION
SETTLEMENT = EpiasSourceKind.SETTLEMENT_INJECTION


@dataclass(frozen=True, slots=True)
class _Incoming:
    publication_id: int | None
    collected_at: datetime
    complete: bool
    has_readings: bool
    readings: int | list[dict[str, object]]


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
    if job.requirement_id is not None and job.requirement is not None:
        return job.requirement.receipt_id
    return None


def _load_incoming(jobs: Sequence[EpiasCollectionJob], now: datetime) -> dict[int, _Incoming]:
    receipt_ids = {rid for job in jobs if (rid := _receipt_id(job)) is not None}
    by_receipt: dict[int, _Incoming] = {}
    if receipt_ids:
        for (
            receipt_id,
            acquired_at,
            publication_id,
            complete,
            reported_hours,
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
            "edition__period_complete",
            "edition__reported_hours",
            "edition_id",
        ):
            by_receipt[receipt_id] = _Incoming(
                publication_id=publication_id,
                collected_at=acquired_at,
                complete=complete,
                has_readings=reported_hours > 0,
                readings=edition_id,
            )
    incoming: dict[int, _Incoming] = {}
    for job in jobs:
        job_receipt_id = _receipt_id(job)
        if job_receipt_id is not None:
            if found := by_receipt.get(job_receipt_id):
                incoming[job.pk] = found
            continue
        if job.requirement is None or period_store.store is None:
            continue
        held = period_store.store.held(job.requirement)
        if held is None or held.available_at > now:
            continue
        end_day = held.data.end_day or held.data.day
        expected = ((end_day - held.data.day).days + 1) * 24
        supplied = sum(reading.total is not None for reading in held.data.readings)
        incoming[job.pk] = _Incoming(
            publication_id=held.publication.pk if held.publication is not None else None,
            collected_at=held.data.collected_at,
            complete=supplied == expected,
            has_readings=bool(held.data.readings),
            readings=[
                {
                    "hour": reading.hour,
                    "period_start": reading.period_start.isoformat(),
                    "period_end": reading.period_end.isoformat(),
                    "total_mwh": str(reading.total) if reading.total is not None else None,
                    "sun_mwh": str(reading.sun) if reading.sun is not None else None,
                }
                for reading in held.data.readings
            ],
        )
    return incoming


def _incoming_day_readings(
    incoming: _Incoming,
    day: date,
    edition_cache: dict[int, list[dict[str, object]]],
) -> list[dict[str, object]]:
    if isinstance(incoming.readings, int):
        edition_id = incoming.readings
        if edition_id not in edition_cache:
            raw = (
                MeterEdition.objects.filter(pk=edition_id)
                .values_list("readings", flat=True)
                .first()
            )
            edition_cache[edition_id] = list(raw) if raw else []
        source = edition_cache[edition_id]
    else:
        source = incoming.readings
    return [
        row
        for row in source
        if datetime.fromisoformat(str(row["period_start"])).astimezone(TIMEZONE).date() == day
    ]


def _day_withdrawn(
    snapshot: EpiasSnapshot, day: date, notices: Mapping[int, list[MeterWithdrawal]]
) -> bool:
    return snapshot.meter_publication_id is not None and any(
        notice.overlaps_day(day) for notice in notices.get(snapshot.meter_publication_id, ())
    )


def _same_kind_correction(
    known: EpiasSnapshot,
    incoming: _Incoming,
    day: date,
    notices: Mapping[int, list[MeterWithdrawal]],
    edition_cache: dict[int, list[dict[str, object]]],
) -> bool:
    if _day_withdrawn(known, day, notices):
        return incoming.has_readings and (
            incoming.publication_id is None or incoming.publication_id != known.meter_publication_id
        )
    if known.complete and not incoming.complete:
        return False
    if (
        incoming.publication_id is not None
        and known.meter_publication_id == incoming.publication_id
    ):
        return False
    if known.complete and incoming.collected_at < known.collected_at:
        return False
    if not known.complete and incoming.complete:
        return True
    if incoming.publication_id is not None and known.meter_publication_id is not None:
        return True
    return not readings_equal(known.readings, _incoming_day_readings(incoming, day, edition_cache))


def _job_is_actionable_correction(
    job: EpiasCollectionJob,
    first_day: date,
    last_day: date,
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
            if rt_known is not None and _same_kind_correction(
                rt_known, incoming, current, notices, edition_cache
            ):
                return True
        else:
            if st_known is not None:
                if _same_kind_correction(st_known, incoming, current, notices, edition_cache):
                    return True
            elif rt_known is not None and incoming.has_readings:
                return True
        current += DAY
    return False


def projection_priorities(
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
    if not remaining:
        return result

    slot = _forecast_slot(today, now)
    plant_windows: dict[int, MeterWindow | None] = {}
    subs = [job.subscription for job in remaining if job.subscription is not None]
    floors = replacement_floors(subs)

    in_window: list[tuple[EpiasCollectionJob, int, date, date]] = []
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
        in_window.append((job, sub.meter_period_start, first_day, last_day))
    if not in_window:
        return result

    incoming_by_job = _load_incoming([job for job, _, _, _ in in_window], now)
    grouped: dict[tuple[int, int, int, int], list[tuple[EpiasCollectionJob, date, date]]] = (
        defaultdict(list)
    )
    for job, period_start_rev, first_day, last_day in in_window:
        if job.pk not in incoming_by_job:
            continue
        key = (
            job.connection_id,
            period_start_rev,
            job.connection_revision,
            job.configuration.code_run,
        )
        grouped[key].append((job, first_day, last_day))

    edition_cache: dict[int, list[dict[str, object]]] = {}
    for (conn_id, period_start_rev, conn_rev, code_run), items in grouped.items():
        min_day = min(first for _, first, _ in items)
        max_day = max(last for _, _, last in items)
        max_cfg_rev = max(job.configuration.revision for job, _, _ in items)
        prior_rows = list(
            winning_meter_snapshots(
                published_meter_snapshots(now).filter(
                    connection_id=conn_id,
                    configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
                    configuration__code_run=code_run,
                    configuration__revision__lte=max_cfg_rev,
                    job__connection_revision__gte=period_start_rev,
                    job__connection_revision__lte=conn_rev,
                ),
                min_day,
                max_day,
            ).select_related("configuration")
        )
        if not prior_rows:
            continue
        pub_ids = {
            row.meter_publication_id for row in prior_rows if row.meter_publication_id is not None
        }
        notices = MeterWithdrawal.by_publication(pub_ids, now) if pub_ids else {}
        for job, first_day, last_day in items:
            prior_by_day: dict[tuple[date, str], EpiasSnapshot] = {}
            for row in sorted(prior_rows, key=lambda snap: snap.configuration.revision):
                if row.configuration.revision <= job.configuration.revision:
                    prior_by_day[(row.target_date, row.source_kind)] = row
            if _job_is_actionable_correction(
                job,
                first_day,
                last_day,
                incoming_by_job[job.pk],
                prior_by_day,
                notices,
                edition_cache,
            ):
                result[job.pk] = ProjectionPriority(foreground=True, deadline=present_deadline)
    return result
