from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from heapq import merge

from django.db.models import Case, F, OuterRef, Q, QuerySet, When
from django.utils import timezone

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.hosted_weather.models import (
    WeatherFeed,
    WeatherFeedStatus,
)
from pyracast.metering.jobs import due_background_epias_jobs
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import METER
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.plants.issued_forecasts import latest_current_issue_at
from pyracast.plants.models import (
    ProductionImportJob,
    active_plant,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as ImportStatus,
)
from pyracast.update_clock import in_update_window

from .background_admission import BackgroundKind, quiet
from .models import RetrospectiveUnit, UnitStatus
from .retrospective import due_units
from .weather_feed_planning import delivery_items
from .weather_feeds import active_feeds
from .weather_history_spending import BackgroundAllowance, background_allowance


def _current_issue() -> Case:
    return Case(When(current_issue__isnull=False, then=True), default=False)


@dataclass(frozen=True)
class Candidate:
    kind: BackgroundKind
    job_id: int
    entity_id: int
    tier: int
    issued: bool
    served_at: datetime | None

    def rank(self) -> tuple[int, bool, bool, datetime | None, int, bool]:
        return (
            self.tier,
            self.tier == 0 and self.issued,
            self.served_at is not None,
            self.served_at,
            self.entity_id,
            self.kind == BackgroundKind.PRODUCTION,
        )


def _ready_weather(now: datetime) -> QuerySet[WeatherFeed]:
    return active_feeds().filter(
        Q(status=WeatherFeedStatus.ACTIVE) | claimable(WeatherFeedStatus.COLLECTING, now),
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
        Q(next_trial_at__isnull=True) | Q(next_trial_at__lte=now),
        Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
        next_work_at__lte=now,
        next_work_tier__in=(0, 1),
    )


def _affordable(allowance: BackgroundAllowance, feed: WeatherFeed, now: datetime) -> bool:
    if not allowance.endpoints:
        return False
    # A feed's cached tier does not identify its next endpoint.
    return allowance.unrestricted(feed) or bool(allowance.eligible(feed, delivery_items(feed, now)))


def _weather_candidates(now: datetime) -> Iterator[Candidate]:
    rows = _ready_weather(now).order_by(
        "next_work_tier", F("last_served_at").asc(nulls_first=True), "pk"
    )
    if not rows.exists() or not (allowance := background_allowance(now)).endpoints:
        return
    for row in rows.iterator(chunk_size=20):
        if row.next_work_tier is not None and _affordable(allowance, row, now):
            yield Candidate(
                BackgroundKind.WEATHER,
                row.pk,
                row.pk,
                row.next_work_tier,
                False,
                row.last_served_at,
            )


def _production_candidate(now: datetime) -> Candidate | None:
    row = (
        due_background_epias_jobs(now)
        .alias(current_issue=latest_current_issue_at(OuterRef("plant__region_id")))
        .annotate(has_live_issue=_current_issue())
        .order_by(
            "has_live_issue",
            F("plant__last_background_served_at").asc(nulls_first=True),
            "plant_id",
            "available_at",
            "pk",
        )
        .values_list("pk", "plant_id", "plant__last_background_served_at", "has_live_issue")
        .first()
    )
    if row is None:
        return None
    job_id, plant_id, served_at, issued = row
    return Candidate(BackgroundKind.PRODUCTION, job_id, plant_id, 0, issued, served_at)


def past_day_candidates(now: datetime) -> QuerySet[RetrospectiveUnit]:
    return due_units(now).order_by(
        F("request__plant__last_background_served_at").asc(nulls_first=True),
        "request__plant_id",
        "request__created_at",
        "request_id",
        "-target_date",
        "-slot_at",
        "pk",
    )


def _past_day_candidate(now: datetime) -> Candidate | None:
    row = (
        past_day_candidates(now)
        .values_list("pk", "request__plant_id", "request__plant__last_background_served_at")
        .first()
    )
    if row is None:
        return None
    job_id, plant_id, served_at = row
    return Candidate(BackgroundKind.PAST_DAY, job_id, plant_id, 2, False, served_at)


def _ready_production_imports(now: datetime) -> QuerySet[ProductionImportJob]:
    return ProductionImportJob.objects.defer("file_bytes", "refused_csv_gz").filter(
        active_plant("plant__"),
        Q(status__in=(ImportStatus.UPLOADED, ImportStatus.QUEUED))
        | claimable(ImportStatus.ANALYSING, now)
        | claimable(ImportStatus.WRITING, now),
        Q(fenced_until__isnull=True) | Q(fenced_until__lte=now),
        available_at__lte=now,
        expires_at__gt=now,
    )


def ranked_background_candidates(now: datetime) -> Iterator[Candidate]:
    selected = (
        _ready_production_imports(now)
        .order_by(F("plant__last_background_served_at").asc(nulls_first=True), "available_at", "pk")
        .values_list("pk", "plant_id", "plant__last_background_served_at")
        .first()
    )
    if selected:
        job_id, plant_id, served_at = selected
        yield Candidate(BackgroundKind.PRODUCTION_IMPORT, job_id, plant_id, -1, False, served_at)
    production = _production_candidate(now)
    yield from merge(
        _weather_candidates(now), [production] if production else [], key=Candidate.rank
    )
    if past_day := _past_day_candidate(now):
        yield past_day


def reserve_background_candidate(candidate: Candidate, now: datetime) -> bool:
    if (
        candidate.kind == BackgroundKind.PRODUCTION
        and reserve(now, METER, background_meter_id=candidate.job_id) is None
    ):
        return False
    due: dict[
        BackgroundKind,
        Callable[
            [datetime],
            QuerySet[WeatherFeed | EpiasCollectionJob | RetrospectiveUnit | ProductionImportJob],
        ],
    ] = {
        BackgroundKind.PRODUCTION_IMPORT: _ready_production_imports,
        BackgroundKind.WEATHER: _ready_weather,
        BackgroundKind.PRODUCTION: due_background_epias_jobs,
        BackgroundKind.PAST_DAY: due_units,
    }
    rows = due[candidate.kind](now).filter(pk=candidate.job_id)
    weather = candidate.kind == BackgroundKind.WEATHER
    row = rows.select_for_update(of=("self",), skip_locked=weather).first()
    if row is None:
        return False
    if isinstance(row, WeatherFeed) and not _affordable(
        background_allowance(now, locked=True), row, timezone.now()
    ):
        return False
    if not quiet(timezone.now()):
        return False
    decision_at = timezone.now()
    if in_update_window(decision_at):
        return False
    row.dispatched_at = decision_at
    row.save(update_fields=("dispatched_at",))
    return True


def has_background_candidates() -> bool:
    now = timezone.now()
    if next(_weather_candidates(now), None) is not None:
        return True
    production = EpiasCollectionJob.objects.filter(
        background=True, status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
    )
    imports = ProductionImportJob.objects.filter(
        status__in=(
            ImportStatus.UPLOADED,
            ImportStatus.QUEUED,
            ImportStatus.ANALYSING,
            ImportStatus.WRITING,
        )
    )
    units = RetrospectiveUnit.objects.exclude(status=UnitStatus.DONE)
    return (
        imports.order_by()
        .values("pk")
        .union(
            production.order_by().values("pk"),
            units.order_by().values("pk"),
            all=True,
        )
        .exists()
    )
