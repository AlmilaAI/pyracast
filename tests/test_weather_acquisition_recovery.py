from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from django.db import IntegrityError, OperationalError, transaction
from psycopg.errors import LockNotAvailable

from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.coordination import sweep_expired_weather_claims
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import (
    HostedRunRecheck,
    MorningOpportunity,
    WeatherPurchaseAttempt,
    WeatherService,
)
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.method_forecasts import fetching, morning_opportunities
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_history_attempts import reconcile_pending_feed_attempt
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError, RequestNotSentError
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries
from pyracast.plants.models import Plant
from tests.support.morning import (
    GATE_ICON,
    ICON,
    REFERENCE,
    TICK,
    WINDOW,
    Morning,
    hold_run,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.support.openmeteo import payload
from tests.support.weather_accounts import deny_access, history_calls, refused
from tests.support.weather_acquisitions import AT, FIXED, LATER, NAMED, POINT, purchase, series
from tests.support.weather_loads import (
    ENTRY_START,
    WeatherScenario,
    charged,
    shorten_history,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
REFUSED_RUN = datetime(2020, 1, 1, tzinfo=UTC)
UNAVAILABLE: str = payload("run-unavailable-icon_global")["reason"]
ICON_DOMAIN = "dwd_icon_global_native_model_level"
OUT_OF_RANGE = "Parameter 'start_hour' is out of allowed range from 2024-01-01 to 2026-04-01"


@pytest.mark.parametrize(
    ("model", "status", "reason", "classification"),
    [
        (Model.ICON_GLOBAL, 404, "", "non_400_refusal"),
        (Model.ICON_GLOBAL, 400, None, "missing_error_payload"),
        (Model.ICON_GLOBAL, 400, OUT_OF_RANGE, "endpoint_unverified"),
        pytest.param(Model.ICON_GLOBAL, 400, UNAVAILABLE + "\n", "run_mismatch", id="trailing-lf"),
        (Model.ICON_GLOBAL, 400, UNAVAILABLE.replace("Model", "model"), "literal_mismatch"),
        (Model.ICON_GLOBAL, 400, UNAVAILABLE.replace(ICON_DOMAIN, "wrong"), "domain_mismatch"),
        pytest.param(
            Model.ICON_GLOBAL,
            400,
            UNAVAILABLE.replace("00:00", "01:00"),
            "run_mismatch",
            id="wrong-hour",
        ),
        (Model.GFS_GLOBAL, 400, UNAVAILABLE, "domain_mismatch"),
        *(
            pytest.param(
                model,
                400,
                payload(f"run-unavailable-{model}")["reason"],
                "",
                id=f"recorded-{model}",
            )
            for model in Model
        ),
        pytest.param(
            Model.ICON_GLOBAL,
            400,
            UNAVAILABLE.replace(ICON_DOMAIN, "dwd_icon"),
            "",
            id="unconfirmed-dwd_icon",
        ),
        pytest.param(
            Model.GFS_GLOBAL,
            400,
            UNAVAILABLE.replace(ICON_DOMAIN, "ncep_gfs025"),
            "",
            id="unconfirmed-ncep_gfs025",
        ),
    ],
)
def test_only_verified_absence_is_recorded_across_all_model_domains(
    model: Model, status: int, reason: str | None, classification: str
) -> None:
    item = (
        FIXED
        if reason == OUT_OF_RANGE
        else HistoryItem(
            model, "single_run", REFUSED_RUN, HourWindow(REFUSED_RUN, REFUSED_RUN + 3 * DAY)
        )
    )
    attempt = purchase(item, AT)
    with pytest.raises(OpenMeteoError) as failure:
        fetch_history_item(
            item,
            access_for("synthetic", production=False),
            POINT,
            now=lambda: AT,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(status, json={"error": True, "reason": reason})
            ),
        )
    error = failure.value
    assert error.status_code == status
    assert error.code == ("provider_refused" if classification else "provider_run_unavailable")
    result = settle_acquisition_attempt(attempt.token, error, clock=lambda: AT)
    assert result.refusal_reason_class == classification
    assert result.outcome == ("unsupported_request" if classification else "verified_absence")
    assert result.item.due_at == (None if classification else AT + 30 * DAY)


@pytest.mark.parametrize("arm", [False, True])
def test_sweep_settles_the_original_month_with_no_plant(arm: bool) -> None:
    end = datetime(2026, 5, 31, 23, 58, 59, tzinfo=UTC)
    next_month = end + timedelta(minutes=3)
    attempt = purchase(NAMED, end, arm=arm)
    assert not sweep_expired_weather_claims(clock=lambda: end)
    assert sweep_expired_weather_claims(clock=lambda: next_month) == {
        (Decimal(39), Decimal(35), "paid")
    }
    assert not sweep_expired_weather_claims(clock=lambda: next_month)
    attempt.refresh_from_db()
    assert attempt.status == ("expired_in_flight" if arm else "abandoned_unsent")
    assert attempt.item.active_claim_token is None
    assert attempt.charge_refunded_at == (None if arm else next_month)
    assert history_calls() == int(arm)
    replacement = purchase(NAMED, next_month)
    assert replacement.generation == 2
    assert allowance_used(next_month) == 1


@pytest.mark.parametrize("case", ["young", "legacy", "mature", "equal", "unsent", "expired"])
def test_pending_load_consumes_one_result_even_after_interruption(
    weather: WeatherScenario, case: str
) -> None:
    plant = weather.plant()
    if case == "equal":
        earlier = purchase(NAMED, AT)
        settle_acquisition_attempt(earlier.token, series(NAMED, AT, "unusable"), clock=lambda: AT)
    attempt = purchase(
        NAMED, LATER, arm=case != "unsent", version=2 if case == "equal" else 1, bucket="entry"
    )
    recheck = case in ("legacy", "mature", "equal")
    load = weather_feed(
        plant,
        "active",
        calls=1,
        pending_attempt_token=attempt.token,
        pending_attempt_recheck=recheck,
        no_data_count=3,
    )
    if case in ("unsent", "expired"):
        assert sweep_expired_weather_claims(clock=lambda: LATER + DAY)
        attempt.refresh_from_db()
    else:
        reply = (
            series(NAMED, LATER, "unusable")
            if case == "equal"
            else OpenMeteoError("provider_run_empty", retryable=False)
        )
        attempt = settle_acquisition_attempt(attempt.token, reply, clock=lambda: LATER)
        if case == "equal":
            assert attempt.outcome == "reused_equal"
    for _ in range(2):
        with transaction.atomic():
            reconcile_pending_feed_attempt(load, attempt)
        load.refresh_from_db()
        assert load.pending_attempt_token is None
        assert load.no_data_count == (4 if case == "young" else 3)
        assert charged(load) == int(case != "unsent")


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize(
    "veto",
    [
        "budget",
        "arm_deadline",
        "expired",
        "lease",
        "denied",
        "delay",
        "item_delay",
        "missing",
        "covered",
        "interrupted",
    ],
)
def test_morning_revalidates_before_transport(morning: Morning, veto: str) -> None:
    morning_version(morning)
    morning.hold_previous()
    for member in Member:
        if member != ICON:
            hold_run(member, gate_run(member, REFERENCE), REFERENCE - TICK)
    if veto in ("missing", "item_delay"):
        hold_run(ICON, GATE_ICON - timedelta(hours=6), REFERENCE - TICK)
    morning.cycle(WINDOW[-1] + TICK, deliver=False)
    job = morning.job()
    elapsed = 0.0
    original = fetch_run

    def intervene(*args: Any, **kwargs: Any) -> ModelSeries:
        nonlocal elapsed
        assert WeatherPurchaseAttempt.objects.get().status == "reserved"
        if veto == "interrupted":
            raise RequestNotSentError
        if veto == "budget":
            elapsed = fetching.LAST_REQUEST_START
        elif veto == "arm_deadline":
            elapsed = fetching.LAST_REQUEST_START - 0.001
        elif veto == "expired":
            morning.now += timedelta(seconds=11)
        elif veto == "lease":
            lease = MorningOpportunity.objects.get()
            assert lease.lease_expires_at
            morning.now = lease.lease_expires_at
        elif veto == "denied":
            deny_access(morning.now)
        elif veto == "delay":
            WeatherService.objects.filter(mode="paid").update(rate_limited_until=morning.now + DAY)
        elif veto == "item_delay":
            HostedRunRecheck.objects.update(retry_after_until=morning.now + DAY)
        elif veto == "missing":
            HostedRunRecheck.objects.update(
                cause="mature_confirmed_absence",
                recorded_at=morning.now,
                due_at=morning.now + 30 * DAY,
            )
        else:
            hold_run(ICON, GATE_ICON, morning.now)
        return original(*args, **kwargs)

    morning.monkeypatch.setattr(fetching, "fetch_run", intervene)
    if veto == "interrupted":
        with pytest.raises(RequestNotSentError):
            deliver_method_issue(job.pk, monotonic=lambda: elapsed)
        assert not morning.received
        assert not morning.checks().exists()
        assert WeatherPurchaseAttempt.objects.get().status == "reserved"
        assert sweep_expired_weather_claims(clock=lambda: morning.now + DAY)
        return

    def monotonic() -> float:
        nonlocal elapsed
        sampled = elapsed
        if veto == "arm_deadline" and sampled:
            elapsed = fetching.LAST_REQUEST_START
        return sampled

    deliver_method_issue(job.pk, monotonic=monotonic)
    assert not morning.received
    assert WeatherPurchaseAttempt.objects.get().status == "cancelled_unsent"
    job.refresh_from_db()
    if veto == "lease":
        assert not morning.rows().exists()
        assert not morning.checks().exists()
        return
    assert morning.rows().filter(status="issued").exists()
    checks = [
        r
        for r in morning.checks().get().runs
        if r["member"] == ICON and r["run"] == GATE_ICON.isoformat()
    ]
    assert checks
    assert all(not r["requested"] for r in checks)
    expected = {
        "denied": "key_refused",
        "delay": "skipped_retry_after",
        "item_delay": "skipped_retry_after",
        "missing": "refused_400",
        "covered": "held",
    }
    assert {r["outcome"] for r in checks} == {expected.get(veto, "transient")}
    if veto == "denied":
        assert all(
            r.inputs["provider_outcomes"]["access"] == "provider_access_denied"
            for r in morning.rows().filter(status="issued")
        )
    if veto in ("missing", "item_delay"):
        assert job.requests_blocked_until is None
        assert WeatherService.objects.get(mode="paid").rate_limited_until is None
    if veto == "delay":
        assert job.requests_blocked_until == morning.now + DAY


def _one_missing_run(weather: WeatherScenario) -> tuple[Plant, HistoryItem]:
    from pyracast.openmeteo.series import HourWindow
    from tests.support.weather_loads import TODAY, WeatherKey, complete_horizon, midnight, seed_held

    shorten_history(weather)
    first = TODAY - 3 * DAY
    plant = weather.plant(first=first)
    weather.connect(plant)
    start = midnight(TODAY)
    item = replace(NAMED, run_time=start, window=HourWindow(start, start + 3 * DAY))
    seed_held(plant, complete_horizon(ENTRY_START) - {WeatherKey(item.model, start)})
    return plant, item


def test_expired_unarmed_history_claim_wakes_the_only_planner(weather: WeatherScenario) -> None:
    from pyracast.hosted_weather.coordination import PRE_SEND_CLAIM_TTL
    from pyracast.method_forecasts import weather_history_reconcile as planner

    plant, item = _one_missing_run(weather)
    claim = purchase(item, weather.clock.now, arm=False)
    weather.reconcile()
    assert not weather.publish()
    assert weather.feeds(plant).get().next_work_at == claim.claim_expires_at
    other = weather.plant("Neighbour", longitude=36)
    other_opened = weather.feeds(other).get().opened_at
    weather.reconcile()
    assert weather.feeds(other).get().next_work_at == other_opened
    weather.clock.advance(PRE_SEND_CLAIM_TTL)
    planner.sweep_expired_weather_claims()
    assert weather.feeds(other).get().next_work_at == other_opened
    assert weather.feeds(plant).get().next_work_at == weather.clock.now
    weather.reconcile()
    assert len(delivery_items(weather.feeds(plant).get(), weather.clock.now)) == 1
    assert history_calls() == 0
    assert not weather.requests


def test_a_busy_claim_released_before_slice_end_is_not_a_processing_failure(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.coordination import expire_weather_claim
    from pyracast.method_forecasts import weather_history_delivery as delivery
    from pyracast.method_forecasts.weather_history_reservations import (
        BusyItem,
        reserve_weather_call,
    )

    plant, item = _one_missing_run(weather)
    feed = weather.feeds(plant).get()

    def overlap(*args: Any, **kwargs: Any) -> BusyItem:
        claim = purchase(item, weather.clock.now, arm=False)
        result = reserve_weather_call(*args, **kwargs)
        assert isinstance(result, BusyItem)
        weather.clock.now = claim.claim_expires_at
        assert expire_weather_claim(claim.pk, clock=lambda: weather.clock.now)
        return result

    with weather.monkeypatch.context() as patch:
        patch.setattr(delivery, "reserve_weather_call", overlap)
        weather.slice(feed.pk)
    feed.refresh_from_db()
    assert (feed.status, feed.failures, feed.next_attempt_at) == ("active", 0, None)
    assert not weather.requests
    weather.clock.advance(delivery.UNSENT_REST)
    weather.slice(feed.pk)
    assert len(weather.requests) == charged(feed) == 1


def test_history_continues_past_an_item_claimed_after_planning(weather: WeatherScenario) -> None:
    from pyracast.hosted_weather.models import WeatherFeed
    from pyracast.method_forecasts import weather_history_delivery as delivery
    from tests.support.weather_loads import (
        TODAY,
        WeatherKey,
        complete_horizon,
        midnight,
        request_key,
        seed_held,
    )

    shorten_history(weather)
    first = TODAY - 3 * DAY
    plant = weather.plant(first=first)
    weather.connect(plant)
    icon = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY))
    gfs = WeatherKey(Model.GFS_GLOBAL, midnight(TODAY))
    seed_held(plant, complete_horizon(ENTRY_START) - {icon, gfs})
    weather.reconcile()
    load = weather.feeds(plant).get()
    weather.feeds(plant).update(failures=5)
    claims: list[WeatherPurchaseAttempt] = []

    def overlap(current: WeatherFeed, at: datetime) -> tuple[HistoryItem, ...]:
        plan = delivery_items(current, at)
        claims.append(purchase(plan[0], at))
        return plan

    weather.monkeypatch.setattr(delivery, "delivery_items", overlap)
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, charged(load), load.failures) == ("active", 1, 0)
    assert load.next_work_at == claims[0].claim_expires_at
    assert [request_key(request) for _, request in weather.requests] == [gfs]


