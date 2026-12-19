import json
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import ceil
from typing import Literal, NoReturn, cast

import pytest
from django.db.models import Q

from pyracast import epias
from pyracast.background import clock as job_clock
from pyracast.background.clock import Clock
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.epias import (
    BASE_URL,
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
    SourceKind,
    _before,
)
from pyracast.metering import acquisition, official_schedules, period_store
from pyracast.metering.collection_models import (
    CallKind,
    Coverage,
    MeterRequirement,
    MeterTransmission,
    Outcome,
    RequirementState,
)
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
    leading,
    provider_pause_ended,
)
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    EpiasSourceKind,
    MarketAccount,
    OfficialRequest,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import run_official_schedule_discovery
from pyracast.metering.official_schedule_policy import RETURN_PAUSES
from pyracast.metering.official_schedule_runtime import (
    _available,
    run_official_schedule_job,
)
from pyracast.metering.official_schedules import OfficialScheduleUnitInput
from pyracast.metering.period_store import PlatformMeterStore
from tests.support.meter_acquisition import Fetcher, FixtureMeter, ProductionAdmission
from tests.support.official_schedule_jobs import JobProvider

type MarketWork = tuple[str, int]

_DEFAULT_METER_ERROR = EpiasError("epias_request_failed", retryable=False, http_status=400)
_EXCLUDED_REPAIR_OUTCOMES = (Outcome.RATE_LIMITED, Outcome.MISSING, Outcome.REJECTED)


def _eligible_market_work(
    now: datetime,
    *,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> set[MarketWork]:
    allowed = history_allowed(now, extra_live_due=extra_live_due)
    meter_filter = Q(background=False) | (
        Q(pk=background_meter_id) if background_meter_id is not None and allowed else Q(pk__in=())
    )
    eligible: set[MarketWork] = {
        (METER, pk)
        for pk in due_requirements(now).filter(meter_filter).values_list("pk", flat=True)
    }

    plans = OfficialScheduleJob.objects.filter(due(now), delivery_days_open(now))
    if not allowed:
        plans = plans.exclude(mapping__plant__region__tenant__is_internal=True)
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
    account = (
        MarketAccount.objects.filter(pk=1)
        .values_list("provider_pause_until", "lease_expires_at", "reserved_until")
        .first()
    )
    if account is not None and any(ts is not None and ts > now for ts in account):
        return None
    winner = leading(
        now,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
    )
    if winner is None:
        return None
    if background_meter_id is not None and (winner.kind, winner.work_id) != (
        METER,
        background_meter_id,
    ):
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
    actual = _next_market_dispatch(
        now,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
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
        cast("SourceKind", feed.source_kind),
        period.period_end if settlement else None,
    )


@dataclass(frozen=True, slots=True)
class _FailingMeter:
    error: EpiasError

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float) -> EpiasDay:
        _before(deadline, send=SendEvent(EpiasCall.REALTIME_GENERATION, 1))
        raise self.error

    def fetch_settlement(
        self, plant: EpiasPlant, day: date, end: date, *, deadline: float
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
        units: tuple[OfficialScheduleUnitInput, ...],
        plant_eic: str,
        pms_plant_id: int,
        retrieved_at: datetime,
        available_hours: int = 24,
    ) -> None:
        super().__init__()
        self.known_units = units
        self._plant_eic = plant_eic
        self._pms_plant_id = pms_plant_id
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
        return (EpiasPmsPlant(self._pms_plant_id, self._plant_eic),)

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self._record_call("units_by_plant", target_date)
        return tuple(
            EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, "Verified solar block")
            for unit in self.known_units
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
    return _MappingScheduleProvider(
        units=units,
        plant_eic=mapping.plant_eic or "",
        pms_plant_id=mapping.pms_plant_id or 22,
        retrieved_at=now,
        available_hours=available_hours,
    )


def _discovery_provider_for_job(job: ScheduleDiscoveryJob, *, now: datetime) -> JobProvider:
    revision = job.connection_revision
    plant_id = revision.connection.plant_id
    unit = OfficialScheduleUnitInput(31, 10_000 + plant_id, f"40W{plant_id:012d}Z")
    return _MappingScheduleProvider(
        units=(unit,),
        plant_eic=revision.eic,
        pms_plant_id=revision.provider_plant_id,
        retrieved_at=now,
    )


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
            admit=admit_background or (lambda *_args: True),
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
            admit=admit_background or (lambda *_args: True),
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
    run_one: object,
) -> list[MeterRequirement]:
    state_name = str(target_state)
    targets = list(requirements)
    by_id = {req.pk: req for req in targets}
    remaining = set(by_id)
    results: dict[int, MeterRequirement] = {}
    with pytest.MonkeyPatch.context() as patch:
        if period_store.store is None:
            patch.setattr(period_store, "store", PlatformMeterStore())
        while remaining:
            winner = leading(now, extra_live_due=extra_live_due)
            if winner is not None:
                if winner.kind != METER or winner.work_id not in remaining:
                    raise AssertionError(
                        f"Cannot reach {state_name!r} for MeterRequirements "
                        f"{sorted(remaining)!r}: blocked by higher-priority work "
                        f"{(winner.kind, winner.work_id)!r} at {now.isoformat()}"
                    )
                next_id = winner.work_id
            else:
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
                bg_winner = leading(
                    now,
                    background_meter_id=bg_id,
                    extra_live_due=extra_live_due,
                )
                if bg_winner is None or (bg_winner.kind, bg_winner.work_id) != (METER, bg_id):
                    raise AssertionError(
                        f"Cannot reach {state_name!r} for background MeterRequirement(pk={bg_id})"
                        f" at {now.isoformat()}: leading returned {bg_winner!r}"
                    )
                next_id = bg_id
            assert callable(run_one)
            settled = cast("MeterRequirement", run_one(by_id[next_id]))
            results[next_id] = settled
            remaining.remove(next_id)
    return [results[req.pk] for req in targets]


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
