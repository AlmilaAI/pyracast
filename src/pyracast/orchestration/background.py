from collections.abc import Mapping
from datetime import datetime
from functools import partial

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.fairness import band, rotation
from pyracast.background.admission import try_admission_lock, try_forward_update_lock
from pyracast.method_forecasts.background_admission import (
    BackgroundKind,
    CycleAdmission,
    forecast_updates_in_flight,
    quiet,
    ready_forecast_updates,
)
from pyracast.method_forecasts.background_candidates import (
    has_background_candidates,
    ranked_background_candidates,
    reserve_background_candidate,
)
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.plants.models import ForecastUpdateLane
from pyracast.update_clock import in_pre_morning_quiet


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
    actors: Mapping[BackgroundKind, Actor[[int], None]],
    *,
    now: datetime | None = None,
    admission: CycleAdmission | None = None,
) -> int:
    if not has_background_candidates(now, admission=admission):
        return 0
    with transaction.atomic():
        if not try_admission_lock():
            return 0
        moment = timezone.now() if now is None else now
        if not quiet(moment, admission=admission):
            return 0
        for candidate in ranked_background_candidates(moment, admission=admission):
            with transaction.atomic():
                if reserve_background_candidate(candidate, moment, admission=admission):
                    transaction.on_commit(partial(actors[candidate.kind].send, candidate.job_id))
                    return 1
                transaction.set_rollback(True)
    return 0
