import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

from django.db.models import Q
from dramatiq import Actor

from pyracast.accounts.models import OutboundMail
from pyracast.background.failures import (
    ItemsFailedError,
    publish_after,
    published_count,
    queue_full,
    record_published,
)
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.outbox import (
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


def deliver_notification(delivery_id: int) -> None:
    now = datetime.now(UTC)
    hold = RestoreHold.objects.filter(lifted_at__isnull=True).first()
    eligible = requested_mail(hold.archive_last_mail_id) if hold else None
    if claim_and_send_one_urgent_mail(now, eligible) or hold:
        return
    process_notification(delivery_id, datetime.now(UTC))


def deliver_outbound_mail(mail_id: int) -> None:
    hold = RestoreHold.objects.filter(lifted_at__isnull=True).first()
    if (
        hold
        and not OutboundMail.objects.filter(
            requested_mail(hold.archive_last_mail_id), pk=mail_id
        ).exists()
    ):
        return
    send_outbound_mail(mail_id, datetime.now(UTC))


def publish_outbound_mail(actor: Actor[[int], None], eligible: Q | None = None) -> int:
    """Ends expired mail and publishes due mail; `eligible`, when given, limits both."""
    now = datetime.now(UTC)
    end_expired_mail(now, eligible=eligible)
    if queue_full(actor, logger):
        return 0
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
        partial(publish_outbound_mail, mail_actor),
        partial(
            publish_after,
            partial(enqueue_due, now),
            partial(pending_notification_ids, now),
            actor,
            logger=logger,
            phase="notification",
        ),
        partial(_ask_about_zero_prices, now),
        partial(_tell_what_waits, now),
        partial(_ask_for_first_steps, now),
    )
    published: list[int | None] = []
    failed = 0
    for step in steps:
        try:
            published.append(step())
        except ItemsFailedError as error:
            failed += error.count
            published.append(published_count(error))
        except Exception as error:
            published.append(published_count(error))
            record_published(
                error, None if None in published else sum(count or 0 for count in published)
            )
            raise
    total = sum(count or 0 for count in published)
    if failed:
        summed = ItemsFailedError(failed)
        summed.published = None if None in published else total
        raise summed
    return total
