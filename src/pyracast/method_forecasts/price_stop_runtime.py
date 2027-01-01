import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial

from django.db import transaction
from django.db.models import Exists, Max, Min, OuterRef, Prefetch, QuerySet, Subquery
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.failures import BACK_OFF, Deferrals, isolate, run_steps
from pyracast.epias import TIMEZONE
from pyracast.incidents.models import IncidentRevision, PlantIncident, PriceStopSetting
from pyracast.incidents.operations import hide_price_calls, settle_price_calls
from pyracast.incidents.price_calls import (
    PriceCall,
    latest_price_stop_settings,
    price_stop_setting,
)
from pyracast.market_rules.register import revision
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.plants.models import (
    Plant,
    PlantCapacity,
    eligible_update_plant,
)
from pyracast.plants.regime import (
    latest_regime,
    market_pays,
    paid_market_price,
    plant_regime,
    regime_rows,
    with_latest_regime,
)
from pyracast.regions.delivery import delivery_on_at

from .price_stop_inputs import (
    DAY,
    Register,
    StaleSiteError,
    chosen_mode,
    is_market_paid,
    learning_cap,
    midnight,
    prices,
)
from .price_stop_limits import expects_stops
from .price_stop_rule import HIGHEST_LIMIT, RULE_VERSION, Basis, Mode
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
    market_rules: int
    region_revision: int
    configuration: int
    capacity: int | None
    regime: int | None
    records: int | None
    setting: int | None
    # Paid the market price that day and not switched off, or below the firm's own limit.
    called_for: bool


@dataclass(frozen=True, slots=True)
class _Try:
    at: datetime
    # What was decided on; None where the plant was locked or failed.
    facts: _Facts | None


# Lost with the process: after a restart every plant is looked at again and nothing is written
# twice.
_tried: dict[int, _Try] = {}
_failed = Deferrals(BACK_OFF)


def enter_price_stops(now: datetime) -> None:
    """Keep tomorrow's stops at low prices as the final prices and the plants' habits tell them."""
    run_steps(
        (("hide_past_stops", partial(_hide_past, now)), ("enter_stops", partial(_enter, now))),
        logger=logger,
        phase="price_stops",
    )


def _hide_past(now: datetime) -> None:
    due = _ready(_wrongly_hidden_or_read(now.astimezone(TIMEZONE).date() + DAY), now)
    _each(due[:PLANTS_PER_CYCLE], now, _hide)


def _enter(now: datetime) -> None:
    day = now.astimezone(TIMEZONE).date() + DAY
    newest_price = _newest_price(day)
    if newest_price is None:
        _tried.clear()
        return
    facts = _facts(day, newest_price)

    def is_due(pk: int) -> bool:
        last = _tried.get(pk)
        return last is None or last.facts != facts[pk] or last.at <= now - LOOK_AGAIN

    def attempt(pk: int) -> None:
        _tried[pk] = _Try(now, None)
        if settled := _settle(pk, facts[pk]):
            _tried[pk] = _Try(now, settled)
        else:
            # What moved meanwhile is decided on before all others in the next cycle.
            _tried.pop(pk, None)

    ready = _ready(facts, now)
    # Stops that lost their reason all go at once: that reads no meter.
    ended = [pk for pk in ready if not facts[pk].called_for]
    due = [pk for pk in ready if facts[pk].called_for and is_due(pk)]
    due.sort(key=lambda pk: (_tried[pk].at.timestamp() if pk in _tried else 0, pk))
    _each([*ended, *due[:PLANTS_PER_CYCLE]], now, attempt)


def _ready(plants: Iterable[int], now: datetime) -> list[int]:
    failed = _failed.active(now)
    return [pk for pk in plants if pk not in failed]


def _each(plants: Sequence[int], now: datetime, work: Callable[[int], None]) -> None:
    isolate(
        plants,
        lambda pk: claim_unless_contended("price_stops", pk, lambda: work(pk)),
        logger=logger,
        event="price_stops_failed",
        name=lambda pk: f"plant:{pk}",
        back_off=lambda pk: _failed.defer(pk, now),
    )


def _stops_stay_hidden(plant: Plant, day: date, mode: Mode) -> bool:
    """Without a zero for the hours to come, hiding what the plant did in such hours makes its
    forecast worse. Under a fixed price it runs in them, so the earlier stops teach nothing."""
    paid = market_pays(plant, day)
    return paid is False or expects_stops(mode, paid)


def _wrongly_hidden_or_read(day: date) -> list[int]:
    rows = PlantIncident.objects.filter(automatic=True, cancelled_at__isnull=True)
    own = rows.filter(plant=OuterRef("pk"))
    plants = with_latest_regime(
        _with_setting(Plant.objects.filter(eligible_update_plant(), pk__in=rows.values("plant")))
    ).annotate(
        some_hidden=Exists(own.filter(read_by_learning=False)),
        some_read=Exists(own.filter(read_by_learning=True)),
    )
    return [
        plant.pk
        for plant in plants
        if vars(plant)[
            "some_read"
            if _stops_stay_hidden(plant, day, chosen_mode(_setting(plant)))
            else "some_hidden"
        ]
    ]


def _with_setting(plants: QuerySet[Plant]) -> QuerySet[Plant]:
    return plants.prefetch_related(
        Prefetch("pricestopsetting_set", latest_price_stop_settings(), to_attr="latest_settings")
    )


def _setting(plant: Plant) -> PriceStopSetting | None:
    """The latest one of a plant that was read together with it."""
    return next(iter(vars(plant)["latest_settings"]), None)


