from datetime import datetime
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _

from pyracast.accounts.terms import legal_url
from pyracast.notifications.event_messages import plant_name
from pyracast.notifications.links import (
    outages_url,
    plant_url,
    production_upload_url,
    reminders_url,
)
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.reminder_slot import edition, later_mail_by, slot_days
from pyracast.notifications.rendering import (
    ForecastMail,
    no_forecast_subject,
    not_ready_text,
    workspace_line,
)
from pyracast.notifications.report_data import needs_plant_id
from pyracast.notifications.send_window import is_late
from pyracast.notifications.stops import forecast_stop_url
from pyracast.plants.report_identity import MailIdentity


def reminder_headers(language: str) -> dict[str, str]:
    return {
        "Auto-Submitted": "auto-generated",
        "X-Auto-Response-Suppress": "OOF, AutoReply",
        "Content-Language": language,
    }


def reminder_footer() -> str:
    return _("The workspace administrators choose the send time, the updates and the recipients.")


def due_line(delivery: NotificationDelivery) -> str:
    if not is_late(delivery):
        return ""
    local = delivery.scheduled_for.astimezone(ZoneInfo(delivery.schedule.region.timezone))
    return _("Sent late (due at %(time)s).") % {"time": local.strftime("%H:%M")}


def forecast_mail(delivery: NotificationDelivery, *, with_stop: bool = True) -> ForecastMail:
    region = delivery.schedule.region
    can_stop = with_stop and delivery.pk is not None
    return ForecastMail(
        footer=reminder_footer(),
        plant_url=plant_url(delivery.schedule.region),
        outages_url=outages_url(delivery.schedule.region),
        production_upload_url=production_upload_url(delivery.schedule.region),
        edition=edition(delivery),
        due_line=due_line(delivery),
        settings_url=reminders_url(region),
        recipient_notice=(
            _("You receive this email because %(company)s added your address.")
            % {"company": region.tenant.name}
            if can_stop
            else ""
        ),
        privacy_url=legal_url("privacy", delivery.language) if can_stop else "",
        stop_url=forecast_stop_url(delivery) if can_stop else "",
    )


def unavailable_text(delivery: NotificationDelivery, now: datetime) -> tuple[str, str]:
    """Subject and body of the notice sent when preparation failed, composed without templates
    so that a broken template cannot suppress it; the caller holds the delivery's language."""
    region = delivery.schedule.region
    tomorrow = slot_days(delivery)[1]
    name = plant_name(region)
    identity = MailIdentity(
        region.tenant_id,
        region.tenant.name,
        region.pk,
        name,
        show_plant_id=needs_plant_id(delivery, name),
    )
    late = due_line(delivery)
    mail = forecast_mail(delivery)
    body = "\n".join(
        (
            identity.mail_plant(),
            workspace_line(identity),
            "",
            not_ready_text(later_mail_by(delivery, now), region.timezone),
            *((late,) if late else ()),
            "",
            f"{_('Open plant in Pyracast')}:",
            plant_url(region),
            "",
            "--",
            reminder_footer(),
            reminders_url(region),
            "",
            mail.recipient_notice,
            f"{_('Privacy notice')}: {mail.privacy_url}",
            f"{_('Stop these emails')}: {mail.stop_url}",
        )
    )
    return no_forecast_subject(identity, tomorrow), body
