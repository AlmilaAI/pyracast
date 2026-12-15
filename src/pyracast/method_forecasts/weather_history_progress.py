from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, TypedDict

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce

from pyracast.hosted_weather.models import (
    DEFAULT_HISTORY_LOAD_CALLS,
    DEFAULT_HISTORY_MONTHLY_CALLS,
    HISTORY_NO_DATA_THRESHOLD,
    OPEN_WEATHER_HISTORY_STATUSES,
    WEATHER_HISTORY_LATEST_FIRST,
    WeatherHistoryHold,
    WeatherHistoryLoad,
    WeatherHistorySettings,
    WeatherHistoryStatus,
    monthly_history_limit,
)
from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.method_forecasts.weather_history_planning import (
    WeatherHistoryQuote,
    delivery_items,
    quote_weather_history,
)
from pyracast.method_forecasts.weather_history_spending import (
    allowance_used,
    next_month_start,
)
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import Plant, active_plant
from pyracast.regions.models import approved_at_current_revision

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

ACCESS_REFUSED = "provider_access_denied"


class _HistoryAccess(TypedDict):
    history_access_refused: bool


@dataclass(frozen=True)
class WeatherHistoryBudget:
    calls_per_load: int
    calls_per_month: int
    calls_used: int
    resets_at: datetime

    @property
    def remaining(self) -> int:
        return max(0, self.calls_per_month - self.calls_used)


def history_budget(now: datetime) -> WeatherHistoryBudget:
    limits = (
        WeatherHistorySettings.objects.filter(pk=1)
        .values_list("calls_per_load", "calls_per_month")
        .first()
    )
    load, month = limits or (DEFAULT_HISTORY_LOAD_CALLS, DEFAULT_HISTORY_MONTHLY_CALLS)
    return WeatherHistoryBudget(
        load, monthly_history_limit(month), allowance_used(now), next_month_start(now)
    )


def _current_revision_history_loads() -> QuerySet[WeatherHistoryLoad]:
    return WeatherHistoryLoad.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        region_revision=F("plant__region__revision"),
    )


def _open_current_loads() -> QuerySet[WeatherHistoryLoad]:
    return _current_revision_history_loads().filter(status__in=OPEN_WEATHER_HISTORY_STATUSES)


def stopped_history_loads() -> QuerySet[WithAnnotations[WeatherHistoryLoad, _HistoryAccess]]:
    return (
        _open_current_loads()
        .annotate(
            history_access_refused=Exists(
                WeatherHistoryHold.objects.filter(pk=1, access_refused=True)
            )
        )
        .filter(Q(status=WeatherHistoryStatus.STOPPED) | Q(history_access_refused=True))
    )


def stopped_history_reasons() -> dict[int, str]:
    loads = stopped_history_loads()
    return {
        region_id: ACCESS_REFUSED if refused else reason
        for region_id, reason, refused in loads.values_list(
            "plant__region_id", "stop_reason", "history_access_refused"
        )
    }


def tripped_history_loads() -> QuerySet[WeatherHistoryLoad]:
    latest = (
        WeatherHistoryLoad.objects.filter(plant_id=OuterRef("plant_id"))
        .order_by(*WEATHER_HISTORY_LATEST_FIRST)
        .values("pk")[:1]
    )
    return (
        _current_revision_history_loads()
        .filter(
            pk=Subquery(latest),
            latitude=coordinate_decimal_sql("plant__region__latitude"),
            longitude=coordinate_decimal_sql("plant__region__longitude"),
            mode=Mode.PAID,
            no_data_count=HISTORY_NO_DATA_THRESHOLD,
        )
        .exclude(status=WeatherHistoryStatus.CANCELLED)
    )


def limited_history_regions(now: datetime) -> list[int]:
    cap = WeatherHistorySettings.objects.filter(pk=1).values("calls_per_load")
    limited = (
        _open_current_loads()
        .filter(
            status=WeatherHistoryStatus.LIMIT,
            calls__gte=Coalesce(Subquery(cap), DEFAULT_HISTORY_LOAD_CALLS),
        )
        .select_related("plant__region", "plant__current_configuration")
    )
    return [load.plant.region_id for load in limited if delivery_items(load, load.plant, now)]


type PreparationState = Literal[
    "queued",
    "loading",
    "next_attempt",
    "waiting",
    "load_limit",
    "month_limit",
    "stopped",
    "ready",
    "partial",
    "not_needed",
]
type _StateDetails = tuple[PreparationState, datetime | None, str]


@dataclass(frozen=True)
class WeatherHistoryProgress:
    state: PreparationState
    total: int = 0
    ready: int = 0
    awaiting_recheck: int = 0
    calls: int | None = None
    available_at: datetime | None = None
    stop_reason: str = ""
    load_id: int | None = None
    tripped: bool = False


def weather_history_progress(plant: Plant | None, now: datetime) -> WeatherHistoryProgress:
    if plant is None:
        return WeatherHistoryProgress("not_needed")
    quote = quote_weather_history(plant, now)
    displayed = (
        WeatherHistoryLoad.objects.filter(plant=plant, region_revision=plant.region.revision)
        .exclude(status=WeatherHistoryStatus.FINISHED, calls=0)
        .order_by(*WEATHER_HISTORY_LATEST_FIRST)
        .first()
    )
    current = displayed if displayed and displayed.status in OPEN_WEATHER_HISTORY_STATUSES else None
    trial_at = (
        tripped_history_loads().filter(plant=plant).values_list("next_trial_at", flat=True).first()
    )
    state, available_at, reason = _preparation_state(quote, current, trial_at, now)
    return WeatherHistoryProgress(
        state=state,
        total=quote.total,
        ready=quote.ready,
        awaiting_recheck=quote.awaiting_recheck,
        calls=displayed.calls if displayed else None,
        available_at=available_at,
        stop_reason=reason,
        load_id=current.pk if current else None,
        tripped=trial_at is not None,
    )


def _preparation_state(
    quote: WeatherHistoryQuote,
    load: WeatherHistoryLoad | None,
    trial_at: datetime | None,
    now: datetime,
) -> _StateDetails:
    hold = (
        WeatherHistoryHold.objects.filter(pk=1).first()
        if load is not None or trial_at is not None
        else None
    )
    access_refused = hold is not None and hold.access_refused
    if load is not None and (state := _active_load_state(load, access_refused, now)):
        return state
    earliest = now if quote.planned else quote.deferred_until
    if earliest is not None:
        delays = (
            earliest,
            load.next_attempt_at if load else None,
            hold.until if hold is not None else None,
            trial_at,
        )
        due = max(until for until in delays if until is not None)
        if due > now:
            return "next_attempt", due, ""
        return "queued", None, ""
    if quote.ready < quote.total:
        return "partial", None, ""
    if quote.waiting:
        return "waiting", None, ""
    return ("ready" if quote.total else "not_needed"), None, ""


def _active_load_state(
    load: WeatherHistoryLoad, access_refused: bool, now: datetime
) -> _StateDetails | None:
    if access_refused:
        return "stopped", None, ACCESS_REFUSED
    if load.status == WeatherHistoryStatus.STOPPED:
        return "stopped", None, load.stop_reason
    if load.status == WeatherHistoryStatus.LOADING and (
        load.lease_expires_at is not None and load.lease_expires_at > now
    ):
        return "loading", None, ""
    if load.status == WeatherHistoryStatus.LIMIT and delivery_items(load, load.plant, now):
        budget = history_budget(now)
        if load.calls >= budget.calls_per_load:
            return "load_limit", None, ""
        if not budget.remaining:
            return "month_limit", budget.resets_at, ""
    return None
