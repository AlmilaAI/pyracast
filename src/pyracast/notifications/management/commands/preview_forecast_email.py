from datetime import datetime
from email.utils import parseaddr
from typing import Any, cast

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.accounts.addresses import is_plain
from pyracast.accounts.authorization import is_platform_admin
from pyracast.accounts.models import Language
from pyracast.mail.errors import SendCancelledError
from pyracast.mail.send import send
from pyracast.notifications.eligibility import revision_can_notify
from pyracast.notifications.forecast_updates import safe_forecast_update_waiting
from pyracast.notifications.mail import render_message
from pyracast.notifications.models import (
    NotificationDelivery,
    PreparedMessageKind,
    ReminderSchedule,
)
from pyracast.notifications.preparation import compose
from pyracast.notifications.recipients import recipient_key
from pyracast.notifications.reminder_slot import method_waiting, published_days
from pyracast.notifications.report_data import ReportDay
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.plants.models import Plant


def _authorize(username: str, address: str) -> int:
    actor = User.objects.filter(username=username).first()
    if actor is None or not is_platform_admin(actor):
        raise CommandError("A platform administrator is required.", returncode=2)
    primary = (
        EmailAddress.objects.filter(user=actor, primary=True, verified=True)
        .values_list("email", flat=True)
        .first()
    )
    if primary is None or recipient_key(primary) != recipient_key(address) or not is_plain(address):
        raise CommandError("Use the administrator's verified primary address.", returncode=2)
    return actor.pk


def _send_slot(at: str | None, now: datetime) -> datetime:
    if at is None:
        return now
    try:
        slot = datetime.fromisoformat(at)
    except ValueError as error:
        raise CommandError("Use an ISO timestamp with an offset.", returncode=2) from error
    if slot.utcoffset() is None or slot > now:
        raise CommandError("Use an ISO timestamp with an offset, at or before now.", returncode=2)
    return slot


class Command(BaseCommand):
    help = "Send a forecast email preview to a platform administrator's verified primary address."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", type=int, required=True)
        parser.add_argument("--to", required=True)
        parser.add_argument("--at")
        parser.add_argument("--language", choices=Language.values)

    def handle(self, *args: Any, **options: Any) -> None:
        address = cast(str, options["to"])
        actor_id = _authorize(options["username"], address)
        now = timezone.now()
        slot = _send_slot(options["at"], now)
        plant = (
            Plant.objects.active()
            .select_related("region__tenant", "current_configuration")
            .filter(pk=options["plant_id"])
            .first()
        )
        if plant is None:
            raise CommandError("Plant not found.")
        schedule = (
            ReminderSchedule.objects.select_related("region")
            .filter(region_id=plant.region_id)
            .first()
        )
        if schedule is None:
            raise CommandError("The plant has no forecast email schedule.")
        revision = schedule.region.approved_revision
        if revision is None or not revision_can_notify(schedule.region_id, revision):
            raise CommandError("The plant is not approved.")
        delivery = NotificationDelivery(
            schedule=schedule,
            region_revision=revision,
            language=options["language"] or schedule.language,
            scheduled_for=slot,
            available_at=slot,
            preparation_deadline=slot + PREPARATION_GRACE,
        )
        days = published_days(delivery, plant.pk, now)
        if method_waiting(delivery, plant.pk, now) or safe_forecast_update_waiting(
            delivery, plant, days, now
        ):
            self.stdout.write("The scheduled forecast update is still pending.")
        prepared_at = min(now, delivery.preparation_deadline)
        forecast = compose(delivery, prepared_at, plant=plant)
        message = render_message(
            delivery,
            forecast.context,
            prepared_at=prepared_at,
            stale=forecast.kind == PreparedMessageKind.SAVED_COMPLETE,
        )
        message.to = [address]
        domain = parseaddr(message.from_email)[1].rpartition("@")[2]
        message.extra_headers["Message-ID"] = f"<preview.{delivery.message_token}@{domain}>"

        def before_send() -> bool:
            try:
                return _authorize(options["username"], address) == actor_id
            except CommandError:
                return False

        try:
            send(message, before_send=before_send)
        except SendCancelledError:
            raise CommandError(
                "The platform administrator or verified primary address changed.", returncode=2
            ) from None
        self.stdout.write(f"Forecast kind {forecast.kind}")
        for day in cast(list[ReportDay], forecast.context["days"]):
            self.stdout.write(f"{day['date']} issue {day['issue_id']}")
        self.stdout.write(str(message.subject))
