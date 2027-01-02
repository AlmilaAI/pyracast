from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import httpx
import pytest
from django.conf import LazySettings
from django.db import connections, transaction
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import (
    HostedRun,
    WeatherFeed,
    WeatherHistorySettings,
    WeatherPurchaseAttempt,
    WeatherService,
)
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob
from pyracast.method_forecasts.retrospective_throttle import live_priority
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds
from pyracast.orchestration.dispatcher import dispatch_epias, phases
from pyracast.orchestration.kinds import KINDS, METHOD_ISSUE, register_actors
from pyracast.plants.approval import decide_review
from pyracast.plants.models import MethodIssue, MethodIssueStatus, Plant, PlantConfiguration
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.immutable_rows import replace_rows
from tests.support.late_morning import LATE, SECOND, plant_at_the_same_point
from tests.support.method_issues import (
    accept_any_record,
    enroll,
    neutral_plant,
    recorded_access,
    weather_transport,
)
from tests.support.morning import (
    CATCH_UP,
    DAY,
    GATE_ICON,
    GFS,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    hold_run,
    is_gate,
    is_previous,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)
OPEN = REFERENCE - 4 * DAY


def feed(longitude: float = 35) -> WeatherFeed:
    with transaction.atomic():
        return ensure_weather_feed(39, longitude, "Europe/Istanbul", OPEN)


def dispatch(at: datetime, *, private: bool = True) -> None:
    broker = StubBroker()
    actors = register_actors(broker)
    deliveries = {kind.actor: kind.deliver for kind in KINDS}
    try:
        assert not dict(phases(actors, at))["method"]().error
        queue = broker.queues[METHOD_ISSUE.queue]
        while not queue.empty():
            message = Message.decode(queue.get_nowait())
            if private or message.actor_name != METHOD_ISSUE.actor:
                deliveries[message.actor_name](message.args[0])
    finally:
        broker.close()


