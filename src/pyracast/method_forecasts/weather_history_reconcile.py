import logging
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from functools import partial

from django.contrib.postgres.expressions import ArraySubquery
from django.db import OperationalError, transaction
from django.db.models import (
    BooleanField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
)
from django.db.models.functions import TruncDate
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.accounts.fairness import advance_discovery_cursor, read_discovery_cursor
from pyracast.background.failures import BACK_OFF, Deferrals, isolate, run_steps
from pyracast.background.lease import holding, release
from pyracast.forecast_method.availability import published_at
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.coordination import sweep_expired_weather_claims as sweep
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    HostedRun,
    HostedRunRecheck,
    MorningOpportunity,
    MorningOpportunityStatus,
    RecheckCause,
    WeatherExtensionDay,
    WeatherExtensionDayStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.plan import (
    DAY,
    FIXED_PURCHASE_KINDS,
    NAMED_RUN_LOOKBACK,
    SINGLE_RUNS_FROM,
    HistoryItem,
    forward_boundary,
    forward_published_items,
)
from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.hosted_weather.selection import active_contracts
from pyracast.hosted_weather.store import reconcile_pending_availability
from pyracast.openmeteo.access import Mode
from pyracast.plants.layout import served_plant_ids
from pyracast.plants.models import Plant
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import QUALIFIED_ZONES, morning_of

from .background_admission import CycleAdmission, QuietCheck, quiet_for_planning
from .gate import gate_run
from .weather_extension_discovery import discover_weather_extensions
from .weather_extension_planning import refresh_extension_progress
from .weather_feed_planning import refresh_progress
from .weather_feeds import (
    active_feeds,
    current_point_feeds,
    ensure_weather_feed,
    qualifying_feed_site,
)
from .weather_history_attempts import pending_attempt, reconcile_pending_feed_attempt
from .weather_history_spending import month_start
from .weather_history_state import lock_history_plant
from .weather_resumption import passing_stop_exists, resume_stopped_weather

logger = logging.getLogger(__name__)
BATCH = 20
# Progress reads a feed's whole history, and mails wait for the cycle; a delivery refreshes its own
# feed.
PROGRESS_BATCH = 5
# A morning buys the runs of its own day and of the day before.
RECENT_RUNS = 3 * DAY


def reconcile_weather_availability(*, clock: Callable[[], datetime] | None = None) -> int:
    published = reconcile_pending_availability(clock=clock)
    if published:
        # These runs may be of any age, and `_pending_bases` watches the recent ones.
        _reckoned.clear()
    return published


def sweep_expired_weather_claims() -> None:
    affected = sweep()
    if affected:
        now = timezone.now()
        for latitude, longitude, mode in affected:
            active_feeds().filter(
                latitude=latitude, longitude=longitude, mode=mode, status=WeatherFeedStatus.ACTIVE
            ).update(next_work_at=now, next_work_tier=0)


def _eligible_plants() -> QuerySet[Plant]:
    candidates = Plant.objects.active().filter(
        approved_at_current_revision("region__"),
        region__timezone__in=QUALIFIED_ZONES,
        region__tenant__is_internal=False,
        current_configuration__region_revision=F("region__revision"),
        current_configuration__timezone=F("region__timezone"),
    )
    return candidates.alias(
        request_latitude=coordinate_decimal_sql("region__latitude"),
        request_longitude=coordinate_decimal_sql("region__longitude"),
    ).filter(
        ~Exists(
            active_feeds().filter(
                latitude=OuterRef("request_latitude"), longitude=OuterRef("request_longitude")
            )
        )
    )


def _served_candidates(batch: list[int]) -> set[int]:
    return set(served_plant_ids(_eligible_plants().filter(pk__in=batch)))


