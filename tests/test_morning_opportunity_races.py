from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest
from django.conf import LazySettings
from django.db import connection, connections, transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.models import (
    HostedRun,
    MorningOpportunity,
    Usage,
    WeatherFeed,
    WeatherHistorySettings,
    WeatherPurchaseAttempt,
    WeatherService,
    WeatherUsage,
)
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.method_forecasts.weather_history_delivery import deliver_weather_feed
from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds
from pyracast.plants.models import MethodIssue, Plant
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.late_morning import LAST_LABEL_DEADLINE, plant_at_the_same_point
from tests.support.method_issues import recorded_access, weather_transport
from tests.support.morning import (
    CATCH_UP,
    DAY,
    GATE_ICON,
    ICON,
    REFERENCE,
    TICK,
    TOMORROW,
    Morning,
    hold_run,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("plants", [0, 2])
@pytest.mark.parametrize("lost", [False, True])
def test_forward_and_morning_share_the_claim_and_keep_the_original_charge(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    request: pytest.FixtureRequest,
    plants: int,
    lost: bool,
) -> None:
    if plants:
        scenario = request.getfixturevalue("morning")
        plant_at_the_same_point(scenario)
        morning_version(scenario)
        CollectionJob.objects.update(status="succeeded")
    recorded_access(monkeypatch, settings)
    WeatherHistorySettings.objects.get_or_create(pk=1)
    with transaction.atomic():
        feed = ensure_weather_feed(39, 35, "Europe/Istanbul", REFERENCE - 4 * DAY)
    cursor = REFERENCE.replace(hour=4, minute=59)
    WeatherFeed.objects.filter(pk=feed.pk).update(
        entry_complete_at=cursor,
        entry_remaining_items=0,
        recent_entry_complete_at=cursor,
        forward_cursor=cursor,
        next_work_at=cursor,
    )
    feed.refresh_from_db()
    now = CATCH_UP[0]
    monkeypatch.setattr(timezone, "now", lambda: now)
    for member in set(Member) - {ICON}:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    assert delivery_items(feed, now) == ()
    now = LAST_LABEL_DEADLINE
    for member in (Member.AIFS025, Member.IFS025):
        hold_run(member, GATE_ICON, now - TICK)
    (missing,) = delivery_items(feed, now)
    assert (missing.model.value, missing.run_time) == (ICON.value, GATE_ICON)
    entered, release = Event(), Event()

    def forward() -> None:
        try:
            deliver_weather_feed(feed.pk)
        finally:
            connections.close_all()

    def answer(call: httpx.Request) -> httpx.Response:
        assert is_gate(call, ICON)
        assert not connection.in_atomic_block
        if not entered.is_set():
            entered.set()
            assert release.wait(30)
        else:
            assert lost
            active = WeatherPurchaseAttempt.objects.get(status="armed")
            assert active.buyer == "morning"
            release.set()
            history.result(timeout=30)
            active.item.refresh_from_db()
            assert active.item.active_claim_token == active.token
        return weather(call)

    def join(delay: float) -> None:
        assert 0 < delay <= 0.25
        assert not connection.in_atomic_block
        release.set()
        history.result(timeout=30)

    calls = weather_transport(monkeypatch, answer)
    with ThreadPoolExecutor(max_workers=1) as worker:
        history = worker.submit(forward)
        try:
            assert entered.wait(30)
            original = WeatherPurchaseAttempt.objects.get()
            assert (original.buyer, original.status) == ("history", "armed")
            feed.refresh_from_db()
            assert feed.pending_attempt_bucket == "forward"
            if lost:
                now = original.claim_expires_at
                assert expire_weather_claim(original.pk, clock=lambda: now)
            WeatherService.objects.filter(mode="paid").update(unverified_opening_weight=None)
            schedule_morning_opportunities(now)
            row = MorningOpportunity.objects.get()
            assert row.check_at == CATCH_UP[-1]
            deliver_morning_opportunity(row.pk, wait=join)
        finally:
            release.set()
        history.result(timeout=30)
    original.refresh_from_db()
    assert (original.status, original.charge_refunded_at) == ("settled", None)
    assert (original.expired_at is not None) == lost
    assert WeatherUsage.objects.get(usage_class=Usage.FORWARD).calls == 1
    assert WeatherUsage.objects.filter(usage_class=Usage.MORNING).values_list(
        "calls", flat=True
    ).first() == (1 if lost else None)
    assert HostedRun.objects.filter(model=ICON, run_time=GATE_ICON).count() == 1
    row.refresh_from_db()
    assert (row.status, row.all_gates_settled) == ("sealed", True)
    saved = MorningOpportunity.objects.values().get()
    deliver_morning_opportunity(row.pk)
    if plants:
        scenario.cycle(now)
        views = list(
            MethodIssue.objects.filter(target_date=TOMORROW).values_list(
                "inputs__weather_ids", flat=True
            )
        )
        assert len(views) == 2
        assert views[0] == views[1]
    else:
        assert not MethodIssue.objects.exists()
    assert MorningOpportunity.objects.values().get() == saved
    assert len(calls) == 1 + int(lost)
    reconcile_weather_feeds(now + TICK)
    feed.refresh_from_db()
    assert feed.forward_cursor == GATE_ICON.replace(hour=8)


def test_a_purge_during_collection_and_the_last_purge_preserve_point_work(morning: Morning) -> None:
    neighbor = plant_at_the_same_point(morning)
    morning_version(morning)
    CollectionJob.objects.update(status="succeeded")
    morning.now = REFERENCE + TICK
    schedule_morning_opportunities(morning.now)
    row = MorningOpportunity.objects.get()

    def remove(tenant: int, region: int) -> None:
        member = Membership.objects.get(tenant_id=tenant).user
        before = MorningOpportunity.objects.values().get(pk=row.pk)
        attempts = list(WeatherPurchaseAttempt.objects.order_by("pk").values())
        trash_region(WorkspaceMember(member), tenant, region)
        assert purge_expired(morning.now + RETENTION) == {"regions": 1, "plants": 1}
        assert MorningOpportunity.objects.values().get(pk=row.pk) == before
        assert list(WeatherPurchaseAttempt.objects.order_by("pk").values()) == attempts

    def answer(request: httpx.Request) -> httpx.Response:
        if len(morning.received) == 1:
            assert MorningOpportunity.objects.get().status == "running"
            assert WeatherPurchaseAttempt.objects.count() == 1
            remove(neighbor.region.tenant_id, neighbor.region_id)
        return weather(request)

    morning.transport(answer)
    deliver_morning_opportunity(row.pk)
    assert not Plant.objects.filter(pk=neighbor.pk).exists()
    morning.cycle(morning.now)
    assert morning.rows().count() == 3
    assert len(morning.received) == 4
    remove(morning.system.tenant.pk, morning.system.region.pk)
    morning.now += DAY
    schedule_morning_opportunities(morning.now)
    deliver_morning_opportunity(MorningOpportunity.objects.get(reference_at=REFERENCE + DAY).pk)
    assert len(morning.received) == 8
    assert MorningOpportunity.objects.filter(status="sealed", all_gates_settled=True).count() == 2
