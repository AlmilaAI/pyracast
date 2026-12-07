from collections.abc import Mapping
from functools import partial

from django.db import transaction
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.admission import try_admission_lock
from pyracast.method_forecasts.background_admission import BackgroundKind, quiet
from pyracast.method_forecasts.background_candidates import (
    has_background_candidates,
    ranked_background_candidates,
    reserve_background_candidate,
)


def dispatch_background(actors: Mapping[BackgroundKind, Actor[[int], None]]) -> int:
    if not has_background_candidates():
        return 0
    with transaction.atomic():
        if not try_admission_lock():
            return 0
        now = timezone.now()
        if not quiet(now):
            return 0
        for candidate in ranked_background_candidates(now):
            with transaction.atomic():
                if reserve_background_candidate(candidate, now):
                    transaction.on_commit(partial(actors[candidate.kind].send, candidate.job_id))
                    return 1
                transaction.set_rollback(True)
    return 0
