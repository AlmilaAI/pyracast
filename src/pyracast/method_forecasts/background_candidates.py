from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from itertools import chain, islice
from typing import cast

from django.db import DatabaseError
from django.db.models import (
    Case,
    CharField,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    SmallIntegerField,
    Subquery,
    Value,
    When,
)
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
from pyracast.metering.market_priority import (
    METER,
    ExtraLiveDue,
    covered_by_settlement,
    meter_feed_rank,
)
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    ProductionImportJob,
    eligible_update_plant,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as ImportStatus,
)
from pyracast.regions.customer_order import CustomerRank, plant_rank
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import in_update_window

from . import kept_past, past_schedule
from .background_admission import (
    RESOURCES,
    BackgroundKind,
    CycleAdmission,
    Resource,
    actionable_production_import,
    may_start,
    ordinary_background_due,
    ready_forecast_updates,
    ready_production_imports,
    ready_weather,
)
from .background_admission import (
    due_background_epias_jobs as due_background_epias_jobs,
)
from .feed_ranks import point_rank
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
    tier: int
    customer_rank: int = CustomerRank.SILENT
    extension: bool = False


MAX_RESERVATION_PROBES = 5
# A file of a plant that waits for approval lets the other work of its rank pass this long.
UNAPPROVED_FILE_PATIENCE = timedelta(hours=1)


def _affordable(
    allowance: BackgroundAllowance, feed: WeatherFeed, now: datetime, *, extension: bool = False
) -> bool:
    # A feed's cached tier does not identify its next endpoint.
    items = extension_delivery_items(feed, now) if extension else delivery_items(feed, now)
    return allowance.unrestricted(feed) or bool(allowance.eligible(feed, items))


def _weather_candidates(now: datetime) -> Iterator[Candidate]:
    rows = ready_weather(now).order_by(
        point_rank(WeatherFeed.objects.all()),
        # Past days are calculated once their point's whole history is in: finish the point that
        # lacks least. A finished point lacks nothing, so its new runs and repairs go first.
        F("entry_remaining_items").asc(nulls_last=True),
        "next_work_tier",
        F("last_served_at").asc(nulls_first=True),
        "pk",
    )
    probe = list(rows[:MAX_RESERVATION_PROBES])
    if not probe or not (allowance := background_allowance(now)).open:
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
        yield Candidate(BackgroundKind.WEATHER, row.pk, cast(int, row.next_work_tier))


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
        .order_by(
            point_rank(WeatherFeed.objects.all()), F("extension_served").asc(nulls_first=True), "pk"
        )
    )


