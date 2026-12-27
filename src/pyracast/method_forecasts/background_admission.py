from collections.abc import Callable, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any

from django.db import DatabaseError
from django.db.models import Q, QuerySet, Value

from pyracast.background.clock import Clock
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.lease import claimable, holding
from pyracast.hosted_weather.models import WeatherFeed, WeatherFeedStatus, WeatherService
from pyracast.hosted_weather.roads import HISTORY_ENDPOINT, open_road
from pyracast.metering.collection_models import MeterRequirement, RequirementState
from pyracast.metering.jobs import ProjectionPriority
from pyracast.metering.market_priority import ExtraLiveDue, due_requirements
from pyracast.metering.models import EpiasCollectionJob
from pyracast.metering.requirements import fully_withdrawn_editions
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    Plant,
    ProductionImportJob,
    active_plant,
    eligible_update_plant,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as ImportStatus,
)
from pyracast.plants.production_import_jobs import summaries as production_import_summaries
from pyracast.regions.customer_order import plant_rank
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import in_update_window, update_windows

from . import kept_past, past_schedule, retrospective_throttle
from .forecast_update_scope import FORECAST_UPDATE_MAX_ATTEMPTS
from .models import RetrospectiveUnit, UnitStatus
from .morning_schedule import morning_opportunity_open
from .projection_priority import projection_priorities
from .retrospective import due_units
from .retrospective_throttle import customer_work_held, live_priority
from .weather_feeds import active_feeds
from .weather_history_spending import background_allowance


class BackgroundKind(StrEnum):
    PRODUCTION_IMPORT = "production_import"
    WEATHER = "weather"
    PRODUCTION = "production"
    FORECAST_UPDATE = "forecast_update"
    PAST_DAY = "past_day"
    KEPT_PAST = "kept_past"


class Resource(StrEnum):
    """What a background unit waits on; units on different resources run side by side."""

    WEATHER = "weather"
    MARKET = "market"
    COMPUTATION = "computation"


RESOURCES = {
    BackgroundKind.PRODUCTION_IMPORT: Resource.COMPUTATION,
    BackgroundKind.WEATHER: Resource.WEATHER,
    BackgroundKind.PRODUCTION: Resource.MARKET,
    BackgroundKind.FORECAST_UPDATE: Resource.COMPUTATION,
    BackgroundKind.PAST_DAY: Resource.COMPUTATION,
    BackgroundKind.KEPT_PAST: Resource.COMPUTATION,
}
# The background service in deploy/compose.yaml has one thread for each of these places.
WEATHER_POINTS = 4
# The host's two processors are one core: two loads side by side do 1.28 times the work of one.
COMPUTATIONS = 1

type QuietCheck = Callable[[datetime], bool]


class CycleAdmission:
    """Answers one dispatcher cycle asks once and shares.

    Other processes may change them meanwhile; workers ask afresh before they start a job. The
    morning windows are read at the moment given, never from an earlier answer.

    The question about live work reads much. Ask it before taking a lock that others wait for, and
    read the kept answer under the lock.
    """

    __slots__ = (
        "_live_beside_market",
        "_live_work_open",
        "_projection_priorities",
        "_ready_forward_updates",
        "_withdrawn_editions",
        "now",
    )

    def __init__(self, now: datetime) -> None:
        self.now = now
        self._live_work_open: bool | None = None
        self._live_beside_market: bool | None = None
        self._ready_forward_updates: bool | None = None
        self._withdrawn_editions: set[int] | None = None
        self._projection_priorities: dict[int, ProjectionPriority] = {}

    def withdrawn_editions(self) -> set[int]:
        if self._withdrawn_editions is None:
            self._withdrawn_editions = fully_withdrawn_editions(self.now)
        return self._withdrawn_editions

    def projection_priorities(
        self, jobs: Sequence[EpiasCollectionJob], at: datetime
    ) -> dict[int, ProjectionPriority]:
        known = self._projection_priorities
        known.update(projection_priorities([job for job in jobs if job.pk not in known], at))
        return {job.pk: known[job.pk] for job in jobs}

    def live_work_open(self, at: datetime) -> bool:
        if self._live_work_open is None:
            self._live_work_open = retrospective_throttle.live_work_open(
                at,
                withdrawn_editions=self._withdrawn_editions,
                classify=self.projection_priorities,
            )
        return self._live_work_open

    def _live_work_beside_market(self, at: datetime) -> bool:
        if not self.live_work_open(at):
            return False
        if self._live_beside_market is None:
            self._live_beside_market = retrospective_throttle.live_work_open(
                at,
                withdrawn_editions=self._withdrawn_editions,
                classify=self.projection_priorities,
                market=False,
            )
        return self._live_beside_market

    def live_priority(self, at: datetime, *, market: bool = True) -> bool:
        return in_update_window(at) or (
            self.live_work_open(at) if market else self._live_work_beside_market(at)
        )

    def quiet_for_planning(self, at: datetime) -> bool:
        return not update_windows(at, LEASE) and not self.live_priority(at, market=False)

    def background_projections_allowed(
        self, at: datetime, *, extra_live_due: ExtraLiveDue | None = None
    ) -> bool:
        return not self.live_priority(at) and not (
            extra_live_due is not None
            and extra_live_due is not morning_opportunity_open
            and extra_live_due(at, at + LEASE)
        )

    @property
    def ready_forward_updates(self) -> bool | None:
        return self._ready_forward_updates

    def note_ready_forward_updates(self, ready: bool | None) -> None:
        self._ready_forward_updates = ready

    def invalidate_all(self) -> None:
        self._live_work_open = None
        self._live_beside_market = None
        self._ready_forward_updates = None
        self._withdrawn_editions = None
        self._projection_priorities = {}


