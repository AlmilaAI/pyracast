from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial

import httpx

from pyracast.hosted_weather.models import HostedRun
from pyracast.method_forecasts import morning_opportunities, runtime
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.openmeteo.access import Access, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.models import MethodIssue, Plant
from tests.support import morning as morning_support
from tests.support.method_issues import enroll, neutral_plant
from tests.support.morning import CATCH_UP, DAY, MINUTE, REFERENCE, Morning, weather

FINAL = CATCH_UP[-1]
LAST_LABEL_DEADLINE = FINAL + timedelta(minutes=30)
LATE = REFERENCE.replace(hour=10, minute=0)
LOCAL_MIDNIGHT = REFERENCE.replace(hour=21, minute=0)
SECOND = timedelta(seconds=1)

Answer = Callable[[httpx.Request], httpx.Response]


def stop(_: httpx.Request) -> httpx.Response:
    raise SystemExit


def unavailable(_: httpx.Request) -> httpx.Response:
    return httpx.Response(503)


@dataclass
class Provider:
    morning: Morning
    answer: Answer = weather
    answer_takes: timedelta = timedelta(0)

    def __post_init__(self) -> None:
        self.morning.transport(self._respond)

    def _respond(self, request: httpx.Request) -> httpx.Response:
        response = self.answer(request)
        self.morning.now += self.answer_takes
        return response

    @property
    def requests(self) -> list[httpx.Request]:
        return self.morning.received


@dataclass
class ComputeClock:
    elapsed: float = 0.0
    spent_after_requests: int | None = None
    requests: list[httpx.Request] = field(default_factory=list)

    def install(self, morning: Morning) -> None:
        morning.monkeypatch.setattr(
            morning_support,
            "deliver_morning_opportunity",
            partial(
                morning_opportunities.deliver_morning_opportunity,
                monotonic=lambda: self.elapsed,
            ),
        )
        morning.monkeypatch.setattr(
            morning_support,
            "deliver_method_issue",
            lambda pk: runtime.deliver_method_issue(pk, monotonic=self.private_time()),
        )

    def private_time(self) -> Callable[[], float]:
        first = True

        def elapsed() -> float:
            nonlocal first
            if first:
                first = False
                return 0.0
            return self.elapsed

        return elapsed

    def counted(self, answer: Answer) -> Answer:
        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if self.spent_after_requests is not None and (
                len(self.requests) >= self.spent_after_requests
            ):
                self.elapsed = 10_000.0
            return answer(request)

        return respond


def fail_access_once(morning: Morning) -> None:
    failed: list[datetime] = []

    def access() -> Access:
        if not failed:
            failed.append(morning.now)
        if morning.now == failed[0]:
            raise OpenMeteoError("provider_request_failed", retryable=True)
        return configured_access()

    morning.monkeypatch.setattr(morning_opportunities, "configured_access", access)


def retry_after_a_minute(morning: Morning) -> None:
    morning.monkeypatch.setattr(runtime, "next_retry_at", lambda now, _attempts: now + MINUTE)


def plant_at_the_same_point(morning: Morning) -> Plant:
    system = morning.system
    system.member.username = "first-member"
    system.member.save(update_fields=("username",))
    system.admin.username = "first-admin"
    system.admin.save(update_fields=("username",))
    system.account.external_account_id = "first-customer"
    system.account.save(update_fields=("external_account_id",))
    with morning.monkeypatch.context() as clock:
        other, plant = neutral_plant(clock)
        enroll(other, plant, clock, at=REFERENCE - 4 * DAY)
    return plant


def catch_up_job(morning: Morning, available_at: datetime) -> MethodSlotJob:
    return MethodSlotJob.objects.create(
        plant=morning.plant, slot_at=REFERENCE, phase="catch_up", available_at=available_at
    )


def used_weather(row: MethodIssue) -> list[HostedRun]:
    ids = [run["id"] for run in row.inputs["target_runs"].values()]
    return list(HostedRun.objects.filter(pk__in=ids))


def assert_labelled_by_their_weather(rows: Iterable[MethodIssue], earliest: datetime) -> None:
    for row in rows:
        assert row.slot_at >= earliest
        assert row.slot_at == datetime.fromisoformat(row.inputs["as_of"])
        assert all(run.fetched_at <= row.slot_at for run in used_weather(row))


def assert_labels_never_decrease(morning: Morning) -> None:
    labels = list(
        morning.rows()
        .filter(reference_at=REFERENCE, status="issued")
        .order_by("pk")
        .values_list("slot_at", flat=True)
    )
    assert labels == sorted(labels)


def send_reminders_at(morning: Morning, *clocks: str) -> None:
    ReminderSchedule.objects.filter(region=morning.system.region).update(times=list(clocks))


def reminder(scheduled_for: datetime) -> NotificationDelivery:
    return NotificationDelivery.objects.get(scheduled_for=scheduled_for)
