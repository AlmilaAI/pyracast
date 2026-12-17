import logging
from calendar import monthrange
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from itertools import chain
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.collection_window import nightly_window
from pyracast.metering.meter_periods import (
    current_evidence,
    meter_period_jobs,
    settlement_collection_eligible,
    settlement_connections,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterWithdrawal,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge
from pyracast.metering.operations import locked_metering_plant
from pyracast.plants.models import PlantConfiguration, active_plant
from pyracast.plants.operations import configuration_is_current
from pyracast.regions.models import approved_at_current_revision

__all__ = [
    "HISTORY_DAYS",
    "HORIZON_DAYS",
    "INITIAL_SETTLEMENT_MONTHS",
    "MARKET_ZONE",
    "REPAIRS_PER_NIGHT",
    "REPAIR_NIGHTS",
    "ROLLING_DAYS",
    "ROLLING_MONTHS",
    "SETTLEMENT_RECHECK",
    "ProductionRange",
    "due_settlement_connections",
    "enqueue_connection",
    "enqueue_due_epias_jobs",
    "enqueue_initial_backfill",
    "enqueue_settlement_backfill",
    "production_range",
    "provider_plant",
    "record_knowledge",
    "repair_connection",
    "settlement_candidate",
    "settlement_check_due",
    "uncollected_initial_slots",
]

MARKET_ZONE = ZoneInfo("Europe/Istanbul")
INITIAL_SETTLEMENT_MONTHS = 12
SETTLEMENT_RECHECK = timedelta(days=1)
HISTORY_DAYS = 366
HORIZON_DAYS = 90
ROLLING_DAYS = 7
ROLLING_MONTHS = 3
# A slot whose repairs keep failing after a request is repaired on at most this many nights, so a
# deterministic failure ends visibly; each repair job ends after three requests.
REPAIR_NIGHTS = 3
REPAIRS_PER_NIGHT = 31

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)


def _open_night(zone: str, now: datetime) -> tuple[datetime, datetime] | None:
    window = nightly_window(now.astimezone(ZoneInfo(zone)).date(), zone)
    return window if window is not None and window[0] <= now < window[1] else None


def _daily_window(connection: EpiasConnection, now: datetime) -> tuple[datetime, datetime] | None:
    window = _open_night(connection.plant.region.timezone, now)
    if window is None or window[0] < connection.updated_at:
        return None
    return window


def provider_plant(connection: EpiasConnection, kind: str) -> dict[str, object]:
    return {
        "id": connection.settlement_plant_id
        if kind == EpiasSourceKind.SETTLEMENT_INJECTION
        else connection.provider_plant_id,
        "eic": connection.eic,
        "name": connection.name,
        "short_name": "",
    }


def _prior_day(today: date, offset: int) -> date:
    return today - timedelta(days=offset)


def _recent_days(today: date, count: int) -> tuple[date, ...]:
    return tuple(_prior_day(today, offset) for offset in range(1, count + 1))


def _calendar_month(day: date) -> tuple[date, date]:
    return day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1])


def _completed_month(today: date, offset: int) -> tuple[date, date]:
    year, month_index = divmod(today.year * 12 + today.month - 1 - offset, 12)
    return _calendar_month(date(year, month_index + 1, 1))


def _completed_months(today: date, count: int) -> tuple[tuple[date, date], ...]:
    return tuple(_completed_month(today, offset) for offset in range(1, count + 1))


@dataclass(frozen=True)
class ProductionRange:
    realtime_days: tuple[date, ...] = ()
    settlement_months: tuple[tuple[date, date], ...] = ()


def production_range(connection: EpiasConnection, today: date) -> ProductionRange:
    configuration = connection.plant.current_configuration
    if not connection.enabled or configuration is None:
        return ProductionRange()
    first = max(configuration.production_start, _prior_day(today, HISTORY_DAYS))
    months = (today.year - first.year) * 12 + today.month - first.month
    return ProductionRange(
        _recent_days(today, min(HORIZON_DAYS, (today - first).days)),
        _completed_months(today, min(INITIAL_SETTLEMENT_MONTHS, months)),
    )


def _initial_range(
    connection: EpiasConnection, scheduled_for: datetime, now: datetime
) -> ProductionRange:
    scheduled_day = scheduled_for.astimezone(MARKET_ZONE).date()
    initial = production_range(connection, scheduled_day)
    today = now.astimezone(MARKET_ZONE).date()
    if today == scheduled_day:
        return initial
    eligible = production_range(connection, today)
    days = set(eligible.realtime_days)
    months = set(eligible.settlement_months)
    return ProductionRange(
        tuple(day for day in initial.realtime_days if day in days),
        tuple(month for month in initial.settlement_months if month in months),
    )


