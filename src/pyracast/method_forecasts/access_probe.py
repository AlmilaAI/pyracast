import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from uuid import UUID

from django.db.models import Exists, Max, OuterRef, QuerySet
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.deadlines import LEASE
from pyracast.background.failures import Deferrals, queue_full
from pyracast.hosted_weather.capacity import (
    Admission,
    account_refusal,
    admission,
    refused_access,
    refused_satellites,
)
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    HostedRun,
    IncidentKind,
    Usage,
    WeatherIncident,
    WeatherReceipt,
    WeatherService,
)
from pyracast.hosted_weather.points import rounded_point
from pyracast.hosted_weather.roads import roads_in_use
from pyracast.hosted_weather.selection import admissible_runs
from pyracast.openmeteo.access import Access, Mode, Road, configured_access
from pyracast.openmeteo.client import (
    HOSTS,
    Endpoint,
    ExchangeMeter,
    ExchangeSpec,
    OpenMeteoError,
)
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.satellite import (
    SatelliteRequest,
    fetch_satellite_light,
    satellite_area_supported,
)
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.plants.models import Plant, active_plant
from pyracast.update_clock import catch_up_checks, morning_of, window_checks

from .gate import DAY
from .stop_light import LATE_LIGHT
from .weather_accounts import reopen_accepted_access
from .weather_feeds import current_point_feeds
from .weather_requests import DatabaseExchangeMeter, morning_forecast_active

logger = logging.getLogger(__name__)
ACCESS_PROBE = "access_probe"
PACE = timedelta(hours=1)
# Two, because an unanswered request would otherwise cost the forecast its newest weather.
BEFORE_CHECK = (timedelta(minutes=15), timedelta(minutes=5))
# The receipts of satellite requests keep no times that could show when the last probe went.
SATELLITES_ASKED = Deferrals(PACE)

type Question = Callable[[Access, ExchangeMeter], object]


@dataclass(frozen=True)
class Probe:
    """A request known to be good, whose acceptance disproves the refusals it is sent for."""

    refusals: Callable[[str], QuerySet[WeatherIncident]]
    usage: Usage
    due: Callable[[WeatherService, datetime], bool]
    question: Callable[[datetime], Question | None]


def _access_due(service: WeatherService, now: datetime) -> bool:
    sent = WeatherReceipt.objects.filter(
        service=service, purpose=ACCESS_PROBE, billed_weight__gt=0, armed_at__gt=now - PACE
    ).aggregate(at=Max("armed_at"))["at"]
    morning = morning_of(now + BEFORE_CHECK[0])
    # The one that issues the forecast of the daily email, and the first for late weather.
    checks = (window_checks(morning)[-1], catch_up_checks(morning)[0])
    return sent is None or any(
        sent < check - ahead <= now for check in checks for ahead in BEFORE_CHECK
    )


def _satellites_due(_service: WeatherService, now: datetime) -> bool:
    return not morning_forecast_active(now, LEASE)


def _newest_held_run(now: datetime) -> HostedRun | None:
    feeds = current_point_feeds().filter(
        latitude=OuterRef("latitude"), longitude=OuterRef("longitude")
    )
    return (
        admissible_runs(Mode.PAID, now)
        .filter(Exists(feeds), kind="single_run")
        # The hosted services may lack a run that came from the weather service itself.
        .exclude(request__host=HOSTS[Road.DWD, Endpoint.SINGLE_RUNS])
        .only("model", "latitude", "longitude", "first_hour")
        .order_by("-first_hour", "pk")
        .first()
    )


def _a_run_already_held(now: datetime) -> Question | None:
    held = _newest_held_run(now)
    if held is None:
        return None
    run = held.first_hour
    return lambda access, meter: fetch_run(
        access,
        Model(held.model),
        Point(float(held.latitude), float(held.longitude)),
        run,
        HourWindow(run, run + 3 * DAY),
        now=timezone.now,
        meter=meter,
    )


def _a_finished_day_of_light(now: datetime) -> Question | None:
    plants = Plant.objects.filter(active_plant(), current_configuration__isnull=False)
    places = plants.order_by("pk").values_list(
        "current_configuration__latitude", "current_configuration__longitude"
    )
    place = next((place for place in places if satellite_area_supported(*place)), None)
    if place is None:
        return None
    point = rounded_point(*place)
    start = datetime.combine((now - LATE_LIGHT).date(), time(), UTC)
    request = SatelliteRequest(point.latitude, point.longitude, start, start + DAY)
    return lambda access, meter: fetch_satellite_light(
        request, access, now=timezone.now, meter=meter
    )


