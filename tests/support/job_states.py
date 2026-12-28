import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from math import ceil
from typing import Any, Literal, NoReturn

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import Exists, F, OuterRef, Q

from pyracast import epias
from pyracast.background import clock as job_clock
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LEASE
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.epias import (
    BASE_URL,
    READ_KEYS,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasDay,
    EpiasError,
    EpiasPlant,
    EpiasPmsPlant,
    EpiasReading,
    EpiasScheduleUnit,
    OfficialKgupDay,
    SendEvent,
    _before,
)
from pyracast.metering import acquisition, official_schedules, period_store, periods
from pyracast.metering.collection_models import (
    CallKind,
    CollectionState,
    Coverage,
    MeterCollection,
    MeterIncident,
    MeterRequirement,
    MeterSubscription,
    MeterTransmission,
    Outcome,
    RequirementState,
    TransmissionState,
)
from pyracast.metering.directory_models import DirectoryHead, DirectoryScope
from pyracast.metering.directory_reconcile import feed_directory_fault
from pyracast.metering.market_controls import stop_official_resource
from pyracast.metering.market_priority import (
    DIRECTORY,
    DISCOVERY,
    FIRST_PLAN_TIME,
    METER,
    PLAN,
    PUBLICATION,
    ExtraLiveDue,
    delivery_days_open,
    due,
    due_directory_refreshes,
    due_requirements,
    history_allowed,
    history_paused,
    leading,
    provider_pause_ended,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSourceKind,
    MarketAccount,
    MeterEdition,
    MeterPublication,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterRequest,
    MeterSend,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_publication_models import ResourceState
from pyracast.metering.official_schedule_discovery import run_official_schedule_discovery
from pyracast.metering.official_schedule_policy import RETURN_PAUSES
from pyracast.metering.official_schedule_runtime import (
    _available,
    run_official_schedule_job,
)
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    revoke_official_schedule,
)
from pyracast.metering.period_store import PlatformMeterStore, Receipt
from pyracast.metering.requirements import (
    fully_withdrawn_editions_for_feed,
    open_meter_incidents,
)
from pyracast.metering.subscriptions import private_start
from pyracast.plants.models import MeasurementBasis
from tests.support.meter_acquisition import Fetcher, FixtureMeter, ProductionAdmission
from tests.support.official_schedule_jobs import JobProvider

type MarketWork = tuple[str, int]

_DEFAULT_METER_ERROR = EpiasError("epias_request_failed", retryable=False)
_EXCLUDED_REPAIR_OUTCOMES = (Outcome.RATE_LIMITED, Outcome.MISSING, Outcome.REJECTED)


