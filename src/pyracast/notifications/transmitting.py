import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.db.models import Model, QuerySet
from django.db.transaction import TransactionManagementError
from django.utils import timezone

from pyracast.accounts.models import OutboundMail, OutboundMailStatus
from pyracast.background.lease import holding
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus
from pyracast.outreach.models import OutreachMail, OutreachStatus

# Two-key shared advisory lock ("PYMS", the monotonic second the sender took it), taken first in
# the transaction that commits a transmit marker and held until the outcome is committed.
# PostgreSQL drops it with the session, so a dead sender never counts.
MAIL_SENDER_LOCK_SPACE = 0x50594D53
DELIVERY_SENDER_LOCK_SPACE = 0x50594E44
_SENDERS_AT_WORK = """
SELECT count(DISTINCT pid), min(objid::bigint)
FROM pg_locks
WHERE locktype = 'advisory'
    AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
    AND classid = %s::oid
    AND objsubid = 2
    AND granted
"""
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TransmittingMail:
    count: int
    oldest_seconds: int


class SenderLock:
    def __init__(self, delivery_id: int | None = None) -> None:
        self._delivery_id = delivery_id
        self._key: tuple[int, int] | None = None
        self._session: object = None

    def take(self) -> None:
        if connection.settings_dict["OPTIONS"].get("pool") not in (None, False):
            raise ImproperlyConfigured(
                "The mail sender lock requires a direct PostgreSQL connection."
            )
        if not connection.in_atomic_block:
            raise TransactionManagementError(
                "The mail sender lock is taken in the transaction that commits the transmit marker."
            )
        key = (MAIL_SENDER_LOCK_SPACE, int(monotonic()))
        with connection.cursor() as cursor:
            # Session locks survive rollback even if interrupted before execute returns.
            self._key, self._session = key, connection.connection
            if self._delivery_id is None:
                cursor.execute("SELECT pg_advisory_lock_shared(%s, %s)", key)
            else:
                # The second key is int4. A collision only defers an unrelated purge.
                cursor.execute(
                    "SELECT pg_advisory_lock_shared(%s, %s), "
                    "pg_advisory_lock_shared(%s, hashtext(%s))",
                    (*key, DELIVERY_SENDER_LOCK_SPACE, str(self._delivery_id)),
                )

    def release(self) -> None:
        """Never raises an `Exception` over the sender's outcome: a lock it cannot release goes
        with the connection it closes."""
        key, self._key = self._key, None
        if key is None:
            return
        try:
            released = (
                connection.connection is self._session
                and connection.is_usable()
                and _unlocked(key, self._delivery_id)
            )
        except BaseException:
            connection.close()
            raise
        if not released:
            connection.close()


def _unlocked(key: tuple[int, int], delivery_id: int | None) -> bool:
    try:
        with connection.cursor() as cursor:
            if delivery_id is None:
                cursor.execute("SELECT pg_advisory_unlock_shared(%s, %s)", key)
            else:
                cursor.execute(
                    "SELECT pg_advisory_unlock_shared(%s, hashtext(%s)), "
                    "pg_advisory_unlock_shared(%s, %s)",
                    (DELIVERY_SENDER_LOCK_SPACE, str(delivery_id), *key),
                )
            refusal = "" if all(cursor.fetchone()) else "not_held"
    except Exception as error:
        refusal = type(error).__name__
    if refusal:
        logger.warning("mail_sender_lock_not_released reason=%s", refusal)
    return not refusal


def try_lock_delivery_sender(delivery_id: int) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_try_advisory_xact_lock(%s, hashtext(%s))",
            [DELIVERY_SENDER_LOCK_SPACE, str(delivery_id)],
        )
        return cursor.fetchone()[0] is True


@contextmanager
def sender_at_work(delivery_id: int | None = None) -> Iterator[SenderLock]:
    """Wraps a sender's transmission and its outcome write; once its `take` has run, the sender
    counts as at work until the block ends."""
    lock = SenderLock(delivery_id)
    try:
        yield lock
    finally:
        lock.release()


def transmitting_mail() -> TransmittingMail:
    """At least the mails a restart could cut: claims that may still begin, then senders at work.
    A sender takes its lock before its marker commit ends its claim's "may begin", so the rows are
    read first and the locks after them, outside any transaction: each handoff is seen at least
    once, a sender in the middle of one possibly twice. The "may begin" clause compares a lease
    written by the sender's clock with this wall clock; the age is the monotonic clock's alone."""
    now = timezone.now()
    may_begin = _may_begin(
        NotificationDelivery.objects.all(), NotificationDeliveryStatus.SENDING, now
    )
    may_begin += _may_begin(OutboundMail.objects.all(), OutboundMailStatus.SENDING, now)
    may_begin += _may_begin(OutreachMail.objects.all(), OutreachStatus.SENDING, now)
    at_work, oldest_second = _senders_at_work()
    oldest = 0 if oldest_second is None else max(0, int(monotonic()) - oldest_second)
    return TransmittingMail(may_begin + at_work, oldest)


def _may_begin[Row: Model](rows: QuerySet[Row], sending: str, now: datetime) -> int:
    return rows.filter(holding(sending, now), transmit_started_at__isnull=True).count()


def _senders_at_work() -> tuple[int, int | None]:
    with connection.cursor() as cursor:
        cursor.execute(_SENDERS_AT_WORK, [MAIL_SENDER_LOCK_SPACE])
        senders, oldest_second = cursor.fetchone()
    return senders, oldest_second
