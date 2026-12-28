from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from datetime import date, datetime, time, timedelta
from functools import reduce
from operator import or_

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Count, Exists, F, Max, OuterRef, Q, QuerySet, Value, When
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import require_platform_admin
from pyracast.epias import TIMEZONE
from pyracast.metering.market_admission import job_retry_at, shared_provider_pause_until
from pyracast.metering.market_priority import FIRST_PLAN_TIME
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSource,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_publication_runtime import seed_official_requests
from pyracast.metering.official_schedule_history import (
    PlanHistory,
    before_plan_history,
    plan_history_starts,
    pre_market_jobs,
)
from pyracast.metering.official_schedule_knowledge import (
    complete_receipts,
    outdated_receipts,
    reconcile_official_schedule_availability,
)
from pyracast.metering.official_schedule_policy import (
    DAILY_RETRY as DAILY_RETRY,
)
from pyracast.metering.official_schedule_policy import (
    DAY as DAY,
)
from pyracast.metering.official_schedule_policy import (
    HISTORY_DAYS as HISTORY_DAYS,
)
from pyracast.metering.official_schedule_policy import (
    PUBLICATION_DEADLINE as PUBLICATION_DEADLINE,
)
from pyracast.metering.official_schedule_policy import (
    RETURN_PAUSES as RETURN_PAUSES,
)
from pyracast.metering.official_schedule_precedence import (
    preferred_schedule_days,
    preferred_schedule_mappings,
)
from pyracast.metering.official_subscriptions import verified_by_current_meter
from pyracast.plants.models import Plant, active_plant
from pyracast.regions.models import Region, approved_at_current_revision

# Bounds one dispatcher cycle, not the collection: a plant's whole year is created together.
HISTORY_PER_CYCLE = 5 * HISTORY_DAYS
RECHECK_WAIT = timedelta(hours=1)
MISSED_STATUSES = (EpiasJobStatus.FAILED, EpiasJobStatus.AWAITING_PUBLICATION)
PUBLICATION_GAPS = (EpiasJobError.UNPUBLISHED_DATA, EpiasJobError.PARTIAL_DATA)
_RETURNING_JOBS = Q(automatic_returns__gt=0, recheck_requested_at__isnull=True)


def schedule_plants() -> QuerySet[Plant]:
    return Plant.objects.active().filter(
        approved_at_current_revision("region__"), region__timezone=TIMEZONE.key
    )


def eligible_mappings() -> QuerySet[OfficialScheduleMapping]:
    return OfficialScheduleMapping.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        revoked_at__isnull=True,
        plant__region__timezone=str(TIMEZONE),
    )


def verified_by(revision: int | OuterRef) -> Q:
    return Q(verified_revision_id=revision)


def removed_under(revision: int | OuterRef) -> Q:
    return Q(revoked_by__isnull=False, verified_revision_id=revision)


def eligible_collection_mappings() -> QuerySet[OfficialScheduleMapping]:
    return eligible_mappings().filter(
        Q(connection_revision__isnull=True) | verified_by_current_meter()
    )


def mapping_change_holds() -> QuerySet[ScheduleDiscoveryJob]:
    return ScheduleDiscoveryJob.objects.filter(
        last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED
    )


def jobs_blocked_by_mapping_change(daily_jobs: Q) -> Q:
    return (daily_jobs | _RETURNING_JOBS) & Q(
        mapping__connection_revision_id__in=mapping_change_holds().values("connection_revision_id")
    )


def _unarchived_without_mapping_change() -> Q:
    archived = complete_receipts().filter(
        mapping_id=OuterRef("mapping_id"), target_date=OuterRef("target_date")
    )
    changed = OfficialScheduleMapping.objects.filter(
        pk=OuterRef("mapping_id"),
        connection_revision_id__in=mapping_change_holds().values("connection_revision_id"),
    )
    return Q(~Exists(archived), ~Exists(changed))


def _before_publication_deadline(day: date, at: datetime, reason: str) -> bool:
    return (
        reason not in PUBLICATION_GAPS
        or at < datetime.combine(day, time.min, TIMEZONE) + PUBLICATION_DEADLINE
    )


def automatic_return_window_open(job: OfficialScheduleJob, now: datetime, reason: str) -> bool:
    today = now.astimezone(TIMEZONE).date()
    first = today - (HISTORY_DAYS - 1) * DAY
    return first <= job.target_date and _before_publication_deadline(job.target_date, now, reason)


