from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from typing import Any, cast

from django.db.models import CharField, Exists, F, OuterRef, Q, QuerySet, Subquery, Value
from django.utils import timezone

from pyracast.accounts.fairness import band, rotation
from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.hosted_weather.models import (
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherPointSpend,
)
from pyracast.metering.collection_models import OPEN, CollectionState, MeterRequirement
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import METER, ExtraLiveDue
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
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
    ready_background_forecast_updates,
    ready_production_imports,
    ready_weather,
)
from .background_admission import (
    due_background_epias_jobs as due_background_epias_jobs,
)
from .models import RetrospectiveUnit, UnitStatus
from .morning_schedule import morning_opportunity_open
from .retrospective import due_units
from .weather_extension_budget import extension_turn_available
from .weather_extension_planning import extension_delivery_items
from .weather_feed_planning import delivery_items
from .weather_feeds import active_feeds
from .weather_history_spending import BackgroundAllowance, background_allowance, month_start


@dataclass(frozen=True)
class Candidate:
    kind: BackgroundKind
    job_id: int
    entity_id: int
    tier: int
    issued: bool
    served_at: datetime | None
    extension: bool = False

    def rank(self) -> tuple[int, bool, bool, datetime | None, bool, int]:
        return (
            self.tier,
            self.tier == 0 and self.issued,
            self.served_at is not None,
            self.served_at,
            self.kind == BackgroundKind.PRODUCTION,
            self.entity_id,
        )


MAX_RESERVATION_PROBES = 5


def _affordable(
    allowance: BackgroundAllowance, feed: WeatherFeed, now: datetime, *, extension: bool = False
) -> bool:
    if not allowance.endpoints:
        return False
    # A feed's cached tier does not identify its next endpoint.
    items = extension_delivery_items(feed, now) if extension else delivery_items(feed, now)
    return allowance.unrestricted(feed) or bool(allowance.eligible(feed, items))