def _due_rechecks(now: datetime) -> QuerySet[HostedRunRecheck]:
    """The rechecks of the feed in the outer query whose time has come."""
    # A fixed UTC day also serves the following local day in the qualified zone.
    return HostedRunRecheck.objects.alias(day=TruncDate("first_hour", tzinfo=UTC)).filter(
        active_contracts(Mode.PAID, ""),
        Q(kind__in=FIXED_PURCHASE_KINDS, day__gte=OuterRef("entry_first_day") - DAY)
        | Q(
            kind="single_run",
            first_hour__gte=SINGLE_RUNS_FROM,
            day__gte=OuterRef("entry_first_day") - NAMED_RUN_LOOKBACK,
        ),
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=Mode.PAID,
        due_at__lte=now,
    )


def _earlier_days_wait(now: datetime) -> Exists:
    unsettled = WeatherExtensionDay.objects.filter(
        latitude=OuterRef("latitude"), longitude=OuterRef("longitude"), mode=OuterRef("mode")
    ).exclude(
        status__in=(WeatherExtensionDayStatus.RESOLVED, WeatherExtensionDayStatus.PERMANENT_GAP)
    )
    return Exists(
        WeatherPointSpend.objects.filter(
            Q(extension_next_work_at__lte=now)
            | Q(extension_limit_reached=True)
            | Q(extension_monthly_blocked_month__isnull=False)
            | Q(extension_repair_limit_month__isnull=False)
            | Exists(unsettled),
            latitude=OuterRef("latitude"),
            longitude=OuterRef("longitude"),
            mode=OuterRef("mode"),
            extension_revision__gt=0,
            extension_complete_at__isnull=True,
        )
    )


def _pending(now: datetime) -> QuerySet[WeatherFeed]:
    reference = morning_of(now)
    last_gate = max(published_at(member, gate_run(member, reference)) for member in Member)
    collected = MorningOpportunity.objects.filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=OuterRef("mode"),
        feed_contract_sha256=OuterRef("contract_sha256"),
        reference_at=reference,
        status=MorningOpportunityStatus.SEALED,
    )
    rechecks = _due_rechecks(now)
    return (
        active_feeds()
        .exclude(holding(WeatherFeedStatus.COLLECTING, now))
        .filter(
            _earlier_days_wait(now)
            | Q(entry_complete_at__isnull=True)
            | Q(recent_entry_complete_at__isnull=True)
            | Q(entry_limit_reached=True)
            | Q(pending_attempt_token__isnull=False)
            | Q(forward_cursor__lt=forward_boundary(now)[0])
            | (Q(forward_cursor__lt=last_gate) & Exists(collected))
            | Q(repair_limit_month__lt=month_start(now))
            | (
                Q(repair_limit_month=month_start(now))
                & ~Exists(rechecks.exclude(cause=RecheckCause.YOUNG_DEFERRAL))
            )
            | (
                Q(status=WeatherFeedStatus.ACTIVE)
                & (Q(next_work_at__gt=now) | Q(next_work_at__isnull=True))
                & (
                    (Q(repair_limit_month__isnull=True) & Exists(rechecks))
                    | Exists(rechecks.filter(cause=RecheckCause.YOUNG_DEFERRAL))
                )
            )
        )
    )


type Basis = tuple[tuple[tuple[datetime, HistoryItem], ...], date, Mapping[str, object]]
# What the progress of each feed was last reckoned from, while its next work lies ahead.
# Process-local: after a restart every feed is reckoned once more.
_reckoned: dict[int, Basis] = {}


