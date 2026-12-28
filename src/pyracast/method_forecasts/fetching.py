from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import TypedDict

from django.db import transaction
from django.db.models import Q, QuerySet

from pyracast.background.deadlines import PROVIDER_REQUEST, TIME_LIMIT
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.weather_selection import RunSummary
from pyracast.hosted_weather.accounting import lock_receipt, reserve_receipt
from pyracast.hosted_weather.capacity import (
    ACCESS_CODES,
    CREDENTIAL_ERRORS,
    Admission,
    admission,
    item_spec,
    lock_service,
)
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.coordination import (
    arm_attempt,
    expire_weather_claim,
    lock_attempt,
    lock_item,
    reserve_attempt,
)
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    AttemptBuyer,
    AttemptOutcome,
    AttemptPurpose,
    AttemptStatus,
    HostedRunRecheck,
    RecheckCause,
    Usage,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherService,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.roads import may_bring, roads_in_use
from pyracast.hosted_weather.selection import (
    HeldItem,
    complete_store_response,
    evaluate_held_weather,
)
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.hosted_weather.store import publish_availability
from pyracast.openmeteo.access import OPEN_FILES, Access, Mode, Road
from pyracast.openmeteo.client import OpenMeteoError, RequestNotSentError
from pyracast.openmeteo.fetch import fetch_from_files, fetch_run
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries, Point
from pyracast.update_clock import window_checks
from pyracast.weather_centres.reads import icon_answer
from pyracast.weather_centres.state import record_hosted_arrival

from .assemble import daylight_starts
from .gate import DAY, gate_run, horizons, previous_run, slot_day, target_candidates

COMPUTE_RESERVE = timedelta(seconds=120)
COMPUTE_START_LIMIT = (TIME_LIMIT - COMPUTE_RESERVE).total_seconds()
LAST_REQUEST_START = COMPUTE_START_LIMIT - PROVIDER_REQUEST.total_seconds()
REQUEST_PREVIOUS = True

type StoreReader = Callable[[Model, Point, datetime, int, Callable[[], float]], dict[str, object]]


class RunOutcome(StrEnum):
    HELD = "held"
    COMPLETE = "complete"
    PARTIAL = "partial"
    PERMANENT_GAP = "permanent_gap"
    REFUSED = "refused_400"
    EMPTY = "empty"
    INVALID = "invalid"
    TRANSIENT = "transient"
    BLOCKED = "skipped_retry_after"
    KEY_REFUSED = "key_refused"


COMPLETE = (RunOutcome.COMPLETE, RunOutcome.HELD)
SETTLED = (*COMPLETE, RunOutcome.PERMANENT_GAP)
LACKS_RUN = (
    AttemptOutcome.EXPLICIT_EMPTY,
    AttemptOutcome.VERIFIED_ABSENCE,
    AttemptOutcome.MALFORMED_RESPONSE,
)
LATE = (RunOutcome.REFUSED, RunOutcome.PARTIAL, RunOutcome.EMPTY)


class LeaseLostError(Exception):
    pass


@dataclass(frozen=True)
class Observation:
    fault: RunOutcome | None = None
    until: datetime | None = None
    version: int | None = None
    requested: bool = False
    yielded: bool = False
    lost: bool = False
    another_road: bool = False
    # The road lacks this run alone and still serves the others.
    lacks_run: bool = False


class RunRecord(TypedDict):
    member: str
    run: str
    day: str
    outcome: str
    version: int | None
    requested: bool


@dataclass(frozen=True)
class RunCheck:
    member: Member
    run: datetime
    day: date
    outcome: RunOutcome
    version: int | None
    requested: bool

    def record(self) -> RunRecord:
        return {
            "member": self.member,
            "run": self.run.isoformat(),
            "day": self.day.isoformat(),
            "outcome": self.outcome,
            "version": self.version,
            "requested": self.requested,
        }

    @classmethod
    def from_record(cls, record: RunRecord) -> RunCheck:
        return cls(
            Member(record["member"]),
            datetime.fromisoformat(record["run"]),
            date.fromisoformat(record["day"]),
            RunOutcome(record["outcome"]),
            record["version"],
            record["requested"],
        )


def _item(member: Member, run: datetime) -> HistoryItem:
    return HistoryItem(Model(member.value), "single_run", run, HourWindow(run, run + 3 * DAY))