def forecast_updates_in_flight(
    now: datetime, lane: ForecastUpdateLane
) -> QuerySet[ForecastUpdateState]:
    return ForecastUpdateState.objects.filter(eligible_update_plant("plant__"), lane=lane).filter(
        holding(ForecastUpdateStatus.RUNNING, now)
        | Q(
            dispatched_at__gt=now - DISPATCH_RESERVATION,
            status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY),
        )
    )


def _in_flight(now: datetime, kind: BackgroundKind) -> QuerySet[Any]:
    recently_dispatched = Q(dispatched_at__gt=now - DISPATCH_RESERVATION)
    match kind:
        case BackgroundKind.KEPT_PAST:
            return past_schedule.running(now)
        case BackgroundKind.PRODUCTION_IMPORT:
            return ProductionImportJob.objects.filter(
                holding(ImportStatus.ANALYSING, now)
                | holding(ImportStatus.WRITING, now)
                | (recently_dispatched & Q(status__in=(ImportStatus.UPLOADED, ImportStatus.QUEUED)))
                | Q(fenced_until__gt=now)
            )
        case BackgroundKind.WEATHER:
            return WeatherFeed.objects.filter(
                holding(WeatherFeedStatus.COLLECTING, now) | recently_dispatched
            )
        case BackgroundKind.PRODUCTION:
            return MeterRequirement.objects.filter(
                holding(RequirementState.RUNNING, now)
                | (recently_dispatched & Q(status=RequirementState.PENDING)),
                background=True,
            )
        case BackgroundKind.FORECAST_UPDATE:
            return forecast_updates_in_flight(now, ForecastUpdateLane.BACKGROUND)
    return RetrospectiveUnit.objects.filter(holding(UnitStatus.RUNNING, now) | recently_dispatched)


def _places(resource: Resource, now: datetime) -> int:
    if resource == Resource.WEATHER:
        slots = (
            WeatherService.objects.filter(mode=open_road(Mode.PAID, HISTORY_ENDPOINT, now))
            .values_list("active_terms__max_processing_slots", flat=True)
            .first()
        )
        return min(WEATHER_POINTS, slots or 1)
    return COMPUTATIONS if resource == Resource.COMPUTATION else 1


def free_places(
    now: datetime, resource: Resource, *, exclude: tuple[BackgroundKind, int] | None = None
) -> int:
    active = {
        kind: _in_flight(now, kind) for kind, needed in RESOURCES.items() if needed == resource
    }
    if not kept_past.enabled():
        active.pop(BackgroundKind.KEPT_PAST, None)
    if exclude is not None:
        kind, identifier = exclude
        active[kind] = active[kind].exclude(pk=identifier)
    places = _places(resource, now)
    if (past := active.pop(BackgroundKind.KEPT_PAST, None)) is not None:
        try:
            with kept_past.storage():
                if past.exists():
                    return 0
        except DatabaseError:
            pass
    probes = [rows.order_by().values(hit=Value(1))[:places] for rows in active.values()]
    return places - min(places, len(probes[0].union(*probes[1:], all=True)))


def may_start(
    now: datetime,
    resource: Resource,
    *,
    exclude: tuple[BackgroundKind, int] | None = None,
    admission: CycleAdmission | None = None,
    file_rank: int | None = None,
) -> bool:
    """`file_rank` is given for a customer's file, which is short and which the email asks for."""
    if free_places(now, resource, exclude=exclude) <= 0:
        return False
    if file_rank is not None:
        return not customer_work_held(now, file_rank)
    live = live_priority if admission is None else admission.live_priority
    return not live(now, market=resource == Resource.MARKET)


def quiet_for_planning(now: datetime) -> bool:
    """Planning asks the market nothing, so it need not wait for its single permit."""
    return not update_windows(now, LEASE) and not live_priority(now, market=False)


def ready_weather(now: datetime) -> QuerySet[WeatherFeed]:
    return active_feeds().filter(
        Q(status=WeatherFeedStatus.ACTIVE) | claimable(WeatherFeedStatus.COLLECTING, now),
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
        Q(next_trial_at__isnull=True) | Q(next_trial_at__lte=now),
        Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
        next_work_at__lte=now,
        next_work_tier__in=(0, 1),
    )


