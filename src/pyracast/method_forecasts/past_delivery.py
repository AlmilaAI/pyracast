import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta

from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Greatest
from django.utils import timezone

from pyracast.background.admission import try_admission_lock
from pyracast.background.deadlines import LEASE, TIME_LIMIT
from pyracast.shared_correction.centre_version import WithheldError

from .background_admission import BackgroundKind, may_claim_background, may_prepare_past
from .kept_past import ZONE, storage
from .models import KeptPast
from .past_preparation import prepare_plant
from .past_schedule import BETWEEN, DAY, crossed_full_look
from .settled_month import compare_settled_months

logger = logging.getLogger(__name__)
# A preparation that fails or is cut off leaves the place to the other plants meanwhile.
_RETRY_AFTER = timedelta(minutes=30)
# No further day of a settled month begins after this; the last one ends within the time limit.
_LAST_START = TIME_LIMIT - timedelta(minutes=1)


def _claim(pk: int, now: datetime) -> KeptPast | None:
    with storage():
        if not try_admission_lock() or not may_claim_background(now, BackgroundKind.KEPT_PAST, pk):
            return None
        row = (
            KeptPast.objects.select_for_update(skip_locked=True)
            .filter(
                Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=now),
                pk=pk,
                due_at__lte=now,
                target_date=now.astimezone(ZONE).date() + DAY,
            )
            .only("pk", "plant_id", "lease_expires_at", "due_at")
            .first()
        )
        if row:
            row.lease_expires_at = now + LEASE
            row.due_at = now + _RETRY_AFTER
            row.save(update_fields=["lease_expires_at", "due_at"])
        return row


def _claim_or_give_back(pk: int, now: datetime) -> KeptPast | None:
    """A reservation without a lease keeps the computing place from every kind of work. After an
    error it stays, so that a claim that keeps failing is not sent again at once."""
    with storage():
        reserved = KeptPast.objects.filter(pk=pk).values_list("dispatched_at", flat=True).first()
    claimed = _claim(pk, now)
    if claimed is None:
        with storage():
            KeptPast.objects.filter(
                Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=now),
                pk=pk,
                dispatched_at=reserved,
            ).update(dispatched_at=None)
    return claimed


def _release(claimed: KeptPast) -> None:
    with storage():
        KeptPast.objects.filter(pk=claimed.pk, lease_expires_at=claimed.lease_expires_at).update(
            lease_expires_at=None, dispatched_at=None
        )


def _settle(claimed: KeptPast, now: datetime, *, done: bool) -> None:
    """Clear `due_at` unless a change since the claim has asked for the plant anew."""
    with storage():
        if done:
            ended = timezone.now()
            next_due = (
                F("due_at")
                if crossed_full_look(now, ended)
                else Greatest(F("due_at"), Value(ended + BETWEEN))
            )
            KeptPast.objects.filter(pk=claimed.pk).update(
                finished_at=ended,
                due_at=Case(
                    When(Q(due_at=claimed.due_at) | Q(due_at__isnull=True), then=Value(None)),
                    default=next_due,
                ),
            )
        else:
            KeptPast.objects.filter(pk=claimed.pk, due_at=claimed.due_at).update(due_at=now)


def _prepare_claimed(claimed: KeptPast, now: datetime) -> None:
    try:
        done = prepare_plant(claimed.plant_id, now, may_continue=may_prepare_past)
    except WithheldError:
        done = True
    _settle(claimed, now, done=done)


def _use_the_rest(pk: int, may_start: Callable[[], bool]) -> None:
    try:
        compare_settled_months(pk, may_start)
    except Exception as error:
        logger.warning("settled_terms_unavailable reason=%s", type(error).__name__)


def deliver_past(pk: int) -> None:
    entered, now = time.monotonic(), timezone.now()
    try:
        claimed = _claim_or_give_back(pk, now)
        if not claimed:
            return
        try:
            _prepare_claimed(claimed, now)
            _use_the_rest(pk, lambda: time.monotonic() - entered < _LAST_START.total_seconds())
        finally:
            _release(claimed)
    except Exception as error:
        logger.warning("past_unavailable row=%s reason=%s", pk, type(error).__name__)
