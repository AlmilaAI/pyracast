"""Many past days of one plant's request in one job, each claimed and committed by itself."""

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from threading import Lock

from django.db import transaction
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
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


@dataclass(frozen=True)
class _Reserved:
    scope: UnitScope
    at: datetime


def _following(scope: UnitScope) -> _Reserved | None:
    """The request's next day, reserved so that the place is not given away while this one is
    committed. None where the day is taken or somebody else holds its row: the day in hand is not
    yet stored and waits for nobody."""
    now = timezone.now()
    due = due_units(now).filter(request_id=scope.request_id).exclude(pk=scope.unit_id)
    unit_id = due.values_list("pk", flat=True).first()
    if unit_id is None:
        return None
    with transaction.atomic():
        waiting = RetrospectiveUnit.objects.select_for_update(skip_locked=True).filter(
            pk=unit_id, status__in=(UnitStatus.PENDING, UnitStatus.RETRY)
        )
        found = waiting.first()
        if found is None:
            return None
        found.dispatched_at = now
        found.save(update_fields=("dispatched_at",))
    return _Reserved(replace(scope, unit_id=unit_id), now)


def _give_back(reserved: _Reserved) -> None:
    """Waits for whoever holds the row, since an abandoned reservation keeps the place for
    `DISPATCH_RESERVATION`. One that the dispatcher has made since is not ours."""
    unit_id = reserved.scope.unit_id
    ours = RetrospectiveUnit.objects.filter(pk=unit_id, dispatched_at=reserved.at)
    claim_unless_contended("retrospective", unit_id, lambda: ours.update(dispatched_at=None))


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
    reserved: _Reserved | None = None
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
            last, scope = scope, reserved.scope if reserved else None
            if not turn.may_start():
                # Storing the last day took a while; `finally` gives the reserved one back.
                break
        if work is not None and _has_open_days(last):
            _interrupted.keep(last, work)
    finally:
        if reserved is not None:
            _give_back(reserved)
