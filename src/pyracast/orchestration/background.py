import logging
from collections.abc import Mapping
from datetime import datetime
from functools import partial

from django.db import close_old_connections, transaction
from django.db.models import F
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.fairness import band, rotation
from pyracast.background.admission import try_admission_lock, try_forward_update_lock
from pyracast.background.failures import log_failure
from pyracast.method_forecasts.background_admission import (
    BackgroundKind,
    CycleAdmission,
    Resource,
    forecast_updates_in_flight,
    free_places,
    may_start,
    ready_forecast_updates,
)
from pyracast.method_forecasts.background_candidates import (
    has_background_candidates,
    ranked_background_candidates,
    reserve_background_candidate,
)
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.plants.models import ForecastUpdateLane
from pyracast.regions.customer_order import plant_rank
from pyracast.update_clock import in_pre_morning_quiet

logger = logging.getLogger(__name__)

type BackgroundActors = Mapping[BackgroundKind, Actor[[int], None]]


def dispatch_forward_forecast_updates(
    actor: Actor[[int], None],
    *,
    now: datetime | None = None,
    admission: CycleAdmission | None = None,
) -> int:
    live = live_work_open if admission is None else admission.live_work_open
    moment = timezone.now() if now is None else now
    if in_pre_morning_quiet(moment):
        return 0
    if not ready_forecast_updates(moment, ForecastUpdateLane.FORWARD).exists():
        return 0
    if live(moment):
        return 0
    with transaction.atomic():
        if not try_forward_update_lock():
            return 0
        moment = timezone.now() if now is None else now
        # A worker that refuses keeps this reservation, which holds every plant's forward update.
        if in_pre_morning_quiet(moment) or live_work_open(moment):
            return 0
        if forecast_updates_in_flight(moment, ForecastUpdateLane.FORWARD).exists():
            return 0
        ready = ready_forecast_updates(moment, ForecastUpdateLane.FORWARD)
        internal = not ready.filter(plant__region__tenant__is_internal=False).exists()
        scope = band("forecast_update_forward", internal)
        row = (
            ready.filter(plant__region__tenant__is_internal=internal)
            .alias(**rotation(scope, "plant__region__tenant_id", "plant_id"))
            .order_by(
                "priority_band",
                plant_rank("plant"),
                "-focus_date",
                F("workspace_wrap"),
                "plant__region__tenant_id",
                F("plant_wrap"),
                "plant_id",
                "due_since",
                "pk",
            )
            .select_for_update(of=("self",), skip_locked=True)
            .first()
        )
        if row is None:
            return 0
        row.dispatched_at = moment
        row.save(update_fields=("dispatched_at",))
        transaction.on_commit(partial(actor.send, row.pk))
        return 1


def dispatch_background(
    actors: BackgroundActors,
    *,
    now: datetime | None = None,
    admission: CycleAdmission | None = None,
) -> int:
    if not has_background_candidates(now, admission=admission):
        return 0
    return sum(_fill(resource, actors, now=now, admission=admission) for resource in Resource)


def _fill(
    resource: Resource,
    actors: BackgroundActors,
    *,
    now: datetime | None = None,
    admission: CycleAdmission | None = None,
) -> int:
    """One attempt for each place that is free now: a unit that ends meanwhile adds none."""
    published = 0
    for _ in range(free_places(timezone.now() if now is None else now, resource)):
        if not _dispatch_unit(resource, actors, now=now, admission=admission):
            break
        published += 1
    return published


def _dispatch_unit(
    resource: Resource,
    actors: BackgroundActors,
    *,
    now: datetime | None,
    admission: CycleAdmission | None,
) -> bool:
    with transaction.atomic():
        if not try_admission_lock():
            return False
        moment = timezone.now() if now is None else now
        if not may_start(moment, resource, admission=admission):
            return False
        for candidate in ranked_background_candidates(moment, resource, admission=admission):
            with transaction.atomic():
                if reserve_background_candidate(candidate, moment, admission=admission):
                    transaction.on_commit(partial(actors[candidate.kind].send, candidate.job_id))
                    return True
                transaction.set_rollback(True)
    return False


class BackgroundRefill:
    """Fills the places that units leave between two dispatcher cycles.

    A resource without further work rests until the next cycle. The market account stays at one
    background request a cycle.
    """

    def __init__(self, actors: BackgroundActors) -> None:
        self._actors = actors
        self._supplied = {Resource.WEATHER, Resource.COMPUTATION}

    def __call__(self) -> None:
        for resource in tuple(self._supplied):
            try:
                resting = free_places(timezone.now(), resource) > 0 and not _fill(
                    resource, self._actors
                )
            except Exception as error:
                log_failure(logger, "background_refill_failed", error, resource=resource)
                close_old_connections()
                resting = True
            if resting:
                self._supplied.discard(resource)
