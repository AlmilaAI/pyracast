from collections.abc import Mapping
from datetime import datetime
from functools import partial

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.fairness import band, rotation
from pyracast.background.admission import try_admission_lock, try_forward_update_lock
from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.method_forecasts.background_admission import BackgroundKind, quiet
from pyracast.method_forecasts.background_candidates import (
    has_affordable_weather,
    has_background_candidates,
    pending_dispatch_kinds,
    ranked_background_candidates,
    reserve_background_candidate,
)
from pyracast.method_forecasts.forecast_update_runtime import ready_forward_forecast_updates
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.plants.models import ForecastUpdateLane, ForecastUpdateState, ForecastUpdateStatus
from pyracast.update_clock import in_pre_morning_quiet


def dispatch_forward_forecast_updates(
    actor: Actor[[int], None], *, now: datetime | None = None
) -> int:
    moment = timezone.now() if now is None else now
    if in_pre_morning_quiet(moment):
        return 0
    if not ready_forward_forecast_updates(moment).exists():
        return 0
    if live_work_open(moment):
        return 0
    with transaction.atomic():
        if not try_forward_update_lock():
            return 0
        moment = timezone.now() if now is None else now
        if in_pre_morning_quiet(moment) or live_work_open(moment):
            return 0
        recently_dispatched = Q(dispatched_at__gt=moment - DISPATCH_RESERVATION)
        in_flight = (
            ForecastUpdateState.objects.filter(lane=ForecastUpdateLane.FORWARD)
            .filter(
                holding(ForecastUpdateStatus.RUNNING, moment)
                | (
                    recently_dispatched
                    & Q(status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY))
                )
            )
            .exists()
        )
        if in_flight:
            return 0
        ready = ready_forward_forecast_updates(moment)
        internal = not ready.filter(plant__region__tenant__is_internal=False).exists()
        scope = band("forecast_update_forward", internal)
        row = (
            ready.filter(plant__region__tenant__is_internal=internal)
            .alias(**rotation(scope, "plant__region__tenant_id", "plant_id"))
            .order_by(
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
        if row is None:
            return 0
        row.dispatched_at = moment
        row.save(update_fields=("dispatched_at",))
        transaction.on_commit(partial(actor.send, row.pk))
        return 1


def _dispatch_background_locked(
    actors: Mapping[BackgroundKind, Actor[[int], None]], *, now: datetime | None = None
) -> int:
    with transaction.atomic():
        if not try_admission_lock():
            return 0
        moment = timezone.now() if now is None else now
        if not quiet(moment):
            return 0
        for candidate in ranked_background_candidates(moment):
            with transaction.atomic():
                if reserve_background_candidate(candidate, moment):
                    transaction.on_commit(partial(actors[candidate.kind].send, candidate.job_id))
                    return 1
                transaction.set_rollback(True)
    return 0


def dispatch_background(
    actors: Mapping[BackgroundKind, Actor[[int], None]], *, now: datetime | None = None
) -> int:
    if not has_background_candidates(now):
        return 0
    return _dispatch_background_locked(actors, now=now)


def dispatch_background_phase(
    forward_actor: Actor[[int], None],
    actors: Mapping[BackgroundKind, Actor[[int], None]],
    *,
    now: datetime | None = None,
) -> int:
    moment = timezone.now() if now is None else now
    kinds = pending_dispatch_kinds(moment)
    published = 0
    if "forward" in kinds:
        published += dispatch_forward_forecast_updates(forward_actor, now=moment)
    if "background" in kinds or ("weather" in kinds and has_affordable_weather(moment)):
        published += _dispatch_background_locked(actors, now=moment)
    return published