def _hide(plant_id: int) -> None:
    with transaction.atomic():
        read = Plant.objects.select_related("region").get(pk=plant_id)
        plant = lock_plant_for_forecast(
            read.region.tenant_id, read.region_id, plant_id, nowait=True
        )
        if plant is None:
            return
        day = timezone.now().astimezone(TIMEZONE).date() + DAY
        mode = chosen_mode(price_stop_setting(plant_id))
        hide_price_calls(plant, hidden=_stops_stay_hidden(plant, day, mode))


def price_awaited(plant_id: int, day: date, now: datetime) -> bool:
    """Whether the final prices of tomorrow, by which the system enters the stops of the plant,
    are still to come."""
    if day != now.astimezone(TIMEZONE).date() + DAY or prices(day, {day}, now)[day].hours:
        return False
    regime = latest_regime(plant_id)
    paid = None if regime is None else paid_market_price(regime_rows(regime), day)
    return expects_stops(chosen_mode(price_stop_setting(plant_id)), paid)


def _standing(day: date) -> QuerySet[PlantIncident]:
    """The system's stops of a day."""
    return PlantIncident.objects.filter(
        automatic=True,
        cancelled_at__isnull=True,
        starts_at__gte=midnight(day),
        starts_at__lt=midnight(day + DAY),
    )


def _newest_price(day: date) -> int | None:
    """The newest price row of a day on which a plant might stand for the price or was expected to;
    None while nothing is to be done."""
    rows = MarketPrice.objects.filter(
        series=PriceSeries.DAY_AHEAD,
        starts_at__gte=midnight(day),
        starts_at__lt=midnight(day + DAY),
    )
    found = rows.aggregate(newest=Max("pk"), lowest=Min("price"))
    newest: int | None = found["newest"]
    if newest is None:
        return None
    if (
        found["lowest"] <= HIGHEST_LIMIT
        or _standing(day).exists()
        or found["lowest"] <= _highest_call(day)
    ):
        return newest
    return None


def _highest_call(day: date) -> Decimal:
    """The price in TL/MWh above which the system calls no plant on a day."""
    fees = Register(timezone.now()).fees(day)
    firms = (row.own_limit or Decimal(0) for row in latest_price_stop_settings())
    return max([learning_cap(fees), *fees.values(), *firms])


def plants_to_decide(day: date) -> QuerySet[Plant]:
    """The plants that the evening before a day looks at, whatever they are paid."""
    return Plant.objects.filter(
        eligible_update_plant(),
        delivery_on_at(midnight(day), "region__"),
        current_configuration__timezone=str(TIMEZONE),
        current_configuration__production_start__lte=day,
    )


def _facts(day: date, newest_price: int, plant_id: int | None = None) -> dict[int, _Facts]:
    """Of the plants that may be called and of those that hold a stop: the others have nothing to
    decide."""
    plants = plants_to_decide(day)
    if plant_id is not None:
        plants = plants.filter(pk=plant_id)
    own = OuterRef("pk")
    rows = with_latest_regime(_with_setting(plants.select_related("region"))).annotate(
        capacity_id=Subquery(
            PlantCapacity.objects.filter(plant=own).order_by("-revision").values("pk")[:1]
        ),
        record_id=Subquery(
            IncidentRevision.objects.filter(incident__plant=own).order_by("-pk").values("pk")[:1]
        ),
        holds_stop=Exists(_standing(day).filter(plant=own)),
    )
    facts = {}
    rules = revision()
    for plant in rows:
        regime, setting = plant_regime(plant), _setting(plant)
        paid = None if regime is None else paid_market_price(regime[1], day)
        called_for = expects_stops(chosen_mode(setting), paid)
        if not called_for and not vars(plant)["holds_stop"]:
            continue
        facts[plant.pk] = _Facts(
            day,
            newest_price,
            rules,
            plant.region.revision,
            plant.current_configuration_id or 0,
            vars(plant)["capacity_id"],
            regime[0] if regime else None,
            vars(plant)["record_id"],
            setting.pk if setting else None,
            called_for=called_for,
        )
    return facts


def _settle(plant_id: int, facts: _Facts) -> _Facts | None:
    """The facts under which the plant is settled now, None where others came in meanwhile."""
    now = timezone.now()
    call = _decide(plant_id, facts, now) if facts.called_for else None
    with transaction.atomic():
        read = Plant.objects.select_related("region").get(pk=plant_id)
        plant = lock_plant_for_forecast(
            read.region.tenant_id, read.region_id, plant_id, nowait=True
        )
        if plant is None or _facts_now(plant_id) != facts:
            return None
        period = midnight(facts.day), midnight(facts.day + DAY)
        if not isinstance(call, StaleSiteError):
            settle_price_calls(plant, period, call)
        written = _facts_now(plant_id)
    # Only the records may be new by now, which are its own.
    if written is None or replace(written, records=facts.records) != facts:
        return None
    return written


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
    """The hours the system enters as a stop, None without any."""
    payment, limit = call.payment, call.decision.limit
    may_stand = call.decision.reason == Basis.FIRM or is_market_paid(payment)
    if limit is None or not call.hours or not may_stand:
        return None
    pay: Mapping[str, object] = {
        "regime_revision": call.meter.regime_revision,
        "scheme": payment.scheme,
        "since": payment.start.isoformat(),
        "register": payment.public.pay.value if payment.public else None,
    }
    return PriceCall(
        RULE_VERSION,
        limit,
        pay,
        tuple((price.start, price.value) for price in call.hours),
        call.decision.reason,
        None if call.until is None else midnight(call.until),
    )
