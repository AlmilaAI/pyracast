from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, TypedDict

from django.db.models import Case, F, OuterRef, Q, QuerySet, When
from django.utils import timezone

from pyracast.background.lease import claimable
from pyracast.hosted_weather.models import (
    WeatherHistoryLoad,
    WeatherHistorySettings,
    WeatherHistoryStatus,
    monthly_history_limit,
)
from pyracast.metering.jobs import due_background_epias_jobs
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import METER, ExtraLiveDue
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
from .weather_history_planning import has_recent_weather
from .weather_history_spending import allowance_used, history_hold, hold_blocks

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class _IssueFlag(TypedDict):
    has_live_issue: bool


def _current_issue() -> Case:
    return Case(When(current_issue__isnull=False, then=True), default=False)


@dataclass(frozen=True)
class Candidate:
    kind: BackgroundKind
    job_id: int
    plant_id: int
    tier: int
    issued: bool
    served_at: datetime | None

    def rank(self) -> tuple[int, bool, bool, datetime | None, int, bool]:
        return (
            self.tier,
            self.tier == 0 and self.issued,
            self.served_at is not None,
            self.served_at,
            self.plant_id,
            self.kind == BackgroundKind.PRODUCTION,
        )


def _ready_weather(now: datetime) -> QuerySet[WeatherHistoryLoad]:
    return WeatherHistoryLoad.objects.filter(
        active_plant("plant__"),
        Q(status__in=(WeatherHistoryStatus.QUEUED, WeatherHistoryStatus.LIMIT))
        | claimable(WeatherHistoryStatus.LOADING, now),
    ).filter(
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
        Q(next_trial_at__isnull=True) | Q(next_trial_at__lte=now),
    )


def _weather_candidate(now: datetime) -> Candidate | None:
    rows = _ready_weather(now)
    if not rows.exists() or hold_blocks(history_hold(), now):
        return None
    settings = WeatherHistorySettings.objects.get(pk=1)
    if allowance_used(now) >= monthly_history_limit(settings.calls_per_month):
        rows = rows.exclude(status=WeatherHistoryStatus.LIMIT)
    else:
        rows = rows.exclude(status=WeatherHistoryStatus.LIMIT, calls__gte=settings.calls_per_load)
    rows_with_issue: QuerySet[WithAnnotations[WeatherHistoryLoad, _IssueFlag]] = (
        rows.select_related("plant__region")
        .alias(current_issue=latest_current_issue_at(OuterRef("plant__region_id")))
        .annotate(has_live_issue=_current_issue())
    )
    candidates = [
        Candidate(
            BackgroundKind.WEATHER,
            load.pk,
            load.plant_id,
            0 if has_recent_weather(load, load.plant, now) else 1,
            load.has_live_issue,
            load.plant.last_background_served_at,
        )
        for load in rows_with_issue
    ]
    return min(candidates, key=Candidate.rank, default=None)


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
    preparation = (_weather_candidate(now), _production_candidate(now))
    yield from sorted((job for job in preparation if job is not None), key=Candidate.rank)
    if past_day := _past_day_candidate(now):
        yield past_day


def reserve_background_candidate(
    candidate: Candidate, now: datetime, *, extra_live_due: ExtraLiveDue | None = None
) -> bool:
    if (
        candidate.kind == BackgroundKind.PRODUCTION
        and reserve(now, METER, background_meter_id=candidate.job_id, extra_live_due=extra_live_due)
        is None
    ):
        return False
    due: dict[
        BackgroundKind,
        Callable[
            [datetime],
            QuerySet[
                WeatherHistoryLoad | EpiasCollectionJob | RetrospectiveUnit | ProductionImportJob
            ],
        ],
    ] = {
        BackgroundKind.PRODUCTION_IMPORT: _ready_production_imports,
        BackgroundKind.WEATHER: _ready_weather,
        BackgroundKind.PRODUCTION: due_background_epias_jobs,
        BackgroundKind.PAST_DAY: due_units,
    }
    rows = due[candidate.kind](now).filter(pk=candidate.job_id)
    row = rows.select_for_update(of=("self",)).first()
    if row is None:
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
    weather = WeatherHistoryLoad.objects.filter(
        status__in=(
            WeatherHistoryStatus.QUEUED,
            WeatherHistoryStatus.LOADING,
            WeatherHistoryStatus.LIMIT,
        )
    )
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
        weather.order_by()
        .values("pk")
        .union(
            imports.order_by().values("pk"),
            production.order_by().values("pk"),
            units.order_by().values("pk"),
            all=True,
        )
        .exists()
    )
