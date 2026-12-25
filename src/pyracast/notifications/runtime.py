import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

from django.db import close_old_connections
from django.db.models import Q
from dramatiq import Actor

from pyracast.accounts.models import WAITING_ACCOUNT_MAIL, OutboundMail
from pyracast.background.deadlines import PUBLISH_BATCH, QUEUE_DEPTH_LIMIT
from pyracast.background.failures import (
    ItemsFailedError,
    log_failure,
    publish_after,
    published_count,
    queued_messages,
    record_published,
)
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.mail_queue import YIELD_OTHER, yield_taken
from pyracast.notifications.outbox import (
    attempt_send_outbound_mail,
    claim_and_send_one_other_mail,
    claim_and_send_one_urgent_mail,
    end_expired_mail,
    publish_due_mail,
    requested_mail,
    send_outbound_mail,
)
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.step_request import ask_for_first_steps
from pyracast.notifications.zero_price_schedule import ask_about_zero_prices
from pyracast.orchestration.models import RestoreHold
from pyracast.outreach.waiting_mail import tell_what_waits

logger = logging.getLogger(__name__)
# Non-urgent mail stops publishing at one batch so forecasts and waiting account codes keep room.
DEFERRED_MAIL_QUEUE_LIMIT = PUBLISH_BATCH


def deliver_notification(delivery_id: int) -> None:
    hold = RestoreHold.objects.filter(lifted_at__isnull=True).first()
    eligible = requested_mail(hold.archive_last_mail_id) if hold else None
    if claim_and_send_one_urgent_mail(datetime.now(UTC), eligible) or hold:
        return
    process_notification(delivery_id, datetime.now(UTC))


def deliver_outbound_mail(mail_id: int) -> None:
    hold = RestoreHold.objects.filter(lifted_at__isnull=True).first()
    if hold is not None:
        if OutboundMail.objects.filter(
            requested_mail(hold.archive_last_mail_id), pk=mail_id
        ).exists():
            send_outbound_mail(mail_id, datetime.now(UTC))
        return
    if claim_and_send_one_urgent_mail(datetime.now(UTC)):
        return
    if attempt_send_outbound_mail(mail_id, datetime.now(UTC), respect_forecasts=True) is not None:
        return
    if yield_taken(YIELD_OTHER):
        claim_and_send_one_other_mail(datetime.now(UTC))


def publish_outbound_mail(actor: Actor[[int], None], eligible: Q | None = None) -> int:
    """Ends expired mail and publishes due mail; `eligible`, when given, limits both."""
    now = datetime.now(UTC)
    end_expired_mail(now, eligible=eligible)
    depth = queued_messages(actor, logger)
    if depth >= QUEUE_DEPTH_LIMIT:
        logger.warning("publication_skipped queue=%s depth=%s", actor.queue_name, depth)
        return 0
    if eligible is None and depth >= DEFERRED_MAIL_QUEUE_LIMIT:
        eligible = Q(kind__in=WAITING_ACCOUNT_MAIL)
    return publish_due_mail(actor.send, now, eligible=eligible)


def _ask_about_zero_prices(now: datetime) -> int:
    ask_about_zero_prices(now)
    return 0


def _tell_what_waits(now: datetime) -> int:
    tell_what_waits(now)
    return 0


def _ask_for_first_steps(now: datetime) -> int:
    ask_for_first_steps(now)
    return 0


def dispatch_notifications(
    actor: Actor[[int], None], mail_actor: Actor[[int], None], now: datetime
) -> int:
    steps: tuple[Callable[[], int], ...] = (
        partial(
            publish_after,
            partial(enqueue_due, now),
            partial(pending_notification_ids, now),
            actor,
            logger=logger,
            phase="notification",
        ),
        partial(publish_outbound_mail, mail_actor),
        partial(_ask_about_zero_prices, now),
        partial(_tell_what_waits, now),
        partial(_ask_for_first_steps, now),
    )
    published: list[int | None] = []
    failed = 0
    fatal: Exception | None = None
    for index, step in enumerate(steps):
        if fatal is not None and index > 1:
            break
        try:
            published.append(step())
        except ItemsFailedError as error:
            failed += error.count
            published.append(published_count(error))
            close_old_connections()
        except Exception as error:
            published.append(published_count(error))
            if fatal is None:
                fatal = error
                close_old_connections()
            else:
                log_failure(logger, "notification_step_failed", fatal)
                log_failure(logger, "notification_step_failed", error)
    total = sum(count or 0 for count in published)
    if fatal is not None:
        record_published(fatal, None if None in published else total)
        raise fatal
    if failed:
        summed = ItemsFailedError(failed)
        summed.published = None if None in published else total
        raise summed
    return total
