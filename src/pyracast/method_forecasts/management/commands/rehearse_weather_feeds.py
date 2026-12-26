from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db.models import Sum
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on
from pyracast.hosted_weather.capacity import capacity
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    ChargeBucket,
    WeatherFeed,
    WeatherHistorySettings,
    WeatherIncident,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.hosted_weather.plan import DAY, HistoryItem, candidate_days
from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.hosted_weather.roads import primary_road
from pyracast.local_time import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.operator_commands import operator
from pyracast.plants.capacity import current_capacity, history_start
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import Plant

from ...assemble import canonical_json
from ...inputs import latest_site_facts
from ...models import RetrospectiveUnit
from ...retrospective_reconcile import WAITING
from ...weather_extension_estimate import estimate_point_weather
from ...weather_feed_planning import feed_plan
from ...weather_feeds import active_feeds, point_fields
from ...weather_history_progress import history_budget
from ...weather_history_spending import month_start


def _possible_days(plant: Plant, gap: set[date], now: datetime) -> list[date]:
    region = plant.region
    facts = latest_site_facts(plant.pk, region)
    configuration = plant.current_configuration
    if not facts or not configuration or not gap:
        return []
    first = history_start(facts.history_from, current_capacity(plant.pk))
    zone = region.timezone
    today = now.astimezone(ZoneInfo(zone)).date()
    candidates = sorted(day for day in gap if first <= day < today)
    if not candidates:
        return []
    start = local_day_bounds(candidates[0], zone)[0]
    end = local_day_bounds(candidates[-1], zone)[1]
    rows, _ = select_plant_meter(
        plant, start, end, now, measurement_basis=configuration.measurement_basis
    )
    hours = {row.starts_at for row in rows}
    site = Site(facts.latitude, facts.longitude, facts.altitude_m)
    return [
        day for day in candidates if hours.intersection(daylight_starts(site, hours_on(day, zone)))
    ]


def _reach(feed: WeatherFeed, items: list[HistoryItem], now: datetime) -> list[dict[str, object]]:
    plants = (
        Plant.objects.alias(
            lat=coordinate_decimal_sql("region__latitude"),
            lon=coordinate_decimal_sql("region__longitude"),
        )
        .filter(lat=feed.latitude, lon=feed.longitude)
        .select_related("region", "current_configuration")
    )
    gap = {day for item in items for day in candidate_days(item, ZoneInfo(feed.timezone))}
    result: list[dict[str, object]] = []
    for plant in plants.order_by("pk"):
        days = _possible_days(plant, gap, now)
        units = RetrospectiveUnit.objects.filter(
            request__plant=plant, target_date__in=gap, status__in=WAITING
        )
        result.append(
            {
                "plant_id": plant.pk,
                "potential_training_days": len(days),
                "first_possible_target": max(
                    now.astimezone(ZoneInfo(plant.region.timezone)).date(), days[0] + 2 * DAY
                )
                if days
                else None,
                "pending_past_units": list(units.order_by("pk").values("id", "target_date")),
                "future_outputs": "forecast issues and their emails and attachments"
                if days
                else "none from these training days",
            }
        )
    return result