def automatic_return_at(job: OfficialScheduleJob, now: datetime, reason: str) -> datetime | None:
    if (
        job.automatic_returns >= len(RETURN_PAUSES)
        or job.recheck_requested_at is not None
        or not OfficialScheduleJob.objects.filter(
            _unarchived_without_mapping_change(), pk=job.pk
        ).exists()
    ):
        return None
    pause_until = max(job.provider_pause_until or now, shared_provider_pause_until(now))
    retry_at = job_retry_at(now, 0, pause_until, minimum=RETURN_PAUSES[job.automatic_returns])
    return retry_at if automatic_return_window_open(job, retry_at, reason) else None


def _resumable_jobs(jobs: QuerySet[OfficialScheduleJob]) -> QuerySet[OfficialScheduleJob]:
    return jobs.filter(
        _unarchived_without_mapping_change(),
        Q(last_error__in=("", EpiasJobError.PROVIDER_FAILURE)) | Q(automatic_returns__gt=0),
        status=EpiasJobStatus.SUPERSEDED,
        recheck_requested_at__isnull=True,
    )


def _collection_available_at(day: date, now: datetime) -> datetime:
    return max(now, datetime.combine(day, FIRST_PLAN_TIME, TIMEZONE))


def _daily_retry_until(day: date) -> datetime:
    return datetime.combine(day, time.min, TIMEZONE) + DAILY_RETRY


def _history_jobs(
    mapping: OfficialScheduleMapping,
    first: date,
    last: date,
    now: datetime,
    *,
    limit: int,
    preferred_dates: set[date] | None = None,
    resume_superseded: bool = False,
) -> list[OfficialScheduleJob]:
    last_covered = last if mapping.ends_before is None else min(last, mapping.ends_before - DAY)
    first_covered = max(first, mapping.starts_on)
    if preferred_dates is None and mapping.source == OfficialScheduleSource.EPIAS_PMS:
        overrides = eligible_mappings().filter(
            Q(ends_before__isnull=True) | Q(ends_before__gt=first_covered),
            plant_id=mapping.plant_id,
            source=OfficialScheduleSource.MANUAL,
            starts_on__lte=last_covered,
        )
        preferred_dates = _selected_dates([mapping, *overrides], first_covered, last_covered).get(
            mapping.pk, set()
        )
    existing = OfficialScheduleJob.objects.filter(
        mapping=mapping, target_date__range=(first_covered, last_covered)
    )
    available_jobs = set(existing.values_list("target_date", flat=True))
    suspended = (
        {job.target_date: job for job in _resumable_jobs(existing).only("target_date")}
        if resume_superseded
        else {}
    )
    archived = set(
        complete_receipts()
        .filter(mapping=mapping, target_date__range=(first_covered, last_covered))
        .values_list("target_date", flat=True)
    )
    today = now.astimezone(TIMEZONE).date()
    rows = []
    for offset in range((last_covered - first_covered).days + 1):
        day = last_covered - offset * DAY
        if (preferred_dates is not None and day not in preferred_dates) or day in archived:
            continue
        if day in suspended:
            rows.append(suspended[day])
        elif day not in available_jobs:
            rows.append(
                OfficialScheduleJob(
                    mapping=mapping,
                    target_date=day,
                    available_at=_collection_available_at(day, now),
                    retry_until=_daily_retry_until(day) if day == today else None,
                )
            )
        if len(rows) == limit:
            break
    return rows


def _requeue_outdated_days(first: date, now: datetime) -> None:
    mappings = preferred_schedule_mappings(eligible_collection_mappings(), OuterRef("target_date"))
    outdated = outdated_receipts().filter(
        mapping_id=OuterRef("mapping_id"), target_date=OuterRef("target_date")
    )
    OfficialScheduleJob.objects.filter(
        Exists(mappings.filter(pk=OuterRef("mapping_id"))),
        Exists(outdated),
        target_date__gte=first,
        status=EpiasJobStatus.SUCCEEDED,
    ).update(
        status=EpiasJobStatus.PENDING,
        attempts=0,
        automatic_returns=0,
        dispatched_at=None,
        available_at=now,
        retry_until=None,
        recheck_requested_at=None,
    )


