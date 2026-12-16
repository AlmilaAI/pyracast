from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from django.db.models import F, OuterRef, QuerySet
from django.utils import timezone

from pyracast.accounts.fairness import band, rotation
from pyracast.hosted_weather.models import (
    WeatherFeed,
)
from pyracast.metering.jobs import due_background_epias_jobs
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import METER, market_scope
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.plants.issued_forecasts import latest_current_issue_at
from pyracast.plants.models import (
    ProductionImportJob,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as ImportStatus,
)
from pyracast.update_clock import in_update_window

from .background_admission import (
    BackgroundKind,
    ordinary_background_due,
    quiet,
    ready_production_imports,
    ready_weather,
    weather_allowed,
)
from .models import RetrospectiveUnit, UnitStatus
from .retrospective import due_units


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


MAX_RESERVATION_PROBES = 5


def _weather_candidates(now: datetime) -> Iterator[Candidate]:
    rows = ready_weather(now).order_by(
        "next_work_tier", F("last_served_at").asc(nulls_first=True), "pk"
    )[:MAX_RESERVATION_PROBES]
    if rows and weather_allowed(now):
        for row in rows:
            yield Candidate(
                BackgroundKind.WEATHER,
                row.pk,
                row.pk,
                cast(int, row.next_work_tier),
                False,
                row.last_served_at,
            )


def _private(
    rows: QuerySet[Any], kind: BackgroundKind, internal: bool, tier: int, *, issued: bool = False
) -> Iterator[Candidate]:
    path = "plant"
    workspace = path + "__region__tenant"
    scope = market_scope(5, internal) if kind == BackgroundKind.PRODUCTION else band(kind, internal)
    turns = rotation(scope, workspace + "_id", path + "_id")
    order = ("available_at", "pk")
    selected = (
        rows.filter(**{workspace + "__is_internal": internal})
        .alias(**turns)
        .order_by("workspace_wrap", workspace + "_id", "plant_wrap", path + "_id", *order)
        .values_list("pk", path + "_id", path + "__last_background_served_at")
    )
    for job, plant, served in selected[:MAX_RESERVATION_PROBES]:
        yield Candidate(kind, job, plant, tier, issued, served)


def past_day_candidates(now: datetime) -> QuerySet[RetrospectiveUnit]:
    rows = due_units(now)
    internal = not rows.filter(request__plant__region__tenant__is_internal=False).exists()
    scope = band(BackgroundKind.PAST_DAY, internal)
    return (
        rows.filter(request__plant__region__tenant__is_internal=internal)
        .alias(**rotation(scope, "request__plant__region__tenant_id", "request__plant_id"))
        .order_by(
            F("workspace_wrap"),
            "request__plant__region__tenant_id",
            F("plant_wrap"),
            F("request__plant__last_background_served_at").asc(nulls_first=True),
            "request__plant_id",
            "request__created_at",
            "request_id",
            "-target_date",
            "-slot_at",
            "pk",
        )
    )


def _past_day_probes(now: datetime, batch: slice) -> Iterator[Candidate]:
    rows = past_day_candidates(now).values_list(
        "pk",
        "request__plant_id",
        "request__plant__last_background_served_at",
        "request__plant__region__tenant__is_internal",
    )
    for job, plant, served, internal in rows[batch]:
        yield Candidate(BackgroundKind.PAST_DAY, job, plant, 12 if internal else 2, False, served)


def _past_day_candidate(now: datetime) -> Candidate | None:
    return next(_past_day_probes(now, slice(1)), None)


def _preparation(now: datetime) -> Iterator[Candidate]:
    weather = list(_weather_candidates(now))
    production = due_background_epias_jobs(now).alias(
        current_issue=latest_current_issue_at(OuterRef("plant__region_id"))
    )
    for tier in (0, 1):
        points = [item for item in weather if item.tier == tier]
        jobs = list(
            _private(
                production.filter(current_issue__isnull=not tier),
                BackgroundKind.PRODUCTION,
                False,
                tier,
                issued=bool(tier),
            )
        )
        # Compare the two lane heads without reordering peers within either lane.
        while points and jobs:
            yield (points if points[0].rank() < jobs[0].rank() else jobs).pop(0)
        yield from points
        yield from jobs


def ranked_background_candidates(now: datetime) -> Iterator[Candidate]:
    yield from _private(ready_production_imports(now), BackgroundKind.PRODUCTION_IMPORT, False, -1)
    yield from _preparation(now)
    past = _past_day_candidate(now)
    if past and past.tier == 2:
        yield past
        yield from _past_day_probes(now, slice(1, MAX_RESERVATION_PROBES))
    yield from _private(ready_production_imports(now), BackgroundKind.PRODUCTION_IMPORT, True, 10)
    yield from _private(due_background_epias_jobs(now), BackgroundKind.PRODUCTION, True, 11)
    if past and past.tier == 12:
        yield past
        yield from _past_day_probes(now, slice(1, MAX_RESERVATION_PROBES))


def reserve_background_candidate(candidate: Candidate, now: datetime) -> bool:
    if candidate.tier >= 10 and ordinary_background_due(now):
        return False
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
        BackgroundKind.PRODUCTION_IMPORT: ready_production_imports,
        BackgroundKind.WEATHER: ready_weather,
        BackgroundKind.PRODUCTION: due_background_epias_jobs,
        BackgroundKind.PAST_DAY: due_units,
    }
    rows = due[candidate.kind](now).filter(pk=candidate.job_id)
    row = rows.select_for_update(of=("self",), skip_locked=True).first()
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
    weather = ready_weather(timezone.now())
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
