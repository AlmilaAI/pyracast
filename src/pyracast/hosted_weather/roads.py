from django.db.models import Exists, Q

from pyracast.openmeteo.access import ROADS, Mode, Road
from pyracast.openmeteo.client import HOSTS, Endpoint

from .capacity import account_refusal, open_denials, provider_denial, refused_satellites
from .models import WeatherService

# The history also asks for fixed leads, so only a road that has them carries it.
HISTORY_ENDPOINT = Endpoint.PREVIOUS_RUNS


def _closed(road: Road, endpoint: Endpoint) -> str:
    if (road, endpoint) not in HOSTS or (
        endpoint == Endpoint.SATELLITE and refused_satellites(road).exists()
    ):
        return "request_refused"
    return account_refusal(WeatherService.objects.get(mode=road))


def open_roads(mode: Mode, endpoint: Endpoint) -> tuple[Road, ...]:
    """The roads that weather may come by now; the first one when a refusal closes them all."""
    roads = tuple(road for road in ROADS[mode] if not _closed(road, endpoint))
    return roads or ROADS[mode][:1]


def next_open_road(mode: Mode, road: Road, endpoint: Endpoint) -> Road | None:
    later = ROADS[mode][ROADS[mode].index(road) + 1 :]
    return next((other for other in later if not _closed(other, endpoint)), None)


def open_road(mode: Mode, endpoint: Endpoint) -> Road:
    return open_roads(mode, endpoint)[0]


def weather_refusal(mode: Mode) -> str:
    """Why no road brings the history; empty while one is open."""
    return _closed(open_road(mode, HISTORY_ENDPOINT), HISTORY_ENDPOINT)


def denied_everywhere(mode: Mode) -> str:
    """What the first service answered when every one of them has refused us."""
    denials = [provider_denial(road) for road in ROADS[mode]]
    return denials[0] if all(denials) else ""


def no_road_open(mode: Mode) -> Q:
    return Q(*(Exists(open_denials(road)) for road in ROADS[mode]))