def _history_mappings(
    candidates: QuerySet[OfficialScheduleMapping],
    floor: date,
    today: date,
    starts: Mapping[int, date],
) -> list[OfficialScheduleMapping]:
    """The mappings, least recently served first, for which `_history_jobs` may queue a day."""
    history = (
        Q(target_date__gte=floor, target_date__lt=today)
        & Q(target_date__gte=F("mapping__starts_on"))
        & (Q(mapping__ends_before=None) | Q(target_date__lt=F("mapping__ends_before")))
    )
    earlier = before_plan_history(starts)
    jobs = OfficialScheduleJob.objects.filter(history).exclude(earlier)
    mappings = list(
        candidates.annotate(
            resume=Exists(_resumable_jobs(jobs).filter(mapping_id=OuterRef("pk"))),
            last_history=Max(
                "collection_jobs__created_at", filter=Q(collection_jobs__retry_until__isnull=True)
            ),
        ).order_by(F("last_history").asc(nulls_first=True), "pk")
    )
    if not mappings:
        return []
    held = Counter(dict(jobs.values_list("mapping_id").annotate(days=Count("pk"))))

    def lacks_days(mapping: OfficialScheduleMapping) -> bool:
        due = min(today, mapping.ends_before or today) - max(
            starts.get(mapping.pk, floor), mapping.starts_on
        )
        return held[mapping.pk] < due.days

    # A saved plan needs no job. Its days are read only for mappings that lack jobs.
    same_day = OfficialScheduleJob.objects.filter(
        mapping_id=OuterRef("mapping_id"), target_date=OuterRef("target_date")
    )
    saved = (
        complete_receipts()
        .filter(
            history, ~Exists(same_day), mapping_id__in=[m.pk for m in mappings if lacks_days(m)]
        )
        .exclude(earlier)
    )
    held.update(
        dict(saved.values_list("mapping_id").annotate(days=Count("target_date", distinct=True)))
    )
    return [mapping for mapping in mappings if mapping.resume or lacks_days(mapping)]


def enqueue_official_schedule_jobs(now: datetime) -> None:
    reconcile_official_schedule_availability()
    seed_official_requests(now)
    today = now.astimezone(TIMEZONE).date()
    available_at = _collection_available_at(today, now)
    expires_at = _daily_retry_until(today)
    mappings = preferred_schedule_mappings(eligible_collection_mappings(), today).exclude(
        connection_revision__official_schedule_discovery__last_error=(
            OfficialScheduleDiscoveryError.MAPPING_CHANGED
        )
    )
    _resumable_jobs(
        OfficialScheduleJob.objects.filter(mapping__in=mappings, target_date=today)
    ).update(status=EpiasJobStatus.PENDING, dispatched_at=None)
    OfficialScheduleJob.objects.bulk_create(
        (
            OfficialScheduleJob(
                mapping_id=identifier,
                target_date=today,
                available_at=available_at,
                retry_until=expires_at,
            )
            for identifier in mappings.exclude(collection_jobs__target_date=today)
            .exclude(
                Exists(complete_receipts().filter(mapping_id=OuterRef("pk"), target_date=today))
            )
            .values_list("pk", flat=True)
        ),
        ignore_conflicts=True,
    )
    floor = today - (HISTORY_DAYS - 1) * DAY
    _requeue_outdated_days(floor, now)
    _queue_history(floor, today, now)


def _queue_history(floor: date, today: date, now: datetime) -> None:
    candidates = (
        eligible_collection_mappings()
        .filter(starts_on__lt=today)
        .filter(Q(ends_before__isnull=True) | Q(ends_before__gt=floor))
    )
    starts = plan_history_starts(candidates.values_list("pk", flat=True), floor)
    OfficialScheduleJob.objects.filter(
        pre_market_jobs(starts), status=EpiasJobStatus.PENDING
    ).update(
        status=EpiasJobStatus.SUPERSEDED,
        dispatched_at=None,
    )
    pending: list[OfficialScheduleJob] = []
    for mapping in _history_mappings(candidates, floor, today, starts):
        pending.extend(
            _history_jobs(
                mapping,
                starts.get(mapping.pk, floor),
                today - DAY,
                now,
                limit=HISTORY_PER_CYCLE - len(pending),
                resume_superseded=True,
            )
        )
        if len(pending) == HISTORY_PER_CYCLE:
            break
    resumed = [job.pk for job in pending if job.pk is not None]
    if resumed:
        _resumable_jobs(OfficialScheduleJob.objects.filter(pk__in=resumed)).update(
            status=EpiasJobStatus.PENDING, dispatched_at=None
        )
    OfficialScheduleJob.objects.bulk_create(
        [job for job in pending if job.pk is None], ignore_conflicts=True
    )


