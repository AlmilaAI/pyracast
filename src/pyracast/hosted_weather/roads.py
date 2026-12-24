from django.db.models import Exists, Q

from pyracast.openmeteo.access import ROADS, Mode, Road
from pyracast.openmeteo.client import HOSTS, Endpoint
from pyracast.openmeteo.series import Model

from .capacity import account_refusal, open_denials, provider_denial, refused_satellites
from .models import WeatherService
from .plan import HistoryItem

# The history also asks for fixed leads, so only a road that has them carries it.
HISTORY_ENDPOINT = Endpoint.PREVIOUS_RUNS


def may_bring(road: Road, item: HistoryItem) -> bool:
    """The German weather service has its own model, of which the run of 00 UTC is read."""
    return road != Road.DWD or (item.model == Model.ICON_GLOBAL and item.window.start.hour == 0)


def _closed(road: Road, endpoint: Endpoint) -> str:
    if (road, endpoint) not in HOSTS or (
        endpoint == Endpoint.SATELLITE and refused_satellites(road).exists()
    ):
        return "request_refused"
    service = WeatherService.objects.filter(mode=road).first()
    return account_refusal(service) if service else "no_safe_capacity_bound"


def next_open_road(mode: Mode, road: Road, endpoint: Endpoint) -> Road | None:
    later = ROADS[mode][ROADS[mode].index(road) + 1 :]
    return next((other for other in later if not _closed(other, endpoint)), None)


def open_road(mode: Mode, endpoint: Endpoint) -> Road:
    """The road that weather comes by now; the first one when a refusal closes them all."""
    first = ROADS[mode][0]
    if not _closed(first, endpoint):
        return first
    return next_open_road(mode, first, endpoint) or first


def _refusal(mode: Mode, endpoint: Endpoint) -> str:
    reasons = []
    for road in ROADS[mode]:
        reason = _closed(road, endpoint)
        if not reason:
            return ""
        reasons.append(reason)
    return reasons[0]


def weather_refusal(mode: Mode) -> str:
    """Why no road brings the history; empty while one is open."""
    return _refusal(mode, HISTORY_ENDPOINT)


def denied_everywhere(mode: Mode) -> str:
    """What a service answered when it refused us and no other road is open."""
    if not open_denials(*ROADS[mode]).exists() or not _refusal(mode, Endpoint.SINGLE_RUNS):
        return ""
    return next(filter(None, map(provider_denial, ROADS[mode])), "")


def no_road_open(mode: Mode) -> Q:
    return Q(*(Exists(open_denials(road)) for road in ROADS[mode]))
