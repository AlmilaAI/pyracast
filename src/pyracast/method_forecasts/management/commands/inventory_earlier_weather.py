import json
from copy import copy
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.hosted_weather.models import WeatherFeed, WeatherHistorySettings, WeatherPointSpend
from pyracast.hosted_weather.plan import DAY
from pyracast.hosted_weather.points import coordinate_decimal, coordinate_decimal_sql
from pyracast.local_time import local_day_bounds
from pyracast.operator_commands import operator
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.parameters import declaration
from pyracast.regions.models import (
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
)

from ...assemble import canonical_json
from ...inputs import latest_site_facts
from ...weather_extension_budget import ordinary_commitments
from ...weather_extension_discovery import Span, site_intervals
from ...weather_extension_estimate import estimate_point_weather
from ...weather_extension_planning import archive_floors, extension_plan
from ...weather_feeds import PointFields, active_feeds, point_fields
from ...weather_history_eligibility import HistorySite, history_capacity, history_site
from ...weather_history_progress import _point, history_budget


def digest(value: object) -> str:
    return sha256(canonical_json(value).encode()).hexdigest()


def _point_digest(point: PointFields) -> str:
    return digest([str(point["latitude"]), str(point["longitude"]), point["mode"]])


def _hours(plant: Plant, spans: tuple[Span, ...], now: datetime) -> tuple[int, int]:
    region = plant.region
    facts = latest_site_facts(plant.pk, region)
    record = declaration(plant)
    if not facts or not record:
        return 0, 0
    site = Site(region.latitude, region.longitude, facts.altitude_m)
    count = paired = 0
    for a, b in spans:
        start = local_day_bounds(a, region.timezone)[0]
        end = local_day_bounds(b, region.timezone)[0]
        rows, _ = select_plant_meter(
            plant, start, end, now, measurement_basis=record.measurement_basis
        )
        if not rows:
            continue
        hours = daylight_starts(site, tuple(row.starts_at for row in rows))
        count += len(hours)

        feed = active_feeds().filter(**_point(plant)).first()
        if feed and hours:
            plan = extension_plan(feed, ((a, b),), now, archive_floors(feed.mode))
            paired += sum(
                any(
                    row.usable(hour)
                    for status in plan.held.values()
                    for row in status.versions
                    if row.kind == "fixed_24h"
                    and row.first_hour <= hour < row.first_hour + row.hour_count * DAY / 24
                )
                for hour in hours
            )
    return count, paired


def _former_sites(plant: Plant, site: HistorySite) -> list[dict[str, Any]]:
    region = plant.region
    rows = (
        PlantMethodFacts.objects.filter(plant=plant)
        .alias(
            cell_lat=coordinate_decimal_sql("latitude"),
            cell_lon=coordinate_decimal_sql("longitude"),
        )
        .exclude(
            cell_lat=coordinate_decimal(region.latitude),
            cell_lon=coordinate_decimal(region.longitude),
        )
        .order_by("-revision")
    )
    result = []
    seen = set()
    for facts in rows:
        point = PointFields(
            latitude=coordinate_decimal(facts.latitude),
            longitude=coordinate_decimal(facts.longitude),
            mode="paid",
        )
        key = _point_digest(point)
        if key in seen:
            continue
        seen.add(key)
        move = (
            RegionLocationChangeRequest.objects.filter(
                region=region,
                status=LocationChangeStatus.APPROVED,
                reviewed_at__gte=facts.recorded_at,
            )
            .order_by("reviewed_at")
            .first()
        )
        end = (
            move.reviewed_at.astimezone(site.zone).date()
            if move and move.reviewed_at
            else site.today
        )
        record = declaration(plant)
        capacity = history_capacity(plant, site.today, record) if record else None
        if not record or not capacity:
            continue
        first = max(facts.history_from, record.production_start, capacity[1][0].first_day)
        held = max(0, (end - first).days)
        missing = not active_feeds().filter(**point).exists()
        result.append(
            {
                "point_digest": key,
                "held_reason": "no_feed" if missing else "ambiguous",
                "held_no_feed_days": held if missing else 0,
                "held_ambiguous_days": 0 if missing else held,
                "admissible_calls": 0,
            }
        )
    return result


def _buyable_days(feed: WeatherFeed, spans: tuple[Span, ...], now: datetime) -> int:
    plan = extension_plan(feed, spans, now, archive_floors(feed.mode))
    return len(
        {
            day
            for work in plan.work
            for day, choice in plan.held[work.item].days.items()
            if not choice.selected
        }
    )