@pytest.fixture
def point(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> WeatherFeed:
    recorded_access(monkeypatch, settings)
    WeatherHistorySettings.objects.get_or_create(pk=1)
    return feed()


def check_gates(received: list[httpx.Request], reference: datetime) -> None:
    assert [request.url.params["models"] for request in received] == list(Member)
    assert set(HostedRun.objects.values_list("model", "run_time")) == {
        (member, gate_run(member, reference)) for member in Member
    }


@pytest.mark.parametrize("state", ["short", "stale", "suspended", "unfacted", "purged"])
def test_morning_gates_do_not_require_a_ready_plant(
    point: WeatherFeed, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    if state != "unfacted":
        facts = enroll(system, plant, monkeypatch, at=OPEN)
        if state == "stale":
            Morning(system, plant, facts, monkeypatch).meter_day(REFERENCE.date() - 14 * DAY)
    now = OPEN
    monkeypatch.setattr(timezone, "now", lambda: now)
    if state in ("suspended", "purged"):
        assert decide_review(system.admin, plant.region_id, "suspend", reason="Review")
    if state == "purged":
        trash_region(WorkspaceMember(system.member), system.tenant.pk, plant.region_id)
        now += RETENTION + DAY
        for _ in range(5):
            purge_expired(now)
        assert not Plant.objects.exists()
    shift = RETENTION if state == "purged" else timedelta()
    received = weather_transport(monkeypatch, weather)
    for check in (*WINDOW, *CATCH_UP):
        now = check + TICK + shift
        dispatch(now)
        if check == REFERENCE:
            check_gates(received, REFERENCE + shift)
        if check == WINDOW[-1] and state in ("short", "stale"):
            assert (
                list(MethodIssue.objects.values_list("status", flat=True))
                == [MethodIssueStatus.SHORT_METER_HISTORY] * 3
            )
    check_gates(received, REFERENCE + shift)
    if state not in ("short", "stale"):
        assert not MethodIssue.objects.exists()


@pytest.mark.parametrize("short_history", [False, True])
def test_day_after_gap_gets_one_evening_run_at_the_end_of_the_window(
    point: WeatherFeed, monkeypatch: pytest.MonkeyPatch, short_history: bool
) -> None:
    if short_history:
        system, plant = neutral_plant(monkeypatch)
        enroll(system, plant, monkeypatch, at=OPEN)
    now: datetime
    monkeypatch.setattr(timezone, "now", lambda: now)
    received = weather_transport(
        monkeypatch, lambda r: weather(r, missing=57 if is_gate(r, ICON) else None)
    )
    counts = []
    for check in WINDOW:
        now = check + TICK
        before = len(received)
        dispatch(now)
        counts.append(len(received) - before)
    assert counts == [4, 1, 2]
    assert [i for i, r in enumerate(received) if is_previous(r)] == [6]
    assert all(is_gate(r, ICON) for r in received[4:6])
    assert HostedRun.objects.filter(model=ICON, run_time=GATE_ICON - 360 * MINUTE).exists()
    assert list(MethodIssue.objects.values_list("status", flat=True)) == [
        MethodIssueStatus.SHORT_METER_HISTORY
    ] * (3 if short_history else 0)


def deliver_in_thread(job_id: int) -> None:
    try:
        deliver_method_issue(job_id)
    finally:
        connections.close_all()


def consume(jobs: list[int], order: str) -> None:
    if order == "together":
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(deliver_in_thread, jobs))
    else:
        for job in reversed(jobs) if order == "b-first" else jobs:
            deliver_method_issue(job)


@pytest.mark.parametrize("order", ["alone", "a-first", "b-first", "together"])
@pytest.mark.parametrize("identical", [False, True])
def test_partial_crossing_a_check_is_read_once_before_repair(
    morning: Morning, order: str, identical: bool
) -> None:
    feed()
    morning_version(morning)
    if order != "alone":
        plant_at_the_same_point(morning)
    if identical:
        hold_run(ICON, GATE_ICON, REFERENCE - TICK, missing=57)
    times = []

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, ICON):
            times.append(morning.now)
            if len(times) == 1:
                morning.now = WINDOW[1] + 2 * SECOND
                return weather(request, missing=57)
        return weather(request)

    morning.transport(answer)
    start = WINDOW[1] - TICK
    for at in (start, WINDOW[1] + TICK, WINDOW[2] + TICK):
        morning.now = at
        dispatch(at, private=False)
        jobs = list(MethodSlotJob.objects.order_by("plant_id").values_list("pk", flat=True))
        consume(jobs, order)
    assert list(
        WeatherPurchaseAttempt.objects.filter(opportunity_at=REFERENCE).values_list(
            "item__model", flat=True
        )
    ) == [ICON]
    assert times == [start, WINDOW[2] + TICK]
    assert [r.url.params["models"] for r in morning.received] == [*Member, ICON]
    assert set(MethodCheck.objects.values_list("check_at", flat=True)) == set(WINDOW[1:3])
    assert set(
        MethodIssue.objects.filter(target_date=TOMORROW).values_list("inputs__as_of", flat=True)
    ) == {(WINDOW[1] + 2 * SECOND).isoformat()}
    assert morning.rows().count() == 3
    assert set(morning.rows().values_list("status", flat=True)) == {"issued"}
    assert HostedRun.objects.filter(model=ICON, run_time=GATE_ICON).count() == 2


@pytest.mark.parametrize("order", ["a-first", "b-first"])
def test_later_commit_cannot_change_a_sibling_view(morning: Morning, order: str) -> None:
    feed()
    morning_version(morning)
    plant_at_the_same_point(morning)
    morning.now = REFERENCE + TICK
    dispatch(morning.now, private=False)
    jobs = list(MethodSlotJob.objects.order_by("plant_id").values_list("pk", flat=True))
    first, second = jobs if order == "a-first" else reversed(jobs)
    deliver_method_issue(first)
    late = hold_run(ICON, GATE_ICON - DAY, morning.now)
    morning.now += TICK
    deliver_method_issue(second)
    rows = list(MethodIssue.objects.filter(target_date=TOMORROW))
    assert len(rows) == 2
    assert (
        len(
            {
                (r.inputs["as_of"], tuple(r.inputs["weather_ids"]), r.inputs["history_sha256"])
                for r in rows
            }
        )
        == 1
    )
    assert all(late not in row.inputs["weather_ids"] for row in rows)


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("crash", [False, True])
def test_final_check_does_not_rebuy_a_lost_answer(morning: Morning, crash: bool) -> None:
    feed()
    plant_at_the_same_point(morning)
    morning_version(morning)
    morning.hold_previous()
    lost: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, GFS) and not lost:
            lost.append(request)
            if crash:
                raise SystemExit
            raise httpx.ReadTimeout("Lost", request=request)
        return weather(request)

    morning.transport(answer)
    morning.now = LATE
    if crash:
        with pytest.raises(SystemExit):
            dispatch(LATE)
        morning.now += LEASE + TICK
    dispatch(morning.now)
    assert sum(is_gate(r, GFS) for r in morning.received) == 1
    rows = list(MethodIssue.objects.filter(target_date=TOMORROW))
    assert len(rows) == 2
    assert len({(r.inputs["as_of"], tuple(r.inputs["weather_ids"])) for r in rows}) == 1


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("plants", [0, 1, 3])
def test_morning_outage_budget_belongs_to_the_point(
    point: WeatherFeed, monkeypatch: pytest.MonkeyPatch, plants: int
) -> None:
    for n in range(plants):
        system, plant = neutral_plant(monkeypatch, label=str(n))
        facts = enroll(system, plant, monkeypatch, at=OPEN)
        scenario = Morning(system, plant, facts, monkeypatch)
        if n == 0:
            scenario.hold_previous()
            morning_version(scenario)
    accept_any_record(monkeypatch)
    now: datetime
    monkeypatch.setattr(timezone, "now", lambda: now)
    received = weather_transport(monkeypatch, lambda _: httpx.Response(503))
    for check in (*WINDOW, *CATCH_UP):
        now = check + TICK
        dispatch(now)
    assert len(received) == 37
    assert sum(map(is_previous, received)) == 1
    assert WeatherPurchaseAttempt.objects.filter(buyer="morning").count() == 37


