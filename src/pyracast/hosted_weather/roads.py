from collections.abc import Callable, Collection
from datetime import datetime

from pyracast.openmeteo.access import ROADS, Access, Mode, Road, configured_access
from pyracast.openmeteo.client import HOSTS, Endpoint, OpenMeteoError
from pyracast.openmeteo.series import Model

from .capacity import (
    ACCESS_CODES,
    CREDENTIAL_ERRORS,
    MINUTE_FULL,
    account_refusal,
    refused_satellites,
)
from .models import WeatherService
from .plan import HistoryItem

# The history also asks for fixed leads, so only a road that has them carries it.
HISTORY_ENDPOINT = Endpoint.PREVIOUS_RUNS
ROAD_CLOSED = (
    *ACCESS_CODES.values(),
    *CREDENTIAL_ERRORS,
    "road_not_in_use",
    "rate_limited",
    MINUTE_FULL,
    "provider_refused",
    "request_refused",
)


def may_bring(road: Road, item: HistoryItem) -> bool:
    """The German weather service has its own model, of which the run of 00 UTC is read."""
    return road != Road.DWD or (item.model == Model.ICON_GLOBAL and item.window.start.hour == 0)


def roads_in_use(mode: Mode) -> tuple[Road, ...]:
    unused = set(
        WeatherService.objects.filter(mode__in=ROADS[mode], in_use=False).values_list(
            "mode", flat=True
        )
    )
    return tuple(road for road in ROADS[mode] if road not in unused)


def primary_road(mode: Mode = Mode.PAID) -> Road:
    """The first road in use that carries the history."""
    roads = roads_in_use(mode)
    return next((road for road in roads if (road, HISTORY_ENDPOINT) in HOSTS), ROADS[mode][0])


def _closed(road: Road, endpoint: Endpoint, now: datetime | None = None) -> str:
    if (road, endpoint) not in HOSTS or (
        endpoint == Endpoint.SATELLITE and refused_satellites(road).exists()
    ):
        return "request_refused"
    service = WeatherService.objects.get(mode=road)
    if not service.in_use:
        return "road_not_in_use"
    if road == Road.PAID:
        try:
            if not configured_access().key:
                return "paid_mode_required"
        except OpenMeteoError as error:
            return error.code
    if reason := account_refusal(service):
        return reason
    if now is not None and service.rate_limited_until and service.rate_limited_until > now:
        return "rate_limited"
    return ""


def next_open_road(
    mode: Mode,
    road: Road,
    endpoint: Endpoint,
    now: datetime | None = None,
    *,
    exclude: Collection[Road] = (),
) -> Road | None:
    later = ROADS[mode][ROADS[mode].index(road) + 1 :]
    return next(
        (other for other in later if other not in exclude and not _closed(other, endpoint, now)),
        None,
    )


def open_road(
    mode: Mode,
    endpoint: Endpoint,
    now: datetime | None = None,
    *,
    exclude: Collection[Road] = (),
) -> Road:
    """The road that weather comes by now; the first road in use when a refusal closes them all."""
    roads = tuple(road for road in roads_in_use(mode) if road not in exclude)
    fallback = next(
        (road for road in roads if (road, endpoint) in HOSTS),
        roads[0] if roads else ROADS[mode][0],
    )
    return next((road for road in roads if not _closed(road, endpoint, now)), fallback)


def weather_refusal(mode: Mode) -> str:
    """Why no road in use brings the history; empty while one is open."""
    reasons = []
    for road in roads_in_use(mode):
        if (road, HISTORY_ENDPOINT) not in HOSTS:
            continue
        reason = _closed(road, HISTORY_ENDPOINT)
        if not reason:
            return ""
        reasons.append(reason)
    return reasons[0] if reasons else "road_not_in_use"


def another_road_may_serve(error: OpenMeteoError) -> bool:
    return error.code in ROAD_CLOSED or error.code == "provider_request_failed"


def ask_open_road[T](
    access: Access,
    endpoint: Endpoint,
    ask: Callable[[Access], T],
    *,
    now: Callable[[], datetime],
    exclude: Collection[Road] = (),
    within_time: Callable[[], bool] = lambda: True,
) -> T:
    road = open_road(access.mode, endpoint, now(), exclude=exclude)
    while True:
        try:
            return ask(access.by(road))
        except OpenMeteoError as error:
            onward = (
                next_open_road(access.mode, road, endpoint, now(), exclude=exclude)
                if another_road_may_serve(error) and within_time()
                else None
            )
            if onward is None:
                raise
            road = onward
