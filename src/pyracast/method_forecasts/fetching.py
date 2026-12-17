from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import TypedDict

from django.db import transaction

from pyracast.accounts.models import Tenant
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
from pyracast.hosted_weather.coordination import (
    arm_attempt,
    expire_weather_claim,
    lock_attempt,
    lock_item,
    reserve_attempt,
)
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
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
from pyracast.hosted_weather.selection import HeldItem, evaluate_held_weather
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.hosted_weather.store import publish_availability
from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import OpenMeteoError, RequestNotSentError
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.update_clock import window_checks

from .assemble import daylight_starts
from .gate import DAY, gate_run, previous_run, target_candidates
from .inputs import WeatherSite

COMPUTE_RESERVE = timedelta(seconds=120)
COMPUTE_START_LIMIT = (TIME_LIMIT - COMPUTE_RESERVE).total_seconds()
LAST_REQUEST_START = COMPUTE_START_LIMIT - PROVIDER_REQUEST.total_seconds()
KEY_REFUSED = "provider_access_denied"
REQUEST_PREVIOUS = True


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


@dataclass
class Fetches:
    access: Access
    site: WeatherSite
    check_at: datetime
    elapsed: Callable[[], float]
    refuse_key: Callable[[], None]
    block_requests: Callable[[datetime], None]
    key_refused: bool
    blocked: bool
    paid_check: bool
    lease_deadline: Callable[[], datetime | None]
    clock: Callable[[], datetime]
    wait: Callable[[float], None]
    yielded: set[HistoryItem] = field(default_factory=set)
    outcomes: dict[str, str] = field(default_factory=dict)

    def _internal(self) -> bool:
        # lease_deadline has locked this workspace through the end of claim or arm.
        return Tenant.objects.filter(
            pk=self.site.facts.plant.region.tenant_id, is_internal=True
        ).exists()

    def _held(self, item: HistoryItem, days: tuple[date, ...]) -> HeldItem:
        return evaluate_held_weather(
            self.site.point,
            self.access.mode,
            {item: days},
            cutoff=self.clock(),
            zone=self.site.plant.timezone,
            calculate=daylight_starts,
        )[item]

    def align(
        self, checks: tuple[RunCheck, ...], snapshot: tuple[RunSummary, ...], as_of: datetime
    ) -> tuple[RunCheck, ...]:
        required: dict[HistoryItem, tuple[date, ...]] = {}
        for check in checks:
            item = _item(check.member, check.run)
            required[item] = (*required.get(item, ()), check.day)
        held = evaluate_held_weather(
            self.site.point,
            self.access.mode,
            required,
            cutoff=as_of,
            zone=self.site.plant.timezone,
            calculate=daylight_starts,
            snapshot=snapshot,
        )
        return tuple(
            _check(
                check.member,
                check.run,
                check.day,
                held[_item(check.member, check.run)],
                requested=check.requested,
                requested_version=check.version if check.outcome == RunOutcome.COMPLETE else None,
            )
            if check.outcome in (*SETTLED, RunOutcome.PARTIAL)
            else check
            for check in checks
        )

    def _record_key_refusal(self) -> None:
        self.key_refused = True
        self.outcomes.setdefault("access", KEY_REFUSED)
        self.refuse_key()

    def _record_request_block(self, blocked_until: datetime) -> None:
        self.block_requests(blocked_until)
        self.blocked = True

    def _can_purchase(self, held: HeldItem) -> bool:
        receipt = held.coordination
        # A withdrawal repair is charged to history. A live check can join its claim.
        return held.buyable(self.check_at) or bool(
            receipt
            and receipt.cause == RecheckCause.WITHDRAWN_REPAIR
            and receipt.active_claim_token
        )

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
            self.access,
            item_spec(receipt.kind, self.access.mode),
            Usage.MORNING,
            now,
            own=own,
        )
        if isinstance(decision, str):
            if decision in CREDENTIAL_ERRORS:
                self.outcomes["access"] = decision
                return Observation(RunOutcome.BLOCKED)
            if decision in ACCESS_CODES.values():
                self.outcomes["access"] = decision
                return Observation(RunOutcome.KEY_REFUSED)
            return Observation(
                RunOutcome.BLOCKED,
                service.rate_limited_until if decision == "rate_limited" else None,
            )
        if receipt.retry_after_until and receipt.retry_after_until > now:
            return Observation(RunOutcome.BLOCKED)
        if (
            receipt.cause == RecheckCause.MATURE_CONFIRMED_ABSENCE
            and receipt.due_at
            and receipt.due_at > now
        ):
            return Observation(RunOutcome.REFUSED)
        if not self._can_purchase(held):
            return Observation()
        if self.elapsed() >= LAST_REQUEST_START:
            return Observation(RunOutcome.TRANSIENT, yielded=True)
        return decision

    @transaction.atomic(durable=True)
    def _claim(
        self, item: HistoryItem, days: tuple[date, ...]
    ) -> Observation | tuple[WeatherPurchaseAttempt, bool]:
        deadline = self.lease_deadline()
        if deadline is None:
            return Observation(lost=True)
        if self._internal():
            return Observation(yielded=True)
        service = lock_service(self.access.mode, self.access)
        receipt = lock_item(self.site.point, self.access.mode, item)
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
        if item.run_time != gate_run(Member(item.model), self.site.slot):
            purpose = AttemptPurpose.FALLBACK
        attempt = reserve_attempt(
            receipt,
            version,
            self.clock(),
            purpose=purpose,
            slot=self.site.slot,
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
        if deadline is None or sampled >= deadline:
            veto = Observation(lost=True)
        elif self._internal():
            veto = Observation(yielded=True)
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
            AttemptOutcome.UNKNOWN_DENIAL: KEY_REFUSED,
        }.get(AttemptOutcome(result.outcome))
        if denial:
            self.outcomes["access"] = denial
            return Observation(RunOutcome.KEY_REFUSED, requested=sent)
        fault = {
            AttemptOutcome.WITHDRAWN_REPEAT: RunOutcome.REFUSED,
            AttemptOutcome.EXPLICIT_EMPTY: RunOutcome.EMPTY,
            AttemptOutcome.VERIFIED_ABSENCE: RunOutcome.REFUSED,
            AttemptOutcome.UNSUPPORTED_REQUEST: RunOutcome.REFUSED,
            AttemptOutcome.ACCESS_REFUSED: RunOutcome.KEY_REFUSED,
            AttemptOutcome.MALFORMED_RESPONSE: RunOutcome.INVALID,
            AttemptOutcome.RATE_LIMITED: RunOutcome.TRANSIENT if sent else RunOutcome.BLOCKED,
            AttemptOutcome.TRANSIENT_FAILURE: RunOutcome.TRANSIENT,
        }.get(AttemptOutcome(result.outcome))
        until = result.retry_after_until
        if not sent and until and until > self.clock():
            fault = RunOutcome.BLOCKED
        return Observation(
            fault,
            until if sent or result.outcome == AttemptOutcome.RATE_LIMITED else None,
            requested=sent,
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
        try:
            response = fetch_run(
                self.access,
                item.model,
                self.site.point,
                run,
                item.window,
                now=self.clock,
                before_send=before_send,
            )
        except RequestNotSentError:
            if veto is None:
                raise
            return veto
        except OpenMeteoError as error:
            self.outcomes[f"{item.model.value}/{run.isoformat()}"] = error.code
            result = settle_acquisition_attempt(claim.token, error, clock=self.clock)
        else:
            result = settle_acquisition_attempt(claim.token, response, clock=self.clock)
        return self._response(result, sent=True)

    def _purchase(self, item: HistoryItem, days: tuple[date, ...]) -> Observation:
        for _ in range(3):
            decision = self._claim(item, days)
            if isinstance(decision, Observation):
                return decision
            claim, owned = decision
            if owned:
                return self._request(item, days, claim)
            while claim.status in ACTIVE_CLAIMS:
                remaining = LAST_REQUEST_START - self.elapsed()
                if remaining <= 0:
                    return Observation(RunOutcome.TRANSIENT, yielded=True)
                expires = (claim.claim_expires_at - self.clock()).total_seconds()
                if expires <= 0:
                    expire_weather_claim(claim.pk, clock=self.clock)
                else:
                    self.wait(min(remaining, expires, 0.25))
                claim.refresh_from_db()
            if claim.status == AttemptStatus.SETTLED:
                return self._response(claim, sent=False)
        return Observation(RunOutcome.TRANSIENT, yielded=True)

    def _member(
        self, member: Member, run: datetime, days: tuple[date, ...]
    ) -> tuple[RunCheck, ...]:
        item = _item(member, run)
        held = self._held(item, days)
        initial = tuple(_check(member, run, day, held) for day in days)
        missing = {row.day for row in initial if row.outcome == RunOutcome.PARTIAL}
        if not missing or held.awaiting_publication or held.slot_blocked:
            return initial
        if self.key_refused:
            result = Observation(RunOutcome.KEY_REFUSED)
        elif self.blocked:
            result = Observation(RunOutcome.BLOCKED)
        elif self.paid_check and self._can_purchase(held):
            result = self._purchase(item, days)
            if result.lost:
                raise LeaseLostError
            if result.yielded:
                self.yielded.add(item)
            if result.fault == RunOutcome.KEY_REFUSED:
                self._record_key_refusal()
            if result.until is not None:
                self._record_request_block(result.until)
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

    def run(self, needed: dict[date, set[Member]]) -> tuple[RunCheck, ...]:
        gates = tuple(
            row
            for member in Member
            if (days := tuple(day for day, members in needed.items() if member in members))
            for row in self._member(member, gate_run(member, self.site.slot), days)
        )
        if not (
            REQUEST_PREVIOUS
            and self.paid_check
            and self.check_at == window_checks(self.site.slot)[-1]
        ):
            return gates
        previous_checks: list[RunCheck] = []
        for gate in gates:
            if gate.outcome in COMPLETE or _item(gate.member, gate.run) in self.yielded:
                continue
            previous = previous_run(gate.member, self.site.slot)
            if (
                previous is not None
                and previous in target_candidates(gate.member, self.site.slot, gate.day).fallbacks
            ):
                previous_checks.extend(self._member(gate.member, previous, (gate.day,)))
        return gates + tuple(previous_checks)
