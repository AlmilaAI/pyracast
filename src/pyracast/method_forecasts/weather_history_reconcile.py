import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from django.db import OperationalError, transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Q, QuerySet, Sum
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError, isolate
from pyracast.background.lease import holding, release
from pyracast.hosted_weather.coordination import (
    expire_weather_claim,
)
from pyracast.hosted_weather.coordination import (
    sweep_expired_weather_claims as sweep,
)
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    OPEN_WEATHER_HISTORY_STATUSES,
    WEATHER_HISTORY_LATEST_FIRST,
    HostedRun,
    HostedRunRecheck,
    WeatherHistoryLoad,
    WeatherHistoryStatus,
)
from pyracast.hosted_weather.plan import history_horizon, publication_boundary
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.store import reconcile_pending_availability
from pyracast.irradiance import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.plants.layout import served_plant_ids
from pyracast.plants.models import Plant, ProductionImportJob
from pyracast.plants.models import ProductionImportJobStatus as ImportStatus
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import QUALIFIED_ZONES

from .background_admission import quiet_for_planning
from .weather_history_attempts import pending_attempt, reconcile_pending_load_attempt
from .weather_history_eligibility import (
    HistorySite,
    MeterEvidence,
    history_site,
    memoized_manual_days,
    meter_evidence,
)
from .weather_history_planning import (
    WeatherHistoryQuote,
    WeatherScope,
    delivery_items,
    delivery_scope,
    quote_scope,
    remaining_work,
)
from .weather_history_state import cancel_load, lock_history_plant

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _NoWork:
    site: HistorySite
    meter: MeterEvidence
    last_acquisition: dict[str, object] | None
    reconsider_at: datetime


@dataclass(frozen=True, slots=True)
class _PlantIdentity:
    plant_id: int
    region_id: int
    tenant_id: int


class _Planner:
    def __init__(self) -> None:
        self.last_plant_id = 0
        self.last_load_id = 0
        self.no_work: dict[int, _NoWork] = {}
        self.failures = Deferrals(BACK_OFF)

    def candidate(self, now: datetime) -> _PlantIdentity | None:
        importing = ProductionImportJob.objects.filter(
            status__in=(ImportStatus.QUEUED, ImportStatus.WRITING)
        )
        eligible = _eligible_plants().exclude(pk__in=importing.values("plant_id"))
        active = set(eligible.filter(pk__in=self.no_work).values_list("pk", flat=True))
        self.no_work = {
            pk: decision
            for pk, decision in self.no_work.items()
            if pk in active and decision.reconsider_at > now
        }
        pending = (
            eligible.filter(~Exists(_open_loads().filter(plant_id=OuterRef("pk"))))
            .exclude(pk__in=self.failures.active(now))
            .order_by("pk")
            .values_list("pk", "region_id", "region__tenant_id")
        )
        selected = pending.filter(pk__gt=self.last_plant_id).first() or pending.first()
        if selected is None:
            return None
        self.last_plant_id = selected[0]
        return _PlantIdentity(*selected)

    def reconcile(self, candidate: _PlantIdentity, now: datetime) -> None:
        try:
            with transaction.atomic():
                plant = lock_history_plant(
                    candidate.tenant_id, candidate.region_id, candidate.plant_id, nowait=True
                )
                if plant is None or _open_loads().filter(plant=plant).exists():
                    return
                if ProductionImportJob.objects.filter(
                    plant=plant, status__in=(ImportStatus.QUEUED, ImportStatus.WRITING)
                ).exists():
                    return
                now = _fresh_time(now)
                if not quiet_for_planning(now) or (site := history_site(plant, now)) is None:
                    return
                meter = meter_evidence(plant, site, now)
                days = memoized_manual_days(plant, site, meter, now, remember=True) | meter.expected
                point = site.point
                lat, lon = coordinate_decimal(point.latitude), coordinate_decimal(point.longitude)
                last_acquisition = (
                    HostedRun.objects.filter(latitude=lat, longitude=lon, mode=Mode.PAID).aggregate(
                        published=Count(
                            "availability", filter=Q(availability__available_at__lte=now)
                        ),
                        last=Max("availability__run_id"),
                        latest=Max("availability__available_at"),
                        pending=Count(
                            "evidence",
                            filter=Q(availability__isnull=True)
                            | Q(availability__available_at__gt=now),
                        ),
                    )
                    if days
                    else None
                )
                if last_acquisition is not None:
                    last_acquisition.update(
                        HostedRunRecheck.objects.filter(
                            latitude=lat, longitude=lon, mode=Mode.PAID
                        ).aggregate(
                            generations=Sum("next_generation"),
                            active=Count("active_claim_token"),
                            validated=Sum("last_validated_generation"),
                            last_receipt=Max("recorded_at"),
                            last_delay=Max("retry_after_until"),
                        )
                    )
                previous = self.no_work.get(plant.pk)
                if previous is not None and (
                    previous.site,
                    previous.meter,
                    previous.last_acquisition,
                ) == (site, meter, last_acquisition):
                    return
                if not quiet_for_planning(_fresh_time(now)):
                    return
                plan = _plan_load(plant, WeatherScope(site, days), now)
                if isinstance(plan, WeatherHistoryLoad):
                    _inherit_trial_state(plan)
                    if quiet_for_planning(_fresh_time(now)):
                        plan.save()
                        self.no_work.pop(plant.pk, None)
                    return
                _, publication = publication_boundary(now)
                _, midnight = local_day_bounds(site.today, site.zone.key)
                reconsider_at = min(publication, midnight, plan.deferred_until or midnight)
                if last_acquisition and last_acquisition["pending"]:
                    reconsider_at = now
                self.no_work[plant.pk] = _NoWork(site, meter, last_acquisition, reconsider_at)
        except OperationalError as error:
            if not isinstance(error.__cause__, LockNotAvailable):
                raise
            return