def _inactive_reason(region: Region, site: HistorySite | None) -> str | None:
    if region.tenant.is_internal:
        return "internal"
    if site is not None:
        return None
    if region.deleted_at:
        return "trashed"
    return region.status if region.status != RegionStatus.APPROVED else "uncomputable"


def inventory(now: datetime) -> dict[str, Any]:
    budget = history_budget(now)
    ordinary = ordinary_commitments(None, now, WeatherHistorySettings.objects.get(pk=1))
    records = []
    inactive = []
    grouped: dict[str, tuple[PointFields, list[Span]]] = {}
    for ordinal, plant in enumerate(
        Plant.objects.select_related("region__tenant", "current_configuration").order_by("pk"), 1
    ):
        region = plant.region
        site = history_site(plant, now)
        reason = _inactive_reason(region, site)
        record: dict[str, Any] = {"ordinal": ordinal, "sites": []}
        if reason is None:
            records.append(record)
        else:
            record["inactive_reason"] = reason
            inactive.append(record)
        if site is None:
            plant.region = copy(region)
            plant.region.deleted_at = None
            site = history_site(plant, now, approval=declaration(plant))
        if not site:
            continue
        record["former_sites"] = _former_sites(plant, site)
        result = site_intervals(plant, site)
        point = result.point
        key = _point_digest(point)
        feed = active_feeds().filter(**point).first()
        spans = (
            tuple(
                (a, min(b, feed.entry_first_day))
                for a, b in result.spans
                if a < feed.entry_first_day
            )
            if feed
            else result.spans
        )
        if reason is None:
            grouped.setdefault(key, (point, []))[1].extend(spans)
        estimate = estimate_point_weather(
            point,
            now,
            proposed_spans=spans,
            private=True,
            held_ambiguous_days=result.held_ambiguous,
        )
        potential, paired = _hours(plant, spans, now)
        record["sites"].append(
            {
                "point_digest": key,
                "distinct_eligible_local_days": sum((b - a).days for a, b in spans),
                "already_usable_days": estimate.days_usable,
                "missing_buyable_days": _buyable_days(feed, spans, now) if feed else 0,
                "unverified_floor_days": estimate.days_unverified_floor,
                "below_floor_days": estimate.days_below_floor,
                "held_ambiguous_days": result.held_ambiguous,
                "held_no_feed_days": estimate.days_held_no_feed,
                "potential_paired_daylight_hours": potential,
                "paired_daylight_hours": paired,
            }
        )
    for spend in WeatherPointSpend.objects.filter(extension_revision__gt=0):
        point = point_fields(spend)
        grouped.setdefault(_point_digest(point), (point, []))
    points = [
        {
            "point_digest": key,
            **asdict(estimate_point_weather(pt, now, proposed_spans=tuple(extra))),
        }
        for key, (pt, extra) in sorted(grouped.items())
    ]
    report = {
        "cutoff": now,
        "archive_floors": [
            {
                "model": r.model,
                "mode": r.mode,
                "kind": r.kind,
                "status": r.status,
                "revision": r.revision,
                "floor_utc": r.floor_utc,
                "evidence_kind": r.evidence_kind,
                "evidence_digest": digest(r.evidence_reference),
            }
            for r in archive_floors("paid").values()
        ],
        "records": records,
        "inactive_demand": inactive,
        "points": points,
        "guard_room": {
            "used": budget.calls_used,
            "limit": budget.calls_per_month,
            "remaining": budget.remaining,
            "entry": ordinary.entry,
            "forward": ordinary.forward,
            "repairs": ordinary.repairs,
            "net": max(0, budget.remaining - ordinary.total),
        },
    }
    return {**report, "inventory_digest": digest(report)}


def _totals(report: dict[str, Any]) -> dict[str, int]:
    return {
        key: sum(site[key] for record in report["records"] for site in record["sites"])
        for key in ("already_usable_days", "paired_daylight_hours")
    }


class Command(BaseCommand):
    help = "Count earlier coverage and spending room without contacting a provider."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--compare-before", type=Path)

    def handle(self, *args: Any, **options: Any) -> None:
        with read_snapshot():
            operator(options["username"])
            report = inventory(timezone.now())
        if path := options.get("compare_before"):
            before = json.loads(Path(path).read_text(encoding="utf-8"))
            if before.pop("inventory_digest", None) != digest(before):
                raise CommandError("Invalid inventory digest.", returncode=2)
            previous = _totals(before)
            report["delta"] = {key: value - previous[key] for key, value in _totals(report).items()}
        self.stdout.write(canonical_json(report))
