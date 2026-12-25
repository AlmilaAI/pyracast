import logging
from datetime import UTC, datetime

from dramatiq import Actor

from pyracast.background.failures import queue_full
from pyracast.orchestration.models import RestoreHold
from pyracast.outreach.queue import publish_due_outreach, send_outreach_mail

logger = logging.getLogger(__name__)


def deliver_outreach_mail(mail_id: int) -> None:
    if not RestoreHold.objects.filter(lifted_at__isnull=True).exists():
        send_outreach_mail(mail_id, datetime.now(UTC))


def publish_outreach_mail(actor: Actor[[int], None]) -> int:
    if queue_full(actor, logger):
        return 0
    return publish_due_outreach(actor.send, datetime.now(UTC))