_planner = _Planner()


def _plan_load(
    plant: Plant, scope: WeatherScope, now: datetime
) -> WeatherHistoryLoad | WeatherHistoryQuote:
    quote = quote_scope(scope, now)
    if not quote.keys or quote.first_day is None:
        return quote
    site = scope.site
    load = WeatherHistoryLoad(
        plant=plant,
        region_revision=site.revision,
        latitude=coordinate_decimal(site.point.latitude),
        longitude=coordinate_decimal(site.point.longitude),
        mode=Mode.PAID,
        first_day=quote.first_day,
        until=history_horizon(now),
        production_days=sorted(scope.days),
        planned=quote.planned,
        created_at=now,
    )
    if delivery_items(load, plant, now):
        return load
    quote = quote_scope(scope, now)
    if quote.keys:
        raise RuntimeError("The weather history quote disagrees with the pinned delivery.")
    return quote


def _inherit_trial_state(load: WeatherHistoryLoad) -> None:
    previous = (
        WeatherHistoryLoad.objects.filter(plant_id=load.plant_id)
        .order_by(*WEATHER_HISTORY_LATEST_FIRST)
        .only(
            "status",
            "region_revision",
            "latitude",
            "longitude",
            "mode",
            "no_data_count",
            "next_trial_at",
        )
        .first()
    )
    if previous is None or previous.status == WeatherHistoryStatus.CANCELLED:
        return
    if (previous.region_revision, previous.latitude, previous.longitude, previous.mode) == (
        load.region_revision,
        load.latitude,
        load.longitude,
        load.mode,
    ):
        load.no_data_count = previous.no_data_count
        load.next_trial_at = previous.next_trial_at


def _eligible_plants() -> QuerySet[Plant]:
    candidates = Plant.objects.active().filter(
        approved_at_current_revision("region__"),
        region__timezone__in=QUALIFIED_ZONES,
        current_configuration__region_revision=F("region__revision"),
    )
    return Plant.objects.filter(pk__in=served_plant_ids(candidates))


def _open_loads() -> QuerySet[WeatherHistoryLoad]:
    return WeatherHistoryLoad.objects.filter(status__in=OPEN_WEATHER_HISTORY_STATUSES)


def _fresh_time(now: datetime) -> datetime:
    return max(now, timezone.now())


def _cancel_invalid(load_id: int, scope: _PlantIdentity, now: datetime) -> None:
    with transaction.atomic():
        plant = lock_history_plant(scope.tenant_id, scope.region_id, scope.plant_id)
        if plant is None:
            return
        load = _open_loads().select_for_update().filter(pk=load_id, plant=plant).first()
        now = _fresh_time(now)
        if load is not None and delivery_scope(load, plant, now, remember_meter_days=True) is None:
            cancel_load(load, now)


def sweep_expired_weather_claims() -> None:
    affected = sweep()
    if affected:
        for pk, decision in tuple(_planner.no_work.items()):
            point = decision.site.point
            if (
                coordinate_decimal(point.latitude),
                coordinate_decimal(point.longitude),
                Mode.PAID,
            ) in affected:
                _planner.no_work.pop(pk, None)


