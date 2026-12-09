from datetime import datetime

from pyracast.accounts.models import OutboundMail
from pyracast.background.deadlines import MAIL_EXCHANGE
from pyracast.notifications.models import NotificationDelivery


def transmitting_mail(now: datetime) -> int:
    """Mail whose sender may still pass its lease check or still be in its exchange. A lease is
    set once at the claim, never renewed, and held only while sending or by an uncertain row
    awaiting its late outcome."""
    since = now - MAIL_EXCHANGE
    return (
        NotificationDelivery.objects.filter(lease_expires_at__gt=since).count()
        + OutboundMail.objects.filter(lease_expires_at__gt=since).count()
    )
