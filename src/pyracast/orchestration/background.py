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
from pyracast.background.broker import broker_url, make_broker
from pyracast.background.claims import left_unclaimed
from pyracast.background.deadlines import WAKE_BROKER_CALL_SECONDS, WAKE_BROKER_SOCKET_SECONDS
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
    Candidate,
    has_background_candidates,
    ranked_background_candidates,
    release_background_candidate,
    reserve_background_candidate,
    waiting_files,
)
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forward_plant
from pyracast.method_forecasts.retrospective_throttle import customer_work_held
from pyracast.orchestration.kinds import FORECAST_UPDATE_FORWARD, LATE_STOPS, WEATHER_FEED
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
)
from pyracast.regions.customer_order import plant_rank

logger = logging.getLogger(__name__)

type BackgroundActors = Mapping[BackgroundKind, Actor[[int], None]]


def _release_forward_dispatch(state_id: int, reserved_at: datetime) -> None:
    ForecastUpdateState.objects.filter(
        pk=state_id,
        dispatched_at=reserved_at,
        status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY),
    ).update(dispatched_at=None)


def _send_forward_update(actor: Actor[[int], None], state_id: int, reserved_at: datetime) -> None:
    try:
        actor.send(state_id)
    except Exception:
        _release_forward_dispatch(state_id, reserved_at)
        raise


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
                "customer_rank",
                "priority_band",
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
        if row is None or customer_work_held(moment, row.customer_rank, is_internal=internal):
            return 0
        row.dispatched_at = moment
        row.save(update_fields=("dispatched_at",))
        transaction.on_commit(partial(_send_forward_update, actor, row.pk, moment))
        return 1


def publish_forward_forecast_updates(now: datetime | None = None) -> int:
    """Publish one ready forward update; on broker or DB failure the dispatcher round catches up."""
    try:
        moment = timezone.now() if now is None else now
        if (
            not broker_url()
            or forecast_updates_in_flight(moment, ForecastUpdateLane.FORWARD).exists()
            or not ready_forecast_updates(moment, ForecastUpdateLane.FORWARD).exists()
        ):
            return 0
        broker = make_broker(
            socket_timeout=WAKE_BROKER_SOCKET_SECONDS,
            call_timeout=WAKE_BROKER_CALL_SECONDS,
        )
        try:
            actor = FORECAST_UPDATE_FORWARD.make_actor(broker)
            return dispatch_forward_forecast_updates(actor, now=now)
        finally:
            broker.close()
    except Exception as error:
        log_failure(logger, "forward_forecast_update_publish_failed", error)
        return 0


def wake_forward_forecast_updates(plant_id: int) -> None:
    """Assess today and tomorrow after a person's commit and send the forward update at once."""
    try:
        if not reconcile_forward_plant(plant_id):
            return
    except Exception as error:
        log_failure(logger, "forward_forecast_update_wake_failed", error, plant_id=plant_id)
        return
    publish_forward_forecast_updates()


def publish_late_stops(plant_id: int) -> None:
    """Lost here, it is sent again after the plant's next judgement."""
    if not broker_url():
        return
    try:
        broker = make_broker(
            socket_timeout=WAKE_BROKER_SOCKET_SECONDS,
            call_timeout=WAKE_BROKER_CALL_SECONDS,
        )
        try:
            LATE_STOPS.make_actor(broker).send(plant_id)
        finally:
            broker.close()
    except Exception as error:
        log_failure(logger, "late_stops_publish_failed", error, plant_id=plant_id)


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
        admission.live_priority(moment, market=False)
    for _ in range(places):
        if not _dispatch_unit(resource, actors, now=now, admission=admission):
            break
        published += 1
    return published


def _send_background(actor: Actor[[int], None], candidate: Candidate) -> None:
    try:
        actor.send(candidate.job_id)
    except Exception:
        release_background_candidate(candidate)
        raise


def publish_next_weather() -> int:
    """Gives the place that a point's turn left to the next point at once; when the broker or the
    database fails here, the dispatcher fills it."""
    try:
        broker = make_broker(
            socket_timeout=WAKE_BROKER_SOCKET_SECONDS,
            call_timeout=WAKE_BROKER_CALL_SECONDS,
        )
        try:
            actor = WEATHER_FEED.make_actor(broker)
            return _fill(Resource.WEATHER, {BackgroundKind.WEATHER: actor})
        finally:
            broker.close()
    except Exception as error:
        log_failure(logger, "next_weather_publish_failed", error)
        return 0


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
                        transaction.on_commit(
                            partial(_send_background, actors[candidate.kind], candidate)
                        )
                        return True
                    transaction.set_rollback(True)
            except DatabaseError as error:
                if not left_unclaimed(error, f"background_{candidate.kind}", candidate.job_id):
                    raise
                return False
    return False


class BackgroundRefill:
    """Fills the places that units leave between two dispatcher cycles.

    A resource without further work rests until the next cycle.
    """

    def __init__(self, actors: BackgroundActors) -> None:
        self._actors = actors
        self._supplied = set(Resource)

    def __call__(self) -> None:
        admission = CycleAdmission(timezone.now())
        for resource in tuple(self._supplied):
            try:
                resting = free_places(timezone.now(), resource) > 0 and not _fill(
                    resource, self._actors, admission=admission
                )
            except Exception as error:
                log_failure(logger, "background_refill_failed", error, resource=resource)
                close_old_connections()
                resting = True
            if resting:
                self._supplied.discard(resource)