def _weather_candidates(now: datetime) -> Iterator[Candidate]:
    rows = ready_weather(now).order_by(
        "next_work_tier", F("last_served_at").asc(nulls_first=True), "pk"
    )
    probe = list(rows[:MAX_RESERVATION_PROBES])
    if not probe or not (allowance := background_allowance(now)).endpoints:
        return
    selected = (
        probe
        if len(allowance.endpoints) == 2 and not allowance.refused
        else islice(
            (row for row in rows.iterator(chunk_size=20) if _affordable(allowance, row, now)),
            MAX_RESERVATION_PROBES,
        )
    )
    for row in selected:
        yield Candidate(
            BackgroundKind.WEATHER,
            row.pk,
            row.pk,
            cast(int, row.next_work_tier),
            False,
            row.last_served_at,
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


def _extension_candidates(now: datetime) -> Iterator[Candidate]:
    rows = _ready_weather_extensions(now)
    probe = list(rows[:MAX_RESERVATION_PROBES])
    if (
        not probe
        or not extension_turn_available(now)
        or not (allowance := background_allowance(now)).endpoints
    ):
        return
    selected = (
        probe
        if len(allowance.endpoints) == 2 and not allowance.refused
        else islice(
            (
                row
                for row in rows.iterator(chunk_size=20)
                if _affordable(allowance, row, now, extension=True)
            ),
            MAX_RESERVATION_PROBES,
        )
    )
    for row in selected:
        yield Candidate(
            BackgroundKind.WEATHER,
            row.pk,
            row.pk,
            3,
            False,
            getattr(row, "extension_served", None),
            extension=True,
        )


def _production_candidates(now: datetime) -> Iterator[Candidate]:
    rows = (
        due_background_epias_jobs(now)
        .order_by(
            F("period__collection__last_served_at").asc(nulls_first=True),
            "period__collection_id",
            "available_at",
            "pk",
        )
        .values_list("pk", "period__collection_id", "period__collection__last_served_at")
    )
    for job_id, collection_id, served_at in rows[:MAX_RESERVATION_PROBES]:
        yield Candidate(BackgroundKind.PRODUCTION, job_id, collection_id, 0, False, served_at)


def _private(
    rows: QuerySet[Any], kind: BackgroundKind, internal: bool, tier: int, *, issued: bool = False
) -> Iterator[Candidate]:
    path = "plant"
    workspace = path + "__region__tenant"
    turns = rotation(band(kind, internal), workspace + "_id", path + "_id")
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
    production = list(_production_candidates(now))
    for tier in (0, 1):
        points = [item for item in weather if item.tier == tier]
        jobs = production if tier == 0 else []
        # Compare the two lane heads without reordering peers within either lane.
        while points and jobs:
            yield (points if points[0].rank() < jobs[0].rank() else jobs).pop(0)
        yield from points
        yield from jobs


def _forecast_update_candidates(now: datetime, *, internal: bool) -> Iterator[Candidate]:
    tier = 11 if internal else 1
    scope = band(BackgroundKind.FORECAST_UPDATE, internal)
    rows = (
        ready_background_forecast_updates(now)
        .filter(plant__region__tenant__is_internal=internal)
        .alias(**rotation(scope, "plant__region__tenant_id", "plant_id"))
        .order_by(
            "priority_band",
            F("workspace_wrap"),
            "plant__region__tenant_id",
            F("plant_wrap"),
            "plant_id",
            "-directly_covered",
            "-focus_date",
            "-automatic_candidate",
            "due_since",
            "pk",
        )
        .values_list("pk", "plant_id", "plant__last_background_served_at")
    )
    for job_id, plant_id, served_at in rows[:MAX_RESERVATION_PROBES]:
        yield Candidate(BackgroundKind.FORECAST_UPDATE, job_id, plant_id, tier, False, served_at)


def ranked_background_candidates(now: datetime) -> Iterator[Candidate]:
    yield from _private(ready_production_imports(now), BackgroundKind.PRODUCTION_IMPORT, False, -1)
    yield from _preparation(now)
    yield from _forecast_update_candidates(now, internal=False)
    past = _past_day_candidate(now)
    if past and past.tier == 2:
        yield past
        yield from _past_day_probes(now, slice(1, MAX_RESERVATION_PROBES))
    extensions = list(_extension_candidates(now))
    if extensions:
        yield from extensions
        return
    yield from _private(ready_production_imports(now), BackgroundKind.PRODUCTION_IMPORT, True, 10)
    yield from _forecast_update_candidates(now, internal=True)
    if past and past.tier == 12:
        yield past
        yield from _past_day_probes(now, slice(1, MAX_RESERVATION_PROBES))


def reserve_background_candidate(
    candidate: Candidate, now: datetime, *, extra_live_due: ExtraLiveDue | None = None
) -> bool:
    if candidate.tier >= 10 and ordinary_background_due(now):
        return False
    if (
        candidate.kind == BackgroundKind.PRODUCTION
        and reserve(
            now,
            METER,
            background_meter_id=candidate.job_id,
            extra_live_due=morning_opportunity_open if extra_live_due is None else extra_live_due,
        )
        is None
    ):
        return False
    due: dict[
        BackgroundKind,
        Callable[
            [datetime],
            QuerySet[
                WeatherFeed
                | MeterRequirement
                | RetrospectiveUnit
                | ProductionImportJob
                | ForecastUpdateState
            ],
        ],
    ] = {
        BackgroundKind.PRODUCTION_IMPORT: ready_production_imports,
        BackgroundKind.WEATHER: _ready_weather_extensions if candidate.extension else ready_weather,
        BackgroundKind.PRODUCTION: due_background_epias_jobs,
        BackgroundKind.FORECAST_UPDATE: ready_background_forecast_updates,
        BackgroundKind.PAST_DAY: due_units,
    }
    rows = due[candidate.kind](now).filter(pk=candidate.job_id)
    row = rows.select_for_update(of=("self",), skip_locked=True).first()
    if row is None:
        return False
    if candidate.extension and not extension_turn_available(timezone.now()):
        return False
    if isinstance(row, WeatherFeed) and not _affordable(
        background_allowance(now, locked=True),
        row,
        timezone.now(),
        extension=candidate.extension,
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


def pending_dispatch_kinds(now: datetime | None = None) -> set[str]:
    moment = timezone.now() if now is None else now
    weather = (
        ready_weather(moment)
        .order_by()
        .annotate(kind=Value("weather", output_field=CharField()))
        .values("kind")[:1]
    )
    extensions = (
        _ready_weather_extensions(moment)
        .order_by()
        .annotate(kind=Value("weather", output_field=CharField()))
        .values("kind")[:1]
    )
    production = (
        MeterRequirement.objects.filter(
            background=True, period__collection__status=CollectionState.ACTIVE, status__in=OPEN
        )
        .order_by()
        .annotate(kind=Value("background", output_field=CharField()))
        .values("kind")[:1]
    )
    imports = (
        ProductionImportJob.objects.filter(
            status__in=(
                ImportStatus.UPLOADED,
                ImportStatus.QUEUED,
                ImportStatus.ANALYSING,
                ImportStatus.WRITING,
            )
        )
        .order_by()
        .annotate(kind=Value("background", output_field=CharField()))
        .values("kind")[:1]
    )
    units = (
        RetrospectiveUnit.objects.exclude(status=UnitStatus.DONE)
        .order_by()
        .annotate(kind=Value("background", output_field=CharField()))
        .values("kind")[:1]
    )
    bg_updates = (
        ForecastUpdateState.objects.filter(
            lane=ForecastUpdateLane.BACKGROUND,
            status__in=(
                ForecastUpdateStatus.PENDING,
                ForecastUpdateStatus.RUNNING,
                ForecastUpdateStatus.RETRY,
            ),
        )
        .order_by()
        .annotate(kind=Value("background", output_field=CharField()))
        .values("kind")[:1]
    )
    fwd_updates = (
        ForecastUpdateState.objects.filter(
            lane=ForecastUpdateLane.FORWARD,
            status__in=(
                ForecastUpdateStatus.PENDING,
                ForecastUpdateStatus.RUNNING,
                ForecastUpdateStatus.RETRY,
            ),
        )
        .order_by()
        .annotate(kind=Value("forward", output_field=CharField()))
        .values("kind")[:1]
    )
    return set(
        imports.union(
            weather,
            extensions,
            production,
            bg_updates,
            fwd_updates,
            units,
            all=True,
        ).values_list("kind", flat=True)
    )


def has_affordable_weather(now: datetime | None = None) -> bool:
    moment = timezone.now() if now is None else now
    return (
        next(_weather_candidates(moment), None) is not None
        or next(_extension_candidates(moment), None) is not None
    )


def has_background_candidates(now: datetime | None = None) -> bool:
    moment = timezone.now() if now is None else now
    kinds = pending_dispatch_kinds(moment)
    return "background" in kinds or ("weather" in kinds and has_affordable_weather(moment))