def _pending_bases(now: datetime) -> dict[int, Basis | None]:
    """All that can move the progress of a pending feed before its next work is due: its own row,
    the call limits, a named run published or a month begun, a recheck come due, and a run that a
    morning bought at its point. None for a feed that has work now."""
    limits = WeatherHistorySettings.objects.filter(pk=1)
    bought = HostedRun.objects.filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=OuterRef("mode"),
        first_hour__gte=now - RECENT_RUNS,
        availability__available_at__lte=now,
    )
    can_rest = Q(
        ~_earlier_days_wait(now),
        Q(next_work_at__gt=now) | Q(next_work_at__isnull=True),
        pending_attempt_token__isnull=True,
    )
    rows = (
        _pending(now)
        .annotate(
            can_rest=ExpressionWrapper(can_rest, output_field=BooleanField()),
            entry_calls_limit=Subquery(limits.values("calls_per_point_entry")),
            repair_calls_limit=Subquery(limits.values("calls_per_point_repair_month")),
            due_rechecks=ArraySubquery(_due_rechecks(now).order_by("pk").values("pk")),
            bought_runs=ArraySubquery(bought.order_by("pk").values("pk")),
        )
        .values()
    )
    newest = forward_published_items(now - DAY, now)[-1:]
    return {row["id"]: (newest, month_start(now), row) if row["can_rest"] else None for row in rows}


def _refresh_pending(now: datetime, is_quiet: QuietCheck) -> None:
    bases = _pending_bases(now)
    resting = {pk: basis for pk, basis in bases.items() if basis is not None}
    for pk in _reckoned.keys() - resting.keys():
        del _reckoned[pk]
    moved = [pk for pk, basis in bases.items() if basis is None or _reckoned.get(pk) != basis]
    if not moved:
        return

    def progress(pk: int, sampled: datetime) -> None:
        _progress(pk, sampled)
        if pk in resting:
            _reckoned[pk] = resting[pk]

    _progress_checks.visit(WeatherFeed.objects.filter(pk__in=moved), progress, now, is_quiet)


@transaction.atomic
def _open(plant_id: int, now: datetime, is_quiet: QuietCheck = quiet_for_planning) -> None:
    scope = Plant.objects.filter(pk=plant_id).values_list("region__tenant_id", "region_id").first()
    if scope is None:
        return
    plant = lock_history_plant(*scope, plant_id, nowait=True)
    if plant and qualifying_feed_site(plant, now) and is_quiet(max(now, timezone.now())):
        region = plant.region
        ensure_weather_feed(
            region.latitude,
            region.longitude,
            region.timezone,
            now,
            nowait=True,
            defer_entry_count=True,
        )


@transaction.atomic
def _rollover(pk: int, now: datetime) -> None:
    old = WeatherFeed.objects.get(pk=pk)
    ensure_weather_feed(
        float(old.latitude),
        float(old.longitude),
        old.timezone,
        now,
        nowait=True,
        defer_entry_count=True,
    )


@transaction.atomic
def _close(pk: int, now: datetime) -> int | None:
    feed = (
        active_feeds()
        .select_for_update(nowait=True)
        .filter(pk=pk)
        .exclude(holding(WeatherFeedStatus.COLLECTING, now))
        .first()
    )
    if feed is None:
        return None
    if previous := pending_attempt(feed):
        if previous.status in ACTIVE_CLAIMS:
            return previous.pk if previous.claim_expires_at <= now else None
        reconcile_pending_feed_attempt(feed, previous, nowait=True)
    if feed.status == WeatherFeedStatus.COLLECTING:
        release(feed)
        feed.status = WeatherFeedStatus.ACTIVE
        feed.dispatched_at = None
    refresh_progress(feed, now)
    feed.save()
    refresh_extension_progress(feed, now)
    return None


def _progress(pk: int, now: datetime) -> None:
    if expired := _close(pk, now):
        expire_weather_claim(expired, clock=lambda: max(now, timezone.now()))
        _close(pk, max(now, timezone.now()))