def _extension_candidates(now: datetime, admission: CycleAdmission | None) -> Iterator[Candidate]:
    rows = _ready_weather_extensions(now)
    probe = list(rows[:MAX_RESERVATION_PROBES])
    if (
        not probe
        or not extension_turn_available(now, admission=admission)
        or not (allowance := background_allowance(now)).open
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
        yield Candidate(BackgroundKind.WEATHER, row.pk, 3, extension=True)


def _production_candidates(now: datetime) -> Iterator[Candidate]:
    rows = (
        due_background_epias_jobs(now)
        .order_by(
            Case(When(covered_by_settlement(now), then=1), default=0),
            meter_feed_rank("period__collection"),
            F("period__collection__last_served_at").asc(nulls_first=True),
            "period__collection_id",
            "available_at",
            "pk",
        )
        .values_list("pk", flat=True)
    )
    for job_id in rows[:MAX_RESERVATION_PROBES]:
        yield Candidate(BackgroundKind.PRODUCTION, job_id, 0)


def _import_candidates(now: datetime, *, internal: bool) -> Iterator[Candidate]:
    rows = (
        ready_production_imports(now)
        .filter(plant__region__tenant__is_internal=internal)
        .alias(
            **rotation(
                band(BackgroundKind.PRODUCTION_IMPORT, internal),
                "plant__region__tenant_id",
                "plant_id",
            )
        )
        .annotate(
            customer_rank=plant_rank("plant"),
            tier=Case(
                When(
                    approved_at_current_revision("plant__region__")
                    | Q(created_at__lte=now - UNAPPROVED_FILE_PATIENCE),
                    then=Value(-1),
                ),
                default=Value(3),
                output_field=SmallIntegerField(),
            ),
        )
        .order_by(
            "tier",
            "customer_rank",
            F("workspace_wrap"),
            "plant__region__tenant_id",
            F("plant_wrap"),
            "plant_id",
            "available_at",
            "pk",
        )
        .values_list("pk", "tier", "customer_rank")
    )
    for job_id, tier, rank in rows[:MAX_RESERVATION_PROBES]:
        yield Candidate(BackgroundKind.PRODUCTION_IMPORT, job_id, 10 if internal else tier, rank)


def waiting_files(now: datetime) -> Iterator[Candidate]:
    """What may start beside the morning's other work."""
    return _import_candidates(now, internal=False)


def past_day_candidates(now: datetime) -> QuerySet[RetrospectiveUnit]:
    rows = due_units(now)
    internal = not rows.filter(request__plant__region__tenant__is_internal=False).exists()
    scope = band(BackgroundKind.PAST_DAY, internal)
    return (
        rows.filter(request__plant__region__tenant__is_internal=internal)
        .alias(**rotation(scope, "request__plant__region__tenant_id", "request__plant_id"))
        .annotate(customer_rank=plant_rank("request__plant"))
        .order_by(
            "customer_rank",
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


def _past_day_candidates(now: datetime, *, internal: bool) -> Iterator[Candidate]:
    rows = past_day_candidates(now).filter(request__plant__region__tenant__is_internal=internal)
    for job_id, rank in rows.values_list("pk", F("customer_rank"))[:MAX_RESERVATION_PROBES]:
        yield Candidate(BackgroundKind.PAST_DAY, job_id, 12 if internal else 2, rank)


def _forecast_update_candidates(now: datetime, *, internal: bool) -> Iterator[Candidate]:
    tier = 11 if internal else 1
    scope = band(BackgroundKind.FORECAST_UPDATE, internal)
    rows = (
        ready_forecast_updates(now, ForecastUpdateLane.BACKGROUND)
        .filter(plant__region__tenant__is_internal=internal)
        .alias(**rotation(scope, "plant__region__tenant_id", "plant_id"))
        .annotate(customer_rank=plant_rank("plant"))
        .order_by(
            "customer_rank",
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
        .values_list("pk", "customer_rank")
    )
    for job_id, rank in rows[:MAX_RESERVATION_PROBES]:
        yield Candidate(BackgroundKind.FORECAST_UPDATE, job_id, tier, rank)


def _computation_candidates(now: datetime, *, internal: bool) -> list[Candidate]:
    return sorted(
        (
            *_import_candidates(now, internal=internal),
            *_forecast_update_candidates(now, internal=internal),
            *_past_day_candidates(now, internal=internal),
        ),
        # Somebody waits for a file, and an upload ends unread after a day.
        key=lambda candidate: (candidate.tier >= 0, candidate.customer_rank, candidate.tier),
    )


def _next_past(now: datetime) -> int | None:
    if not past_schedule.available(now):
        return None
    try:
        with kept_past.storage():
            last = kept_past.last_judged()
            return (
                past_schedule.waiting(now)
                .order_by("due_at", Case(When(plant_id__gt=last, then=0), default=1), "plant_id")
                .values_list("pk", flat=True)
                .first()
            )
    except DatabaseError:
        return None


def _with_kept_past(now: datetime, others: Iterable[Candidate]) -> Iterator[Candidate]:
    """The forecasts of today and tomorrow come before the many past days to calculate again."""
    waits = True
    for candidate in others:
        if waits and candidate.kind == BackgroundKind.PAST_DAY:
            yield from _kept_past_candidate(now)
            waits = False
        yield candidate
    if waits:
        yield from _kept_past_candidate(now)


def _kept_past_candidate(now: datetime) -> Iterator[Candidate]:
    if (pk := _next_past(now)) is not None:
        yield Candidate(BackgroundKind.KEPT_PAST, pk, 2)


def ranked_background_candidates(
    now: datetime, resource: Resource, *, admission: CycleAdmission | None = None
) -> Iterator[Candidate]:
    if resource == Resource.WEATHER:
        yield from _weather_candidates(now)
        yield from _extension_candidates(now, admission)
    elif resource == Resource.MARKET:
        yield from _production_candidates(now)
    else:
        yield from _with_kept_past(
            now,
            chain.from_iterable(
                _computation_candidates(now, internal=internal) for internal in (False, True)
            ),
        )


def reserve_background_candidate(
    candidate: Candidate,
    now: datetime,
    *,
    extra_live_due: ExtraLiveDue | None = None,
    admission: CycleAdmission | None = None,
) -> bool:
    if candidate.kind == BackgroundKind.KEPT_PAST:
        if not past_schedule.available(now):
            return False
        try:
            with kept_past.storage():
                return bool(
                    past_schedule.waiting(now).filter(pk=candidate.job_id).update(dispatched_at=now)
                )
        except DatabaseError:
            return False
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
        BackgroundKind.FORECAST_UPDATE: partial(
            ready_forecast_updates, lane=ForecastUpdateLane.BACKGROUND
        ),
        BackgroundKind.PAST_DAY: due_units,
    }
    rows = due[candidate.kind](now).filter(pk=candidate.job_id)
    row = rows.select_for_update(of=("self",), skip_locked=True).first()
    if row is None:
        return False
    if candidate.extension and not extension_turn_available(timezone.now(), admission=admission):
        return False
    is_file = candidate.kind == BackgroundKind.PRODUCTION_IMPORT
    if not may_start(
        timezone.now(),
        RESOURCES[candidate.kind],
        admission=admission,
        file_rank=candidate.customer_rank if is_file else None,
    ):
        return False
    decision_at = timezone.now()
    if in_update_window(decision_at) and not is_file:
        return False
    row.dispatched_at = decision_at
    row.save(update_fields=("dispatched_at",))
    return True


def has_background_candidates(
    now: datetime | None = None, *, admission: CycleAdmission | None = None
) -> bool:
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
            actionable_production_import(moment),
            status__in=(
                ImportStatus.UPLOADED,
                ImportStatus.QUEUED,
                ImportStatus.ANALYSING,
                ImportStatus.WRITING,
            ),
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
            eligible_update_plant("plant__"),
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
    kinds = set(
        imports.union(
            weather,
            extensions,
            production,
            bg_updates,
            units,
            all=True,
        ).values_list("kind", flat=True)
    )
    if "background" in kinds or _next_past(moment) is not None:
        return True
    return "weather" in kinds and (
        next(_weather_candidates(moment), None) is not None
        or next(_extension_candidates(moment, admission), None) is not None
    )
