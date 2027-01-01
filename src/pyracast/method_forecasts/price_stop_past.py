import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.epias import TIMEZONE
from pyracast.incidents.models import PlantIncident, PriceStopSetting
from pyracast.incidents.operations import PastPriceStops, settle_past_price_calls
from pyracast.incidents.price_calls import PriceCall
from pyracast.plants.issued_forecasts import days_with_live_rounds
from pyracast.plants.models import (
    MethodIssue,
    Plant,
    PlantCapacity,
    ProductionImport,
    eligible_update_plant,
)
from pyracast.plants.plan_source import plan_submission_deadline
from pyracast.plants.regime import (
    RegimeRow,
    paid_market_price,
    plant_regime,
    with_latest_regime,
)
from pyracast.regions.customer_order import customer_regions

from .price_stop_inputs import DAY, Inputs, StaleSiteError, midnight
from .price_stop_runtime import LOOK_AGAIN, price_call
from .price_stops import Call, PastStops, past_price_stops, stops_until
from .runtime import lock_plant_for_forecast

# Yesterday's readings are in and the first forecasts of the morning are not yet made.
NIGHT = time(3)
# When final prices ordinarily come out, for days whose hour of publication is not on record.
PRICES_OUT = time(14)
PLANTS_PER_CYCLE = 3
logger = logging.getLogger(__name__)


class Scope(StrEnum):
    """For which plants the system enters the stops of past days."""

    NONE = ""
    MEASURED = "measured"
    ALL = "all"


@dataclass(frozen=True, slots=True)
class _Facts:
    through: date
    region_revision: int
    configuration: int | None
    capacity: int | None
    regime: int | None
    imported: int | None
    setting: int | None


@dataclass(frozen=True, slots=True)
class _Due:
    facts: _Facts
    awaits_first_forecast: bool


# Lost with the process: after a restart every plant is looked at again and nothing is written
# twice.
_settled: dict[int, tuple[_Facts, datetime]] = {}
_failed = Deferrals(BACK_OFF)


def enter_past_price_stops(now: datetime) -> None:
    """Enter for past days the stops at low prices that the rule would have told, and beside them
    those that it would not have told and that only the learning skips."""
    if (scope := Scope(settings.PYRACAST_PRICE_STOP_PAST)) is Scope.NONE:
        return
    plants = _plants(scope, now)
    failed = _failed.active(now)

    def is_due(pk: int, plant: _Due) -> bool:
        facts, at = _settled.get(pk, (None, now))
        return facts != plant.facts or (plant.awaits_first_forecast and at <= now - LOOK_AGAIN)

    due = [pk for pk, plant in plants.items() if pk not in failed and is_due(pk, plant)]
    due.sort(key=lambda pk: (not plants[pk].awaits_first_forecast, pk))
    isolate(
        due[:PLANTS_PER_CYCLE],
        lambda pk: claim_unless_contended(
            "price_stops", pk, lambda: _settle(pk, scope, plants[pk].facts)
        ),
        logger=logger,
        event="past_price_stops_failed",
        name=lambda pk: f"plant:{pk}",
        back_off=lambda pk: _failed.defer(pk, now),
    )


