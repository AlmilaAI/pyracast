import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial

from django.db import transaction
from django.db.models import Exists, Max, OuterRef, QuerySet, Subquery
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.failures import BACK_OFF, Deferrals, isolate, run_steps
from pyracast.epias import TIMEZONE
from pyracast.incidents.models import IncidentRevision, PlantIncident, PriceStopSetting
from pyracast.incidents.operations import hide_price_calls, settle_price_calls
from pyracast.incidents.price_calls import PriceCall, enters_price_stops
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.plants.models import (
    Plant,
    PlantCapacity,
    eligible_update_plant,
)
from pyracast.plants.regime import (
    latest_regime,
    paid_market_price,
    plant_regime,
    regime_rows,
    with_latest_regime,
)
from pyracast.regions.delivery import delivery_on_at

from .price_stop_inputs import DAY, StaleSiteError, midnight, prices
from .price_stop_rule import HIGHEST_LIMIT, RULE_VERSION, Pay
from .price_stops import Call, price_stop_calls
from .runtime import lock_plant_for_forecast

PLANTS_PER_CYCLE = 10
# Late readings move the learned limit without changing any of the facts below.
LOOK_AGAIN = timedelta(minutes=15)
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Facts:
    """What a call was decided on, by the newest row of each kind."""

    day: date
    prices: int
    region_revision: int
    configuration: int
    capacity: int | None
    regime: int | None
    records: int | None
    setting: datetime | None
    # Paid the market price that day and not switched off.
    called_for: bool


@dataclass(frozen=True, slots=True)
class _Settled:
    facts: _Facts
    at: datetime


# Lost with the process: after a restart every plant is looked at again and nothing is written
# twice.
_settled: dict[int, _Settled] = {}
_failed = Deferrals(BACK_OFF)


def enter_price_stops(now: datetime) -> None:
    """Keep tomorrow's stops at low prices as the final prices and the plants' habits tell them."""
    run_steps(
        (("hide_past_stops", partial(_hide_past, now)), ("enter_stops", partial(_enter, now))),
        logger=logger,
        phase="price_stops",
    )


def _hide_past(now: datetime) -> None:
    _each(_wrongly_hidden_or_read(now.astimezone(TIMEZONE).date() + DAY), now, _hide)


def _enter(now: datetime) -> None:
    day = now.astimezone(TIMEZONE).date() + DAY
    newest_price = _newest_price(day)
    if newest_price is None:
        _settled.clear()
        return
    facts = _facts(day, newest_price)
    for pk in _settled.keys() - facts.keys():
        del _settled[pk]
    due = [
        pk
        for pk, current in facts.items()
        if (held := _settled.get(pk)) is None
        or held.facts != current
        or (current.called_for and held.at <= now - LOOK_AGAIN)
    ]
    # Plants without a decision come first, then the oldest one.
    due.sort(key=lambda pk: (_settled[pk].at.timestamp() if pk in _settled else 0, pk))
    _each(due, now, lambda pk: _settle(pk, facts[pk]))


def _each(due: Sequence[int], now: datetime, work: Callable[[int], None]) -> None:
    failed = _failed.active(now)
    isolate(
        [pk for pk in due if pk not in failed][:PLANTS_PER_CYCLE],
        lambda pk: claim_unless_contended("price_stops", pk, lambda: work(pk)),
        logger=logger,
        event="price_stops_failed",
        name=lambda pk: f"plant:{pk}",
        back_off=lambda pk: _failed.defer(pk, now),
    )


def _stops_stay_hidden(plant: Plant, day: date, *, switched_off: bool) -> bool:
    """Without a zero for the hours to come, hiding what the plant did in such hours makes its
    forecast worse. Under a fixed price it runs in them, so the earlier stops teach nothing."""
    regime = plant_regime(plant)
    return not switched_off and regime is not None and paid_market_price(regime[1], day) is not None


def _wrongly_hidden_or_read(day: date) -> list[int]:
    rows = PlantIncident.objects.filter(automatic=True, cancelled_at__isnull=True)
    own = rows.filter(plant=OuterRef("pk"))
    plants = with_latest_regime(
        Plant.objects.filter(eligible_update_plant(), pk__in=rows.values("plant"))
    ).annotate(
        some_hidden=Exists(own.filter(read_by_learning=False)),
        some_read=Exists(own.filter(read_by_learning=True)),
        switched_off=Exists(PriceStopSetting.objects.filter(plant=OuterRef("pk"), automatic=False)),
    )
    return [
        plant.pk
        for plant in plants
        if vars(plant)[
            "some_read"
            if _stops_stay_hidden(plant, day, switched_off=vars(plant)["switched_off"])
            else "some_hidden"
        ]
    ]


def _hide(plant_id: int) -> None:
    with transaction.atomic():
        read = Plant.objects.select_related("region").get(pk=plant_id)
        plant = lock_plant_for_forecast(
            read.region.tenant_id, read.region_id, plant_id, nowait=True
        )
        if plant is None:
            return
        day = timezone.now().astimezone(TIMEZONE).date() + DAY
        hide_price_calls(
            plant,
            hidden=_stops_stay_hidden(plant, day, switched_off=not enters_price_stops(plant.pk)),
        )