def _lock_plant(actor: User, plant_id: int) -> None:
    require_platform_admin(actor)
    require_platform_admin(User.objects.select_for_update(no_key=True).get(pk=actor.pk))
    region_id = Plant.objects.values_list("region_id", flat=True).get(pk=plant_id)
    Region.objects.active().select_for_update().get(pk=region_id)
    Plant.objects.select_for_update().get(pk=plant_id)


def _selected_dates(
    mappings: list[OfficialScheduleMapping], first: date, last: date
) -> dict[int, set[date]]:
    return _dates_by_mapping(preferred_schedule_days(mappings, first, last))


def _dates_by_mapping(days: dict[date, OfficialScheduleMapping]) -> dict[int, set[date]]:
    dates: dict[int, set[date]] = {}
    for day, mapping in days.items():
        dates.setdefault(mapping.pk, set()).add(day)
    return dates


def collection_days(plant_id: int, first: date, last: date) -> dict[date, OfficialScheduleMapping]:
    mappings = list(
        eligible_collection_mappings().filter(
            Q(ends_before__isnull=True) | Q(ends_before__gt=first),
            plant_id=plant_id,
            starts_on__lte=last,
        )
    )
    history = PlanHistory.read({mapping.pk for mapping in mappings}, first)
    return history.expected_days(preferred_schedule_days(mappings, first, last))


def _jobs_for_collection_days(
    days: dict[date, OfficialScheduleMapping],
) -> QuerySet[OfficialScheduleJob]:
    dates = _dates_by_mapping(days)
    selected_days = reduce(
        or_,
        (Q(mapping_id=mapping_id, target_date__in=days) for mapping_id, days in dates.items()),
        Q(pk__in=()),
    )
    return OfficialScheduleJob.objects.filter(selected_days)


def _missed_job() -> Q:
    return Q(status__in=MISSED_STATUSES) & _unarchived_without_mapping_change()


def settled_collection_jobs(
    mapping_ids: Collection[int], first: date, last: date
) -> Iterable[tuple[int, date, str, bool]]:
    resumable = _resumable_jobs(OfficialScheduleJob.objects.filter(pk=OuterRef("pk")))
    return (
        OfficialScheduleJob.objects.filter(
            Q(status__in=MISSED_STATUSES)
            | (Q(status=EpiasJobStatus.SUPERSEDED) & ~Exists(resumable)),
            mapping_id__in=mapping_ids,
            target_date__range=(first, last),
        )
        .annotate(missed=_missed_job())
        .values_list("mapping_id", "target_date", "status", "missed")
    )


def missed_schedule_jobs(plant_id: int, today: date) -> QuerySet[OfficialScheduleJob]:
    first = today - (HISTORY_DAYS - 1) * DAY
    days = collection_days(plant_id, first, today)
    return _jobs_for_collection_days(days).filter(_missed_job())


@transaction.atomic
def retry_missed_official_schedules(actor: User, plant_id: int, *, now: datetime) -> int:
    _lock_plant(actor, plant_id)
    jobs = missed_schedule_jobs(plant_id, now.astimezone(TIMEZONE).date())
    locked = list(jobs.select_for_update().order_by("pk").values_list("pk", flat=True))
    return jobs.filter(pk__in=locked).update(
        status=EpiasJobStatus.PENDING,
        attempts=0,
        repair_requested=True,
        last_error="",
        dispatched_at=None,
        available_at=now,
        retry_until=Case(When(retry_until__gt=now, then=F("retry_until")), default=Value(None)),
    )