class _Rotation:
    def __init__(self, scope: str = "weather_admissions", most: int = BATCH) -> None:
        self.scope = "reconcile:" + scope
        self.most = most
        self.failures = Deferrals(BACK_OFF)

    @property
    def last(self) -> int:
        return read_discovery_cursor(self.scope)

    def visit(
        self,
        rows: QuerySet[WeatherFeed] | QuerySet[Plant],
        step: Callable[[int, datetime], None],
        now: datetime,
        is_quiet: QuietCheck,
    ) -> None:
        ids = (
            rows.exclude(pk__in=self.failures.active(now))
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        last = self.last
        size = min(self.most, BATCH)
        batch = list(ids.filter(pk__gt=last)[:size])
        if last and len(batch) < size:
            batch.extend(ids.filter(pk__lte=last)[: size - len(batch)])

        served = _served_candidates(batch) if rows.model is Plant else None
        visited = None

        def visit_one(pk: int) -> None:
            nonlocal visited
            sampled = max(now, timezone.now())
            if not is_quiet(sampled):
                return
            visited = pk
            if served is not None and pk not in served:
                return
            try:
                step(pk, sampled)
            except OperationalError as error:
                if not isinstance(error.__cause__, LockNotAvailable):
                    raise

        try:
            isolate(
                batch,
                visit_one,
                logger=logger,
                event="weather_feed_reconcile_failed",
                name=str,
                back_off=lambda pk: self.failures.defer(pk, now),
            )
        finally:
            if visited is not None:
                advance_discovery_cursor(self.scope, visited, now)


_rollovers = _Rotation("weather_rollovers")
_admissions = _Rotation()
_progress_checks = _Rotation("weather_progress", PROGRESS_BATCH)
EARLIER_DAYS_SEARCH = 0
_earlier_days_searches = Deferrals(timedelta(minutes=10))


def _search_earlier_days(now: datetime, is_quiet: QuietCheck) -> None:
    if _earlier_days_searches.active(now):
        return
    discover_weather_extensions(now, is_quiet=is_quiet)
    _earlier_days_searches.defer(EARLIER_DAYS_SEARCH, now)


def _service_state(now: datetime) -> tuple[bool, bool, bool]:
    """Whether a rate limit passed, stale satellite charges remain, or a stop waits."""
    cutoff = now.timestamp() - 86400
    rows = WeatherService.objects.annotate(stopped=passing_stop_exists()).values_list(
        "rate_limited_until", "free_satellite_charges", "stopped"
    )
    services = list(rows)
    return (
        any(until is not None and until <= now for until, _, _ in services),
        any(any(entry["at"] <= cutoff for entry in charges) for _, charges, _ in services),
        any(stopped for _, _, stopped in services),
    )


def _prune_free_satellite_charges(now: datetime) -> None:
    cutoff = now.timestamp() - 86400
    with transaction.atomic():
        free = WeatherService.objects.select_for_update().filter(mode=Mode.FREE).first()
        if free is None:
            return
        kept = [entry for entry in free.free_satellite_charges if entry["at"] > cutoff]
        if len(kept) != len(free.free_satellite_charges):
            free.free_satellite_charges = kept
            free.save(update_fields=["free_satellite_charges"])


def reconcile_weather_feeds(
    now: datetime,
    *,
    admission: CycleAdmission | None = None,
) -> None:
    sampled = max(now, timezone.now())
    limit_passed, stale_charges, stop_waits = _service_state(sampled)
    if limit_passed:
        WeatherService.objects.filter(rate_limited_until__lte=sampled).update(
            rate_limited_until=None
        )
    if stale_charges:
        _prune_free_satellite_charges(sampled)
    is_quiet = quiet_for_planning if admission is None else admission.quiet_for_planning
    if not is_quiet(sampled):
        return
    outdated = current_point_feeds().exclude(contract_sha256=feed_contract_sha256(Mode.PAID))
    resumption = (("resumption", partial(resume_stopped_weather, sampled)),) if stop_waits else ()
    run_steps(
        (
            *resumption,
            ("earlier_days_search", partial(_search_earlier_days, now, is_quiet)),
            ("rollovers", partial(_rollovers.visit, outdated, _rollover, now, is_quiet)),
            (
                "admissions",
                partial(
                    _admissions.visit,
                    _eligible_plants(),
                    partial(_open, is_quiet=is_quiet),
                    now,
                    is_quiet,
                ),
            ),
            ("progress", partial(_refresh_pending, now, is_quiet)),
        ),
        logger=logger,
        phase="weather_feeds",
    )
