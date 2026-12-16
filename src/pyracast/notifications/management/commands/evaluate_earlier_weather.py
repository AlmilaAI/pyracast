import re
from base64 import b64decode, b64encode
from datetime import UTC, date, datetime
from io import BytesIO
from typing import Any
from zipfile import ZipFile

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone, translation

from pyracast.db import read_snapshot
from pyracast.forecast_method.method import choose_version
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.inputs import WeatherSite
from pyracast.method_forecasts.payloads import figures
from pyracast.method_forecasts.weather_extension_evaluation import Arm, historical, prospective
from pyracast.method_forecasts.weather_feeds import active_feeds
from pyracast.method_forecasts.weather_history_progress import _point
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.rendering import ForecastMail, render_forecast
from pyracast.notifications.report_data import report_context
from pyracast.operator_commands import active_plant, operator
from pyracast.plants.capacity import capacity_rows, covering
from pyracast.plants.issued_forecasts import Issued
from pyracast.plants.models import MethodIssue, Plant


def _mail(plant: Plant, site: WeatherSite, arm: Arm) -> list[dict[str, str]]:
    slot = site.slot
    days = {}
    configuration = plant.current_configuration
    for day in arm.days:
        if day.status != "issued" or not configuration:
            continue
        facts = arm.prepared.inputs.plant
        version = choose_version(facts.layouts_by_date)
        values = figures(
            day,
            facts,
            covering(capacity_rows(site.capacity), day.day),
            configuration,
            version,
            slot,
            slot,
            label=slot,
        )
        issue = MethodIssue(
            plant=plant,
            configuration=configuration,
            capacity=site.capacity,
            facts=site.facts,
            slot_at=slot,
            status=day.status,
            version=version,
            target_date=day.day,
            inputs=arm.prepared.manifest,
            **values,
        )
        days[day.day] = Issued(issue)
    delivery = NotificationDelivery(
        schedule=ReminderSchedule(region=plant.region), scheduled_for=slot
    )
    context = report_context(delivery, days, plant=plant, known_at=slot)
    messages = []
    for language in ("en", "tr"):
        with translation.override(language):
            messages.append(
                render_forecast(
                    prepared_at=slot,
                    report_context=context,
                    stale=False,
                    mail=ForecastMail("", "https://example.org/plant/"),
                )
            )
    return messages


def _at_slot(message: dict[str, str], slot: datetime) -> dict[str, str]:
    # The workbook writer samples wall time for the ZIP entries and both core timestamps.
    if not (payload := message.get("attachment_base64")):
        return message
    clock = slot.astimezone(UTC)
    fixed = BytesIO()
    with ZipFile(BytesIO(b64decode(payload))) as original, ZipFile(fixed, "w") as archive:
        for entry in original.infolist():
            data = original.read(entry)
            if entry.filename == "docProps/core.xml":
                data = re.sub(
                    rb"(<dcterms:(?:created|modified)\b[^>]*>)[^<]+",
                    lambda match: match[1] + clock.strftime("%Y-%m-%dT%H:%M:%SZ").encode(),
                    data,
                )
            entry.date_time = (
                clock.year,
                clock.month,
                clock.day,
                clock.hour,
                clock.minute,
                clock.second,
            )
            archive.writestr(entry, data)
    return {**message, "attachment_base64": b64encode(fixed.getvalue()).decode("ascii")}


class Command(BaseCommand):
    help = "Compare archived earlier history at fixed cutoffs without issuing or sending anything."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--prospective-slot")
        parser.add_argument("--candidate-floor")

    def handle(self, *args: Any, **options: Any) -> None:
        with read_snapshot():
            operator(options["username"])
            plant = active_plant(options["plant_id"])
            feed = active_feeds().filter(**_point(plant)).first()
            if not feed:
                raise CommandError("No active weather collection.", returncode=2)
            now = timezone.now()
            if stamp := options.get("prospective_slot"):
                slot = datetime.fromisoformat(stamp)
                if slot.utcoffset() is None:
                    raise CommandError("An aware slot is required.", returncode=2)
                site, a, b, report = prospective(plant, feed, slot, now)
                left, right = _mail(plant, site, a), _mail(plant, site, b)
                report["raw_mail_equal"] = left == right
                report["mail_equal"] = all(
                    _at_slot(x, slot) == _at_slot(y, slot) for x, y in zip(left, right, strict=True)
                )
                unexplained = not report["added_weather"] and not report["inputs_equal"]
                if not report["added_paired_hours"]:
                    unexplained |= not all(
                        report[k] for k in ("mail_equal", "figures_equal", "refusals_equal")
                    )
                report["result"] = "HOLD" if unexplained else "PASS"
                if unexplained:
                    report["reason"] = "unexplained_delta"
            else:
                floor = options.get("candidate_floor")
                report = historical(plant, feed, now, date.fromisoformat(floor) if floor else None)
        self.stdout.write(canonical_json(report))
        if report.get("result") == "HOLD":
            raise CommandError("Earlier history requires a release decision.", returncode=2)
