from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime

from django.db.models import Case, Exists, F, OuterRef, Q, QuerySet, Subquery, When
from django.utils import timezone

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.hosted_weather.models import (
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPointSpend,
    monthly_history_limit,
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
from .weather_extension_budget import extension_turn_available
from .weather_feeds import active_feeds
from .weather_history_spending import allowance_used, history_hold, hold_blocks, month_start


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
    extension: bool = False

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


def _weather_candidate(now: datetime) -> Candidate | None:
    row = (
        _ready_weather(now)
        .order_by("next_work_tier", F("last_served_at").asc(nulls_first=True), "pk")
        .first()
    )
    if row is None or row.next_work_tier is None or hold_blocks(history_hold(), now):
        return None
    settings = WeatherHistorySettings.objects.get(pk=1)
    if allowance_used(now) >= monthly_history_limit(settings.calls_per_month):
        return None
    return Candidate(
        BackgroundKind.WEATHER, row.pk, row.pk, row.next_work_tier, False, row.last_served_at
    )


def _ready_weather_extensions(now: datetime) -> QuerySet[WeatherFeed]:
    spend = WeatherPointSpend.objects.filter(
        Q(extension_next_attempt_at__isnull=True) | Q(extension_next_attempt_at__lte=now),
        Q(extension_next_trial_at__isnull=True) | Q(extension_next_trial_at__lte=now),
        Q(extension_monthly_blocked_month__isnull=True)
        | Q(extension_monthly_blocked_month__lt=month_start(now)),
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=OuterRef("mode"),
        extension_status=WeatherExtensionStatus.ACTIVE,
        extension_next_work_at__lte=now,
    )
    return (
        active_feeds()
        .filter(
            Q(status=WeatherFeedStatus.ACTIVE) | claimable(WeatherFeedStatus.COLLECTING, now),
            Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
            Exists(spend),
        )
        .annotate(extension_served=Subquery(spend.values("extension_last_served_at")))
        .order_by(F("extension_served").asc(nulls_first=True), "pk")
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
    preparation = (_weather_candidate(now), _production_candidate(now))
    yield from sorted((job for job in preparation if job is not None), key=Candidate.rank)
    if past_day := _past_day_candidate(now):
        yield past_day
    if preparation[0] is None:
        row = _ready_weather_extensions(now).first()
        if row and extension_turn_available(now):
            yield Candidate(
                BackgroundKind.WEATHER,
                row.pk,
                row.pk,
                3,
                False,
                getattr(row, "extension_served", None),
                extension=True,
            )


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
        BackgroundKind.WEATHER: _ready_weather_extensions
        if candidate.extension
        else _ready_weather,
        BackgroundKind.PRODUCTION: due_background_epias_jobs,
        BackgroundKind.PAST_DAY: due_units,
    }
    rows = due[candidate.kind](now).filter(pk=candidate.job_id)
    row = rows.select_for_update(of=("self",)).first()
    if row is None:
        return False
    if candidate.extension and not extension_turn_available(timezone.now()):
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
    weather = _ready_weather(timezone.now())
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
            _ready_weather_extensions(timezone.now()).order_by().values("pk"),
            imports.order_by().values("pk"),
            production.order_by().values("pk"),
            units.order_by().values("pk"),
            all=True,
        )
        .exists()
    )
