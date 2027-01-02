from datetime import datetime

from django.utils.translation import gettext as _

from pyracast.accounts.terms import legal_url
from pyracast.notifications.event_messages import plant_name
from pyracast.notifications.formats import update_moment_text
from pyracast.notifications.links import (
    outages_url,
    plant_url,
    production_upload_url,
    reminders_url,
)
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.reminder_slot import edition, slot_days
from pyracast.notifications.rendering import (
    ForecastMail,
    no_forecast_subject,
    not_in_email_text,
    recipient_notice,
    workspace_line,
)
from pyracast.notifications.report_data import needs_plant_id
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


def due_line(delivery: NotificationDelivery, forecast_at: datetime) -> str:
    return _("This email carries the %(time)s forecast; the latest is in Pyracast.") % {
        "time": update_moment_text(
            forecast_at,
            timezone=delivery.schedule.region.timezone,
            today=slot_days(delivery)[0],
        )
    }


def forecast_mail(
    delivery: NotificationDelivery, *, with_stop: bool = True, due_line: str = ""
) -> ForecastMail:
    region = delivery.schedule.region
    return ForecastMail(
        footer=reminder_footer(),
        plant_url=plant_url(delivery.schedule.region),
        outages_url=outages_url(delivery.schedule.region),
        production_upload_url=production_upload_url(delivery.schedule.region),
        edition=edition(delivery),
        due_line=due_line,
        settings_url=reminders_url(region),
        privacy_url=legal_url("privacy", delivery.language) if with_stop else "",
        stop_url=forecast_stop_url(delivery) if with_stop else "",
    )


def unavailable_text(delivery: NotificationDelivery) -> tuple[str, str]:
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
    mail = forecast_mail(delivery)
    body = "\n".join(
        (
            identity.mail_plant(),
            workspace_line(identity),
            "",
            not_in_email_text(),
            "",
            f"{_('Open plant in Pyracast')}:",
            plant_url(region),
            "",
            "--",
            reminder_footer(),
            reminders_url(region),
            "",
            recipient_notice(identity),
            f"{_('Privacy notice')}: {mail.privacy_url}",
            f"{_('Stop these emails')}: {mail.stop_url}",
        )
    )
    return no_forecast_subject(identity, tomorrow), body