def rehearsal(now: datetime) -> dict[str, object]:
    budget = history_budget(now)
    points = []
    stops = []
    total = 0
    for feed in active_feeds().order_by("pk"):
        plan = feed_plan(feed, now)
        entry = [work.item for work in plan.outstanding if work.bucket == ChargeBucket.ENTRY]
        repairs = sum(
            1
            for work in plan.outstanding
            if work.bucket == ChargeBucket.REPAIR and work.due and work.due <= now
        )
        point = point_fields(feed)
        spent = WeatherPointSpend.objects.get(**point).entry_calls
        repaired = (
            WeatherPointRepairAllowance.objects.filter(**point, month=month_start(now))
            .values_list("calls", flat=True)
            .first()
            or 0
        )
        repair_room = max(0, budget.calls_per_point_repair_month - repaired)
        total += len(entry) + repairs
        if (
            spent >= budget.calls_per_point_entry
            or spent + len(entry) > budget.calls_per_point_entry
        ):
            stops.append(f"entry limit at feed {feed.pk}")
        if repairs > repair_room:
            stops.append(f"monthly repair limit at feed {feed.pk}")
        extension = estimate_point_weather(point, now)
        points.append(
            {
                "feed_id": feed.pk,
                "extension_summary": {
                    "marginal_calls": extension.marginal_calls,
                    "admissible_calls": extension.admissible_calls,
                    "deferred_calls": extension.deferred_calls,
                    "days_unverified_floor": extension.days_unverified_floor,
                    "eta_status": extension.eta_status,
                },
                "latitude": str(feed.latitude),
                "longitude": str(feed.longitude),
                "mode": feed.mode,
                "timezone": feed.timezone,
                "entry_first_day": feed.entry_first_day,
                "entry_until_day": feed.entry_until_day,
                "monthly_repair_room": repair_room,
                "entry_calls": spent,
                "entry_limit": budget.calls_per_point_entry,
                "marginal_entry_items": len(entry),
                "first_utc": min((item.window.start for item in entry), default=None),
                "until_utc": max((item.window.end for item in entry), default=None),
                "monthly_room": budget.remaining,
                "due_repairs": repairs,
                "monthly_repair_limit": budget.calls_per_point_repair_month,
                "reach": _reach(feed, entry, now),
            }
        )
    if total > budget.remaining:
        stops.append("monthly allowance")
    service = WeatherService.objects.select_related("active_terms").get(
        mode=primary_road(Mode.PAID)
    )
    terms = service.active_terms
    incidents = list(
        WeatherIncident.objects.filter(status="open", service__in_use=True)
        .order_by("pk")
        .values("id", "service__mode", "kind", "scope", "scope_key", "generation", "opened_at")
    )
    if incidents:
        stops.append("open weather incidents")
    if not terms or (terms.monthly_allowance is None and terms.free_per_day is None):
        stops.append("missing monthly allowance")
    room = capacity(service, terms, now) if terms else None
    if room and terms and terms.monthly_allowance is not None and room.operations <= 0:
        stops.append("no operational capacity")
    ambiguous = WeatherUsage.objects.filter(
        service=service, utc_date__range=(now.date() - timedelta(days=31), now.date())
    ).aggregate(total=Sum("ambiguous_weight", default=0))["total"]
    return {
        "points": points,
        "stops": stops,
        "combined_calls": total,
        "terms_verified": bool(terms and terms.verified),
        "monthly_allowance": str(terms.monthly_allowance)
        if terms and terms.monthly_allowance is not None
        else None,
        "reset_kind": terms.reset_kind if terms else None,
        "unverified_opening_weight": str(service.unverified_opening_weight)
        if service.unverified_opening_weight is not None
        else None,
        "rolling_ops": str(room.known_ops) if room else None,
        "rolling_non_ops": str(room.known_other) if room else None,
        "rolling_ambiguous": str(ambiguous),
        "operational_room": str(room.operations) if room else None,
        "non_operational_room": str(room.other) if room else None,
        "history": WeatherHistorySettings.objects.values(
            "calls_per_month",
            "monthly_guard_review",
            "calls_per_point_entry",
            "calls_per_point_repair_month",
        ).first(),
        "active_receipts": WeatherReceipt.objects.filter(status__in=ACTIVE_CLAIMS).count(),
        "incidents": incidents,
    }


class Command(BaseCommand):
    help = "Check spending and training exposure on a migrated copy before enabling workers."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        with read_snapshot():
            operator(options["username"])
            report = rehearsal(timezone.now())
        self.stdout.write(canonical_json(report))
        if report["stops"]:
            raise CommandError("Weather purchases need a release decision.", returncode=2)
