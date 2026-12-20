from datetime import timedelta
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _

from pyracast.notifications.event_messages import plant_name
from pyracast.notifications.formats import utc_offset
from pyracast.notifications.links import outages_url, plant_url
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.reminder_slot import edition
from pyracast.notifications.rendering import (
    ForecastMail,
    no_forecast_sentence,
    no_forecast_subject,
    workspace_line,
)
from pyracast.notifications.report_data import needs_plant_id
from pyracast.notifications.send_window import is_late
from pyracast.plants.report_identity import MailIdentity


def reminder_headers(language: str) -> dict[str, str]:
    return {
        "Auto-Submitted": "auto-generated",
        "X-Auto-Response-Suppress": "OOF, AutoReply",
        "Content-Language": language,
    }


def reminder_footer_for(workspace_name: str, plant_name: str) -> str:
    return _(
        "Forecast email of %(plant)s in %(workspace)s. The workspace's administrators manage "
        "who receives it."
    ) % {"workspace": workspace_name, "plant": plant_name}


def reminder_footer(delivery: NotificationDelivery, plant: str) -> str:
    return reminder_footer_for(delivery.schedule.region.tenant.name, plant)


def due_line(delivery: NotificationDelivery) -> str:
    if not is_late(delivery):
        return ""
    local = delivery.scheduled_for.astimezone(ZoneInfo(delivery.schedule.region.timezone))
    return _("This email was due at %(time)s (%(offset)s).") % {
        "time": local.strftime("%H:%M"),
        "offset": utc_offset(local),
    }


def forecast_mail(
    delivery: NotificationDelivery, *, workspace_name: str, plant_name: str
) -> ForecastMail:
    return ForecastMail(
        footer=reminder_footer_for(workspace_name, plant_name),
        plant_url=plant_url(delivery.schedule.region),
        outages_url=outages_url(delivery.schedule.region),
        edition=edition(delivery),
        due_line=due_line(delivery),
    )


def unavailable_text(delivery: NotificationDelivery) -> tuple[str, str]:
    """Subject and body of the notice sent when preparation failed, composed without templates
    so that a broken template cannot suppress it; the caller holds the delivery's language."""
    region = delivery.schedule.region
    tomorrow = delivery.scheduled_for.astimezone(ZoneInfo(region.timezone)).date() + timedelta(
        days=1
    )
    name = plant_name(region)
    identity = MailIdentity(
        region.tenant_id,
        region.tenant.name,
        region.pk,
        name,
        show_plant_id=needs_plant_id(delivery, name),
    )
    late = due_line(delivery)
    body = "\n".join(
        (
            identity.mail_plant(),
            workspace_line(identity),
            "",
            no_forecast_sentence(tomorrow),
            *((late,) if late else ()),
            "",
            f"{_('Open plant in Pyracast')}:",
            plant_url(region),
            "",
            "--",
            reminder_footer(delivery, name),
        )
    )
    return no_forecast_subject(identity, tomorrow, edition(delivery)), body