@transaction.atomic
def _close_fulfilled(load_id: int, identity: _PlantIdentity, now: datetime) -> int | None:
    plant = lock_history_plant(
        identity.tenant_id, identity.region_id, identity.plant_id, nowait=True
    )
    if (
        plant is None
        or ProductionImportJob.objects.filter(
            plant=plant, status__in=(ImportStatus.QUEUED, ImportStatus.WRITING)
        ).exists()
    ):
        return None
    now = _fresh_time(now)
    load = (
        _open_loads()
        .exclude(holding(WeatherHistoryStatus.LOADING, now))
        .select_for_update(nowait=True)
        .filter(pk=load_id, plant=plant)
        .first()
    )
    if load is None:
        return None
    if previous := pending_attempt(load):
        if previous.status in ACTIVE_CLAIMS:
            return previous.pk if previous.claim_expires_at <= now else None
        reconcile_pending_load_attempt(load, previous)
    scope = delivery_scope(load, plant, now, remember_meter_days=True)
    if scope is None:
        cancel_load(load, now)
        return None
    if scope.days:
        work = remaining_work(scope, load, now, load.first_day)
        if not work.outstanding and not work.deferred_count:
            release(load)
            load.status = WeatherHistoryStatus.FINISHED
            load.stop_reason = ""
            load.failures = 0
            load.dispatched_at = None
            load.next_attempt_at = None
            load.finished_at = now
            load.save()
    return None


def _reconcile_open_loads(now: datetime, failed: set[int]) -> None:
    point = {field: OuterRef(field) for field in ("latitude", "longitude", "mode")}
    candidates = (
        _open_loads()
        .filter(
            Exists(HostedRun.objects.filter(**point))
            | Exists(HostedRunRecheck.objects.filter(**point))
        )
        .exclude(pk__in=failed)
        .exclude(holding(WeatherHistoryStatus.LOADING, now))
        .order_by("pk")
        .values_list("pk", "plant_id", "plant__region_id", "plant__region__tenant_id")
    )
    batch = list(candidates.filter(pk__gt=_planner.last_load_id)[:20]) or list(candidates[:20])

    def close(row: tuple[int, int, int, int]) -> None:
        pk, plant, region, tenant = row
        if not quiet_for_planning(_fresh_time(now)):
            return
        _planner.last_load_id = pk
        identity = _PlantIdentity(plant, region, tenant)
        try:
            if expired := _close_fulfilled(pk, identity, now):
                expire_weather_claim(expired, clock=lambda: _fresh_time(now))
                _close_fulfilled(pk, identity, now)
        except OperationalError as error:
            if not isinstance(error.__cause__, LockNotAvailable):
                raise

    isolate(
        batch,
        close,
        logger=logger,
        event="weather_history_close_failed",
        name=lambda row: str(row[0]),
        back_off=lambda _: None,
    )


def reconcile_weather_availability(
    _now: datetime | None = None, *, clock: Callable[[], datetime] | None = None
) -> int:
    return reconcile_pending_availability(clock=clock)


def reconcile_weather_history(now: datetime) -> None:
    open_loads = (
        _open_loads()
        .order_by("plant_id")
        .values_list("pk", "plant_id", "plant__region_id", "plant__region__tenant_id")
    )
    failures = 0
    failed: set[int] = set()
    try:
        isolate(
            list(open_loads),
            lambda row: _cancel_invalid(row[0], _PlantIdentity(*row[1:]), now),
            logger=logger,
            event="weather_history_cancel_failed",
            name=lambda row: str(row[0]),
            back_off=lambda row: failed.add(row[0]),
        )
    except ItemsFailedError as error:
        failures = error.count
    now = _fresh_time(now)
    if quiet_for_planning(now):
        try:
            _reconcile_open_loads(now, failed)
        except ItemsFailedError as error:
            failures += error.count
    if quiet_for_planning(now) and (candidate := _planner.candidate(now)) is not None:
        try:
            isolate(
                (candidate,),
                lambda item: _planner.reconcile(item, now),
                logger=logger,
                event="weather_history_plan_failed",
                name=lambda item: str(item.plant_id),
                back_off=lambda item: _planner.failures.defer(item.plant_id, now),
            )
        except ItemsFailedError as error:
            failures += error.count
    if failures:
        raise ItemsFailedError(failures)