@pytest.mark.parametrize("resume", ["claim", "reconcile", "reservation"])
def test_a_survivor_recovers_the_original_debit_before_replacement(
    weather: WeatherScenario, resume: str
) -> None:
    from uuid import uuid4

    from pyracast.hosted_weather.coordination import PRE_SEND_CLAIM_TTL
    from pyracast.hosted_weather.models import WeatherFeed
    from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        ReservedCall,
        reserve_weather_call,
    )

    plant, item = _one_missing_run(weather)
    weather.reconcile()
    load = weather.feeds(plant).get()
    token = uuid4()
    load.status = "collecting"
    load.lease_token = token
    load.lease_expires_at = weather.clock.now + LEASE
    load.save()

    def reserve() -> object:
        return reserve_weather_call(load.pk, token, item, now=lambda: weather.clock.now)

    old = reserve()
    assert isinstance(old, ReservedCall)
    assert reserve() == ReservationDecision.PAUSE
    if resume != "reservation":
        WeatherFeed.objects.filter(pk=load.pk).update(
            status="active", lease_token=None, lease_expires_at=None
        )
        reconcile_weather_feeds(weather.clock.now)
        load.refresh_from_db()
        assert load.pending_attempt_token == old.token
    weather.clock.advance(PRE_SEND_CLAIM_TTL)
    if resume == "claim":
        weather.deliver(load.pk)
        load.refresh_from_db()
        assert (charged(load), load.status, len(weather.requests)) == (1, "active", 1)
        assert load.entry_complete_at
    elif resume == "reconcile":
        reconcile_weather_feeds(weather.clock.now)
        load.refresh_from_db()
        assert (load.pending_attempt_token, charged(load), load.status) == (None, 0, "active")
    else:
        replacement = reserve()
        assert isinstance(replacement, ReservedCall)
        assert replacement.token != old.token
        settle = WeatherPurchaseAttempt.objects.get(token=replacement.token)
        from pyracast.hosted_weather.coordination import arm_attempt

        with transaction.atomic():
            assert arm_attempt(
                settle, weather.clock.now, receipt=settle.weatherreceipt, allowed=True
            )
        settle_acquisition_attempt(
            settle.token,
            OpenMeteoError("provider_refused", retryable=False),
            clock=lambda: weather.clock.now,
        )
        assert reserve() == ReservationDecision.LOST
        load.refresh_from_db()
        assert (load.status, charged(load), load.stop_reason) == ("stopped", 1, "request_refused")
    assert history_calls() == charged(load)
    assert WeatherPurchaseAttempt.objects.get(token=old.token).status == "abandoned_unsent"


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize(
    "end", ["expired", "delay", "contended", "lost", "lost_after_lock", "rate", "access"]
)
def test_a_morning_join_rechecks_authority_and_uses_only_its_own_budget(
    morning: Morning, end: str
) -> None:

    from django.db import connection

    from pyracast.hosted_weather.coordination import PRE_SEND_CLAIM_TTL
    from pyracast.openmeteo.series import HourWindow

    morning_version(morning)
    for member in Member:
        if member != ICON:
            hold_run(member, gate_run(member, REFERENCE), REFERENCE - TICK)
    morning.cycle(REFERENCE + TICK, deliver=False)
    item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", GATE_ICON, HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    )
    job = morning.job()
    if end.startswith("lost"):
        deadline = None if end == "lost" else morning.now
        morning.monkeypatch.setattr(
            morning_opportunities.OpportunityLease, "deadline", lambda _: deadline
        )
        deliver_method_issue(job.pk)
        assert not morning.received
        assert not morning.checks().exists()
        assert not WeatherPurchaseAttempt.objects.exists()
        return
    start = morning.now if end != "expired" else morning.now.replace(month=11, day=30)

    hold, _ = WeatherService.objects.get_or_create(mode="paid")
    claims = [purchase(item, start, arm=end in ("delay", "rate", "access"))]

    def settle(wait: float) -> None:
        assert not connection.in_atomic_block
        assert 0 < wait <= 0.25
        claim = claims[-1]
        if end in ("delay", "rate", "access"):
            reply = (
                OpenMeteoError("provider_access_denied", retryable=False, status_code=403)
                if end == "access"
                else OpenMeteoError(
                    "provider_request_failed",
                    retryable=True,
                    status_code=503 if end == "delay" else 429,
                    retry_after_seconds=60,
                )
            )
            settle_acquisition_attempt(claim.token, reply, clock=lambda: morning.now)
        else:
            assert end == "contended"
            morning.now += PRE_SEND_CLAIM_TTL
            assert sweep_expired_weather_claims(clock=lambda: morning.now)
            if len(claims) < 3:
                claims.append(purchase(item, morning.now, arm=False))

    deliver_method_issue(
        job.pk, wait=settle, monotonic=lambda: (morning.now - REFERENCE).total_seconds()
    )
    checks = [r for r in morning.checks().get().runs if r["member"] == ICON]
    assert checks
    if end == "expired":
        assert len(morning.received) == 1
        assert history_calls() == 0
        assert all(r["requested"] for r in checks)
    else:
        assert not morning.received
        assert {r["outcome"] for r in checks} == {
            "key_refused"
            if end == "access"
            else "skipped_retry_after"
            if end in ("delay", "rate")
            else "transient"
        }
        assert all(not r["requested"] for r in checks)
        job.refresh_from_db()
        assert job.requests_blocked_until == (
            morning.now + timedelta(seconds=60) if end == "rate" else None
        )
        assert len(claims) == (3 if end == "contended" else 1)
        hold.refresh_from_db()
        assert refused() == (end == "access")
        assert hold.rate_limited_until == (
            morning.now + timedelta(seconds=60) if end == "rate" else None
        )


