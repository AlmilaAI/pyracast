import logging
from collections.abc import Mapping
from datetime import datetime
from functools import partial

from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import F
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.fairness import band, rotation
from pyracast.background.admission import try_admission_lock, try_forward_update_lock
from pyracast.background.claims import left_unclaimed
from pyracast.background.failures import log_failure
from pyracast.metering.market_admission import account_free
from pyracast.metering.market_priority import history_paused
from pyracast.method_forecasts.background_admission import (
    BackgroundKind,
    CycleAdmission,
    Resource,
    due_background_epias_jobs,
    forecast_updates_in_flight,
    free_places,
    may_start,
    ready_forecast_updates,
)
from pyracast.method_forecasts.background_candidates import (
    has_background_candidates,
    ranked_background_candidates,
    reserve_background_candidate,
    waiting_files,
)
from pyracast.method_forecasts.retrospective_throttle import customer_work_held
from pyracast.plants.models import ForecastUpdateLane
from pyracast.regions.customer_order import plant_rank

logger = logging.getLogger(__name__)

type BackgroundActors = Mapping[BackgroundKind, Actor[[int], None]]


def dispatch_forward_forecast_updates(
    actor: Actor[[int], None],
    *,
    now: datetime | None = None,
) -> int:
    moment = timezone.now() if now is None else now
    if not ready_forecast_updates(moment, ForecastUpdateLane.FORWARD).exists():
        return 0
    with transaction.atomic():
        if not try_forward_update_lock():
            return 0
        moment = timezone.now() if now is None else now
        if forecast_updates_in_flight(moment, ForecastUpdateLane.FORWARD).exists():
            return 0
        ready = ready_forecast_updates(moment, ForecastUpdateLane.FORWARD)
        internal = not ready.filter(plant__region__tenant__is_internal=False).exists()
        scope = band("forecast_update_forward", internal)
        row = (
            ready.filter(plant__region__tenant__is_internal=internal)
            .alias(**rotation(scope, "plant__region__tenant_id", "plant_id"))
            .annotate(customer_rank=plant_rank("plant"))
            .order_by(
                "priority_band",
                "customer_rank",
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
        # A worker that refuses keeps this reservation, which holds every plant's forward update.
        if row is None or customer_work_held(moment, row.customer_rank):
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
    moment = timezone.now() if now is None else now
    published = 0
    admission = admission or CycleAdmission(moment)
    if places := free_places(moment, resource):
        admission.live_priority(moment, market=resource == Resource.MARKET)
    for _ in range(places):
        if not _dispatch_unit(resource, actors, now=now, admission=admission):
            break
        published += 1
    return published


def _dispatch_unit(
    resource: Resource,
    actors: BackgroundActors,
    *,
    now: datetime | None,
    admission: CycleAdmission,
) -> bool:
    with transaction.atomic():
        if not try_admission_lock():
            return False
        moment = timezone.now() if now is None else now
        if may_start(moment, resource, admission=admission):
            candidates = ranked_background_candidates(moment, resource, admission=admission)
        elif resource == Resource.COMPUTATION:
            candidates = waiting_files(moment)
        else:
            return False
        for candidate in candidates:
            try:
                with transaction.atomic():
                    if reserve_background_candidate(candidate, moment, admission=admission):
                        send = actors[candidate.kind].send
                        transaction.on_commit(partial(send, candidate.job_id))
                        return True
                    transaction.set_rollback(True)
            except DatabaseError as error:
                if not left_unclaimed(error, f"background_{candidate.kind}", candidate.job_id):
                    raise
                return False
    return False


class BackgroundRefill:
    """Fills the places that units leave between two dispatcher cycles.

    A resource without further work rests until the next cycle. The market is often busy with a live
    request or a person's for a moment, so it rests only when no past reading is due.
    """

    def __init__(self, actors: BackgroundActors) -> None:
        self._actors = actors
        self._supplied = set(Resource)

    def __call__(self) -> None:
        admission = CycleAdmission(timezone.now())
        for resource in tuple(self._supplied):
            try:
                if resource == Resource.MARKET and (
                    not account_free(timezone.now()) or history_paused(timezone.now())
                ):
                    continue
                resting = (
                    free_places(timezone.now(), resource) > 0
                    and not _fill(resource, self._actors, admission=admission)
                    and not (
                        resource == Resource.MARKET
                        and due_background_epias_jobs(timezone.now()).exists()
                    )
                )
            except Exception as error:
                log_failure(logger, "background_refill_failed", error, resource=resource)
                close_old_connections()
                resting = True
            if resting:
                self._supplied.discard(resource)
