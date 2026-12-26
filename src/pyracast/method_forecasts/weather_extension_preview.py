from copy import copy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.core.signing import BadSignature, Signer
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.errors import ConflictError, ErrorCode
from pyracast.hosted_weather.capacity import capacity, estimated_weight, item_spec
from pyracast.hosted_weather.models import (
    ChargeBucket,
    WeatherFeed,
    WeatherHistorySettings,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.roads import primary_road, weather_refusal
from pyracast.openmeteo.access import Mode
from pyracast.plants.approval import Declarations, declarations
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.regions.models import RegionLocationChangeRequest
from pyracast.update_clock import qualified_zone

from .weather_extension_discovery import Span, site_intervals, union_spans
from .weather_extension_estimate import estimate_point_weather
from .weather_extension_planning import archive_floors
from .weather_feed_planning import feed_plan
from .weather_feeds import PointFields, active_feeds, new_feed
from .weather_history_eligibility import history_capacity, history_site


@dataclass(frozen=True)
class WeatherEstimate:
    active: bool
    calls: int
    spent: int
    additional: int
    admissible: int
    unverified: int
    held: int
    preview: dict[str, Any]
    weight: Decimal = Decimal(0)
    notice: str = ""
    rolling: bool = False
    protected: bool = False
    available: bool = True


def initial_requests(
    shown: Declarations,
    now: datetime,
    *,
    move: RegionLocationChangeRequest | None = None,
    lock: bool = False,
) -> WeatherEstimate | None:
    if not shown:
        return None
    region = shown[0][0].region
    target = move or region
    zone = target.timezone
    if not qualified_zone(zone):
        return None
    point = PointFields(
        latitude=coordinate_decimal(target.latitude),
        longitude=coordinate_decimal(target.longitude),
        mode=Mode.PAID,
    )
    spend_rows = WeatherPointSpend.objects.filter(**point)
    if lock:
        # A successor inherits its predecessor's state. Match the opening path's lock order.
        list(
            WeatherFeed.objects.select_for_update()
            .filter(**point)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        spend_rows = spend_rows.select_for_update()
    current = active_feeds().filter(**point).first()
    feed = current or new_feed(point, zone, now)
    proposed: list[Span] = []
    served = False
    held = 0
    for plant, record in shown:
        if not record or not history_capacity(plant, now.astimezone(ZoneInfo(zone)).date(), record):
            continue
        if isinstance(record, PlantConfiguration) and record.timezone != zone:
            if not move and record.region_revision == region.revision:
                continue
            record = copy(record)
            record.timezone = zone
        served = True
        if move:
            plant = copy(plant)
            plant.region = copy(region)
            plant.region.latitude = move.latitude
            plant.region.longitude = move.longitude
            plant.region.timezone = zone
        if site := history_site(plant, now, approval=record):
            result = site_intervals(plant, site)
            proposed.extend((a, min(b, feed.entry_first_day)) for a, b in result.spans)
            held += result.held_ambiguous
    if not served:
        return None
    service = WeatherService.objects.select_related("active_terms").get(
        mode=primary_road(Mode.PAID)
    )
    terms = service.active_terms
    if not terms:
        return WeatherEstimate(current is not None, 0, 0, 0, 0, 0, 0, {}, available=False)
    spend = spend_rows.first() or WeatherPointSpend(**point)
    # Approval still needs to lock the point's spans. Shared policy locks come later, at purchase.
    settings = WeatherHistorySettings.objects.filter(pk=1).first() or WeatherHistorySettings()
    floors = archive_floors(feed.mode)
    calls = 0
    weight = Decimal(0)
    notice = ""
    rolling = False
    protected = False
    if not current:
        plan = feed_plan(feed, now)
        costs = [
            estimated_weight(terms, item_spec(work.item.kind))
            for work in plan.outstanding
            if work.priority in {1, 2} and work.available_at and work.available_at <= now
        ]
        calls = len(costs)
        weight = sum(costs, Decimal(0))
        room = capacity(service, terms, now)
        notice = weather_refusal(Mode.PAID)
        rolling = room.rolling and terms.monthly_allowance is not None
        protected = (
            terms.monthly_allowance is not None and weight > room.other
        ) or weight + room.history_weight > room.guard
        feed.entry_remaining_items = sum(
            work.bucket == ChargeBucket.ENTRY for work in plan.outstanding
        )
    spans = union_spans(proposed)
    additional = admissible = unknown = 0
    if spans:
        before = estimate_point_weather(point, now, opening=feed)
        after = estimate_point_weather(point, now, opening=feed, proposed_spans=spans)
        additional = max(0, after.marginal_calls - before.marginal_calls)
        admissible = max(0, after.admissible_calls - before.admissible_calls)
        unknown = max(0, after.days_unverified_floor - before.days_unverified_floor)
        held += max(0, after.days_below_floor - before.days_below_floor)
    preview = {
        "action": "move" if move else "approve",
        "target": move.pk if move else region.pk,
        "point": [str(point["latitude"]), str(point["longitude"]), point["mode"]],
        "feed": feed.pk if spans else None,
        "contract": feed.contract_sha256,
        "revision": spend.extension_revision,
        "floors": {
            f"{r.model}/{r.kind}": [r.revision, r.floor_utc.isoformat() if r.floor_utc else ""]
            for r in floors.values()
        },
        "spans": [[a.isoformat(), b.isoformat()] for a, b in spans],
        "entry": calls,
        "extra": additional,
        "admissible": admissible,
        "spent": spend.entry_calls,
        "limit": settings.calls_per_point_entry,
    }
    return WeatherEstimate(
        current is not None,
        calls,
        spend.entry_calls,
        additional,
        admissible,
        unknown,
        held,
        preview,
        weight,
        notice,
        rolling,
        protected,
    )


def sign_extension_preview(quote: WeatherEstimate | None) -> str:
    return (
        Signer(salt="weather-extension-preview").sign_object(quote.preview, compress=True)
        if quote and quote.available
        else ""
    )


def verify_extension_preview(token: str, live: WeatherEstimate | None) -> None:
    if not live:
        return
    message = _(
        "Weather history requirements changed after this page opened. Reload this "
        "page to review the updated estimate before confirming."
    )
    if not live.available:
        raise ConflictError(ErrorCode.CONFLICT, message)
    try:
        old = Signer(salt="weather-extension-preview").unsign_object(token)
    except BadSignature as exc:
        raise ConflictError(ErrorCode.CONFLICT, message) from exc
    new = live.preview
    growth = any(new[k] != old[k] for k in ("action", "target", "point", "contract", "revision"))
    growth |= new["feed"] is not None and old["feed"] not in (None, new["feed"])
    growth |= any(
        not any(a <= first and end <= b for a, b in old["spans"]) for first, end in new["spans"]
    )
    growth |= any(
        floor and (not (previous := old["floors"].get(key, [0, ""])[1]) or floor < previous)
        for key, (_, floor) in new["floors"].items()
    )
    growth |= any(new[k] > old[k] for k in ("entry", "extra", "admissible"))
    growth |= new["spent"] + new["extra"] > old["spent"] + old["extra"] + old["entry"]
    growth |= new["limit"] < min(old["limit"], old["spent"] + old["admissible"])
    if growth:
        raise ConflictError(ErrorCode.CONFLICT, message)


def confirm_move(token: str, change: RegionLocationChangeRequest) -> None:
    list(Plant.objects.select_for_update().filter(region_id=change.region_id).order_by("pk"))
    verify_extension_preview(
        token,
        initial_requests(declarations(change.region_id), timezone.now(), move=change, lock=True),
    )