PRODUCTION_IMPORT_WAITING = (ImportStatus.UPLOADED, ImportStatus.QUEUED)


# Every import but a confirmed one that waits for its plant's approval.
NOT_WAITING_FOR_APPROVAL = Q(configuration__isnull=False) | ~Q(status=ImportStatus.QUEUED)


def actionable_production_import(now: datetime) -> Q:
    return (
        Q(expires_at__gt=now)
        & (Q(fenced_until__isnull=True) | Q(fenced_until__lte=now))
        & (NOT_WAITING_FOR_APPROVAL | approved_at_current_revision("plant__region__"))
    )


def ready_production_imports(now: datetime) -> QuerySet[ProductionImportJob]:
    return production_import_summaries().filter(
        active_plant("plant__"),
        actionable_production_import(now),
        Q(status__in=PRODUCTION_IMPORT_WAITING)
        | claimable(ImportStatus.ANALYSING, now)
        | claimable(ImportStatus.WRITING, now),
        available_at__lte=now,
    )


def weather_allowed(now: datetime) -> bool:
    return background_allowance(now).open


def due_background_epias_jobs(now: datetime) -> QuerySet[MeterRequirement]:
    return due_requirements(now).filter(background=True)


def ready_forecast_updates(
    now: datetime, lane: ForecastUpdateLane
) -> QuerySet[ForecastUpdateState]:
    return ForecastUpdateState.objects.filter(eligible_update_plant("plant__"), lane=lane).filter(
        (
            Q(status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY))
            & Q(available_at__lte=now)
        )
        | (
            claimable(ForecastUpdateStatus.RUNNING, now)
            & Q(attempts__lt=FORECAST_UPDATE_MAX_ATTEMPTS)
        ),
        Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
    )


def may_prepare_past(now: datetime) -> bool:
    forward = ForecastUpdateLane.FORWARD
    return (
        past_schedule.available(now)
        and not live_priority(now, market=False)
        and not forecast_updates_in_flight(now, forward).exists()
        and not ready_forecast_updates(now, forward).exists()
    )


def ordinary_background_due(now: datetime) -> bool:
    return (
        ready_production_imports(now).filter(plant__region__tenant__is_internal=False).exists()
        or due_background_epias_jobs(now).exists()
        or ready_forecast_updates(now, ForecastUpdateLane.BACKGROUND)
        .filter(plant__region__tenant__is_internal=False)
        .exists()
        or due_units(now).filter(request__plant__region__tenant__is_internal=False).exists()
        or (ready_weather(now).exists() and weather_allowed(now))
    )


def may_claim_background(
    now: datetime,
    kind: BackgroundKind,
    job_id: int,
    *,
    extra_live_due: ExtraLiveDue | None = None,
    admission: CycleAdmission | None = None,
) -> bool:
    file_rank = None
    if kind == BackgroundKind.PRODUCTION_IMPORT:
        file = ProductionImportJob.objects.filter(pk=job_id)
        file_rank = file.values_list(plant_rank("plant"), flat=True).get()
    if not may_start(
        now, RESOURCES[kind], exclude=(kind, job_id), admission=admission, file_rank=file_rank
    ) or (extra_live_due and extra_live_due(now, now + LEASE)):
        return False
    if kind in (BackgroundKind.WEATHER, BackgroundKind.PRODUCTION):
        return True
    if kind == BackgroundKind.KEPT_PAST:
        return may_prepare_past(now)
    if kind == BackgroundKind.PAST_DAY:
        internal = RetrospectiveUnit.objects.filter(
            pk=job_id, request__plant__region__tenant__is_internal=True
        ).exists()
    elif kind == BackgroundKind.FORECAST_UPDATE:
        internal = ForecastUpdateState.objects.filter(
            pk=job_id, plant__region__tenant__is_internal=True
        ).exists()
    else:
        internal = ProductionImportJob.objects.filter(
            pk=job_id, plant__region__tenant__is_internal=True
        ).exists()
    return not internal or not ordinary_background_due(now)


def admit_production_import(job_id: int, now: datetime) -> bool:
    return may_claim_background(now, BackgroundKind.PRODUCTION_IMPORT, job_id)


def admit_production(job_id: int, now: datetime) -> bool:
    clock = Clock(now)
    return may_claim_background(now, BackgroundKind.PRODUCTION, job_id) and not in_update_window(
        clock.now()
    )


def background_projections_allowed(
    now: datetime, *, extra_live_due: ExtraLiveDue | None = None
) -> bool:
    return not live_priority(now) and not (
        extra_live_due is not None
        and extra_live_due is not morning_opportunity_open
        and extra_live_due(now, now + LEASE)
    )


def admit_background_projection(
    _job_id: int, now: datetime, *, extra_live_due: ExtraLiveDue | None = None
) -> bool:
    return background_projections_allowed(Clock(now).now(), extra_live_due=extra_live_due)


def mark_background_served(plant_id: int, now: datetime) -> None:
    Plant.objects.filter(pk=plant_id).update(last_background_served_at=now)
