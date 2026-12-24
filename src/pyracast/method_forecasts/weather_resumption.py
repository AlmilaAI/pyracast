import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Exists, Max, OuterRef, Q

from pyracast.hosted_weather.capacity import account_refusal
from pyracast.hosted_weather.models import (
    HostedRunAvailability,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistoryStop,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.rechecks import MAX_FAILURES
from pyracast.hosted_weather.roads import open_road
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.client import Endpoint

from .weather_history_state import active_feeds

logger = logging.getLogger(__name__)
PASSING_STOPS = (WeatherHistoryStop.PROVIDER_UNAVAILABLE, WeatherHistoryStop.UNREADABLE_RESPONSE)
RESUME_AFTER = timedelta(hours=4)
RESUME_SPACING = timedelta(minutes=1)


def probing(now: datetime) -> Q:
    """A resumed feed keeps its failures until the service answers, so the next one stops it."""
    return (
        Q(failures__gte=MAX_FAILURES)
        & ~Q(status=WeatherFeedStatus.STOPPED)
        & (Q(next_work_at__lte=now) | Q(next_attempt_at__gt=now))
    )


def passing_stop_exists() -> Exists:
    earlier = WeatherPointSpend.objects.filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=OuterRef("mode"),
        extension_status=WeatherExtensionStatus.STOPPED,
        extension_stop_reason__in=PASSING_STOPS,
    )
    return Exists(
        active_feeds().filter(
            Q(status=WeatherFeedStatus.STOPPED, stop_reason__in=PASSING_STOPS)
            | (~Q(status=WeatherFeedStatus.STOPPED) & Exists(earlier))
        )
    )


def is_probing(feed: WeatherFeed, now: datetime) -> bool:
    return bool(
        feed.failures >= MAX_FAILURES
        and feed.status != WeatherFeedStatus.STOPPED
        and (
            (feed.next_work_at and feed.next_work_at <= now)
            or (feed.next_attempt_at and feed.next_attempt_at > now)
        )
    )


@dataclass(frozen=True)
class Stop:
    pk: int
    stopped_at: datetime
    failures: int


def _due(
    stops: Sequence[Stop], answered_at: datetime | None, now: datetime, *, probe_open: bool
) -> Sequence[Stop]:
    # A stop beyond MAX_FAILURES already resumed in vain, so another success proves nothing for it.
    due = [
        stop
        for stop in stops
        if stop.failures <= MAX_FAILURES and answered_at and answered_at > stop.stopped_at
    ]
    if due or probe_open or not stops or stops[-1].stopped_at > now - RESUME_AFTER:
        return due
    return stops[:1]


def _resume_feeds(answered_at: datetime | None, now: datetime) -> None:
    stopped = WeatherFeed.objects.filter(status=WeatherFeedStatus.STOPPED)
    stops = [
        Stop(pk, stopped_at, failures)
        for pk, stopped_at, failures in active_feeds()
        .filter(status=WeatherFeedStatus.STOPPED, stop_reason__in=PASSING_STOPS)
        .order_by("stopped_at", "pk")
        .values_list("pk", "stopped_at", "failures")
        if stopped_at
    ]
    probe_open = bool(stops) and active_feeds().filter(probing(now)).exists()
    for turn, stop in enumerate(_due(stops, answered_at, now, probe_open=probe_open)):
        at = now + turn * RESUME_SPACING
        changed = stopped.filter(pk=stop.pk, stopped_at=stop.stopped_at).update(
            status=WeatherFeedStatus.ACTIVE,
            stop_reason="",
            stopped_at=None,
            next_attempt_at=at,
            next_work_at=at,
            next_work_tier=0,
        )
        logger.info("weather_feed_resumed feed=%s changed=%s", stop.pk, changed)


def _resume_extensions(answered_at: datetime | None, now: datetime) -> None:
    spends = WeatherPointSpend.objects.filter(
        Exists(
            active_feeds()
            .exclude(status=WeatherFeedStatus.STOPPED)
            .filter(
                latitude=OuterRef("latitude"),
                longitude=OuterRef("longitude"),
                mode=OuterRef("mode"),
            )
        )
    )
    stopped = WeatherPointSpend.objects.filter(extension_status=WeatherExtensionStatus.STOPPED)
    stops = [
        Stop(pk, stopped_at, failures)
        for pk, stopped_at, failures in spends.filter(
            extension_status=WeatherExtensionStatus.STOPPED,
            extension_stop_reason__in=PASSING_STOPS,
        )
        .order_by("extension_stopped_at", "pk")
        .values_list("pk", "extension_stopped_at", "extension_failures")
        if stopped_at
    ]
    probe_open = (
        bool(stops)
        and spends.filter(
            Q(extension_next_work_at__lte=now) | Q(extension_next_attempt_at__gt=now),
            extension_status=WeatherExtensionStatus.ACTIVE,
            extension_failures__gte=MAX_FAILURES,
        ).exists()
    )
    for turn, stop in enumerate(_due(stops, answered_at, now, probe_open=probe_open)):
        at = now + turn * RESUME_SPACING
        changed = stopped.filter(pk=stop.pk, extension_stopped_at=stop.stopped_at).update(
            extension_status=WeatherExtensionStatus.ACTIVE,
            extension_stop_reason="",
            extension_stopped_at=None,
            extension_next_attempt_at=at,
            extension_next_work_at=at,
        )
        logger.info("weather_extension_resumed point=%s changed=%s", stop.pk, changed)


def resume_stopped_weather(now: datetime) -> None:
    service = WeatherService.objects.get(mode=open_road(Mode.PAID, Endpoint.SINGLE_RUNS))
    limited = service.rate_limited_until and service.rate_limited_until > now
    if limited or account_refusal(service):
        return
    answered_at = HostedRunAvailability.objects.aggregate(at=Max("available_at"))["at"]
    _resume_feeds(answered_at, now)
    _resume_extensions(answered_at, now)