@pytest.mark.usefixtures("paid_road_only")
def test_service_delay_covers_the_point_but_leaves_other_points_free(morning: Morning) -> None:
    feed()
    plant_at_the_same_point(morning)
    morning_version(morning)
    with morning.monkeypatch.context() as patch:
        other, plant = neutral_plant(patch, label="east")
        other.region.longitude = 36
        other.region.save(update_fields=("longitude",))
        assert plant.current_configuration is not None
        replace_rows(
            PlantConfiguration.objects.filter(pk=plant.current_configuration.pk),
            longitude=36,
        )
        plant.current_configuration.refresh_from_db()
        enroll(other, plant, patch, at=OPEN)
    feed(36)

    def east(request: httpx.Request) -> bool:
        return float(request.url.params["longitude"]) == 36

    def answer(request: httpx.Request) -> httpx.Response:
        if not east(request) and is_gate(request, ICON):
            return httpx.Response(503, headers={"Retry-After": "600"})
        return weather(request)

    morning.transport(answer)
    for check in WINDOW[:2]:
        morning.now = check + TICK
        dispatch(morning.now)
    assert sum(not east(r) for r in morning.received) == 1
    assert sum(map(east, morning.received)) == 4
    for record in MethodCheck.objects.exclude(job__plant=plant).filter(check_at=WINDOW[1]):
        assert {r["outcome"] for r in record.runs} == {"skipped_retry_after"}


def test_upcoming_empty_point_check_protects_live_work(
    point: WeatherFeed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.market_directory import request_directory_refresh

    now: datetime
    monkeypatch.setattr(timezone, "now", lambda: now)
    request_directory_refresh([DirectoryScope.SETTLEMENT], WINDOW[-1])
    weather_transport(monkeypatch, lambda _: httpx.Response(503))
    now = WINDOW[-1] + TICK
    dispatch(now)
    broker = StubBroker()
    actors = register_actors(broker)
    now = CATCH_UP[0] - 3 * MINUTE
    assert (live_priority(now), dispatch_epias(actors, now=now)) == (True, 0)
    weather_transport(monkeypatch, weather)
    now = CATCH_UP[0] + TICK
    dispatch(now)
    assert (live_priority(now), dispatch_epias(actors, now=now)) == (False, 1)
    broker.close()


def test_empty_point_closes_forward_work_even_during_a_history_hold(
    point: WeatherFeed, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = CATCH_UP[0]
    monkeypatch.setattr(timezone, "now", lambda: now)
    WeatherService.objects.filter(mode="paid").update(unverified_opening_weight=None)
    cursor = REFERENCE.replace(hour=4, minute=59)
    WeatherFeed.objects.filter(pk=point.pk).update(
        entry_complete_at=cursor,
        entry_remaining_items=0,
        recent_entry_complete_at=cursor,
        forward_cursor=cursor,
    )
    for member in set(Member) - {ICON}:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    received = weather_transport(monkeypatch, weather)
    dispatch(now)
    now += MINUTE
    reconcile_weather_feeds(now)
    point.refresh_from_db()
    assert (len(received), point.forward_cursor > cursor) == (1, True)
    assert is_gate(received[0], ICON)
    assert HostedRun.objects.filter(model=ICON, run_time=GATE_ICON).exists()
    assert list(WeatherPurchaseAttempt.objects.values_list("buyer", "opportunity_at")) == [
        ("morning", CATCH_UP[0])
    ]
    assert point.forward_cursor == REFERENCE.replace(minute=30)
