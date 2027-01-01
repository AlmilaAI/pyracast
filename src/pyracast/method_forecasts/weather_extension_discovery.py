import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.db import OperationalError, transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Greatest
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.hosted_weather.models import (
    HostedRun,
    WeatherDiscoveryCursor,
    WeatherExtensionSpan,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherHistorySettings,
    WeatherPointSpend,
)
from pyracast.hosted_weather.plan import (
    DAY,
    FIXED_THROUGH,
    SINGLE_RUNS_FROM,
    interval_plan,
    only_in_our_copy,
)
from pyracast.hosted_weather.points import coordinate_decimal, coordinate_decimal_sql
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.past_start import first_day_with_weather
from pyracast.regions.models import (
    LocationChangeStatus,
    RegionLocationChangeRequest,
    approved_at_current_revision,
)
from pyracast.update_clock import QUALIFIED_ZONES

from .background_admission import QuietCheck, quiet_for_planning
from .weather_extension_budget import ordinary_work_ready
from .weather_history_eligibility import HistorySite, history_site
from .weather_history_state import PointFields, active_feeds, lock_history_plant

type Span = tuple[date, date]
BATCH = 20
logger = logging.getLogger(__name__)
_failures = Deferrals(BACK_OFF)


def union_spans(spans: Iterable[Span]) -> tuple[Span, ...]:
    result: list[Span] = []
    for first, end in sorted(spans):
        if first >= end:
            continue
        if result and first <= result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((first, end))
    return tuple(result)


@dataclass(frozen=True)
class SiteIntervalResult:
    point: PointFields
    spans: tuple[Span, ...]
    held_ambiguous: int


def site_intervals(plant: Plant, site: HistorySite) -> SiteIntervalResult:
    point = PointFields(
        latitude=coordinate_decimal(site.point.latitude),
        longitude=coordinate_decimal(site.point.longitude),
        mode=Mode.PAID,
    )
    move = (
        RegionLocationChangeRequest.objects.filter(
            region_id=plant.region_id, status=LocationChangeStatus.APPROVED
        )
        .order_by("-reviewed_at")
        .first()
    )
    first = site.first
    if move and move.reviewed_at:
        first = max(first, move.reviewed_at.astimezone(site.zone).date() + DAY)
    elif (
        PlantMethodFacts.objects.filter(plant=plant)
        .alias(
            cell_lat=coordinate_decimal_sql("latitude"),
            cell_lon=coordinate_decimal_sql("longitude"),
        )
        .exclude(cell_lat=point["latitude"], cell_lon=point["longitude"])
        .exists()
    ):
        first = site.today
    return SiteIntervalResult(
        point,
        union_spans([(first, site.today)]),
        max(0, (min(first, site.today) - site.first).days),
    )


def applicable_site_intervals(plant: Plant, now: datetime) -> SiteIntervalResult | None:
    site = history_site(plant, now)
    return site_intervals(plant, site) if site else None


def admitted_spans(point: PointFields) -> tuple[Span, ...]:
    return tuple(
        WeatherExtensionSpan.objects.filter(**point)
        .order_by("first_day")
        .values_list("first_day", "until_day")
    )


def _entry_is_short_until() -> date:
    """Before named runs an entry asks for what is learnt alone, not for all that a past day
    reads. That counts once those days are calculated."""
    return FIXED_THROUGH if first_day_with_weather() < FIXED_THROUGH else date.min


def before_the_entry(feed: WeatherFeed, spans: Iterable[Span]) -> tuple[Span, ...]:
    """Of the spans, the days for which the point's entry did not ask for all weather."""
    end = max(feed.entry_first_day, _entry_is_short_until())
    return union_spans((first, min(until, end)) for first, until in spans)


def _ended_without_our_copy(
    point: PointFields, zone: ZoneInfo, spans: Iterable[Span], now: datetime
) -> bool:
    """Whether an earlier release, which does not know those runs, called the point complete."""
    return (
        first_day_with_weather() < FIXED_THROUGH
        and any(
            only_in_our_copy(item)
            for first, until in spans
            for item in interval_plan(first, until, zone, now)
        )
        and not HostedRun.objects.filter(
            **point, kind="single_run", first_hour__lt=SINGLE_RUNS_FROM
        ).exists()
    )