def _connection_jobs(
    connection: EpiasConnection, configuration: PlantConfiguration
) -> QuerySet[EpiasCollectionJob]:
    """The jobs of the connection's current meter period for this configuration."""
    return EpiasCollectionJob.objects.filter(
        meter_period_jobs(connection), configuration=configuration
    )


def _job_slots(jobs: QuerySet[EpiasCollectionJob]) -> set[tuple[str, date]]:
    return set(_slots(jobs.values_list("source_kind", "target_date").distinct()))


def _whole_slots_of_the_meter(
    connection: EpiasConnection, jobs: QuerySet[EpiasCollectionJob]
) -> set[tuple[str, date]]:
    """Slots these jobs request whole from the connection's meter: a realtime day under its
    realtime id, a calendar month to its last day under its settlement id."""
    rows = (
        jobs.filter(
            Q(
                source_kind=EpiasSourceKind.REALTIME_GENERATION,
                provider_plant__id=connection.provider_plant_id,
            )
            | Q(
                source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
                provider_plant__id=connection.settlement_plant_id,
            ),
            provider_plant__eic=connection.eic,
        )
        .values_list("source_kind", "target_date", "period_end_day")
        .distinct()
    )
    return {
        (kind, target)
        for kind, target, end in rows
        if kind == EpiasSourceKind.REALTIME_GENERATION or (target, end) == _calendar_month(target)
    }


def _uncovered(eligible: ProductionRange, held: set[tuple[str, date]]) -> ProductionRange:
    return ProductionRange(
        tuple(
            day
            for day in eligible.realtime_days
            if (EpiasSourceKind.REALTIME_GENERATION, day) not in held
        ),
        tuple(
            month
            for month in eligible.settlement_months
            if (EpiasSourceKind.SETTLEMENT_INJECTION, month[0]) not in held
        ),
    )


def _oldest_target(eligible: ProductionRange) -> date | None:
    return min(
        (*eligible.realtime_days, *(month for month, _ in eligible.settlement_months)),
        default=None,
    )


def _initial_batch(
    connection: EpiasConnection,
    configuration: PlantConfiguration,
    slot: datetime,
    now: datetime,
) -> tuple[ProductionRange, set[tuple[str, date]]]:
    """The initial range without the slots the meter period collected or the activation holds
    at another time. Only non-superseded jobs occupy the activation slot."""
    if slot > now:
        return ProductionRange(), set()
    eligible = _initial_range(connection, slot, now)
    if not settlement_collection_eligible(connection):
        eligible = ProductionRange(eligible.realtime_days)
    oldest = _oldest_target(eligible)
    if oldest is None:
        return eligible, set()
    jobs = (
        _connection_jobs(connection, configuration)
        .filter(target_date__gte=oldest)
        .exclude(status=EpiasJobStatus.SUPERSEDED)
    )
    activation = jobs.filter(connection_revision=connection.revision)
    at_slot = _job_slots(activation.filter(scheduled_for=slot))
    elsewhere = _whole_slots_of_the_meter(connection, activation.exclude(scheduled_for=slot))
    collected = _whole_slots_of_the_meter(
        connection,
        jobs.filter(connection_revision__lt=connection.revision, status=EpiasJobStatus.SUCCEEDED),
    )
    return _uncovered(eligible, collected | (elsewhere - at_slot)), at_slot


def uncollected_initial_slots(
    connection: EpiasConnection,
    configuration: PlantConfiguration,
    slot: datetime,
    now: datetime,
) -> ProductionRange:
    """The initial batch's slots that neither an earlier activation of the meter period
    collected nor the current activation holds a job for."""
    batch, at_slot = _initial_batch(connection, configuration, slot, now)
    return _uncovered(batch, at_slot)


def _nightly_slot(
    connection: EpiasConnection,
    configuration: PlantConfiguration,
    window: tuple[datetime, datetime],
) -> datetime:
    start, retry_until = window
    yesterday = _prior_day(start.astimezone(MARKET_ZONE).date(), 1)
    return (
        _connection_jobs(connection, configuration)
        .filter(
            target_date=yesterday,
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            scheduled_for__gte=start,
            scheduled_for__lt=retry_until,
            retry_until=retry_until,
        )
        .order_by("scheduled_for", "pk")
        .values_list("scheduled_for", flat=True)
        .first()
    ) or start


