from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.db.models import Sum

from pyracast.hosted_weather.capacity import MINUTE_FULL, Admission, admission, item_spec
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HISTORY,
    IncidentKind,
    Usage,
    WeatherFeed,
    WeatherIncident,
    WeatherService,
    WeatherUsage,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.roads import HISTORY_ENDPOINT, open_road, primary_road, roads_in_use
from pyracast.openmeteo.access import Mode, Road, configured_access
from pyracast.openmeteo.client import Endpoint, OpenMeteoError
from pyracast.openmeteo.series import Point
from pyracast.weather_centres.country_runs import held_items

# Final admission under the allowance lock sets the charge month; the guard allows for clock skew.
MONTH_END_GUARD = timedelta(seconds=60)
STORE_HISTORY_DAYS = timedelta(days=80)


def month_start(now: datetime) -> date:
    return now.astimezone(UTC).date().replace(day=1)


def next_month_start(now: datetime) -> datetime:
    month = month_start(now)
    year, index = divmod(month.year * 12 + month.month, 12)
    return datetime(year, index + 1, 1, tzinfo=UTC)


def in_month_end_guard(now: datetime) -> bool:
    return next_month_start(now) - now <= MONTH_END_GUARD


def allowance_used(now: datetime, road: Road | None = None) -> int:
    value = WeatherUsage.objects.filter(
        service__mode=road or primary_road(Mode.PAID),
        usage_class__in=HISTORY,
        utc_date__gte=month_start(now),
        utc_date__lt=next_month_start(now).date(),
    ).aggregate(total=Sum("calls"))["total"]
    return int(value or 0)


def open_file_items(
    feed: WeatherFeed, items: Collection[HistoryItem], store_since: datetime
) -> frozenset[HistoryItem]:
    """The runs that need no service: the public store has the newer ones, and our own copy of the
    country has those of ECMWF from before."""
    point = Point(float(feed.latitude), float(feed.longitude))
    return held_items(point, items) | {
        item for item in items if item.kind == "single_run" and item.window.start >= store_since
    }


@dataclass(frozen=True)
class BackgroundAllowance:
    endpoints: frozenset[Endpoint]
    refused: frozenset[tuple[Decimal, Decimal, str, str]]
    store_since: datetime | None = None

    @property
    def open(self) -> bool:
        return bool(self.endpoints or self.store_since)

    def unrestricted(self, feed: WeatherFeed) -> bool:
        return len(self.endpoints) == 2 and not any(
            (lat, lon) == (feed.latitude, feed.longitude) for lat, lon, _, _ in self.refused
        )

    def eligible(
        self, feed: WeatherFeed, items: tuple[HistoryItem, ...]
    ) -> tuple[HistoryItem, ...]:
        if self.unrestricted(feed):
            return items
        filed = open_file_items(feed, items, self.store_since) if self.store_since else frozenset()
        return tuple(
            item
            for item in items
            if (
                item_spec(item.kind).endpoint in self.endpoints
                and (
                    feed.latitude,
                    feed.longitude,
                    item.model,
                    contract_sha256(feed.mode, item.model, item.kind),
                )
                not in self.refused
            )
            or item in filed
        )


def background_allowance(now: datetime, *, road: Road | None = None) -> BackgroundAllowance:
    denied = BackgroundAllowance(frozenset(), frozenset())
    try:
        access = configured_access()
    except OpenMeteoError:
        return denied
    if access.mode != Mode.PAID:
        return denied
    access = access.by(road or open_road(Mode.PAID, HISTORY_ENDPOINT, now))
    service = WeatherService.objects.select_related("active_terms").get(mode=access.road)
    endpoints = set()
    blocked = False
    for kind in ("single_run", "fixed_24h"):
        spec = item_spec(kind)
        decision = admission(service, access, spec, Usage.ENTRY, now)
        # A full minute passes within a turn, which waits for it.
        if isinstance(decision, Admission) or decision == MINUTE_FULL:
            endpoints.add(spec.endpoint)
        elif decision not in ("monthly_limit", "insufficient_capacity", "request_refused"):
            blocked = True
            endpoints.clear()
            break
    store_since: datetime | None = None
    if (
        access.road == Road.FREE
        and Endpoint.SINGLE_RUNS not in endpoints
        and Road.STORE in roads_in_use(Mode.PAID)
    ):
        store_service = WeatherService.objects.select_related("active_terms").get(mode=Road.STORE)
        if isinstance(
            admission(
                store_service, access.by(Road.STORE), item_spec("single_run"), Usage.ENTRY, now
            ),
            Admission,
        ):
            store_since = now - STORE_HISTORY_DAYS
    if blocked and store_since is None:
        return denied
    refused = (
        frozenset(
            (lat, lon, model, digest)
            for lat, lon, model, digest in WeatherIncident.objects.filter(
                service=service, status="open", kind=IncidentKind.POINT
            ).values_list("point_latitude", "point_longitude", "model", "contract_sha256")
            if lat is not None and lon is not None
        )
        if endpoints
        else frozenset()
    )
    return BackgroundAllowance(frozenset(endpoints), refused, store_since)
