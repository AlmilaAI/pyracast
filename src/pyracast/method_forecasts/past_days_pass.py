"""Many past days of one plant's request in one job, each claimed and committed by itself."""

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Lock

from django.db import transaction
from django.utils import timezone

from pyracast.background.deadlines import TIME_LIMIT
from pyracast.background.draining import DRAINING

from .background_candidates import other_work_comes_first
from .models import RequestStatus, RetrospectiveUnit, UnitStatus
from .pass_work import PassWork
from .retrospective import due_units
from .retrospective_runtime import (
    RetrospectiveResult,
    UnitScope,
    claim_unit,
    compute_unit,
    finish_unit,
    unit_scope,
)
from .retrospective_swap import ForgetMails, no_mails

# No day begins after this. The last one still ends well before the job's time limit.
LAST_START = TIME_LIMIT - timedelta(minutes=1)
# Live forecasts are looked for before every day, other background work this often.
LOOK_FOR_OTHER_WORK = timedelta(seconds=10)


class _Interrupted:
    """The work of the last request whose pass stopped before its last day. Whoever takes it has
    it alone, and the work of another request is dropped."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._held: tuple[int, PassWork] | None = None

    def take(self, scope: UnitScope) -> PassWork:
        with self._lock:
            held, self._held = self._held, None
        work = held[1] if held and held[0] == scope.request_id else PassWork(scope.plant_id)
        work.start()
        return work

    def keep(self, scope: UnitScope, work: PassWork) -> None:
        with self._lock:
            self._held = (scope.request_id, work)


_interrupted = _Interrupted()


def _following(scope: UnitScope) -> UnitScope | None:
    """The request's next day, reserved so that the place is not given away while this one is
    committed."""
    now = timezone.now()
    due = due_units(now).filter(request_id=scope.request_id).exclude(pk=scope.unit_id)
    unit_id = due.values_list("pk", flat=True).first()
    if unit_id is None:
        return None
    following = replace(scope, unit_id=unit_id)
    return following if _mark_dispatched(following, now) else None


def _mark_dispatched(scope: UnitScope, at: datetime | None) -> bool:
    """False where the day is taken or somebody else holds its row: the day in hand is not yet
    stored and waits for nobody."""
    with transaction.atomic():
        waiting = RetrospectiveUnit.objects.select_for_update(skip_locked=True).filter(
            pk=scope.unit_id, status__in=(UnitStatus.PENDING, UnitStatus.RETRY)
        )
        found = waiting.first()
        if found is None:
            return False
        found.dispatched_at = at
        found.save(update_fields=("dispatched_at",))
        return True


def _is_closed(scope: UnitScope) -> bool:
    return RetrospectiveUnit.objects.filter(pk=scope.unit_id, status=UnitStatus.DONE).exists()


def _has_open_days(scope: UnitScope) -> bool:
    units = RetrospectiveUnit.objects.filter(
        request_id=scope.request_id, request__status=RequestStatus.OPEN
    )
    return units.exclude(status=UnitStatus.DONE).exists()


class _Turn:
    """How long one job may keep its place."""

    def __init__(self, monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._entered = self._looked = monotonic()
        self.deadline = self._entered + TIME_LIMIT.total_seconds()

    def may_start(self) -> bool:
        late = self._monotonic() - self._entered >= LAST_START.total_seconds()
        return not (late or DRAINING.is_set())

    def goes_on(self, scope: UnitScope) -> bool:
        if not self.may_start():
            return False
        now = self._monotonic()
        if now - self._looked < LOOK_FOR_OTHER_WORK.total_seconds():
            return True
        self._looked = now
        return not other_work_comes_first(scope.unit_id, timezone.now())


def deliver_past_days(
    unit_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] = time.sleep,
    forget_mails: ForgetMails = no_mails,
) -> None:
    """The given day and then the days of its request that are due, newest first. The job ends
    where the claim of a day is refused, as for a live round; the dispatcher sends the rest."""
    turn = _Turn(monotonic)
    scope = unit_scope(unit_id, forget_mails)
    work: PassWork | None = None
    reserved: UnitScope | None = None
    try:
        while scope is not None:
            lease = claim_unit(scope)
            if lease is None:
                if not _is_closed(scope):
                    break
                reserved = _following(scope) if turn.goes_on(scope) else None
            else:
                work = work or _interrupted.take(scope)
                result = compute_unit(lease, monotonic, work)
                if not isinstance(result, RetrospectiveResult) or result.is_fault:
                    # The next try shares nothing with the one that failed.
                    work = None
                reserved = _following(scope) if turn.goes_on(scope) else None
                finish_unit(
                    scope, lease, result, monotonic=monotonic, wait=wait, deadline=turn.deadline
                )
            last, scope = scope, reserved
            if not turn.may_start():
                # Storing the last day took a while; `finally` gives the reserved one back.
                break
        if work is not None and _has_open_days(last):
            _interrupted.keep(last, work)
    finally:
        if reserved is not None:
            _mark_dispatched(reserved, None)