def enqueue_connection(
    connection: EpiasConnection, now: datetime, *, initial: bool = False
) -> list[int]:
    plant = connection.plant
    configuration = plant.current_configuration
    if (
        not connection.enabled
        or configuration is None
        or not configuration_is_current(configuration)
    ):
        return []
    scheduled_for = max(connection.updated_at, configuration.created_at) if initial else now
    market_slot = scheduled_for
    retry_until = None
    if scheduled_for > now:
        return []
    if initial:
        region = plant.region
        window = nightly_window(
            scheduled_for.astimezone(ZoneInfo(region.timezone)).date(), region.timezone
        )
        if window is not None and window[0] <= scheduled_for <= now < window[1]:
            retry_until = window[1]
    else:
        window = _daily_window(connection, now)
        if window is None:
            return []
        scheduled_for = _nightly_slot(connection, configuration, window)
        market_slot, retry_until = window
    today = market_slot.astimezone(MARKET_ZONE).date()
    yesterday = _prior_day(today, 1)
    eligible = (
        _initial_batch(connection, configuration, scheduled_for, now)[0]
        if initial
        else production_range(connection, today)
    )
    jobs = []
    days = eligible.realtime_days if initial else eligible.realtime_days[:ROLLING_DAYS]
    for day in days:
        deadline = retry_until if not initial or day == yesterday else None
        job, _ = EpiasCollectionJob.objects.exclude(status=EpiasJobStatus.SUPERSEDED).get_or_create(
            connection=connection,
            plant=plant,
            connection_revision=connection.revision,
            configuration=configuration,
            target_date=day,
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            scheduled_for=scheduled_for,
            defaults={
                "provider_plant": provider_plant(connection, EpiasSourceKind.REALTIME_GENERATION),
                "available_at": now,
                "retry_until": deadline,
                "background": initial and deadline is None,
            },
        )
        if job.background and day == yesterday and deadline is not None:
            EpiasCollectionJob.objects.filter(pk=job.pk, background=True).update(
                background=False, retry_until=deadline, dispatched_at=None
            )
        jobs.append(job.pk)
    month_limit = INITIAL_SETTLEMENT_MONTHS if initial else 3 if today.weekday() == 0 else 2
    jobs.extend(
        _enqueue_settlement_months(
            connection,
            configuration,
            eligible.settlement_months[:month_limit],
            scheduled_for,
            now,
            None if initial else retry_until,
        )
    )
    return jobs


def _enqueue_settlement_months(
    connection: EpiasConnection,
    configuration: PlantConfiguration,
    months: tuple[tuple[date, date], ...],
    scheduled_for: datetime,
    now: datetime,
    retry_until: datetime | None,
) -> list[int]:
    if not settlement_collection_eligible(connection):
        return []
    jobs = []
    for month_start, month_end in months:
        job, _ = EpiasCollectionJob.objects.exclude(status=EpiasJobStatus.SUPERSEDED).get_or_create(
            connection=connection,
            plant_id=connection.plant_id,
            connection_revision=connection.revision,
            configuration=configuration,
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            target_date=month_start,
            scheduled_for=scheduled_for,
            defaults={
                "period_end_day": month_end,
                "background": retry_until is None,
                "provider_plant": provider_plant(connection, EpiasSourceKind.SETTLEMENT_INJECTION),
                "available_at": now,
                "retry_until": retry_until,
            },
        )
        jobs.append(job.pk)
    return jobs


def _horizon(connection: EpiasConnection, today: date) -> dict[tuple[str, date], date | None]:
    eligible = production_range(connection, today)
    slots: dict[tuple[str, date], date | None] = {
        (EpiasSourceKind.REALTIME_GENERATION, day): None
        for day in eligible.realtime_days[ROLLING_DAYS:]
    }
    if settlement_collection_eligible(connection):
        for month_start, month_end in eligible.settlement_months[ROLLING_MONTHS:]:
            slots[(EpiasSourceKind.SETTLEMENT_INJECTION, month_start)] = month_end
    return slots


def _slot(source_kind: str, target_date: date) -> tuple[str, date]:
    if source_kind == EpiasSourceKind.SETTLEMENT_INJECTION:
        return source_kind, target_date.replace(day=1)
    return source_kind, target_date


def _slots(rows: Iterable[tuple[str, date]]) -> list[tuple[str, date]]:
    return [_slot(kind, target) for kind, target in rows]