@transaction.atomic
def admit_extension_spans(
    point: PointFields, spans: Iterable[Span], now: datetime, *, nowait: bool = False
) -> bool:
    feed = active_feeds().select_for_update(nowait=nowait).filter(**point).first()
    if not feed:
        return False
    additions = before_the_entry(feed, spans)
    if not additions:
        return False
    spend = WeatherPointSpend.objects.select_for_update(nowait=nowait).get(**point)
    rows = (
        WeatherExtensionSpan.objects.select_for_update(nowait=nowait)
        .filter(**point)
        .order_by("first_day")
    )
    previous = tuple(rows.values_list("first_day", "until_day"))
    merged = union_spans((*previous, *additions))
    if previous == merged and not (
        spend.extension_complete_at
        and _ended_without_our_copy(point, ZoneInfo(feed.timezone), merged, now)
    ):
        return False
    rows.delete()
    WeatherExtensionSpan.objects.bulk_create(
        [
            WeatherExtensionSpan(**point, first_day=a, until_day=b, admitted_at=now)
            for a, b in merged
        ]
    )
    spend.extension_revision += 1
    spend.extension_complete_at = None
    if spend.extension_status == WeatherExtensionStatus.ACTIVE:
        spend.extension_next_work_at = now
    spend.save(
        update_fields=("extension_revision", "extension_complete_at", "extension_next_work_at")
    )
    return True


def admit_plant(plant: Plant, now: datetime, *, nowait: bool = False) -> None:
    if plant.region.tenant.is_internal:
        return
    if result := applicable_site_intervals(plant, now):
        admit_extension_spans(result.point, result.spans, now, nowait=nowait)


def discover_weather_extensions(
    now: datetime, *, is_quiet: QuietCheck = quiet_for_planning
) -> None:
    feed = active_feeds().filter(
        latitude=coordinate_decimal_sql(OuterRef("region__latitude")),
        longitude=coordinate_decimal_sql(OuterRef("region__longitude")),
    )
    earlier = PlantMethodFacts.objects.filter(
        plant_id=OuterRef("pk"), history_from__lt=OuterRef("opening")
    )
    candidates = (
        Plant.objects.active()
        .filter(
            approved_at_current_revision("region__"),
            region__timezone__in=QUALIFIED_ZONES,
            current_configuration__region_revision=F("region__revision"),
            current_configuration__timezone=F("region__timezone"),
        )
        .exclude(pk__in=_failures.active(now))
        .alias(
            opening=Greatest(Subquery(feed.values("entry_first_day")[:1]), _entry_is_short_until())
        )
        .filter(
            Exists(earlier)
            | Q(
                created_at__lt=Subquery(feed.values("opened_at")[:1]),
                region__approved_at__lt=Subquery(feed.values("opened_at")[:1]),
            )
        )
        .order_by("pk")
        .values_list("pk", "region__tenant_id", "region_id")
    )
    last = (
        WeatherDiscoveryCursor.objects.filter(pk=1).values_list("last_key", flat=True).first() or 0
    )
    batch = list(candidates.filter(pk__gt=last)[:BATCH])
    if last and len(batch) < BATCH:
        batch.extend(candidates.filter(pk__lte=last)[: BATCH - len(batch)])
    if not batch or ordinary_work_ready(
        max(now, timezone.now()), WeatherHistorySettings.objects.get(pk=1)
    ):
        return

    def ready() -> Iterator[tuple[int, int, int, datetime]]:
        for pk, tenant, region in batch:
            sampled = max(now, timezone.now())
            if not is_quiet(sampled):
                break
            yield pk, tenant, region, sampled
            WeatherDiscoveryCursor.objects.update_or_create(pk=1, defaults={"last_key": pk})

    def visit(candidate: tuple[int, int, int, datetime]) -> None:
        pk, tenant, region, sampled = candidate
        try:
            with transaction.atomic():
                plant = lock_history_plant(tenant, region, pk, nowait=True)
                if plant:
                    admit_plant(plant, sampled, nowait=True)
        except OperationalError as exc:
            if not isinstance(exc.__cause__, LockNotAvailable):
                raise

    isolate(
        ready(),
        visit,
        logger=logger,
        event="weather_extension_discovery_failed",
        name=lambda row: str(row[0]),
        back_off=lambda row: _failures.defer(row[0], now),
    )