@pytest.mark.parametrize("change", ["publication", "delay", "lease", "new_gap"])
def test_slice_completion_rechecks_coverage_and_private_deadline(
    weather: WeatherScenario, change: str
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery
    from pyracast.method_forecasts.weather_feed_planning import refresh_progress

    plant, item = _one_missing_run(weather)
    weather.reconcile()
    load = weather.feeds(plant).get()
    now = weather.clock.now
    if change in ("delay", "new_gap"):
        claim = purchase(item, now)
        settle_acquisition_attempt(
            claim.token,
            OpenMeteoError(
                "provider_request_failed", retryable=True, status_code=503, retry_after_seconds=7
            ),
            clock=lambda: now,
        )
    elif change == "publication":
        from tests.support.weather_loads import WeatherKey, seed_held

        seed_held(plant, {WeatherKey(item.model, item.window.start)}, fetched_at=now + DAY)

    def check(*args: Any, **kwargs: Any) -> Any:
        if change == "new_gap":
            weather.clock.advance(timedelta(seconds=8))
            args = (args[0], weather.clock.now)
        refresh_progress(*args, **kwargs)
        if change == "lease":
            expires = weather.feeds(plant).get().lease_expires_at
            assert expires
            weather.clock.now = expires

    weather.monkeypatch.setattr(delivery, "refresh_progress", check)
    weather.deliver(load.pk)
    load.refresh_from_db()
    assert load.status == ("collecting" if change == "lease" else "active")
    assert load.failures == 0
    assert load.next_attempt_at is None
    if change == "delay":
        assert load.next_work_at == now + timedelta(seconds=7)
    assert len(weather.requests) == int(change == "lease")


def test_failed_quiet_closure_does_not_strand_a_peer_under_a_hold(weather: WeatherScenario) -> None:
    from django.db import OperationalError

    from pyracast.background.failures import ItemsFailedError
    from pyracast.method_forecasts import weather_history_reconcile as planner
    from tests.support.weather_loads import TODAY, complete_horizon, seed_held

    shorten_history(weather)
    first = TODAY - 3 * DAY
    plants = [weather.plant(str(i), first=first, longitude=35 + i) for i in range(2)]
    for plant in plants:
        weather.connect(plant)
        seed_held(plant, complete_horizon(ENTRY_START))
    blocked, peer = [weather_feed(plant, entry_limit_reached=True) for plant in plants]

    deny_access(weather.clock.now)
    close = planner._close

    def broken(pk: int, *args: Any, **kwargs: Any) -> int | None:
        if pk == blocked.pk:
            raise OperationalError("Interruption")
        return close(pk, *args, **kwargs)

    weather.monkeypatch.setattr(planner, "_close", broken)
    with pytest.raises(ItemsFailedError) as failure:
        planner.reconcile_weather_feeds(weather.clock.now)
    assert failure.value.count == 1
    blocked.refresh_from_db()
    peer.refresh_from_db()
    assert blocked.entry_limit_reached
    assert not blocked.entry_complete_at
    assert not peer.entry_limit_reached
    assert peer.entry_complete_at
    assert not weather.requests


@pytest.mark.parametrize("loss", ["deleted", "cancelled"])
def test_history_handoff_after_feed_or_lease_loss_cannot_spend(
    weather: WeatherScenario, loss: str
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery

    plant, _ = _one_missing_run(weather)
    weather.reconcile()
    load = weather.feeds(plant).get()

    def remove_consumer(*args: Any, **kwargs: Any) -> ModelSeries:
        if loss == "deleted":
            weather.feeds(plant).delete()
        else:
            weather.feeds(plant).update(lease_token=None, lease_expires_at=None, status="active")
        return fetch_history_item(*args, **kwargs)

    weather.monkeypatch.setattr(delivery, "fetch_history_item", remove_consumer)
    weather.deliver(load.pk)
    assert not weather.requests
    assert WeatherPurchaseAttempt.objects.get().status == "cancelled_unsent"
    assert history_calls() == 0
    assert [row.status for row in weather.feeds(plant)] == ([] if loss == "deleted" else ["active"])


@pytest.mark.parametrize("fault", [IntegrityError, OperationalError, LockNotAvailable])
def test_expired_storage_failure_cannot_stop_or_requeue_the_load(
    weather: WeatherScenario, fault: type[Exception]
) -> None:
    plant, _ = _one_missing_run(weather)
    weather.reconcile()
    load = weather.feeds(plant).get()

    def fail_to_store(*args: object, **kwargs: object) -> None:
        weather.clock.advance(LEASE)
        if fault is LockNotAvailable:
            raise OperationalError("Storage lock unavailable") from LockNotAvailable()
        raise fault("Storage failed")

    weather.monkeypatch.setattr("pyracast.hosted_weather.answers.insert_run", fail_to_store)
    weather.deliver(load.pk)
    load.refresh_from_db()
    assert load.lease_expires_at == weather.clock.now
    assert (load.status, load.failures, load.stop_reason, load.next_attempt_at) == (
        "collecting",
        0,
        "",
        None,
    )
    assert load.pending_attempt_token == WeatherPurchaseAttempt.objects.get().token
    assert charged(load) == history_calls() == len(weather.requests) == 1


def test_expired_local_access_failure_cannot_block_other_buyers(
    weather: WeatherScenario,
) -> None:
    from uuid import uuid4

    from pyracast.hosted_weather.models import WeatherFeed
    from pyracast.method_forecasts import weather_history_delivery as delivery
    from pyracast.openmeteo.access import Access

    plant, _ = _one_missing_run(weather)
    weather.reconcile()
    load = weather.feeds(plant).get()
    other_token = uuid4()
    other_expiry = weather.clock.now + 2 * LEASE

    def missing_access() -> Access:
        weather.clock.advance(LEASE)
        WeatherFeed.objects.filter(pk=load.pk).update(
            lease_token=other_token,
            lease_expires_at=other_expiry,
        )
        return access_for("bad key", production=True)

    weather.monkeypatch.setattr(delivery, "configured_access", missing_access)
    weather.deliver(load.pk)
    load.refresh_from_db()
    assert (load.lease_token, load.lease_expires_at) == (other_token, other_expiry)
    assert (load.status, charged(load), load.failures) == ("collecting", 0, 0)
    assert not refused()
    assert not weather.requests


def test_redelivery_consumes_a_permanent_refusal_before_buying(weather: WeatherScenario) -> None:
    plant, item = _one_missing_run(weather)
    weather.reconcile()
    claim = purchase(item, weather.clock.now)
    weather_feed(plant, calls=1, pending_attempt_token=claim.token)
    settle_acquisition_attempt(
        claim.token,
        OpenMeteoError("provider_refused", retryable=False),
        clock=lambda: weather.clock.now,
    )
    load = weather.feeds(plant).get()
    weather.deliver(load.pk)
    load.refresh_from_db()
    assert (load.status, load.stop_reason, charged(load)) == ("stopped", "request_refused", 1)
    assert load.pending_attempt_token is None
    assert not weather.requests


@pytest.mark.parametrize("stage", ["claim", "reservation"])
def test_repeated_expirations_yield_to_the_next_delivery(
    weather: WeatherScenario, stage: str
) -> None:
    from pyracast.hosted_weather.coordination import PRE_SEND_CLAIM_TTL, expire_weather_claim
    from pyracast.method_forecasts import weather_history_delivery as delivery
    from pyracast.method_forecasts import weather_history_reservations as reservations

    plant, item = _one_missing_run(weather)
    weather.reconcile()
    load = weather.feeds(plant).get()

    def abandoned() -> None:
        claim = purchase(
            item, weather.clock.now, arm=False, bucket="entry" if stage == "claim" else ""
        )
        if stage == "claim":
            weather_feed(plant, calls=1, pending_attempt_token=claim.token)
        weather.clock.advance(PRE_SEND_CLAIM_TTL)

    def replaced(pk: int, **kwargs: Any) -> bool:
        assert expire_weather_claim(pk, **kwargs)
        abandoned()
        return True

    if stage == "claim":
        abandoned()
        weather.monkeypatch.setattr(delivery, "expire_weather_claim", replaced)
    else:

        def contended(*args: Any, **kwargs: Any) -> object:
            abandoned()
            return reservations.reserve_weather_call(*args, **kwargs)

        weather.monkeypatch.setattr(delivery, "reserve_weather_call", contended)
        weather.monkeypatch.setattr(reservations, "expire_weather_claim", replaced)
    weather.deliver(load.pk)
    assert not weather.requests
    assert WeatherPurchaseAttempt.objects.filter(status="abandoned_unsent").count() == 3
    assert history_calls() == 1
    assert sweep_expired_weather_claims(clock=lambda: weather.clock.now)
    assert history_calls() == 0


@pytest.mark.parametrize("barrier", ["lock", "deleted", "closed", "revision", "window", "meter"])
def test_quiet_closure_revalidates_candidates(weather: WeatherScenario, barrier: str) -> None:
    from contextlib import nullcontext

    from pyracast.method_forecasts import weather_history_reconcile as planner
    from tests.support.concurrency import row_locked_elsewhere
    from tests.support.weather_loads import WeatherKey, seed_held

    plant, item = _one_missing_run(weather)
    weather.reconcile()
    load = weather.feeds(plant).get()
    seed_held(plant, {WeatherKey(item.model, item.window.start)})
    close = planner._close

    def intervene(pk: int, now: datetime) -> int | None:
        if barrier == "deleted":
            from pyracast.accounts.authorization import Member as AccountMember
            from pyracast.accounts.models import Membership
            from pyracast.trash import RETENTION, purge_expired, trash_region

            member = AccountMember(Membership.objects.get(tenant_id=plant.region.tenant_id).user)
            trash_region(member, plant.region.tenant_id, plant.region_id)
            purge_expired(now + RETENTION + timedelta(seconds=1))
        if barrier == "closed":
            weather.feeds(plant).update(
                entry_complete_at=now - DAY,
                entry_remaining_items=0,
                recent_entry_complete_at=now - DAY,
            )
        if barrier == "revision":
            from pyracast.regions.models import Region

            Region.objects.filter(pk=plant.region_id).update(status="suspended")
        if barrier == "meter":
            from pyracast.metering.models import EpiasConnection

            EpiasConnection.objects.filter(plant=plant).update(enabled=False)
        return close(pk, now)

    from pyracast.hosted_weather.models import WeatherFeed

    weather.monkeypatch.setattr(planner, "_close", intervene)
    if barrier == "window":
        weather.monkeypatch.setattr(planner, "quiet_for_planning", lambda _: False)
    with row_locked_elsewhere(WeatherFeed, load.pk) if barrier == "lock" else nullcontext():
        planner.reconcile_weather_feeds(weather.clock.now)
    if barrier == "deleted":
        assert not Plant.objects.filter(pk=plant.pk).exists()
    load.refresh_from_db()
    assert load.status == "active"
    assert load.entry_complete_at == (
        None
        if barrier in ("window", "lock")
        else weather.clock.now - DAY
        if barrier == "closed"
        else weather.clock.now
    )
    assert not weather.requests


def test_a_private_retry_floor_does_not_delay_other_buyers() -> None:
    claim = purchase(NAMED, AT)
    result = settle_acquisition_attempt(
        claim.token,
        OpenMeteoError("provider_request_failed", retryable=True, status_code=500),
        backoff=LATER,
        clock=lambda: AT,
    )
    assert result.retry_after_until == LATER
    assert result.item.retry_after_until is None
    assert result.item.due_at is None


@pytest.mark.parametrize("reply", ["verified_absence", "explicit_empty", "stored_unusable"])
@pytest.mark.parametrize("legacy", [False, True])
def test_partial_run_recovery_is_shared_even_when_it_adds_no_weather(
    weather: WeatherScenario, reply: str, legacy: bool
) -> None:
    from pyracast.hosted_weather.contracts import contract_sha256
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history
    from tests.support.weather_loads import (
        HOUR,
        TODAY,
        WeatherKey,
        complete_horizon,
        midnight,
        seed_held,
        verified_absence,
        weather_answer,
    )

    shorten_history(weather)
    first = TODAY - 5 * DAY
    plant = weather.plant(first=first)
    weather.connect(plant)
    start = midnight(TODAY - 3 * DAY if legacy else TODAY)
    key = WeatherKey(Model.ICON_GLOBAL, start)
    seed_held(plant, complete_horizon(ENTRY_START) - {key})
    seed_held(plant, [key], fetched_at=start + 6 * HOUR, missing_hour=10)
    now = weather.clock.now
    if legacy:
        HostedRunRecheck.objects.create(
            latitude=39,
            longitude=35,
            mode="paid",
            model=key.model,
            kind=key.kind,
            first_hour=start,
            contract_sha256=contract_sha256("paid", key.model, key.kind),
            cause="legacy_ambiguous_recheck",
            recorded_at=now - DAY,
            due_at=now,
        )
    weather.reconcile()
    load = weather.feeds(plant).get()
    if not legacy:
        assert not delivery_items(load, now)
        now = weather.clock.now = start + 21 * HOUR
    assert len(delivery_items(load, now)) == 1

    def answer(request: httpx.Request) -> httpx.Response:
        if reply == "verified_absence":
            return verified_absence(request)
        if reply == "explicit_empty":
            return weather_answer(request, empty=True)
        data = weather_answer(request).json()
        hourly = data["hourly"]
        hourly["direct_normal_irradiance"] = [None] * len(hourly["time"])
        return httpx.Response(200, json=data)

    weather.answer = answer
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.status == "active"
    # A repair, or a run of today, which no past day waits for: neither is part of the entry.
    assert charged(load) == 0
    assert history_calls() == 1
    assert load.no_data_count == int(reply == "stored_unusable" and not legacy)
    receipt = HostedRunRecheck.objects.get()
    assert receipt.last_validated_outcome == reply
    assert receipt.recovery_observed_at == receipt.recorded_at == now
    assert (receipt.cause, receipt.due_at) == ("", None)
    twin = weather.plant("Twin", first=first)
    weather.connect(twin)
    assert quote_weather_history(twin, now + HOUR).planned == 0
    weather.reconcile()
    assert weather.feeds(twin).get() == load
    assert len(weather.requests) == 1


@pytest.mark.parametrize("trial", [False, True])
@pytest.mark.parametrize("wait", ["publication", "busy", "delay"])
def test_a_load_waits_only_for_outstanding_work_after_progress(
    weather: WeatherScenario, trial: bool, wait: str
) -> None:

    from tests.support.weather_loads import (
        HOUR,
        TODAY,
        WeatherKey,
        complete_horizon,
        midnight,
        seed_held,
    )

    shorten_history(weather)
    first = TODAY - 5 * DAY
    plant = weather.plant(first=first)
    weather.connect(plant)
    keys = {WeatherKey(Model.ICON_GLOBAL, midnight(TODAY - n * DAY)) for n in (1, 2, 3)}
    seed_held(plant, complete_horizon(ENTRY_START) - keys)
    weather.reconcile()
    load = weather.feeds(plant).get()
    now = weather.clock.now
    items = delivery_items(load, now)
    assert [item.window.start for item in items] == sorted(
        (key.first_hour for key in keys), reverse=True
    )
    pending, absent = items[1], items[2]
    miss = purchase(absent, now)
    settle_acquisition_attempt(
        miss.token, OpenMeteoError("provider_run_empty", retryable=False), clock=lambda: now
    )
    retry = None
    if wait == "publication":
        seed_held(plant, [WeatherKey(pending.model, pending.window.start)], fetched_at=now + HOUR)
    else:
        claim = purchase(pending, now)
        retry = claim.claim_expires_at
        if wait == "delay":
            settle_acquisition_attempt(
                claim.token,
                OpenMeteoError(
                    "provider_request_failed",
                    retryable=True,
                    status_code=503,
                    retry_after_seconds=90,
                ),
                clock=lambda: now,
            )
            retry = now + timedelta(seconds=90)
    weather.feeds(plant).update(
        failures=5, no_data_count=20 if trial else 0, next_trial_at=now if trial else None
    )
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, charged(load), load.failures, load.next_work_at) == (
        "active",
        1,
        0,
        retry or now + HOUR,
    )
    assert load.next_trial_at is None


def test_a_peer_repair_does_not_hide_days_already_covered(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history
    from pyracast.method_forecasts.weather_history_progress import weather_history_progress
    from tests.support.weather_loads import (
        HOUR,
        TODAY,
        WeatherKey,
        complete_horizon,
        midnight,
        seed_held,
    )

    shorten_history(weather)
    first = TODAY - 4 * DAY
    plant = weather.plant(first=first + DAY)
    weather.connect(plant)
    peer = weather.plant("Peer", first=first)
    weather.connect(peer)
    start = midnight(first)
    key = WeatherKey(Model.ICON_GLOBAL, start)
    seed_held(plant, complete_horizon(ENTRY_START) - {key})
    seed_held(plant, [key], fetched_at=start + 6 * HOUR, missing_hour=10)
    now = weather.clock.now
    (item,) = quote_weather_history(peer, now).keys
    before = quote_weather_history(plant, now)
    assert before.ready == before.total > 0
    load = weather.feeds(plant).get()
    claim = purchase(item, now, version=2)
    assert quote_weather_history(peer, now).deferred_until == claim.claim_expires_at
    assert quote_weather_history(plant, now) == before
    assert weather_history_progress(plant, now).ready == before.total
    weather.reconcile()
    load.refresh_from_db()
    assert not load.entry_complete_at
    assert load.next_work_at == claim.claim_expires_at
    assert not weather.requests


def test_a_failed_expiry_does_not_block_morning_dispatch_or_other_refunds(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    from django.db import OperationalError

    from pyracast.hosted_weather import coordination
    from pyracast.orchestration.kinds import METHOD_ISSUE

    broken = purchase(NAMED, AT, arm=False)
    peer = purchase(FIXED, AT, arm=False)
    expire = coordination.expire_weather_claim

    def fail_one(pk: int, **kwargs: Any) -> bool:
        if pk == broken.pk:
            raise OperationalError("failed expiry")
        return expire(pk, **kwargs)

    morning.monkeypatch.setattr(coordination, "expire_weather_claim", fail_one)
    sent = morning.cycle(REFERENCE + TICK, deliver=False)
    assert sent[METHOD_ISSUE.queue] == [MorningOpportunity.objects.get().pk, morning.job().pk]
    assert "weather_claim_expiry_failed" in caplog.text
    peer.refresh_from_db()
    broken.refresh_from_db()
    assert (peer.status, broken.status) == ("abandoned_unsent", "reserved")
    assert history_calls() == 1


def test_sweep_ignores_a_claim_already_refunded_by_a_buyer(weather: WeatherScenario) -> None:
    from pyracast.hosted_weather import coordination
    from pyracast.hosted_weather.accounting import lock_receipt
    from tests.support.concurrency import committed_elsewhere

    claim = purchase(NAMED, AT, arm=False)
    expire = coordination.expire_weather_claim

    def buyer_first(pk: int, **kwargs: Any) -> bool:
        def cancel() -> None:
            receipt = lock_receipt(claim.token, refund=True)
            pending = coordination.lock_attempt(claim.token)
            assert not coordination.arm_attempt(pending, LATER, receipt=receipt, allowed=False)

        committed_elsewhere(cancel)
        return expire(pk, **kwargs)

    weather.monkeypatch.setattr(coordination, "expire_weather_claim", buyer_first)
    assert not sweep_expired_weather_claims(clock=lambda: LATER)
    claim.refresh_from_db()
    assert claim.charge_refunded_at == LATER
    assert history_calls() == 0