def resume_shadowed_schedule_jobs(
    plant_id: int, starts_on: date, ends_before: date | None, *, now: datetime
) -> None:
    jobs = OfficialScheduleJob.objects.filter(
        Q(mapping__ends_before__isnull=True) | Q(mapping__ends_before__gt=F("target_date")),
        mapping__in=eligible_collection_mappings().filter(
            plant_id=plant_id, source=OfficialScheduleSource.EPIAS_PMS
        ),
        mapping__starts_on__lte=F("target_date"),
        target_date__gte=starts_on,
        status=EpiasJobStatus.SUPERSEDED,
    ).exclude(jobs_blocked_by_mapping_change(Q(retry_until__gt=now)))
    if ends_before is not None:
        jobs = jobs.filter(target_date__lt=ends_before)
    keep_schedule = Q(last_error=EpiasJobError.PROVIDER_FAILURE) | _RETURNING_JOBS
    jobs.update(
        status=EpiasJobStatus.PENDING,
        attempts=Case(When(keep_schedule, then=F("attempts")), default=Value(0)),
        last_error=Case(When(_RETURNING_JOBS, then=F("last_error")), default=Value("")),
        dispatched_at=None,
        retry_until=Case(
            When(~keep_schedule & Q(retry_until__lte=now), then=Value(None)),
            default=F("retry_until"),
        ),
        available_at=Case(When(keep_schedule, then=F("available_at")), default=Value(now)),
    )


@transaction.atomic
def queue_official_schedule_backfill(
    actor: User, plant_id: int, first: date, last: date, *, now: datetime
) -> int:
    if not 0 <= (last - first).days < HISTORY_DAYS or last > now.astimezone(TIMEZONE).date():
        raise ValidationError(_("Choose up to 366 days through today."))
    _lock_plant(actor, plant_id)
    mappings = list(
        eligible_collection_mappings()
        .select_for_update(of=("self",))
        .filter(
            plant_id=plant_id,
            starts_on__lte=last,
        )
        .filter(Q(ends_before__isnull=True) | Q(ends_before__gt=first))
        .order_by("starts_on")
    )
    days = preferred_schedule_days(mappings, first, last)
    if len(days) != (last - first).days + 1:
        raise ValidationError(_("Every requested day needs a verified UEVÇB mapping."))
    history = PlanHistory.read({mapping.pk for mapping in mappings}, first)
    dates = _dates_by_mapping(history.expected_days(days))
    mapping_ids = list(dates)
    existing = OfficialScheduleJob.objects.filter(
        mapping_id__in=mapping_ids, target_date__range=(first, last)
    )
    archived = complete_receipts().filter(
        mapping_id__in=mapping_ids, target_date__range=(first, last)
    )
    completed = set(archived.values_list("mapping_id", "target_date"))
    jobs = list(
        existing.select_for_update()
        .filter(
            status__in=(
                EpiasJobStatus.FAILED,
                EpiasJobStatus.AWAITING_PUBLICATION,
                EpiasJobStatus.SUPERSEDED,
            )
        )
        .order_by("pk")
    )
    retry = [
        row.pk
        for row in jobs
        if row.target_date in dates[row.mapping_id]
        and (row.mapping_id, row.target_date) not in completed
    ]
    reset = existing.filter(pk__in=retry).update(
        status=EpiasJobStatus.PENDING,
        attempts=0,
        repair_requested=True,
        last_error="",
        dispatched_at=None,
        retry_until=None,
        available_at=now,
    )
    new = [
        row
        for mapping in mappings
        if mapping.pk in dates
        for row in _history_jobs(
            mapping, first, last, now, limit=HISTORY_DAYS, preferred_dates=dates[mapping.pk]
        )
    ]
    for job in new:
        job.repair_requested = True
    OfficialScheduleJob.objects.bulk_create(new, ignore_conflicts=True)
    return reset + len(new)


@transaction.atomic
def request_official_schedule_recheck(
    actor: User, plant_id: int, target: date, *, now: datetime
) -> bool:
    _lock_plant(actor, plant_id)
    mapping = (
        preferred_schedule_mappings(
            eligible_collection_mappings().filter(plant_id=plant_id), target
        )
        .select_for_update(of=("self",))
        .first()
    )
    if (
        mapping is None
        or not complete_receipts().filter(mapping=mapping, target_date=target).exists()
    ):
        raise ValidationError(_("Choose a saved day with a current verified mapping."))
    job, created = OfficialScheduleJob.objects.select_for_update().get_or_create(
        mapping=mapping,
        target_date=target,
        defaults={"available_at": now, "recheck_requested_at": now},
    )
    if created:
        return True
    if job.status in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING) or (
        job.recheck_requested_at is not None and now < job.recheck_requested_at + RECHECK_WAIT
    ):
        return False
    job.status = EpiasJobStatus.PENDING
    job.available_at = now
    job.attempts = 0
    job.last_error = ""
    job.dispatched_at = None
    job.retry_until = None
    job.recheck_requested_at = now
    job.save()
    return True
