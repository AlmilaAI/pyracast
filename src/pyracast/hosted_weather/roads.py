from django.db.models import Exists, Q

from pyracast.openmeteo.access import ROADS, Mode
from pyracast.openmeteo.client import Endpoint

from .capacity import account_refusal, open_denials, provider_denial, refused_satellites
from .models import WeatherService


def _closed(road: Mode, endpoint: Endpoint) -> str:
    if endpoint == Endpoint.SATELLITE and refused_satellites(road).exists():
        return "request_refused"
    service = WeatherService.objects.filter(mode=road).first()
    return account_refusal(service) if service else "no_safe_capacity_bound"


def next_open_road(mode: Mode, road: Mode, endpoint: Endpoint) -> Mode | None:
    later = ROADS[mode][ROADS[mode].index(road) + 1 :]
    return next((other for other in later if not _closed(other, endpoint)), None)


def open_road(mode: Mode, endpoint: Endpoint) -> Mode:
    """The road that weather comes by now; the first one when a refusal closes them all."""
    first = ROADS[mode][0]
    if not _closed(first, endpoint):
        return first
    return next_open_road(mode, first, endpoint) or first


def weather_refusal(mode: Mode) -> str:
    """Why no road brings weather; empty while one is open."""
    reasons = []
    for road in ROADS[mode]:
        reason = _closed(road, Endpoint.SINGLE_RUNS)
        if not reason:
            return ""
        reasons.append(reason)
    return reasons[0]


def denied_everywhere(mode: Mode) -> str:
    """What a service answered when it refused us and no other road is open."""
    if not open_denials(*ROADS[mode]).exists() or not weather_refusal(mode):
        return ""
    return next(filter(None, map(provider_denial, ROADS[mode])), "")


def no_road_open(mode: Mode) -> Q:
    return Q(*(Exists(open_denials(road)) for road in ROADS[mode]))
