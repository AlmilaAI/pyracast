import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from django.db.models import Exists, Max, OuterRef
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.failures import queue_full
from pyracast.hosted_weather.capacity import (
    Admission,
    account_refusal,
    admission,
    refused_access,
)
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    HostedRun,
    Usage,
    WeatherReceipt,
    WeatherService,
)
from pyracast.hosted_weather.selection import admissible_runs
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import ExchangeSpec, OpenMeteoError
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.update_clock import catch_up_checks, morning_of

from .gate import DAY
from .weather_accounts import reopen_accepted_access
from .weather_feeds import current_point_feeds
from .weather_requests import DatabaseExchangeMeter

logger = logging.getLogger(__name__)
ACCESS_PROBE = "access_probe"
PACE = timedelta(hours=1)
# Two, because an unanswered request would otherwise cost the morning mail its newest weather.
BEFORE_LAST_CHECK = (timedelta(minutes=15), timedelta(minutes=5))


def _due(service: WeatherService, now: datetime, own: WeatherReceipt | None = None) -> bool:
    receipts = WeatherReceipt.objects.filter(service=service)
    in_flight = receipts.filter(status__in=ACTIVE_CLAIMS)
    if own:
        in_flight = in_flight.exclude(pk=own.pk)
    if in_flight.exists():
        return False
    sent = receipts.filter(
        purpose=ACCESS_PROBE, billed_weight__gt=0, armed_at__gt=now - PACE
    ).aggregate(at=Max("armed_at"))["at"]
    last_check = catch_up_checks(morning_of(now))[0]
    return sent is None or any(sent < last_check - ahead <= now for ahead in BEFORE_LAST_CHECK)


@dataclass(frozen=True)
class SentProbe:
    token: UUID
    refusals: dict[int, datetime]


@dataclass(frozen=True)
class AccessProbeMeter(DatabaseExchangeMeter):
    """Lets one request pass the open refusals of the present credential, and nothing else."""

    sent: list[SentProbe] = field(default_factory=list)

    def admit(
        self,
        service: WeatherService,
        spec: ExchangeSpec,
        now: datetime,
        own: WeatherReceipt | None = None,
    ) -> Admission | str:
        refusals = dict(refused_access(service.mode).values_list("pk", "last_observed_at"))
        if not refusals or not _due(service, now, own):
            return "access_probe_not_due"
        decision = admission(
            service, self.access, spec, self.usage, now, own=own, passing=refusals.keys()
        )
        if own and isinstance(decision, Admission):
            self.sent.append(SentProbe(own.token, refusals))
        return decision


def dispatch_access_probe(actor: Actor[[int], None], *, now: datetime) -> int:
    refusals = list(refused_access(Mode.PAID).select_related("service"))
    if not refusals:
        return 0
    service = refusals[0].service
    if (
        (service.rate_limited_until and service.rate_limited_until > now)
        or account_refusal(service, passing=[row.pk for row in refusals])
        or not _due(service, now)
        or _newest_held_run(now) is None
        or queue_full(actor, logger)
    ):
        return 0
    actor.send(service.pk)
    return 1


def _newest_held_run(now: datetime) -> HostedRun | None:
    feeds = current_point_feeds().filter(
        latitude=OuterRef("latitude"), longitude=OuterRef("longitude")
    )
    return (
        admissible_runs(Mode.PAID, now)
        .filter(Exists(feeds), kind="single_run")
        .only("model", "latitude", "longitude", "first_hour")
        .order_by("-first_hour", "pk")
        .first()
    )


def deliver_access_probe(service_id: int) -> None:
    """Ask for a run already held, so that only the access can be refused; its answer is dropped."""
    service = WeatherService.objects.get(pk=service_id)
    held = _newest_held_run(timezone.now())
    if held is None:
        logger.warning("weather_access_probe_without_held_run")
        return
    run = held.first_hour
    try:
        access = configured_access()
        if access.mode != service.mode:
            return
        meter = AccessProbeMeter(access, Usage.MORNING, timezone.now, purpose=ACCESS_PROBE)
        fetch_run(
            access,
            Model(held.model),
            Point(float(held.latitude), float(held.longitude)),
            run,
            HourWindow(run, run + 3 * DAY),
            now=timezone.now,
            meter=meter,
        )
    except OpenMeteoError as error:
        logger.info("weather_access_probe_ended code=%s", error.code)
        return
    probe = meter.sent[-1]
    receipt = WeatherReceipt.objects.get(token=probe.token)
    reopened = reopen_accepted_access(access, receipt, probe.refusals, timezone.now())
    logger.info("weather_access_probe_accepted reopened=%s", reopened)
