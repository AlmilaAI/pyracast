from datetime import date, datetime

import httpx
import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import HostedRun, MorningOpportunity, WeatherPurchaseAttempt
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.selection import evaluate_held_weather, summaries, summary
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.metering.market_admission import may_claim
from pyracast.metering.market_priority import LOOKUP, METER, SETTLEMENT
from pyracast.metering.models import MarketAccount
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.morning_schedule import morning_opportunity_open, opportunity
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries
from pyracast.orchestration.kinds import EIC_LOOKUP, METERING, SETTLEMENT_DIRECTORY
from tests.support.hosted_weather import POINT
from tests.support.late_morning import plant_at_the_same_point
from tests.support.morning import (
    CATCH_UP,
    DAY,
    GATE_ICON,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    hold_run,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_acquisitions import purchase

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("kind", [METER, LOOKUP, SETTLEMENT])
def test_an_opportunity_opened_after_reservation_prevents_history_delivery(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = CATCH_UP[0]
    MarketAccount.objects.update_or_create(
        pk=1, defaults={"kind": kind, "work_id": 5, "reserved_until": at + TICK}
    )
    opportunity(POINT, Mode.PAID, "Europe/Istanbul", REFERENCE, at).save()
    with transaction.atomic():
        assert not may_claim(
            kind, 5, at, require_reservation=True, extra_live_due=morning_opportunity_open
        )
    assert MarketAccount.objects.get().reserved_until is None
    monkeypatch.setattr(timezone, "now", lambda: at)
    actor = next(job for job in (EIC_LOOKUP, METERING, SETTLEMENT_DIRECTORY) if job.actor == kind)
    MarketAccount.objects.filter(pk=1).update(kind=kind, work_id=5, reserved_until=at + TICK)
    with CaptureQueriesContext(connection) as queries:
        actor.deliver(5)
    assert any(MorningOpportunity._meta.db_table in query["sql"] for query in queries)
    account = MarketAccount.objects.get()
    assert account.reserved_until is None
    assert account.lease_token is None


def test_a_late_equal_confirmation_cannot_settle_an_earlier_gap(morning: Morning) -> None:
    member = Member.IFS025
    run = gate_run(member, REFERENCE)
    item = HistoryItem(Model(member), "single_run", run, HourWindow(run, run + 3 * DAY))

    def partial(at: datetime) -> ModelSeries:
        return fetch_history_item(
            item,
            configured_access(),
            POINT,
            now=lambda: at,
            transport=httpx.MockTransport(lambda request: weather(request, missing=15)),
        )

    first = purchase(item, REFERENCE - TICK)
    settle_acquisition_attempt(
        first.token, partial(REFERENCE - TICK), clock=lambda: REFERENCE - TICK
    )
    morning_version(morning)
    morning.transport(lambda r: httpx.Response(503) if is_gate(r, member) else weather(r))
    morning.cycle(WINDOW[-1] + TICK)
    earlier = MorningOpportunity.objects.get(status="sealed")
    before = list(morning.rows().values())
    records = earlier.runs
    assert not earlier.all_gates_settled
    assert earlier.weather_ids is not None
    assert earlier.snapshot_at is not None
    snapshot = tuple(map(summary, summaries(HostedRun.objects.filter(pk__in=earlier.weather_ids))))
    late = run + DAY
    equal = purchase(item, late, version=2)
    result = settle_acquisition_attempt(equal.token, partial(late), clock=lambda: late)
    assert result.outcome == "reused_equal"
    day = REFERENCE.date()
    requirement: dict[HistoryItem, tuple[date, ...]] = {item: (day,)}
    for cutoff, repairable in ((earlier.snapshot_at, True), (late, False)):
        held = evaluate_held_weather(
            POINT, Mode.PAID, requirement, cutoff=cutoff, zone=earlier.timezone, snapshot=snapshot
        )
        assert held[item].days[day].repairable is repairable
    earlier.refresh_from_db()
    assert earlier.runs == records
    assert not earlier.all_gates_settled
    assert list(morning.rows().values()) == before


def test_complementary_whole_revisions_need_no_private_repair(morning: Morning) -> None:
    plant_at_the_same_point(morning)
    morning_version(morning)
    first = hold_run(ICON, GATE_ICON, REFERENCE - TICK, missing=9)
    second = hold_run(ICON, GATE_ICON, REFERENCE - TICK, version=2, missing=33)
    morning.cycle(REFERENCE + TICK)
    assert [request.url.params["models"] for request in morning.received] == [
        m for m in Member if m != ICON
    ]
    assert not WeatherPurchaseAttempt.objects.filter(item__model=ICON).exists()
    sealed = MorningOpportunity.objects.get()
    assert sealed.all_gates_settled
    assert sealed.weather_ids is not None
    assert {first, second}.issubset(sealed.weather_ids)
    assert morning.rows().get(target_date=TOMORROW).inputs["target_runs"][ICON]["id"] == first
    assert (
        morning.rows().get(target_date=REFERENCE.date()).inputs["target_runs"][ICON]["id"] == second
    )


def test_a_busy_gate_passes_a_rate_limit_to_the_next_opportunity(morning: Morning) -> None:
    from pyracast.hosted_weather.coordination import (
        arm_attempt,
        lock_feedback,
        lock_item,
        reserve_attempt,
    )
    from pyracast.hosted_weather.models import AttemptPurpose
    from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
    from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
    from pyracast.openmeteo.client import OpenMeteoError

    at = WINDOW[1] - TICK
    item = HistoryItem(
        Model(ICON), "single_run", GATE_ICON, HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    )
    with transaction.atomic():
        lock_feedback(Mode.PAID, REFERENCE)
        attempt = reserve_attempt(
            lock_item(POINT, Mode.PAID, item),
            1,
            at,
            purpose=AttemptPurpose.INITIAL,
            slot=REFERENCE,
            opportunity=REFERENCE,
        )
        assert arm_attempt(attempt, at, allowed=True)
    morning.now = WINDOW[1]
    schedule_morning_opportunities(morning.now)
    row = MorningOpportunity.objects.get()

    def settle(delay: float) -> None:
        assert not connection.in_atomic_block
        assert len(morning.received) == 3
        settle_acquisition_attempt(
            attempt.token,
            OpenMeteoError(
                "provider_request_failed", retryable=True, status_code=429, retry_after_seconds=60
            ),
            clock=lambda: morning.now,
        )

    deliver_morning_opportunity(row.pk, wait=settle)
    row.refresh_from_db()
    assert len(morning.received) == 3
    assert row.runs
    assert {r["outcome"] for r in row.runs if r["member"] == ICON} == {"skipped_retry_after"}
    assert row.blocked_until == morning.now + MINUTE