def _check(
    member: Member,
    run: datetime,
    day: date,
    held: HeldItem,
    *,
    requested: bool = False,
    requested_version: int | None = None,
    fault: RunOutcome | None = None,
) -> RunCheck:
    status = held.days[day]
    version: int | None
    if complete := status.selected:
        outcome = RunOutcome.COMPLETE if complete.version == requested_version else RunOutcome.HELD
        version = complete.version
    else:
        latest = held.latest
        permanent = latest is not None and not status.repairable
        outcome = RunOutcome.PERMANENT_GAP if permanent else fault or RunOutcome.PARTIAL
        version = latest.version if latest else None
    return RunCheck(member, run, day, outcome, version, requested)


def failure(outcome: AttemptOutcome) -> RunOutcome | None:
    return {
        AttemptOutcome.WITHDRAWN_REPEAT: RunOutcome.REFUSED,
        AttemptOutcome.EXPLICIT_EMPTY: RunOutcome.EMPTY,
        AttemptOutcome.VERIFIED_ABSENCE: RunOutcome.REFUSED,
        AttemptOutcome.UNSUPPORTED_REQUEST: RunOutcome.REFUSED,
        AttemptOutcome.ACCESS_REFUSED: RunOutcome.KEY_REFUSED,
        AttemptOutcome.AUTHENTICATION_FAILED: RunOutcome.KEY_REFUSED,
        AttemptOutcome.QUOTA_EXCEEDED: RunOutcome.KEY_REFUSED,
        AttemptOutcome.UNKNOWN_DENIAL: RunOutcome.KEY_REFUSED,
        AttemptOutcome.MALFORMED_RESPONSE: RunOutcome.INVALID,
        AttemptOutcome.RATE_LIMITED: RunOutcome.TRANSIENT,
        AttemptOutcome.TRANSIENT_FAILURE: RunOutcome.TRANSIENT,
    }.get(outcome)


def morning_attempts(point: Point, mode: Mode, slot: datetime) -> QuerySet[WeatherPurchaseAttempt]:
    contracts = [contract_sha256(mode, member.value, "single_run") for member in Member]
    return WeatherPurchaseAttempt.objects.filter(
        buyer=AttemptBuyer.MORNING,
        slot_at=slot,
        item__mode=mode,
        item__latitude=coordinate_decimal(point.latitude),
        item__longitude=coordinate_decimal(point.longitude),
        item__contract_sha256__in=contracts,
    )


def morning_days(slot: datetime, zone: str) -> tuple[date, ...]:
    return (slot_day(slot, zone), *horizons(slot, zone))


def aligned_checks(
    point: Point,
    mode: Mode,
    zone: str,
    checks: tuple[RunCheck, ...],
    snapshot: tuple[RunSummary, ...],
    as_of: datetime,
) -> tuple[RunCheck, ...]:
    required: dict[HistoryItem, tuple[date, ...]] = {}
    for check in checks:
        item = _item(check.member, check.run)
        required[item] = (*required.get(item, ()), check.day)
    held = evaluate_held_weather(
        point, mode, required, cutoff=as_of, zone=zone, calculate=daylight_starts, snapshot=snapshot
    )
    return tuple(
        _check(
            check.member,
            check.run,
            check.day,
            held[_item(check.member, check.run)],
            requested=check.requested,
            requested_version=check.version if check.outcome == RunOutcome.COMPLETE else None,
            fault=check.outcome if check.outcome not in (*SETTLED, RunOutcome.PARTIAL) else None,
        )
        for check in checks
    )


