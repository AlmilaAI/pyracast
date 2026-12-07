import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

from dramatiq import Actor

from pyracast.background.actor import fresh_connections
from pyracast.background.failures import ItemsFailedError, publish_after, queue_full
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.outbox import end_expired_mail, publish_due_mail, send_outbound_mail
from pyracast.notifications.scheduler import enqueue_due

logger = logging.getLogger(__name__)


@fresh_connections
def deliver_notification(delivery_id: int) -> None:
    process_notification(delivery_id, datetime.now(UTC))


@fresh_connections
def deliver_outbound_mail(mail_id: int) -> None:
    send_outbound_mail(mail_id, datetime.now(UTC))


def publish_outbound_mail(actor: Actor[[int], None]) -> int:
    now = datetime.now(UTC)
    end_expired_mail(now)
    if queue_full(actor, logger):
        return 0
    return publish_due_mail(actor.send, now)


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
    )
    published: list[int | None] = []
    failed = 0
    for step in steps:
        try:
            published.append(step())
        except ItemsFailedError as error:
            failed += error.count
            published.append(error.published)
    total = sum(count or 0 for count in published)
    if failed:
        summed = ItemsFailedError(failed)
        summed.published = None if None in published else total
        raise summed
    return total