def _failed_repairs(
    connection: EpiasConnection, jobs: QuerySet[EpiasCollectionJob]
) -> Counter[tuple[str, date]]:
    horizons: dict[date, set[tuple[str, date]]] = {}
    failed: Counter[tuple[str, date]] = Counter()
    for kind, target, scheduled_for in jobs.filter(
        status=EpiasJobStatus.FAILED, retry_until__isnull=False, attempts__gt=0
    ).values_list("source_kind", "target_date", "scheduled_for"):
        night = scheduled_for.astimezone(MARKET_ZONE).date()
        if night not in horizons:
            horizons[night] = set(_horizon(connection, night))
        if (key := _slot(kind, target)) in horizons[night]:
            failed[key] += 1
    return failed


def repair_connection(
    connection: EpiasConnection, configuration: PlantConfiguration, now: datetime
) -> list[int]:
    window = _daily_window(connection, now)
    if window is None or not configuration_is_current(configuration):
        return []
    slot, retry_until = window
    horizon = _horizon(connection, slot.astimezone(MARKET_ZONE).date())
    if not horizon:
        return []
    oldest = min(target for _, target in horizon)
    jobs = (
        _connection_jobs(connection, configuration)
        .filter(target_date__gte=oldest)
        .exclude(status=EpiasJobStatus.SUPERSEDED)
    )
    kinds_and_dates = ("source_kind", "target_date")
    tonight = set(_slots(jobs.filter(scheduled_for=slot).values_list(*kinds_and_dates)))
    busy = set(
        _slots(
            jobs.filter(status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)).values_list(
                *kinds_and_dates
            )
        )
    )
    snapshots = list(
        EpiasSnapshot.objects.filter(
            job__in=jobs.values("pk"), target_date__gte=oldest
        ).values_list("source_kind", "target_date", "meter_publication_id", "available_at")
    )
    notices = MeterWithdrawal.by_publication(
        {pk for _, _, pk, _ in snapshots if pk is not None}, now
    )
    last_read: dict[tuple[str, date], datetime] = {}
    withdrawn: dict[tuple[str, date], datetime] = {}
    for kind, day, publication, available in snapshots:
        key = _slot(kind, day)
        last_read[key] = max(last_read.get(key, available), available)
        for notice in notices.get(publication or 0, []):
            if notice.overlaps_day(day):
                withdrawn[key] = max(withdrawn.get(key, notice.effective_at), notice.effective_at)
    collected = {
        key for key, at in last_read.items() if key not in withdrawn or at >= withdrawn[key]
    }
    failures = _failed_repairs(connection, jobs)
    candidates = sorted(
        (
            key
            for key in horizon.keys() - tonight - busy - collected
            if failures[key] < REPAIR_NIGHTS
        ),
        key=lambda key: (key[1], key[0]),
        reverse=True,
    )
    for kind, target in candidates[: max(REPAIRS_PER_NIGHT - len(tonight & horizon.keys()), 0)]:
        EpiasCollectionJob.objects.exclude(status=EpiasJobStatus.SUPERSEDED).get_or_create(
            connection=connection,
            plant_id=connection.plant_id,
            connection_revision=connection.revision,
            configuration=configuration,
            source_kind=kind,
            target_date=target,
            scheduled_for=slot,
            defaults={
                "period_end_day": horizon[(kind, target)],
                "provider_plant": provider_plant(connection, kind),
                "available_at": now,
                "retry_until": retry_until,
            },
        )
    return [
        pk
        for pk, kind, target in jobs.filter(
            scheduled_for=slot, connection_revision=connection.revision
        )
        .order_by("source_kind", "-target_date", "pk")
        .values_list("pk", *kinds_and_dates)
        if (kind, target) in horizon
    ]


def enqueue_due_epias_jobs(*, now: datetime | None = None) -> list[int]:
    now = now or timezone.now()
    if now.tzinfo is None:
        raise ValidationError("An aware timestamp is required.")
    connections = list(
        EpiasConnection.objects.filter(active_plant("plant__"), enabled=True)
        .exclude(pk__in=_deferrals.active(now))
        .select_related("plant")
        .order_by("pk")
    )
    batches = isolate(
        connections,
        partial(_enqueue_due_connection, now=now),
        logger=logger,
        event="metering_connection_failed",
        name=lambda connection: f"connection:{connection.pk}",
        back_off=lambda connection: _deferrals.defer(connection.pk, now),
    )
    return list(dict.fromkeys(chain.from_iterable(batches)))