@dataclass
class Fetches:
    access: Access
    point: Point
    zone: str
    slot: datetime
    check_at: datetime
    next_at: datetime | None
    elapsed: Callable[[], float]
    lease_deadline: Callable[[], datetime | None]
    clock: Callable[[], datetime]
    wait: Callable[[float], None]
    read_store: StoreReader
    authorized: Callable[[], bool] | None = None
    blocked_until: datetime | None = None
    yielded: set[HistoryItem] = field(default_factory=set)
    outcomes: dict[str, str] = field(default_factory=dict)
    roads: list[Road] = field(init=False)
    road: Access = field(init=False)
    _road_count: int = field(init=False)

    def __post_init__(self) -> None:
        self.roads = [*roads_in_use(self.access.mode)]
        self._road_count = len(self.roads)
        self.road = self.access

    def _buyable(self, held: HeldItem) -> bool:
        if not held.buyable(self.check_at):
            return False
        latest = held.latest
        if latest is None:
            return True
        # An equal response has a new receipt but reuses the old revision and availability.
        return (
            latest.available_at < self.check_at
            and not WeatherPurchaseAttempt.objects.filter(
                Q(settled_at__gte=self.check_at) | Q(received_at__gte=self.check_at),
                item=held.coordination,
                stored_run__isnull=False,
            ).exists()
        )

    def _can_purchase(self, held: HeldItem) -> bool:
        receipt = held.coordination
        # A withdrawal repair is charged to history. A live check can join its claim.
        if (
            receipt
            and receipt.cause == RecheckCause.WITHDRAWN_REPAIR
            and receipt.active_claim_token
        ):
            return True
        return self._buyable(held)

    def _remaining(self) -> float:
        budget = LAST_REQUEST_START - self.elapsed()
        return (
            min(budget, (self.next_at - self.clock()).total_seconds()) if self.next_at else budget
        )

    def _held(self, item: HistoryItem, days: tuple[date, ...]) -> HeldItem:
        return evaluate_held_weather(
            self.point,
            self.access.mode,
            {item: days},
            cutoff=self.clock(),
            zone=self.zone,
            calculate=daylight_starts,
        )[item]

    def _gate(
        self,
        held: HeldItem,
        service: WeatherService,
        receipt: HostedRunRecheck,
        own: WeatherReceipt | None = None,
    ) -> Observation | Admission:
        now = self.clock()
        decision = admission(
            service,
            self.road,
            item_spec(receipt.kind, self.access.mode),
            Usage.MORNING,
            now,
            own=own,
        )
        if isinstance(decision, str):
            if decision in CREDENTIAL_ERRORS:
                self.outcomes["access"] = decision
                return Observation(RunOutcome.BLOCKED, another_road=True)
            if decision in ACCESS_CODES.values():
                self.outcomes["access"] = decision
                return Observation(RunOutcome.KEY_REFUSED, another_road=True)
            return Observation(
                RunOutcome.BLOCKED,
                service.rate_limited_until if decision == "rate_limited" else None,
                another_road=True,
            )
        delayed = (
            morning_attempts(self.point, self.access.mode, self.slot)
            .filter(retry_after_until__gt=now, weatherreceipt__service=service)
            .order_by("retry_after_until")
            .last()
        )
        if delayed:
            return Observation(
                RunOutcome.BLOCKED,
                delayed.retry_after_until,
                another_road=True,
            )
        if (
            receipt.retry_after_until
            and receipt.retry_after_until > now
            and not receipt.attempts.filter(retry_after_until=receipt.retry_after_until)
            .exclude(weatherreceipt__service=service)
            .exists()
        ):
            return Observation(RunOutcome.BLOCKED, another_road=True)
        if (
            receipt.cause == RecheckCause.MATURE_CONFIRMED_ABSENCE
            and receipt.due_at
            and receipt.due_at > now
        ):
            return Observation(RunOutcome.REFUSED)
        if not self._can_purchase(held):
            return Observation()
        if self._remaining() <= 0:
            return Observation(RunOutcome.TRANSIENT, yielded=True)
        return decision

    @transaction.atomic(durable=True)
    def _claim(
        self, item: HistoryItem, days: tuple[date, ...]
    ) -> Observation | tuple[WeatherPurchaseAttempt, bool]:
        if self._remaining() <= 0:
            return Observation(RunOutcome.TRANSIENT, yielded=True)
        deadline = self.lease_deadline()
        if deadline is None or (self.authorized is not None and not self.authorized()):
            return Observation(lost=True)
        service = lock_service(self.road.road, self.road)
        receipt = lock_item(self.point, self.access.mode, item)
        held = self._held(item, days)
        veto = self._gate(held, service, receipt)
        if self.clock() >= deadline:
            return Observation(lost=True)
        if isinstance(veto, Observation):
            return veto
        if receipt.active_claim_token:
            return WeatherPurchaseAttempt.objects.get(token=receipt.active_claim_token), False
        version = held.next_version
        purpose = AttemptPurpose.REPAIR if version > 1 else AttemptPurpose.INITIAL
        if item.run_time != gate_run(Member(item.model), self.slot):
            purpose = AttemptPurpose.FALLBACK
        attempt = reserve_attempt(
            receipt,
            version,
            self.clock(),
            purpose=purpose,
            slot=self.slot,
            opportunity=self.check_at,
        )
        reserve_receipt(
            service,
            veto,
            item_spec(item.kind, self.access.mode),
            Usage.MORNING,
            attempt.reserved_at,
            attempt=attempt,
        )
        return attempt, True

    @transaction.atomic(durable=True)
    def _arm(
        self, item: HistoryItem, days: tuple[date, ...], claim: WeatherPurchaseAttempt
    ) -> Observation | None:
        deadline = self.lease_deadline()
        charge = lock_receipt(claim.token)
        attempt = lock_attempt(claim.token)
        decision = (
            self._gate(self._held(item, days), charge.service, attempt.item, charge)
            if deadline
            else None
        )
        veto = decision if isinstance(decision, Observation) else None
        sampled = self.clock()
        if (
            deadline is None
            or sampled >= deadline
            or (self.authorized is not None and not self.authorized())
        ):
            veto = Observation(lost=True)
        elif veto is None and self._remaining() <= 0:
            veto = Observation(RunOutcome.TRANSIENT, yielded=True)
        if arm_attempt(
            attempt,
            sampled,
            receipt=charge,
            allowed=veto is None and charge.utc_date == sampled.date(),
        ):
            return None
        return veto or Observation(RunOutcome.TRANSIENT, yielded=True)

    def _response(self, result: WeatherPurchaseAttempt, *, sent: bool) -> Observation:
        if result.stored_run_id:
            if not sent:
                publish_availability(result.stored_run_id, clock=self.clock)
            return Observation(
                requested=sent,
                version=result.stored_run.version if sent and result.stored_run else None,
            )
        denial = {
            AttemptOutcome.AUTHENTICATION_FAILED: "provider_authentication_failed",
            AttemptOutcome.QUOTA_EXCEEDED: "provider_quota_exceeded",
            AttemptOutcome.UNKNOWN_DENIAL: "provider_access_denied",
        }.get(AttemptOutcome(result.outcome))
        if denial:
            self.outcomes["access"] = denial
            return Observation(RunOutcome.KEY_REFUSED, requested=sent, another_road=True)
        fault = failure(AttemptOutcome(result.outcome))
        if not sent and result.outcome == AttemptOutcome.RATE_LIMITED:
            fault = RunOutcome.BLOCKED
        until = result.retry_after_until
        if not sent and until and until > self.clock():
            fault = RunOutcome.BLOCKED
        same_morning = result.buyer == AttemptBuyer.MORNING and result.slot_at == self.slot
        if not sent and not same_morning and result.outcome != AttemptOutcome.RATE_LIMITED:
            until = None
        lacks_run = (
            result.outcome in LACKS_RUN
            or result.weatherreceipt.outcome == NOT_READY
            or (self.road.road == Road.STORE and result.outcome == AttemptOutcome.TRANSIENT_FAILURE)
        )
        return Observation(
            fault,
            until,
            requested=sent,
            another_road=lacks_run
            or result.outcome in (AttemptOutcome.TRANSIENT_FAILURE, AttemptOutcome.RATE_LIMITED),
            lacks_run=lacks_run,
        )

    def _request(
        self, item: HistoryItem, days: tuple[date, ...], claim: WeatherPurchaseAttempt
    ) -> Observation:
        veto = None

        def before_send() -> None:
            nonlocal veto
            veto = self._arm(item, days, claim)
            if veto:
                raise RequestNotSentError

        run = item.window.start
        key = f"{item.model.value}/{run.isoformat()}"
        try:
            response = self._fetch(item, before_send)
            if self.road.road in OPEN_FILES and not complete_store_response(
                self.point, item, response
            ):
                raise OpenMeteoError(NOT_READY, retryable=True)
        except RequestNotSentError:
            if veto is None:
                raise
            return veto
        except OpenMeteoError as error:
            self.outcomes[key] = error.code
            result = settle_acquisition_attempt(claim.token, error, clock=self.clock)
            return self._response(result, sent=True)
        self.outcomes.pop(key, None)
        result = settle_acquisition_attempt(claim.token, response, clock=self.clock)
        if result.stored_run_id is not None and complete_store_response(self.point, item, response):
            record_hosted_arrival(item.model, item.window.start, self.clock())
        return self._response(result, sent=True)

    def _fetch(self, item: HistoryItem, before_send: Callable[[], None]) -> ModelSeries:
        order = (self.road, item.model, self.point, item.window.start, item.window)
        if self.road.road == Road.DWD:
            return fetch_from_files(icon_answer, *order, now=self.clock, before_send=before_send)
        if self.road.road == Road.STORE:
            return fetch_from_files(
                lambda model, point, run, hours: self.read_store(
                    model, point, run, hours, self._remaining
                ),
                *order,
                now=self.clock,
                before_send=before_send,
            )
        return fetch_run(*order, now=self.clock, before_send=before_send)

    def _purchase(
        self, item: HistoryItem, days: tuple[date, ...], *, join: bool
    ) -> Observation | None:
        candidates = [road for road in self.roads if may_bring(road, item)]
        if not candidates:
            return Observation(RunOutcome.BLOCKED)
        *others, last = candidates
        requested = False
        missed = RunOutcome.TRANSIENT
        for road in others:
            result = self._purchase_by_road(road, item, days, join=join or requested)
            if result is None:
                return None
            requested |= result.requested
            if not result.another_road:
                return replace(result, requested=requested)
            if not result.lacks_run:
                # The rest of this check goes without this road; the next one starts anew.
                self.roads.remove(road)
            elif result.fault and result.fault != RunOutcome.TRANSIENT:
                missed = result.fault
        result = self._purchase_by_road(last, item, days, join=join or requested)
        if result is None:
            return None
        several = self._road_count > 1
        if several and result.another_road and not result.lacks_run:
            self.outcomes.pop("access", None)
            result = replace(result, fault=missed, until=None)
        return replace(result, requested=requested or result.requested)

    def _purchase_by_road(
        self, road: Road, item: HistoryItem, days: tuple[date, ...], *, join: bool
    ) -> Observation | None:
        self.road = self.access.by(road)
        self.outcomes.pop("access", None)
        for _ in range(3):
            decision = self._claim(item, days)
            if isinstance(decision, Observation):
                return decision
            claim, owned = decision
            if owned:
                return self._request(item, days, claim)
            if not join:
                return None
            while claim.status in ACTIVE_CLAIMS:
                remaining = self._remaining()
                if remaining <= 0:
                    return Observation(RunOutcome.TRANSIENT, yielded=True)
                expires = (claim.claim_expires_at - self.clock()).total_seconds()
                if expires <= 0:
                    expire_weather_claim(claim.pk, clock=self.clock)
                else:
                    self.wait(min(remaining, expires, 0.25))
                claim.refresh_from_db()
            # What another road answered says nothing about this one, unless it brought the run.
            if claim.status == AttemptStatus.SETTLED and (
                claim.stored_run_id or claim.weatherreceipt.service.mode == road
            ):
                return self._response(claim, sent=False)
        return Observation(RunOutcome.TRANSIENT, yielded=True)

    def _member(
        self, member: Member, run: datetime, days: tuple[date, ...], *, join: bool = True
    ) -> tuple[RunCheck, ...]:
        item = _item(member, run)
        held = self._held(item, days)
        initial = tuple(_check(member, run, day, held) for day in days)
        missing = {row.day for row in initial if row.outcome == RunOutcome.PARTIAL}
        if not missing or held.awaiting_publication or held.slot_blocked:
            return initial
        result: Observation | None
        if self.blocked_until and self.blocked_until > self.clock():
            result = Observation(RunOutcome.BLOCKED)
        elif self._can_purchase(held):
            result = self._purchase(item, days, join=join)
            if result is None:
                return ()
            if result.lost:
                raise LeaseLostError
            if result.yielded:
                self.yielded.add(item)
            if result.until is not None:
                self.blocked_until = max(self.blocked_until or result.until, result.until)
            if result.fault is None:
                held = self._held(item, days)
        else:
            return initial
        return tuple(
            _check(
                member,
                run,
                day,
                held,
                requested=result.requested and day in missing,
                requested_version=result.version,
                fault=result.fault,
            )
            for day in days
        )

    def run(self) -> tuple[RunCheck, ...]:
        days = morning_days(self.slot, self.zone)
        ordinary = {m: self._member(m, gate_run(m, self.slot), days, join=False) for m in Member}
        gates = tuple(
            row
            for member, checks in ordinary.items()
            for row in checks or self._member(member, gate_run(member, self.slot), days)
        )
        if not (REQUEST_PREVIOUS and self.check_at == window_checks(self.slot)[-1]):
            return gates
        missed: dict[tuple[Member, datetime], tuple[date, ...]] = {}
        for gate in gates:
            if gate.outcome in COMPLETE or _item(gate.member, gate.run) in self.yielded:
                continue
            previous = previous_run(gate.member, self.slot)
            if (
                previous is not None
                and previous in target_candidates(gate.member, self.slot, gate.day).fallbacks
            ):
                missed[gate.member, previous] = (
                    *missed.get((gate.member, previous), ()),
                    gate.day,
                )
        return gates + tuple(
            check
            for (member, previous), missed_days in missed.items()
            for check in self._member(member, previous, missed_days)
        )