def _eligible_market_work(
    now: datetime,
    *,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> set[MarketWork]:
    del background_meter_id
    if history_paused(now):
        return set()
    allowed = history_allowed(now, extra_live_due=extra_live_due)
    meter_filter = Q() if allowed else Q(background=False)
    eligible: set[MarketWork] = {
        (METER, pk)
        for pk in due_requirements(now).filter(meter_filter).values_list("pk", flat=True)
    }

    plans = OfficialScheduleJob.objects.filter(due(now), delivery_days_open(now))
    if not allowed:
        plans = plans.exclude(mapping__plant__region__tenant__is_internal=True)
    if not allowed or due_requirements(now).filter(background=True).exists():
        plans = plans.filter(Q(retry_until__gt=now) | Q(recheck_requested_at__isnull=False))
    eligible.update((PLAN, pk) for pk in plans.values_list("pk", flat=True))

    discoveries = ScheduleDiscoveryJob.objects.filter(due(now))
    if not allowed:
        discoveries = discoveries.exclude(
            connection_revision__connection__plant__region__tenant__is_internal=True
        )
    eligible.update((DISCOVERY, pk) for pk in discoveries.values_list("pk", flat=True))

    publications = OfficialRequest.objects.filter(due(now), status="pending")
    if not allowed:
        publications = publications.filter(
            Q(purpose__in=("catalogue", "recheck")) | Q(purpose="daily", retry_until__gt=now)
        )
    eligible.update((PUBLICATION, pk) for pk in publications.values_list("pk", flat=True))

    if allowed:
        eligible.update(
            (DIRECTORY, pk) for pk in due_directory_refreshes(now).values_list("pk", flat=True)
        )
    return eligible


def _next_market_dispatch(
    now: datetime,
    *,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> MarketWork | None:
    del background_meter_id
    account = (
        MarketAccount.objects.filter(pk=1)
        .values_list("provider_pause_until", "lease_expires_at", "reserved_until")
        .first()
    )
    if account is not None and any(ts is not None and ts > now for ts in account):
        return None
    winner = leading(
        now,
        extra_live_due=extra_live_due,
    )
    if winner is None:
        return None
    return (winner.kind, winner.work_id)


def _prove_market_state(
    label: str,
    state: str,
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> None:
    state_name = str(state)
    eligible = _eligible_market_work(
        now,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    requested = set(competing)
    actual = _next_market_dispatch(
        now,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    bg_meters = {
        (METER, pk)
        for pk in due_requirements(now).filter(background=True).values_list("pk", flat=True)
    }
    tracks_bg = (
        background_meter_id is not None
        or bool(requested & bg_meters)
        or (expect_next is not None and expect_next in bg_meters)
    )
    if not tracks_bg:
        eligible = eligible - bg_meters
        if actual in bg_meters:
            actual = None
    if not requested:
        if eligible:
            raise AssertionError(
                f"{label} reached {state_name!r}, but unexpected competing market work is "
                f"eligible at {now.isoformat()}: {sorted(eligible)!r}"
            )
    elif not requested <= eligible:
        raise AssertionError(
            f"{label} reached {state_name!r}, but requested competing work "
            f"{sorted(requested - eligible)!r} is not eligible at {now.isoformat()}"
        )
    if actual != expect_next:
        raise AssertionError(
            f"{label} reached {state_name!r}, expected next dispatch {expect_next!r} "
            f"at {now.isoformat()}, got {actual!r}"
        )


def _default_meter_day(requirement: MeterRequirement, now: datetime) -> EpiasDay:
    period = requirement.period
    feed = period.collection
    settlement = feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
    plant = EpiasPlant(feed.provider_plant_id, feed.eic, "", "")
    days = (period.period_end - period.period_start).days + 1
    readings = tuple(
        EpiasReading(
            datetime.combine(
                period.period_start + timedelta(days=offset), time.min, tzinfo=TIMEZONE
            )
            + timedelta(hours=hour),
            f"{hour:02}:00",
            Decimal("1.5"),
            None,
        )
        for offset in range(days)
        for hour in range(24)
    )
    endpoint = "injection-quantity" if settlement else "realtime-generation"
    return EpiasDay(
        plant,
        period.period_start,
        readings,
        now,
        json.dumps({"items": [{"total": "1.5", "sun": None}]}),
        f"{BASE_URL}/{endpoint}",
        "settlement_injection" if settlement else "realtime_generation",
        period.period_end if settlement else None,
    )


@dataclass(frozen=True, slots=True)
class _FailingMeter:
    error: EpiasError

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float) -> EpiasDay:
        _before(deadline, send=SendEvent(EpiasCall.REALTIME_GENERATION, 1))
        raise self.error

    def fetch_settlement(
        self, plant: EpiasPlant, day: date, end: date, *, deadline: float, whole: bool = False
    ) -> EpiasDay:
        _before(deadline, send=SendEvent(EpiasCall.SETTLEMENT_INJECTION, 1))
        raise self.error


class _RefusalScheduleProvider(EpiasClient):
    def _forbid(self) -> NoReturn:
        raise AssertionError("supersede_official_schedule_job must never call the provider")

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self._forbid()

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        self._forbid()

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self._forbid()

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        self._forbid()

    def bulk_schedule_units(
        self,
        organization_ids: Sequence[int],
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        self._forbid()

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self._forbid()


class _MappingScheduleProvider(JobProvider):
    def __init__(
        self,
        *,
        plants: tuple[EpiasPmsPlant, ...],
        units_by_pms: Mapping[int, tuple[OfficialScheduleUnitInput, ...]],
        retrieved_at: datetime,
        available_hours: int = 24,
    ) -> None:
        super().__init__()
        self._plants = plants
        self._units_by_pms = {pms_id: tuple(items) for pms_id, items in units_by_pms.items()}
        self.known_units = tuple(unit for items in self._units_by_pms.values() for unit in items)
        self.retrieved_at = retrieved_at
        self.available_hours = available_hours

    def _catalog(self, organization_id: int) -> tuple[EpiasScheduleUnit, ...]:
        if self.catalog_error is not None:
            raise self.catalog_error
        return tuple(
            EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, "Verified solar block")
            for unit in self.known_units
            if unit.organization_id == organization_id
        )

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        self._record_call("plant_list", target_date)
        self.discovery_days.append(target_date)
        self.before_discovery()
        if self.catalog_error is not None:
            raise self.catalog_error
        return self._plants

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self._record_call("units_by_plant", target_date)
        units = self._units_by_pms.get(pms_plant_id, self.known_units)
        return tuple(
            EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, "Verified solar block")
            for unit in units
        )

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        self._record_call("organization_list", target_date)
        self.organization_lookups += 1
        return tuple(dict.fromkeys(unit.organization_id for unit in self.known_units))

    def bulk_schedule_units(
        self,
        organization_ids: Sequence[int],
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        self._record_call("unit_check", target_date)
        return tuple(
            (identifier, unit)
            for identifier in organization_ids
            for unit in self._catalog(identifier)
        )


def _schedule_provider_for_job(
    job: OfficialScheduleJob, *, now: datetime, available_hours: int = 24
) -> JobProvider:
    mapping = job.mapping
    units = tuple(
        OfficialScheduleUnitInput(u.organization_id, u.uevcb_id, u.uevcb_eic)
        for u in mapping.units.order_by("pk")
    )
    pms_id = mapping.pms_plant_id or 22
    return _MappingScheduleProvider(
        plants=(EpiasPmsPlant(pms_id, mapping.plant_eic or ""),),
        units_by_pms={pms_id: units},
        retrieved_at=now,
        available_hours=available_hours,
    )


def discovery_provider_for_revisions(
    revisions: Sequence[EpiasConnectionRevision], *, now: datetime
) -> JobProvider:
    plants = tuple(EpiasPmsPlant(rev.provider_plant_id, rev.eic) for rev in revisions)
    units_by_pms = {
        rev.provider_plant_id: (
            OfficialScheduleUnitInput(
                31, 10_000 + rev.connection.plant_id, f"40W{rev.connection.plant_id:012d}Z"
            ),
        )
        for rev in revisions
    }
    return _MappingScheduleProvider(
        plants=plants,
        units_by_pms=units_by_pms,
        retrieved_at=now,
    )


def cleanup_discovered_schedules(
    revisions: Sequence[EpiasConnectionRevision],
    *,
    actor: User,
    reason: str = "Clear unrelated official resource",
) -> None:
    for mapping in OfficialScheduleMapping.objects.filter(
        connection_revision__in=revisions, revoked_at__isnull=True
    ):
        assert revoke_official_schedule(mapping.pk, actor=actor)
    for resource in OfficialResource.objects.filter(state=ResourceState.ACTIVE):
        stop_official_resource(
            resource.pk,
            actor=actor,
            expected_revision=resource.revision,
            reason=reason,
        )


def _discovery_provider_for_job(job: ScheduleDiscoveryJob, *, now: datetime) -> JobProvider:
    return discovery_provider_for_revisions((job.connection_revision,), now=now)


def _complete_meter_requirement(
    requirement: MeterRequirement,
    *,
    now: datetime,
    fetch: Fetcher | None = None,
    admit_background: ProductionAdmission | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> MeterRequirement:
    req = MeterRequirement.objects.select_related("period__collection").get(pk=requirement.pk)
    if req.status != RequirementState.PENDING:
        raise AssertionError(
            f"MeterRequirement(pk={req.pk}) cannot transition to "
            f"{str(RequirementState.COMPLETE)!r} from {req.status!r}"
        )
    answer_fetch: Fetcher = (
        fetch if fetch is not None else lambda _plant, _day: _default_meter_day(req, now)
    )
    with pytest.MonkeyPatch.context() as patch:
        if period_store.store is None:
            patch.setattr(period_store, "store", PlatformMeterStore())
        patch.setattr(Clock, "elapsed", lambda _clock: 0.0)
        patch.setattr(epias, "time", vars(job_clock)["time"])
        patch.setattr(acquisition, "get_epias_client", lambda: FixtureMeter(answer_fetch))
        acquisition.acquire_meter_period(
            req.pk,
            now=now,
            extra_live_due=extra_live_due,
        )
    req.refresh_from_db()
    req.period.refresh_from_db()
    if (
        req.status != RequirementState.COMPLETE
        or req.lease_token is not None
        or req.lease_expires_at is not None
        or req.receipt_id is None
        or req.period.coverage_state != Coverage.COMPLETE
    ):
        raise AssertionError(
            f"MeterRequirement(pk={req.pk}) did not reach {str(RequirementState.COMPLETE)!r}: "
            f"status={req.status!r}, lease_token={req.lease_token!r}, "
            f"receipt_id={req.receipt_id!r}, coverage={req.period.coverage_state!r}"
        )
    return req


def _verify_unsent_expiry(req: MeterRequirement) -> None:
    req.refresh_from_db()
    has_qualifying = (
        MeterTransmission.objects.filter(
            requirement=req,
            call_kind=CallKind.PAGE,
            armed_at__isnull=False,
        )
        .exclude(outcome_code__in=_EXCLUDED_REPAIR_OUTCOMES)
        .exists()
    )
    if (
        req.status != RequirementState.FAILED
        or req.last_error != "retry_window_expired"
        or req.lease_token is not None
        or req.lease_expires_at is not None
        or has_qualifying
    ):
        raise AssertionError(
            f"MeterRequirement(pk={req.pk}) did not reach {str(RequirementState.FAILED)!r} via "
            f"unsent_expiry: status={req.status!r}, last_error={req.last_error!r}, "
            f"lease_token={req.lease_token!r}, qualifying_tx={has_qualifying!r}"
        )


def _fail_meter_requirement(
    requirement: MeterRequirement,
    *,
    now: datetime,
    mode: Literal["sent_failure", "unsent_expiry"] = "sent_failure",
    error: EpiasError | None = None,
    admit_background: ProductionAdmission | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> MeterRequirement:
    if mode == "unsent_expiry" and error is not None:
        raise ValueError("error cannot be provided when mode='unsent_expiry'")
    req = MeterRequirement.objects.select_related("period__collection").get(pk=requirement.pk)
    if req.status != RequirementState.PENDING:
        raise AssertionError(
            f"MeterRequirement(pk={req.pk}) cannot transition to {str(RequirementState.FAILED)!r} "
            f"from {req.status!r}"
        )
    if mode == "unsent_expiry":
        if req.retry_until is None or now < req.retry_until:
            raise AssertionError(
                f"MeterRequirement(pk={req.pk}) cannot reach {str(RequirementState.FAILED)!r} via "
                f"unsent_expiry at {now.isoformat()}: retry_until={req.retry_until!r}"
            )
        acquisition.expire_requirements(now)
        _verify_unsent_expiry(req)
        return req

    failure = error if error is not None else _DEFAULT_METER_ERROR
    with pytest.MonkeyPatch.context() as patch:
        if period_store.store is None:
            patch.setattr(period_store, "store", PlatformMeterStore())
        patch.setattr(Clock, "elapsed", lambda _clock: 0.0)
        patch.setattr(epias, "time", vars(job_clock)["time"])
        patch.setattr(acquisition, "get_epias_client", lambda: _FailingMeter(failure))
        acquisition.acquire_meter_period(
            req.pk,
            now=now,
            extra_live_due=extra_live_due,
        )
    req.refresh_from_db()
    has_settled_tx = MeterTransmission.objects.filter(
        requirement=req,
        generation=req.generation,
        status="settled",
    ).exists()
    if (
        req.status != RequirementState.FAILED
        or req.lease_token is not None
        or req.lease_expires_at is not None
        or not has_settled_tx
    ):
        raise AssertionError(
            f"MeterRequirement(pk={req.pk}) did not reach {str(RequirementState.FAILED)!r} via "
            f"sent_failure: status={req.status!r}, lease_token={req.lease_token!r}, "
            f"settled_tx={has_settled_tx!r}"
        )
    return req


def complete_meter_requirement(
    requirement: MeterRequirement,
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    fetch: Fetcher | None = None,
    admit_background: ProductionAdmission | None = None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> MeterRequirement:
    req = _complete_meter_requirement(
        requirement,
        now=now,
        fetch=fetch,
        admit_background=admit_background,
        extra_live_due=extra_live_due,
    )
    _prove_market_state(
        f"MeterRequirement(pk={req.pk})",
        RequirementState.COMPLETE,
        now=now,
        competing=competing,
        expect_next=expect_next,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    return req


def _drain_meter_requirements(
    requirements: Iterable[MeterRequirement],
    *,
    target_state: str,
    now: datetime,
    extra_live_due: ExtraLiveDue | None,
    run_one: Callable[[MeterRequirement], MeterRequirement],
) -> list[MeterRequirement]:
    state_name = str(target_state)
    targets = list(requirements)
    by_id = {req.pk: req for req in targets}
    remaining = set(by_id)
    results: dict[int, MeterRequirement] = {}
    with pytest.MonkeyPatch.context() as patch:
        if period_store.store is None:
            patch.setattr(period_store, "store", PlatformMeterStore())
        live = True
        while remaining:
            # Settling background work brings no live work at the same moment, and the claim itself
            # refuses a requirement that has to wait.
            winner = leading(now, extra_live_due=extra_live_due) if live else None
            if winner is not None and winner.priority < 5:
                if winner.kind != METER or winner.work_id not in remaining:
                    raise AssertionError(
                        f"Cannot reach {state_name!r} for MeterRequirements "
                        f"{sorted(remaining)!r}: blocked by higher-priority work "
                        f"{(winner.kind, winner.work_id)!r} at {now.isoformat()}"
                    )
                next_id = winner.work_id
            elif winner is not None and winner.kind == METER and winner.work_id in remaining:
                next_id = winner.work_id
            else:
                live = False
                bg_id = (
                    due_requirements(now)
                    .filter(pk__in=remaining, background=True)
                    .order_by("available_at", "pk")
                    .values_list("pk", flat=True)
                    .first()
                )
                if bg_id is None:
                    raise AssertionError(
                        f"Cannot reach {state_name!r}: remaining MeterRequirements "
                        f"{sorted(remaining)!r} are not claimable at {now.isoformat()}"
                    )
                next_id = bg_id
            settled = run_one(by_id[next_id])
            results[next_id] = settled
            remaining.remove(next_id)
    return [results[req.pk] for req in targets]


def _reconcile_bulk_projections(
    reqs: Sequence[MeterRequirement],
    now: datetime,
) -> None:
    reqs_by_feed: dict[int, list[MeterRequirement]] = defaultdict(list)
    for req in reqs:
        reqs_by_feed[req.period.collection_id].append(req)
    subs = list(
        MeterSubscription.objects.filter(
            collection_id__in=reqs_by_feed,
            active=True,
            connection__enabled=True,
            plant__current_configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
        )
        .select_related("plant__current_configuration", "collection", "connection")
        .order_by("pk")
    )
    if not subs:
        return
    withdrawn_by_feed: dict[int, set[int]] = {}
    for sub in subs:
        config = sub.plant.current_configuration
        assert config is not None
        link = sub.connection
        feed = sub.collection
        if feed.pk not in withdrawn_by_feed:
            withdrawn_by_feed[feed.pk] = fully_withdrawn_editions_for_feed(feed, now)
        excluded = withdrawn_by_feed[feed.pk]
        min_day = max(sub.entry_floor_day, private_start(sub, config).astimezone(TIMEZONE).date())
        sub_reqs = [
            req
            for req in reqs_by_feed[feed.pk]
            if req.period.period_end >= min_day
            and (req.receipt is None or req.receipt.edition_id not in excluded)
        ]
        if not sub_reqs:
            continue
        sub_req_ids = [req.pk for req in sub_reqs]
        existing = EpiasCollectionJob.objects.filter(
            subscription=sub,
            configuration=config,
            connection_revision=link.revision,
            requirement_id__in=sub_req_ids,
        )
        existing.filter(status="pending", attempts=0, available_at__lt=now).update(
            available_at=now, dispatched_at=None
        )
        existing.filter(status="superseded").update(
            status="pending", available_at=now, dispatched_at=None
        )
        covered_ids = set(
            existing.exclude(status="superseded").values_list("requirement_id", flat=True)
        )
        settlement = feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
        delivered_ids = set(
            MeterRequirement.objects.filter(pk__in=sub_req_ids)
            .filter(
                Exists(
                    EpiasCollectionJob.objects.filter(
                        target_date=OuterRef("period__period_start"),
                        provider_plant__id=feed.provider_plant_id,
                        provider_plant__eic=feed.eic,
                        period_end_day=OuterRef("period__period_end") if settlement else None,
                        subscription=sub,
                        configuration=config,
                        requirement_id=OuterRef("pk"),
                        status="succeeded",
                    )
                )
            )
            .values_list("pk", flat=True)
        )
        skip_ids = covered_ids | delivered_ids
        provider = {
            "id": feed.provider_plant_id,
            "eic": feed.eic,
            "name": link.name,
            "short_name": "",
        }
        to_create = [
            EpiasCollectionJob(
                subscription=sub,
                requirement=req,
                receipt_id=req.receipt_id,
                plant_id=link.plant_id,
                connection=link,
                connection_revision=link.revision,
                configuration=config,
                source_kind=feed.source_kind,
                target_date=req.period.period_start,
                period_end_day=req.period.period_end if settlement else None,
                scheduled_for=max(
                    req.available_at if req.publication_checks else req.scheduled_for,
                    config.created_at,
                    link.updated_at,
                ),
                available_at=now,
                background=req.background,
                retry_until=req.retry_until,
                provider_plant=provider,
            )
            for req in sorted(sub_reqs, key=lambda item: item.period.period_start, reverse=True)
            if req.pk not in skip_ids
        ]
        if to_create:
            EpiasCollectionJob.objects.bulk_create(to_create, ignore_conflicts=True)


_EMPTY_PAGES_SHA256 = periods._digest([])
_DEFAULT_RAW_ITEMS: list[dict[str, object]] = [{"total": "1.5", "sun": None}]
_DEFAULT_RAW_ITEMS_JSON = json.dumps(_DEFAULT_RAW_ITEMS, separators=(",", ":"))


@lru_cache(maxsize=2048)
def _default_edition_payload(period_start: date, period_end: date) -> tuple[str, str, int]:
    readings: list[dict[str, object]] = []
    days_meta: dict[str, dict[str, object]] = {}
    total_hours = 0
    for offset in range((period_end - period_start).days + 1):
        day = period_start + timedelta(days=offset)
        day_start = datetime.combine(day, time.min, TIMEZONE)
        for hour in range(24):
            start = day_start + timedelta(hours=hour)
            end = start + timedelta(hours=1)
            readings.append(
                {
                    "period_start": start.isoformat(),
                    "period_end": end.isoformat(),
                    "hour": f"{hour:02}:00",
                    "total_mwh": "1.5",
                    "sun_mwh": None,
                    "total_present": True,
                    "sun_present": False,
                    "echoed_identifier": None,
                }
            )
        days_meta[str(day)] = {"expected_hours": 24, "reported_hours": 24, "complete": True}
        total_hours += 24
    readings_json = json.dumps(readings, sort_keys=True, separators=(",", ":"))
    days_json = json.dumps(days_meta, separators=(",", ":"))
    return readings_json, days_json, total_hours


def _default_edition_digest(request: MeterRequest, readings_json: str) -> str:
    skeleton = json.dumps(
        {
            **periods._identity(request),
            "period_start": request.period_start.astimezone(UTC).isoformat(),
            "period_end": request.period_end.astimezone(UTC).isoformat(),
            "energy_unit": "MWh",
            "readings": "__READINGS__",
        },
        sort_keys=True,
        separators=(",", ":"),
    ).replace('"__READINGS__"', readings_json)
    return hashlib.sha256(skeleton.encode()).hexdigest()


type _EditionKey = tuple[str, str, str, int, datetime, datetime, str, str]


def seed_completed_meter_history(
    requirements: Iterable[MeterRequirement],
    *,
    now: datetime,
    fetch: Fetcher | None = None,
) -> list[MeterRequirement]:
    """Audited set-based bulk backdrop builder for completed meter history.

    Writes the complete production footprint of ``acquire_meter_period`` in bulk
    queries. Equivalence against real completion is pinned in
    ``tests/test_job_state_builders.py``.
    """
    targets = list(requirements)
    if not targets:
        return []
    req_ids = [req.pk for req in targets]
    loaded_by_id = {
        req.pk: req
        for req in MeterRequirement.objects.select_related("period__collection").filter(
            pk__in=req_ids
        )
    }
    reqs: list[MeterRequirement] = [loaded_by_id[pk] for pk in req_ids]
    seen_periods: set[int] = set()
    for req in reqs:
        if req.status != RequirementState.PENDING:
            raise AssertionError(
                f"MeterRequirement(pk={req.pk}) cannot transition to "
                f"{str(RequirementState.COMPLETE)!r} from {req.status!r}"
            )
        if req.period.collection.status != CollectionState.ACTIVE:
            raise AssertionError(
                f"MeterRequirement(pk={req.pk}) cannot transition to "
                f"{str(RequirementState.COMPLETE)!r}: collection status is "
                f"{req.period.collection.status!r}"
            )
        if req.period_id in seen_periods:
            raise AssertionError(f"Duplicate MeterPeriod(pk={req.period_id}) in bulk history seed")
        seen_periods.add(req.period_id)

    scopes = {
        DirectoryScope.SETTLEMENT
        if req.period.collection.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
        else DirectoryScope.REALTIME
        for req in reqs
    }
    heads = {
        head.scope: head.current_edition
        for head in DirectoryHead.objects.select_related("current_edition").filter(
            scope__in=scopes, current_edition__isnull=False
        )
        if head.current_edition is not None
    }
    dir_meta_by_feed: dict[int, tuple[str, datetime | None, str]] = {}
    for req in reqs:
        feed = req.period.collection
        if feed.pk in dir_meta_by_feed:
            continue
        scope = (
            DirectoryScope.SETTLEMENT
            if feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
            else DirectoryScope.REALTIME
        )
        edition = heads.get(scope)
        if edition is None:
            dir_meta_by_feed[feed.pk] = ("", None, "")
        else:
            fault = feed_directory_fault(edition, feed.eic, feed.provider_plant_id)
            if fault is not None:
                raise AssertionError(
                    f"MeterRequirement(pk={req.pk}) cannot transition to "
                    f"{str(RequirementState.COMPLETE)!r}: directory fault {str(fault)!r}"
                )
            dir_meta_by_feed[feed.pk] = (feed.eic, edition.acquired_at, f"edition:{edition.pk}")

    days_data: list[EpiasDay] | None = None
    if fetch is not None:
        days_data = []
        for req in reqs:
            period = req.period
            feed = period.collection
            plant = EpiasPlant(feed.provider_plant_id, feed.eic, "", "")
            data = fetch(plant, period.period_start)
            expected = ((period.period_end - period.period_start).days + 1) * 24
            supplied = sum(reading.total is not None for reading in data.readings)
            if supplied != expected:
                raise AssertionError(
                    f"MeterRequirement(pk={req.pk}) cannot reach "
                    f"{str(RequirementState.COMPLETE)!r} in bulk seed: "
                    f"supplied {supplied} of {expected} hours"
                )
            days_data.append(data)

    with transaction.atomic():
        account, _ = MarketAccount.objects.get_or_create(pk=1)
        account.last_call = ""
        account.last_call_status = ""
        account.kind = ""
        account.work_id = None
        account.lease_token = None
        account.lease_expires_at = None
        account.reserved_until = None
        account.save()

        bg_feed_ids = {req.period.collection_id for req in reqs if req.background}
        if bg_feed_ids:
            MeterCollection.objects.filter(pk__in=bg_feed_ids).update(last_served_at=now)

        request_objs: list[MeterRequest] = []
        for req in reqs:
            period = req.period
            feed = period.collection
            settlement = feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
            endpoint = "injection-quantity" if settlement else "realtime-generation"
            dir_eic, dir_matched_at, dir_edition_ref = dir_meta_by_feed[feed.pk]
            request_objs.append(
                MeterRequest(
                    request_uuid=uuid.uuid4(),
                    provider=feed.provider,
                    product=feed.source_kind,
                    market_zone=TIMEZONE.key,
                    endpoint=f"{BASE_URL}/{endpoint}",
                    provider_identifier=feed.provider_plant_id,
                    wire_start_day=period.period_start,
                    wire_end_day=period.period_end,
                    period_start=datetime.combine(
                        period.period_start, time.min, TIMEZONE
                    ).astimezone(UTC),
                    period_end=datetime.combine(
                        period.period_end + timedelta(days=1), time.min, TIMEZONE
                    ).astimezone(UTC),
                    normalization_contract=feed.contract_version,
                    eic=dir_eic,
                    directory_matched_at=dir_matched_at,
                    directory_edition_ref=dir_edition_ref,
                    requested_at=now,
                )
            )
        requests = MeterRequest.objects.bulk_create(request_objs)

        MeterSend.objects.bulk_create(
            [
                MeterSend(
                    request=request,
                    sequence=1,
                    call_kind=(
                        EpiasCall.SETTLEMENT_INJECTION
                        if req.period.collection.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
                        else EpiasCall.REALTIME_GENERATION
                    ),
                    page_number=1,
                    page_size=None,
                    started_at=now,
                )
                for req, request in zip(reqs, requests, strict=True)
            ]
        )

        edition_specs: list[
            tuple[
                _EditionKey,
                str,
                str,
                str,
                str,
                str,
                int,
                int,
                bool,
                datetime,
            ]
        ] = []
        if days_data is None:
            for req, request in zip(reqs, requests, strict=True):
                readings_json, days_json, total_hours = _default_edition_payload(
                    req.period.period_start, req.period.period_end
                )
                digest = _default_edition_digest(request, readings_json)
                ed_key = f"content:{digest}"
                nat_key: _EditionKey = (
                    request.provider,
                    request.product,
                    request.market_zone,
                    request.provider_identifier,
                    request.period_start,
                    request.period_end,
                    request.normalization_contract,
                    ed_key,
                )
                edition_specs.append(
                    (
                        nat_key,
                        "",
                        digest,
                        readings_json,
                        _DEFAULT_RAW_ITEMS_JSON,
                        days_json,
                        total_hours,
                        total_hours,
                        True,
                        now,
                    )
                )
        else:
            for request, data in zip(requests, days_data, strict=True):
                readings = [
                    periods._reading(row)
                    for row in sorted(data.readings, key=lambda r: r.period_start)
                ]
                keys = READ_KEYS[EpiasCall(request.product)]
                raw = [
                    {k: item[k] for k in keys if k in item}
                    for item in json.loads(data.raw_payload)["items"]
                ]
                digest = periods.edition_content_sha256(request, readings)
                revision = data.supplied_revision
                ed_key = f"supplied:{revision}" if revision else f"content:{digest}"
                nat_key = (
                    request.provider,
                    request.product,
                    request.market_zone,
                    request.provider_identifier,
                    request.period_start,
                    request.period_end,
                    request.normalization_contract,
                    ed_key,
                )
                cov = periods._coverage(request, data)
                edition_specs.append(
                    (
                        nat_key,
                        revision,
                        digest,
                        json.dumps(readings, separators=(",", ":")),
                        json.dumps(raw, separators=(",", ":")),
                        json.dumps(cov["day_completeness"], separators=(",", ":")),
                        int(cov["expected_hours"]),
                        int(cov["reported_hours"]),
                        bool(cov["period_complete"]),
                        data.collected_at,
                    )
                )

        existing_edition_ids: dict[_EditionKey, tuple[int, str]] = {}
        for row in MeterEdition.objects.filter(
            edition_key__in={spec[0][7] for spec in edition_specs},
            provider_identifier__in={spec[0][3] for spec in edition_specs},
        ).values_list(
            "id",
            "provider",
            "product",
            "market_zone",
            "provider_identifier",
            "period_start",
            "period_end",
            "normalization_contract",
            "edition_key",
            "content_sha256",
        ):
            existing_key: _EditionKey = (
                row[1],
                row[2],
                row[3],
                row[4],
                row[5],
                row[6],
                row[7],
                row[8],
            )
            existing_edition_ids[existing_key] = (row[0], row[9])

        new_edition_rows: list[
            tuple[
                _EditionKey,
                MeterRequest,
                str,
                str,
                str,
                str,
                str,
                int,
                int,
                bool,
                datetime,
            ]
        ] = []
        planned_digests: dict[_EditionKey, str] = {}
        for request, spec in zip(requests, edition_specs, strict=True):
            (
                nat_key,
                revision,
                digest,
                readings_json,
                raw_json,
                days_json,
                expected_hours,
                reported_hours,
                period_complete,
                first_acquired_at,
            ) = spec
            if nat_key in existing_edition_ids:
                if existing_edition_ids[nat_key][1] != digest:
                    raise AssertionError(
                        f"Conflicting supplied revision {revision!r} in bulk meter history seed"
                    )
                continue
            if nat_key in planned_digests:
                if planned_digests[nat_key] != digest:
                    raise AssertionError(
                        f"Conflicting supplied revision {revision!r} in bulk meter history seed"
                    )
                continue
            planned_digests[nat_key] = digest
            new_edition_rows.append(
                (
                    nat_key,
                    request,
                    revision,
                    digest,
                    readings_json,
                    raw_json,
                    days_json,
                    expected_hours,
                    reported_hours,
                    period_complete,
                    first_acquired_at,
                )
            )
        if new_edition_rows:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO metering_meteredition (
                        provider, product, market_zone, provider_identifier,
                        wire_start_day, wire_end_day, period_start, period_end,
                        normalization_contract, edition_key, supplied_revision,
                        content_sha256, energy_unit, readings, raw_items,
                        expected_hours, reported_hours, period_complete,
                        day_completeness, first_acquired_at
                    )
                    SELECT
                        provider, product, market_zone, provider_identifier,
                        wire_start_day, wire_end_day, period_start, period_end,
                        normalization_contract, edition_key, supplied_revision,
                        content_sha256, 'MWh', readings::jsonb, raw_items::jsonb,
                        expected_hours, reported_hours, period_complete,
                        day_completeness::jsonb, first_acquired_at
                    FROM unnest(
                        %s::text[], %s::text[], %s::text[], %s::bigint[],
                        %s::date[], %s::date[], %s::timestamptz[], %s::timestamptz[],
                        %s::text[], %s::text[], %s::text[],
                        %s::text[], %s::text[], %s::text[],
                        %s::integer[], %s::integer[], %s::boolean[],
                        %s::text[], %s::timestamptz[]
                    ) AS t(
                        provider, product, market_zone, provider_identifier,
                        wire_start_day, wire_end_day, period_start, period_end,
                        normalization_contract, edition_key, supplied_revision,
                        content_sha256, readings, raw_items,
                        expected_hours, reported_hours, period_complete,
                        day_completeness, first_acquired_at
                    )
                    RETURNING id
                    """,
                    [
                        [r[1].provider for r in new_edition_rows],
                        [r[1].product for r in new_edition_rows],
                        [r[1].market_zone for r in new_edition_rows],
                        [r[1].provider_identifier for r in new_edition_rows],
                        [r[1].wire_start_day for r in new_edition_rows],
                        [r[1].wire_end_day for r in new_edition_rows],
                        [r[1].period_start for r in new_edition_rows],
                        [r[1].period_end for r in new_edition_rows],
                        [r[1].normalization_contract for r in new_edition_rows],
                        [r[0][7] for r in new_edition_rows],
                        [r[2] for r in new_edition_rows],
                        [r[3] for r in new_edition_rows],
                        [r[4] for r in new_edition_rows],
                        [r[5] for r in new_edition_rows],
                        [r[7] for r in new_edition_rows],
                        [r[8] for r in new_edition_rows],
                        [r[9] for r in new_edition_rows],
                        [r[6] for r in new_edition_rows],
                        [r[10] for r in new_edition_rows],
                    ],
                )
                inserted_ids = [int(row[0]) for row in cursor.fetchall()]
            for item, ed_id in zip(new_edition_rows, inserted_ids, strict=True):
                existing_edition_ids[item[0]] = (ed_id, item[3])

        receipt_objs: list[MeterReceipt] = []
        edition_ids_for_reqs: list[int] = []
        for idx, (request, spec) in enumerate(zip(requests, edition_specs, strict=True)):
            nat_key = spec[0]
            revision = spec[1]
            acquired_at = spec[9]
            edition_id = existing_edition_ids[nat_key][0]
            edition_ids_for_reqs.append(edition_id)
            if days_data is None:
                pages: list[dict[str, Any]] = []
                pages_sha = _EMPTY_PAGES_SHA256
                total_bytes = 0
                received_items = 0
            else:
                pages = [asdict(page) for page in days_data[idx].pages]
                pages_sha = periods._digest(pages) if pages else _EMPTY_PAGES_SHA256
                total_bytes = sum(p["body_bytes"] for p in pages)
                received_items = sum(p["item_count"] for p in pages)
            receipt_objs.append(
                MeterReceipt(
                    request=request,
                    outcome=MeterReceiptOutcome.ADMITTED,
                    edition_id=edition_id,
                    acquired_at=acquired_at,
                    recorded_at=now,
                    http_status=200,
                    pages=pages,
                    page_count=len(pages),
                    pages_sha256=pages_sha,
                    total_bytes=total_bytes,
                    received_item_count=received_items,
                    supplied_revision=revision,
                )
            )
        receipts = MeterReceipt.objects.bulk_create(receipt_objs)

        edition_id_set = set(edition_ids_for_reqs)
        pubs_by_edition: dict[int, MeterPublication] = {
            pub.edition_id: pub
            for pub in MeterPublication.objects.filter(edition_id__in=edition_id_set)
        }
        new_pubs: dict[int, MeterPublication] = {}
        for edition_id, receipt in zip(edition_ids_for_reqs, receipts, strict=True):
            if edition_id not in pubs_by_edition and edition_id not in new_pubs:
                new_pubs[edition_id] = MeterPublication(
                    edition_id=edition_id, receipt=receipt, available_at=now
                )
        if new_pubs:
            for pub in MeterPublication.objects.bulk_create(list(new_pubs.values())):
                pubs_by_edition[pub.edition_id] = pub

        tx_objs: list[MeterTransmission] = []
        period_ids: list[int] = []
        period_receipt_ids: list[int] = []
        req_update_ids: list[int] = []
        req_generations: list[int] = []
        req_receipt_ids: list[int] = []
        receipt_by_req_id = {req.pk: receipt for req, receipt in zip(reqs, receipts, strict=True)}
        for req in reqs:
            receipt = receipt_by_req_id[req.pk]
            period = req.period
            new_gen = period.next_generation
            tx_objs.append(
                MeterTransmission(
                    requirement=req,
                    token=uuid.uuid4(),
                    generation=new_gen,
                    page_number=1,
                    call_kind=CallKind.PAGE,
                    status=TransmissionState.SETTLED,
                    reserved_at=now,
                    armed_at=now,
                    claim_expires_at=now + LEASE,
                    settled_at=now,
                    expired_at=None,
                    http_status=200,
                    outcome_code=Outcome.COMPLETE,
                    stored_receipt=receipt,
                )
            )
            period.next_generation = new_gen + 1
            period.missing_hours = 0
            period.latest_checked_at = now
            period.coverage_state = Coverage.COMPLETE
            period.latest_complete_at = now
            period.repair_exhausted_at = None
            period.latest_receipt = receipt
            period_ids.append(period.pk)
            period_receipt_ids.append(receipt.pk)

            req.generation = new_gen
            req.attempts += 1
            req.dispatched_at = None
            req.lease_token = None
            req.lease_expires_at = None
            req.active_meter_request = None
            req.receipt = receipt
            req.last_error = ""
            req.last_call = ""
            req.last_call_status = ""
            req.attempt_ended_at = now
            req_update_ids.append(req.pk)
            req_generations.append(new_gen)
            req_receipt_ids.append(receipt.pk)

        transmissions = MeterTransmission.objects.bulk_create(tx_objs)
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE metering_meterperiod AS p
                SET next_generation = p.next_generation + 1,
                    missing_hours = 0,
                    latest_checked_at = %s,
                    coverage_state = %s,
                    latest_complete_at = %s,
                    repair_exhausted_at = NULL,
                    latest_receipt_id = v.receipt_id
                FROM unnest(%s::bigint[], %s::bigint[]) AS v(id, receipt_id)
                WHERE p.id = v.id
                """,
                [now, str(Coverage.COMPLETE), now, period_ids, period_receipt_ids],
            )
            cursor.execute(
                """
                UPDATE metering_meterrequirement AS r
                SET generation = v.generation,
                    receipt_id = v.receipt_id
                FROM unnest(
                    %s::bigint[], %s::integer[], %s::bigint[]
                ) AS v(id, generation, receipt_id)
                WHERE r.id = v.id
                """,
                [req_update_ids, req_generations, req_receipt_ids],
            )
        MeterRequirement.objects.filter(pk__in=req_update_ids).update(
            status=RequirementState.COMPLETE,
            attempts=F("attempts") + 1,
            dispatched_at=None,
            lease_token=None,
            lease_expires_at=None,
            active_meter_request=None,
            last_error="",
            last_call="",
            last_call_status="",
            attempt_ended_at=now,
        )

        tx_by_scope = {
            (req.period_id, req.period.collection_id, req.period.collection.public_scope_key): tx
            for req, tx in zip(reqs, transmissions, strict=True)
        }
        open_incidents = list(
            open_meter_incidents().filter(period_id__in=[req.period_id for req in reqs])
        )
        resolved_incidents: list[MeterIncident] = []
        for incident in open_incidents:
            if incident.period_id is None:
                continue
            matched_tx = tx_by_scope.get(
                (incident.period_id, incident.collection_id, incident.required_edition)
            )
            if matched_tx is not None:
                incident.resolved_at = now
                incident.resolved_by_transmission = matched_tx
                resolved_incidents.append(incident)
        if resolved_incidents:
            MeterIncident.objects.bulk_update(
                resolved_incidents, ("resolved_at", "resolved_by_transmission")
            )

    if period_store.store is not None and not isinstance(period_store.store, PlatformMeterStore):
        for idx, (req, receipt, edition_id) in enumerate(
            zip(reqs, receipts, edition_ids_for_reqs, strict=True)
        ):
            data = days_data[idx] if days_data is not None else _default_meter_day(req, now)
            period_store.store.retain(
                req,
                Receipt(
                    data,
                    now,
                    publication=pubs_by_edition[edition_id],
                    record=receipt,
                ),
            )
    _reconcile_bulk_projections(reqs, now)
    refreshed = {
        row.pk: row
        for row in MeterRequirement.objects.select_related("period__collection", "receipt").filter(
            pk__in=req_ids
        )
    }
    return [refreshed[pk] for pk in req_ids]


def complete_meter_requirements(
    requirements: Iterable[MeterRequirement],
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    fetch: Fetcher | None = None,
    admit_background: ProductionAdmission | None = None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> list[MeterRequirement]:
    settled = _drain_meter_requirements(
        requirements,
        target_state=RequirementState.COMPLETE,
        now=now,
        extra_live_due=extra_live_due,
        run_one=lambda req: _complete_meter_requirement(
            req,
            now=now,
            fetch=fetch,
            admit_background=admit_background,
            extra_live_due=extra_live_due,
        ),
    )
    _prove_market_state(
        f"MeterRequirements({[r.pk for r in settled]!r})",
        RequirementState.COMPLETE,
        now=now,
        competing=competing,
        expect_next=expect_next,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    return settled


def fail_meter_requirement(
    requirement: MeterRequirement,
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    mode: Literal["sent_failure", "unsent_expiry"] = "sent_failure",
    error: EpiasError | None = None,
    admit_background: ProductionAdmission | None = None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> MeterRequirement:
    req = _fail_meter_requirement(
        requirement,
        now=now,
        mode=mode,
        error=error,
        admit_background=admit_background,
        extra_live_due=extra_live_due,
    )
    _prove_market_state(
        f"MeterRequirement(pk={req.pk})",
        RequirementState.FAILED,
        now=now,
        competing=competing,
        expect_next=expect_next,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    return req


def fail_meter_requirements(
    requirements: Iterable[MeterRequirement],
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    mode: Literal["sent_failure", "unsent_expiry"] = "sent_failure",
    error: EpiasError | None = None,
    admit_background: ProductionAdmission | None = None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> list[MeterRequirement]:
    if mode == "unsent_expiry" and error is not None:
        raise ValueError("error cannot be provided when mode='unsent_expiry'")
    targets = list(requirements)
    if mode == "unsent_expiry":
        loaded = [
            MeterRequirement.objects.select_related("period__collection").get(pk=req.pk)
            for req in targets
        ]
        for req in loaded:
            if (
                req.status != RequirementState.PENDING
                or req.retry_until is None
                or now < req.retry_until
            ):
                raise AssertionError(
                    f"MeterRequirement(pk={req.pk}) cannot reach {str(RequirementState.FAILED)!r} "
                    f"via unsent_expiry at {now.isoformat()}: status={req.status!r}, "
                    f"retry_until={req.retry_until!r}"
                )
        for _ in range(max(1, ceil(len(loaded) / 100))):
            acquisition.expire_requirements(now)
            if not MeterRequirement.objects.filter(
                pk__in=[req.pk for req in loaded], status=RequirementState.PENDING
            ).exists():
                break
        for req in loaded:
            _verify_unsent_expiry(req)
        settled = loaded
    else:
        settled = _drain_meter_requirements(
            targets,
            target_state=RequirementState.FAILED,
            now=now,
            extra_live_due=extra_live_due,
            run_one=lambda req: _fail_meter_requirement(
                req,
                now=now,
                mode="sent_failure",
                error=error,
                admit_background=admit_background,
                extra_live_due=extra_live_due,
            ),
        )
    _prove_market_state(
        f"MeterRequirements({[r.pk for r in settled]!r})",
        RequirementState.FAILED,
        now=now,
        competing=competing,
        expect_next=expect_next,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    return settled


def succeed_official_schedule_job(
    job: OfficialScheduleJob,
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    provider: JobProvider | None = None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> OfficialScheduleJob:
    row = OfficialScheduleJob.objects.select_related("mapping").get(pk=job.pk)
    if row.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING):
        raise AssertionError(
            f"OfficialScheduleJob(pk={row.pk}) cannot transition to "
            f"{str(EpiasJobStatus.SUCCEEDED)!r} from {row.status!r}"
        )
    client = provider if provider is not None else _schedule_provider_for_job(row, now=now)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Clock, "elapsed", lambda _clock: 0.0)
        patch.setattr(official_schedules, "get_epias_client", lambda: client)
        run_official_schedule_job(row.pk, now=now, extra_live_due=extra_live_due)
    row.refresh_from_db()
    if (
        row.status != EpiasJobStatus.SUCCEEDED
        or row.lease_token is not None
        or row.lease_expires_at is not None
        or row.last_error != ""
    ):
        raise AssertionError(
            f"OfficialScheduleJob(pk={row.pk}) did not reach {str(EpiasJobStatus.SUCCEEDED)!r}: "
            f"status={row.status!r}, lease_token={row.lease_token!r}, last_error={row.last_error!r}"
        )
    _prove_market_state(
        f"OfficialScheduleJob(pk={row.pk})",
        EpiasJobStatus.SUCCEEDED,
        now=now,
        competing=competing,
        expect_next=expect_next,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    return row


def supersede_official_schedule_job(
    job: OfficialScheduleJob,
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> OfficialScheduleJob:
    row = OfficialScheduleJob.objects.select_related("mapping").get(pk=job.pk)
    claimable_now = OfficialScheduleJob.objects.filter(
        delivery_days_open(now), provider_pause_ended(now), pk=row.pk
    ).exists()
    if (
        row.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
        or row.available_at > now
        or not claimable_now
        or _available(row)
    ):
        raise AssertionError(
            f"OfficialScheduleJob(pk={row.pk}) cannot transition to "
            f"{str(EpiasJobStatus.SUPERSEDED)!r} at {now.isoformat()}: status={row.status!r}, "
            f"available_at={row.available_at.isoformat()}, claimable={claimable_now!r}, "
            f"mapping_available={_available(row)!r}"
        )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Clock, "elapsed", lambda _clock: 0.0)
        patch.setattr(official_schedules, "get_epias_client", _RefusalScheduleProvider)
        run_official_schedule_job(row.pk, now=now, extra_live_due=extra_live_due)
    row.refresh_from_db()
    if (
        row.status != EpiasJobStatus.SUPERSEDED
        or row.lease_token is not None
        or row.lease_expires_at is not None
    ):
        raise AssertionError(
            f"OfficialScheduleJob(pk={row.pk}) did not reach {str(EpiasJobStatus.SUPERSEDED)!r}: "
            f"status={row.status!r}, lease_token={row.lease_token!r}"
        )
    _prove_market_state(
        f"OfficialScheduleJob(pk={row.pk})",
        EpiasJobStatus.SUPERSEDED,
        now=now,
        competing=competing,
        expect_next=expect_next,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    return row


def await_official_schedule_publication(
    job: OfficialScheduleJob,
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    partial: bool = False,
    provider: JobProvider | None = None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> OfficialScheduleJob:
    row = OfficialScheduleJob.objects.select_related("mapping").get(pk=job.pk)
    if row.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING):
        raise AssertionError(
            f"OfficialScheduleJob(pk={row.pk}) cannot transition to "
            f"{str(EpiasJobStatus.AWAITING_PUBLICATION)!r} from {row.status!r}"
        )
    if row.retry_until is not None and row.retry_until > now:
        raise AssertionError(
            f"OfficialScheduleJob(pk={row.pk}) cannot reach "
            f"{str(EpiasJobStatus.AWAITING_PUBLICATION)!r} before retry_until="
            f"{row.retry_until.isoformat()} (now={now.isoformat()})"
        )
    first_open = datetime.combine(row.target_date, FIRST_PLAN_TIME, TIMEZONE)
    at = max(row.available_at, first_open)
    if row.retry_until is not None:
        at = max(at, row.retry_until)
    if (
        at > now
        or not OfficialScheduleJob.objects.filter(delivery_days_open(at), pk=row.pk).exists()
    ):
        raise AssertionError(
            f"OfficialScheduleJob(pk={row.pk}) cannot reach "
            f"{str(EpiasJobStatus.AWAITING_PUBLICATION)!r}: earliest open attempt {at.isoformat()} "
            f"exceeds now={now.isoformat()} or delivery day is not open"
        )
    client = (
        provider
        if provider is not None
        else _schedule_provider_for_job(row, now=now, available_hours=12 if partial else 0)
    )
    max_iterations = PROVIDER_JOB.max_attempts + len(RETURN_PAUSES)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Clock, "elapsed", lambda _clock: 0.0)
        patch.setattr(official_schedules, "get_epias_client", lambda: client)
        for _ in range(max_iterations):
            if row.status != EpiasJobStatus.PENDING or at > now:
                break
            client.retrieved_at = at
            run_official_schedule_job(row.pk, now=at, extra_live_due=extra_live_due)
            row.refresh_from_db()
            at = row.available_at
    expected_error = EpiasJobError.PARTIAL_DATA if partial else EpiasJobError.UNPUBLISHED_DATA
    if (
        row.status != EpiasJobStatus.AWAITING_PUBLICATION
        or row.last_error != expected_error
        or row.lease_token is not None
        or row.lease_expires_at is not None
    ):
        raise AssertionError(
            f"OfficialScheduleJob(pk={row.pk}) did not reach "
            f"{str(EpiasJobStatus.AWAITING_PUBLICATION)!r}: status={row.status!r}, "
            f"last_error={row.last_error!r} (expected {expected_error!r}), "
            f"lease_token={row.lease_token!r}"
        )
    _prove_market_state(
        f"OfficialScheduleJob(pk={row.pk})",
        EpiasJobStatus.AWAITING_PUBLICATION,
        now=now,
        competing=competing,
        expect_next=expect_next,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    return row


def succeed_schedule_discovery_job(
    job: ScheduleDiscoveryJob,
    *,
    now: datetime,
    competing: Collection[MarketWork],
    expect_next: MarketWork | None,
    provider: JobProvider | None = None,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> ScheduleDiscoveryJob:
    row = ScheduleDiscoveryJob.objects.select_related("connection_revision__connection").get(
        pk=job.pk
    )
    if row.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING):
        raise AssertionError(
            f"ScheduleDiscoveryJob(pk={row.pk}) cannot transition to "
            f"{str(EpiasJobStatus.SUCCEEDED)!r} from {row.status!r}"
        )
    client = provider if provider is not None else _discovery_provider_for_job(row, now=now)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Clock, "elapsed", lambda _clock: 0.0)
        patch.setattr(official_schedules, "get_epias_client", lambda: client)
        run_official_schedule_discovery(row.pk, now=now, extra_live_due=extra_live_due)
    row.refresh_from_db()
    if (
        row.status != EpiasJobStatus.SUCCEEDED
        or row.lease_token is not None
        or row.lease_expires_at is not None
        or row.last_error != ""
    ):
        raise AssertionError(
            f"ScheduleDiscoveryJob(pk={row.pk}) did not reach {str(EpiasJobStatus.SUCCEEDED)!r}: "
            f"status={row.status!r}, lease_token={row.lease_token!r}, last_error={row.last_error!r}"
        )
    _prove_market_state(
        f"ScheduleDiscoveryJob(pk={row.pk})",
        EpiasJobStatus.SUCCEEDED,
        now=now,
        competing=competing,
        expect_next=expect_next,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    return row