def settlement_check_due(connection: EpiasConnection, now: datetime) -> bool:
    configuration = connection.plant.current_configuration
    return (
        configuration is not None
        and _settlement_window_due(connection, now)
        and configuration_is_current(configuration)
    )


def _settlement_window_due(connection: EpiasConnection, now: datetime) -> bool:
    return (
        connection.enabled
        and connection.plant.region.timezone == MARKET_ZONE.key
        and settlement_connections(recheck=True)
        .filter(pk=connection.pk, revision=connection.revision)
        .exists()
        and (
            connection.settlement_checked_at is None
            or connection.settlement_checked_at <= now - SETTLEMENT_RECHECK
        )
        and _daily_window(connection, now) is not None
    )


def due_settlement_connections(now: datetime, limit: int) -> list[EpiasConnection]:
    window = _open_night(MARKET_ZONE.key, now)
    if window is None:
        return []
    rows = settlement_connections(recheck=True).filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        Q(settlement_checked_at__isnull=True)
        | Q(settlement_checked_at__lte=now - SETTLEMENT_RECHECK),
        plant__region__timezone=MARKET_ZONE.key,
        updated_at__lte=window[0],
        plant__current_configuration__region_revision=F("plant__region__approved_revision"),
        plant__current_configuration__region_id=F("plant__region_id"),
        plant__current_configuration__plant_id=F("plant_id"),
    )
    return list(
        rows.annotate(evidence_id=Subquery(current_evidence().values("pk")[:1]))
        .select_related("plant__region", "plant__current_configuration")
        .order_by(Coalesce(F("settlement_checked_at") + SETTLEMENT_RECHECK, "updated_at"), "pk")[
            :limit
        ]
    )


def settlement_candidate(now: datetime) -> tuple[datetime, int] | None:
    candidates = due_settlement_connections(now, 1)
    if not candidates:
        return None
    row = candidates[0]
    due_at = (
        row.settlement_checked_at + SETTLEMENT_RECHECK
        if row.settlement_checked_at
        else row.updated_at
    )
    return due_at, row.pk


def enqueue_settlement_backfill(connection: EpiasConnection, now: datetime) -> list[int]:
    configuration = connection.plant.current_configuration
    if (
        configuration is None
        or not settlement_collection_eligible(connection)
        or not configuration_is_current(configuration)
    ):
        return []
    window = _daily_window(connection, now)
    slot = _nightly_slot(connection, configuration, window) if window else now
    today = (window[0] if window else now).astimezone(MARKET_ZONE).date()
    months = production_range(connection, today).settlement_months
    scheduled_months = set(
        _connection_jobs(connection, configuration)
        .filter(
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            provider_plant__id=connection.settlement_plant_id,
            provider_plant__eic=connection.eic,
        )
        .exclude(status=EpiasJobStatus.SUPERSEDED)
        .values_list("target_date", "period_end_day")
    )
    return _enqueue_settlement_months(
        connection,
        configuration,
        tuple(month for month in months if month not in scheduled_months),
        slot,
        now,
        window[1] if window else None,
    )


def enqueue_initial_backfill(connection: EpiasConnection, now: datetime) -> list[int]:
    configuration = connection.plant.current_configuration
    if configuration is None or not _missing_initial_slots(connection, configuration, now):
        return []
    return enqueue_connection(connection, now, initial=True)


def _missing_initial_slots(
    connection: EpiasConnection, configuration: PlantConfiguration, now: datetime
) -> bool:
    slot = max(connection.updated_at, configuration.created_at)
    missing = uncollected_initial_slots(connection, configuration, slot, now)
    return bool(missing.realtime_days or missing.settlement_months)


def _enqueue_due_connection(connection: EpiasConnection, now: datetime) -> list[int]:
    identifiers: list[int] = []
    with transaction.atomic():
        plant = locked_metering_plant(connection.plant_id, region_id=connection.plant.region_id)
        if plant is None:
            return identifiers
        current = EpiasConnection.objects.select_for_update().filter(pk=connection.pk).first()
        if current is None or not current.enabled:
            return identifiers
        current.plant = plant
        configuration = plant.current_configuration
        if configuration is None:
            return identifiers
        identifiers.extend(enqueue_initial_backfill(current, now))
        identifiers.extend(enqueue_connection(current, now))
        identifiers.extend(repair_connection(current, configuration, now))
    return identifiers