def _plants(scope: Scope, now: datetime, plant_id: int | None = None) -> dict[int, _Due]:
    local = now.astimezone(TIMEZONE)
    through = local.date() - (DAY if local.time() >= NIGHT else 2 * DAY)
    own = OuterRef("pk")
    settings_of = PriceStopSetting.objects.filter(plant=own).order_by("-pk")
    plants = Plant.objects.filter(
        eligible_update_plant(),
        current_configuration__timezone=str(TIMEZONE),
    )
    if scope is Scope.MEASURED:
        plants = plants.exclude(region__in=customer_regions())
    if plant_id is not None:
        plants = plants.filter(pk=plant_id)
    rows = with_latest_regime(plants.select_related("region")).annotate(
        capacity_id=Subquery(
            PlantCapacity.objects.filter(plant=own).order_by("-revision").values("pk")[:1]
        ),
        import_id=Subquery(
            ProductionImport.objects.filter(plant=own).order_by("-pk").values("pk")[:1]
        ),
        has_stops=Exists(PlantIncident.objects.filter(plant=own, automatic=True)),
        has_forecast=Exists(MethodIssue.objects.filter(plant=own)),
        setting_id=Subquery(settings_of.values("pk")[:1]),
        automatic=Subquery(settings_of.values("automatic")[:1]),
        had_limit=Exists(settings_of.filter(own_limit__isnull=False)),
    )
    found = {}
    for plant in rows:
        regime = plant_regime(plant)
        read = vars(plant)
        # Switched off, nothing is entered any more, nor for days before.
        if read["automatic"] is False:
            continue
        if (
            read["has_stops"]
            or read["had_limit"]
            or (regime and _was_market_paid(regime[1], through))
        ):
            found[plant.pk] = _Due(
                _Facts(
                    through,
                    plant.region.revision,
                    plant.current_configuration_id,
                    read["capacity_id"],
                    regime[0] if regime else None,
                    read["import_id"],
                    read["setting_id"],
                ),
                awaits_first_forecast=not read["has_forecast"],
            )
    return found


def _was_market_paid(rows: tuple[RegimeRow, ...], through: date) -> bool:
    changes = {row.first_day for row in rows} | {
        row.scheme_ends_on + DAY
        for row in rows
        if row.scheme_ends_on is not None and row.scheme_ends_on < date.max
    }
    return any(paid_market_price(rows, day) is True for day in changes if day <= through)


def _settle(plant_id: int, scope: Scope, facts: _Facts) -> None:
    now = timezone.now()
    read = Plant.objects.select_related("region").get(pk=plant_id)
    try:
        past = past_price_stops(read, facts.through, as_of=now)
    except StaleSiteError:
        # A location that was just approved waits for its configuration; what stands stays.
        _settled[plant_id] = facts, now
        return
    with transaction.atomic():
        plant = lock_plant_for_forecast(
            read.region.tenant_id, read.region_id, plant_id, nowait=True
        )
        current = _plants(scope, now, plant_id).get(plant_id)
        # What changed while the readings were compared is decided on in the next cycle.
        if plant is None or current is None or current.facts != facts:
            return
        first = min((term.effective for term in past.data.terms), default=facts.through)
        settle_past_price_calls(
            plant, (midnight(first), midnight(facts.through + DAY)), _as_calls(plant, past, now)
        )
    _settled[plant_id] = facts, now


def _as_calls(plant: Plant, past: PastStops, now: datetime) -> PastPriceStops:
    # What was shown live was told without them or carries its own.
    live = days_with_live_rounds(plant.pk, past.told.keys(), now)

    def until(day: date) -> datetime | None:
        ends = stops_until(past.data, day, now)
        return None if ends is None else midnight(ends)

    told = [
        (call, _stated_at(day, known, past.data))
        for day, known in past.told.items()
        if day not in live and (call := price_call(known)) is not None
    ]
    return PastPriceStops(told, list(_seen(past, told)), live, until)


def _seen(past: PastStops, told: list[tuple[PriceCall, datetime]]) -> Iterator[PriceCall]:
    expected = [(call.starts_at, call.ends_at) for call, _ in told for call in call.runs()]
    for known in past.seen.values():
        if (call := price_call(known)) is not None:
            yield from call.runs(expected)


def _stated_at(day: date, call: Call, data: Inputs) -> datetime:
    """Once its prices were stored and what the firm had chosen by then was entered."""
    filed = plan_submission_deadline(day)
    stored = max(price.first_seen_at for price in call.prices.hours)
    if stored >= filed:
        stored = datetime.combine(day - timedelta(days=1), PRICES_OUT, TIMEZONE)
    choice = data.choice_before(filed)
    return max(stored, choice.entered_at) if choice else stored