ACCESS = Probe(refused_access, Usage.MORNING, _access_due, _a_run_already_held)
SATELLITES = Probe(refused_satellites, Usage.SATELLITE, _satellites_due, _a_finished_day_of_light)


def _probes_needed(*roads: str) -> dict[str, Probe]:
    """Refused access comes first: it holds back the satellite requests too."""
    refusals = refused_access(*roads) | refused_satellites(*roads)
    kinds: dict[str, set[str]] = {}
    for road, kind in refusals.values_list("service__mode", "kind"):
        kinds.setdefault(road, set()).add(kind)
    return {
        road: SATELLITES if refused == {IncidentKind.ENDPOINT} else ACCESS
        for road, refused in kinds.items()
    }


def _in_flight(service: WeatherService, own: WeatherReceipt | None = None) -> bool:
    receipts = WeatherReceipt.objects.filter(service=service, status__in=ACTIVE_CLAIMS)
    return (receipts.exclude(pk=own.pk) if own else receipts).exists()


@dataclass(frozen=True)
class SentProbe:
    token: UUID
    refusals: dict[int, datetime]


@dataclass(frozen=True, kw_only=True)
class ProbeMeter(DatabaseExchangeMeter):
    """Lets one request pass the open refusals that it is sent for, and nothing else."""

    probe: Probe
    sent: list[SentProbe] = field(default_factory=list)

    def admit(
        self,
        service: WeatherService,
        spec: ExchangeSpec,
        now: datetime,
        own: WeatherReceipt | None = None,
    ) -> Admission | str:
        refusals = dict(self.probe.refusals(service.mode).values_list("pk", "last_observed_at"))
        if not refusals or _in_flight(service, own) or not self.probe.due(service, now):
            return "access_probe_not_due"
        decision = admission(
            service, self.access, spec, self.usage, now, own=own, passing=refusals.keys()
        )
        if own and isinstance(decision, Admission):
            self.sent.append(SentProbe(own.token, refusals))
        return decision


def dispatch_access_probe(actor: Actor[[int], None], *, now: datetime) -> int:
    roads = roads_in_use(Mode.PAID)
    needed = _probes_needed(*roads)
    return sum(_dispatch(actor, road, needed[road], now) for road in roads if road in needed)


def _dispatch(actor: Actor[[int], None], road: Road, probe: Probe, now: datetime) -> int:
    service = WeatherService.objects.get(mode=road)
    passing = list(probe.refusals(road).values_list("pk", flat=True))
    if (
        (service.rate_limited_until and service.rate_limited_until > now)
        or account_refusal(service, passing=passing)
        or _in_flight(service)
        or not probe.due(service, now)
        or (probe is SATELLITES and service.pk in SATELLITES_ASKED.active(now))
        or probe.question(now) is None
        or queue_full(actor, logger)
    ):
        return 0
    actor.send(service.pk)
    if probe is SATELLITES:
        SATELLITES_ASKED.defer(service.pk, now)
    return 1


def deliver_access_probe(service_id: int) -> None:
    """Ask for what the service is known to have, so that only a refusal can come of it; the
    answer is dropped."""
    service = WeatherService.objects.get(pk=service_id)
    if not service.in_use:
        return
    probe = _probes_needed(service.mode).get(service.mode)
    if probe is None:
        return
    question = probe.question(timezone.now())
    if question is None:
        logger.warning("weather_access_probe_without_question")
        return
    try:
        access = configured_access()
        if access.mode != Mode.PAID or (service.mode == Road.PAID and not access.key):
            return
        access = access.by(Road(service.mode))
        meter = ProbeMeter(access, probe.usage, timezone.now, purpose=ACCESS_PROBE, probe=probe)
        question(access, meter)
    except OpenMeteoError as error:
        logger.info(
            "weather_access_probe_ended code=%s status=%s reason=%s",
            *error.log_fields.values(),
        )
        return
    sent = meter.sent[-1]
    receipt = WeatherReceipt.objects.get(token=sent.token)
    reopened = reopen_accepted_access(
        access, receipt, probe.refusals(service.mode), sent.refusals, timezone.now()
    )
    logger.info("weather_access_probe_accepted reopened=%s", reopened)