def price_awaited(plant_id: int, day: date, now: datetime) -> bool:
    """Whether the final prices of tomorrow, once out, may still zero hours of the forecast: the
    plant stood for the price before."""
    if (
        day != now.astimezone(TIMEZONE).date() + DAY
        or not PlantIncident.objects.filter(plant=plant_id, automatic=True).exists()
        or not enters_price_stops(plant_id)
        or prices(day, {day}, now)[day].hours
    ):
        return False
    regime = latest_regime(plant_id)
    return regime is not None and paid_market_price(regime_rows(regime), day) is True


def _newest_price(day: date) -> int | None:
    """The newest price row of a day on which a plant might stand for the price or was expected to;
    None while nothing is to be done."""
    start, end = midnight(day), midnight(day + DAY)
    rows = MarketPrice.objects.filter(
        series=PriceSeries.DAY_AHEAD, starts_at__gte=start, starts_at__lt=end
    )
    newest: int | None = rows.aggregate(newest=Max("pk"))["newest"]
    if newest is None:
        return None
    if (
        rows.filter(price__lte=HIGHEST_LIMIT).exists()
        or PlantIncident.objects.filter(
            automatic=True, cancelled_at__isnull=True, starts_at__gte=start, starts_at__lt=end
        ).exists()
    ):
        return newest
    return None


def _facts(day: date, newest_price: int, plant_id: int | None = None) -> dict[int, _Facts]:
    plants: QuerySet[Plant] = Plant.objects.filter(
        eligible_update_plant(),
        delivery_on_at(midnight(day), "region__"),
        current_configuration__timezone=str(TIMEZONE),
        current_configuration__production_start__lte=day,
    )
    if plant_id is not None:
        plants = plants.filter(pk=plant_id)
    own = OuterRef("pk")
    rows = with_latest_regime(plants.select_related("region")).annotate(
        capacity_id=Subquery(
            PlantCapacity.objects.filter(plant=own).order_by("-revision").values("pk")[:1]
        ),
        record_id=Subquery(
            IncidentRevision.objects.filter(incident__plant=own).order_by("-pk").values("pk")[:1]
        ),
        switched_at=Subquery(PriceStopSetting.objects.filter(plant=own).values("changed_at")),
        switched_off=Subquery(
            PriceStopSetting.objects.filter(plant=own, automatic=False).values("pk")
        ),
    )
    facts = {}
    for plant in rows:
        regime = plant_regime(plant)
        facts[plant.pk] = _Facts(
            day,
            newest_price,
            plant.region.revision,
            plant.current_configuration_id or 0,
            vars(plant)["capacity_id"],
            regime[0] if regime else None,
            vars(plant)["record_id"],
            vars(plant)["switched_at"],
            called_for=vars(plant)["switched_off"] is None
            and regime is not None
            and paid_market_price(regime[1], day) is True,
        )
    return facts


def _settle(plant_id: int, facts: _Facts) -> None:
    now = timezone.now()
    call = _decide(plant_id, facts, now) if facts.called_for else None
    with transaction.atomic():
        read = Plant.objects.select_related("region").get(pk=plant_id)
        plant = lock_plant_for_forecast(
            read.region.tenant_id, read.region_id, plant_id, nowait=True
        )
        # What changed while the readings were compared is decided on in the next cycle.
        if plant is None or _facts_now(plant_id) != facts:
            return
        period = midnight(facts.day), midnight(facts.day + DAY)
        if not isinstance(call, StaleSiteError):
            settle_price_calls(plant, period, call)
        settled = _facts_now(plant_id)
    if settled is not None:
        _settled[plant_id] = _Settled(settled, now)


def _facts_now(plant_id: int) -> _Facts | None:
    day = timezone.now().astimezone(TIMEZONE).date() + DAY
    newest_price = _newest_price(day)
    return None if newest_price is None else _facts(day, newest_price, plant_id).get(plant_id)


def _decide(plant_id: int, facts: _Facts, now: datetime) -> PriceCall | StaleSiteError | None:
    plant = Plant.objects.select_related("region").get(pk=plant_id)
    try:
        call = price_stop_calls(plant, [facts.day], as_of=now).get(facts.day)
    except StaleSiteError as error:
        # A location that was just approved waits for its configuration; what stands stays.
        return error
    return None if call is None else price_call(call)


def price_call(call: Call) -> PriceCall | None:
    """The hours the system enters as a stop, None without any. The plant's own record must say
    that it is paid the market price; the public support register can only speak against it."""
    payment, limit = call.payment, call.decision.limit
    if (
        limit is None
        or not call.hours
        or payment.firm != Pay.MARKET
        or payment.pay not in (Pay.MARKET, Pay.UNKNOWN)
    ):
        return None
    pay: Mapping[str, object] = {
        "regime_revision": call.meter.regime_revision,
        "scheme": payment.scheme,
        "since": payment.start.isoformat(),
        "register": payment.public.pay.value if payment.public else None,
    }
    return PriceCall(
        RULE_VERSION, limit, pay, tuple((price.start, price.value) for price in call.hours)
    )
