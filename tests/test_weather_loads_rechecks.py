import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.db import connections
from django.utils.html import strip_tags

from pyracast.hosted_weather import plan
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunRecheck,
    WeatherFeed,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.plan import HistoryItem, Kind
from pyracast.hosted_weather.rechecks import MAX_FAILURES
from pyracast.method_forecasts import (
    retrospective,
    weather_feed_planning,
)
from pyracast.method_forecasts.weather_feed_planning import delivery_items, refresh_progress
from pyracast.method_forecasts.weather_history_reservations import (
    ArmedCalls,
    ReservationDecision,
    ReservedCall,
    reserve_weather_call,
)
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import (
    Plant,
)
from tests.support.concurrency import committed_elsewhere
from tests.support.delivery_health import health_count
from tests.support.openmeteo import body
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    ENTRY_START,
    EVENING_MODELS,
    GATE_DAY,
    HOUR,
    JUNE,
    RECHECK_INTERVAL,
    REFUSED_RUN,
    SECOND,
    TODAY,
    WeatherKey,
    WeatherScenario,
    charged,
    complete_horizon,
    history_rows,
    incident_pair,
    midnight,
    missing_keys,
    new_load,
    observe_missing_run,
    plant_without_weather,
    quote_has,
    quote_history,
    record_day,
    request_key,
    seed_held,
    shorten_history,
    store_answer,
    verified_absence,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import (
    weather as weather,
)

pytestmark = pytest.mark.django_db(transaction=True)


def _hold_new_eligible_runs(
    weather: WeatherScenario, plant: Plant, first: date, last: date
) -> None:
    current = weather.clock.now.date()
    added = complete_horizon(first, current) - complete_horizon(first, last)
    seed_held(plant, added, fetched_at=weather.clock.now)


def _plant_for_recorded_answer(weather: WeatherScenario, key: WeatherKey) -> Plant:
    # The refusal includes its UTC run stamp, which predates the named archive.
    if key.kind == "single_run":
        weather.monkeypatch.setattr(
            weather_feed_planning,
            "_entry",
            lru_cache(maxsize=16)(weather_feed_planning._entry.__wrapped__),
        )
        weather.monkeypatch.setattr(plan, "SINGLE_RUNS_FROM", key.first_hour)
        weather.monkeypatch.setattr(plan, "FIXED_THROUGH", key.first_hour.date() + 2 * DAY)
    now = key.first_hour + 3 * DAY + 9 * HOUR
    weather.clock.now = now
    first = key.first_hour.date() + DAY
    plant = weather.plant(first=first, production_start=first)
    weather.connect(plant)
    keys = {
        WeatherKey(item.model, item.window.start, item.kind)
        for item in quote_history(plant, now).keys
    }
    assert key in keys
    feed = weather.feeds(plant).get()
    all_keys = {
        WeatherKey(item.model, item.window.start, item.kind) for item in delivery_items(feed, now)
    }
    assert key in all_keys
    seed_held(plant, (all_keys | keys) - {key}, fetched_at=now)
    return plant


def test_weather_delivery_buys_same_hour_runs_of_a_different_model(
    weather: WeatherScenario,
) -> None:
    plant, missing = incident_pair(weather)
    quote = quote_history(plant, weather.clock.now)
    assert {WeatherKey(item.model, item.window.start, item.kind) for item in quote.keys} == set(
        missing
    )
    assert quote.total - quote.ready == 4
    load = new_load(weather, plant)
    assert len(delivery_items(load, weather.clock.now)) == 2
    weather.slice(load.pk)
    assert [request_key(request) for _, request in weather.requests] == missing
    assert allowance_used(AS_OF) == 2

    weather.clock.advance(31 * SECOND)
    weather.reconcile()
    assert weather.publish_weather() == []
    assert [(row.pk, row.status, charged(row)) for row in weather.feeds(plant)] == [
        (load.pk, "active", 2)
    ]


@pytest.mark.parametrize("first_answer", ["reason-bearing-400", "readable-empty"])
def test_mature_missing_pair_finishes_and_leaves_the_plant_free_for_new_work(
    weather: WeatherScenario, first_answer: str
) -> None:
    plant, missing = incident_pair(weather)
    before = quote_history(plant, AS_OF)
    load = new_load(weather, plant)

    def respond(request: httpx.Request) -> httpx.Response:
        if first_answer == "readable-empty" and request_key(request) == missing[0]:
            return weather_answer(request, empty=True)
        return verified_absence(request)

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.failures, load.stop_reason) == ("active", 0, "")
    assert [request_key(request) for _, request in weather.requests] == missing
    assert charged(load) == allowance_used(AS_OF) == 2
    quote = quote_history(plant, weather.clock.now)
    assert (quote.planned, quote.ready, quote.awaiting_recheck) == (0, before.ready, 4)
    assert set(
        HostedRunRecheck.objects.filter(model=Model.ECMWF_AIFS025_SINGLE).values_list(
            "model", "kind", "first_hour", "recorded_at"
        )
    ) == {
        (key.model, key.kind, key.first_hour, sent_at)
        for key, (sent_at, _) in zip(missing, weather.requests, strict=True)
    }
    assert (
        list(
            HostedRunRecheck.objects.filter(model=Model.ECMWF_IFS025).values_list(
                "recorded_at", flat=True
            )
        )
        == [AS_OF - 10 * DAY] * 2
    )
    health = delivery_health(weather.clock.now)
    assert health.counts["weather_history_stopped"] == health.counts["weather_history_no_data"] == 0

    weather.deliver(load.pk)
    weather.clock.advance(31 * SECOND)
    weather.reconcile()
    assert weather.publish_weather() == []
    assert [(row.pk, row.status, charged(row), row.attempts) for row in weather.feeds(plant)] == [
        (load.pk, "active", 2, 1)
    ]
    assert allowance_used(AS_OF) == len(weather.requests) == 2

    weather.clock.now = AS_OF + DAY
    unrelated = WeatherKey(Model.ICON_GLOBAL, GATE_DAY + DAY)
    newly_ready = complete_horizon(ENTRY_START, TODAY + DAY) - complete_horizon(ENTRY_START, TODAY)
    seed_held(plant, newly_ready - {unrelated}, fetched_at=weather.clock.now)
    weather.reconcile()
    weather.clock.now = weather.clock.now.replace(hour=10)
    next_load = weather.feeds(plant).get()
    assert next_load.pk == load.pk
    assert len(delivery_items(next_load, weather.clock.now)) == 1
    weather.answer = weather_answer
    weather.slice(next_load.pk)
    next_load.refresh_from_db()
    assert next_load.entry_complete_at is not None
    assert (next_load.status, charged(next_load), allowance_used(AS_OF)) == ("active", 2, 3)
    assert [request_key(request) for _, request in weather.requests] == [*missing, unrelated]


@pytest.mark.parametrize("resolution", ["still-pending", "filled-elsewhere", "lease-expired"])
def test_weather_skips_finish_only_after_the_item_is_resolved(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, resolution: str
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery

    key = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))
    plant = missing_keys(weather, {key})
    load = new_load(weather, plant)

    def skip(*args: Any, **kwargs: Any) -> Any:
        if resolution != "still-pending":
            seed_held(plant, {key}, fetched_at=weather.clock.now)
            return reserve_weather_call(*args, **kwargs)
        return ReservationDecision.SKIP

    def skip_group(
        _feed: int, _token: object, items: tuple[HistoryItem, ...], **_: object
    ) -> ArmedCalls:
        return ArmedCalls(seen=len(items))

    def check_after_expiry(feed: WeatherFeed, now: datetime) -> None:
        refresh_progress(feed, now)
        if feed.entry_complete_at and resolution == "lease-expired":
            assert feed.lease_expires_at
            weather.clock.now = feed.lease_expires_at

    started = weather.clock.now
    monkeypatch.setattr(delivery, "reserve_weather_call", skip)
    # After a failure the point turns to the free road, whose calls are booked in groups.
    monkeypatch.setattr(delivery, "arm_weather_calls", skip_group)
    with monkeypatch.context() as lease_check:
        lease_check.setattr(delivery, "refresh_progress", check_after_expiry)
        weather.slice(load.pk)
    load.refresh_from_db()
    if resolution == "lease-expired":
        assert (load.status, load.failures) == ("collecting", 0)
        weather.slice(load.pk)
        load.refresh_from_db()
    if resolution != "still-pending":
        assert load.entry_complete_at is not None
        assert (load.status, load.failures) == ("active", 0)
    else:
        assert (load.status, load.failures) == ("active", 1)
        assert load.next_attempt_at == started + timedelta(minutes=1)
        weather.clock.advance(31 * SECOND)
        weather.reconcile()
        assert weather.publish() == []

        for minutes in (5, 15, 60, 60, None):
            assert load.next_attempt_at is not None
            started = load.next_attempt_at
            weather.clock.now = started
            weather.slice(load.pk)
            load.refresh_from_db()
            assert load.next_attempt_at == (
                None if minutes is None else started + timedelta(minutes=minutes)
            )
        assert (load.status, load.stop_reason, load.failures) == (
            "stopped",
            "processing_failed",
            MAX_FAILURES,
        )

    weather.reconcile()
    assert weather.publish_weather() == []
    assert [(row.pk, charged(row)) for row in weather.feeds(plant)] == [(load.pk, 0)]
    assert weather.requests == []
    assert allowance_used(AS_OF) == 0


@pytest.mark.parametrize(
    ("state", "expected_version"),
    [
        ("missing", 1),
        ("present", None),
        ("partial", 2),
        ("exact-observation-before-expiry", None),
        ("exact-observation-at-expiry", 1),
        ("other-model-before-expiry", 1),
        ("other-model-at-expiry", 1),
        ("different-mode", 1),
        ("held-with-observation", None),
        ("partial-with-reserved-recovery", None),
        ("mixed-deadlines", None),
        ("deferred", None),
        ("defer-expired", 1),
        ("recovered-today", None),
        ("recovered-yesterday", 2),
        ("recovery-marker-on-first-call", 1),
        ("unpublished", None),
        ("uncovered", None),
    ],
)
def test_private_quote_and_feed_differ_only_on_production_coverage(
    weather: WeatherScenario, state: str, expected_version: int | None
) -> None:
    shorten_history(weather)
    from pyracast.method_forecasts.weather_history_planning import (
        quote_weather_history,
    )

    has_observation = state.startswith(("exact-observation", "other-model")) or state in {
        "different-mode",
        "held-with-observation",
        "mixed-deadlines",
        "partial-with-reserved-recovery",
    }
    if state == "unpublished":
        weather.clock.now = AS_OF.replace(hour=7, minute=59, second=59)
    first = TODAY - (50 if has_observation else 10) * DAY
    plant = weather.plant(first=first)
    if state == "uncovered":
        record_day(plant, first)
    else:
        weather.connect(plant)
    hour = GATE_DAY if state == "unpublished" else GATE_DAY - (40 if has_observation else 3) * DAY
    model = Model.ECMWF_IFS025 if state == "unpublished" else Model.ICON_GLOBAL
    now = weather.clock.now
    key = WeatherKey(model, hour)
    item = HistoryItem(model, "single_run", hour, HourWindow(hour, hour + 3 * DAY))
    if state in {"present", "held-with-observation"}:
        seed_held(plant, {key})
    elif state in {
        "partial",
        "recovered-today",
        "recovered-yesterday",
        "partial-with-reserved-recovery",
    }:
        seed_held(plant, {key}, fetched_at=hour + 6 * HOUR, missing_hour=12)

    if state in {"deferred", "defer-expired"}:
        observe_missing_run(plant, key, now)
        HostedRunRecheck.objects.update(
            cause="young_deferral", due_at=now + SECOND if state == "deferred" else now
        )
    if has_observation:
        observed = WeatherKey(Model.GFS_GLOBAL, hour) if state.startswith("other-model") else key
        ages = {
            "exact-observation-before-expiry": RECHECK_INTERVAL - timedelta(microseconds=1),
            "exact-observation-at-expiry": RECHECK_INTERVAL,
            "other-model-at-expiry": RECHECK_INTERVAL,
            "mixed-deadlines": RECHECK_INTERVAL - 2 * HOUR,
            "partial-with-reserved-recovery": RECHECK_INTERVAL,
        }
        observe_missing_run(
            plant,
            observed,
            now - ages.get(state, DAY),
            mode="free" if state == "different-mode" else "paid",
        )

    if state.startswith("recover") or state == "partial-with-reserved-recovery":
        receipt, _ = HostedRunRecheck.objects.get_or_create(
            latitude=39,
            longitude=35,
            mode="paid",
            kind=key.kind,
            model=key.model,
            first_hour=key.first_hour,
            contract_sha256=contract_sha256("paid", key.model, key.kind),
        )
        receipt.recovery_observed_at = now - DAY if state == "recovered-yesterday" else now
        receipt.save()
    quote = quote_history(plant, now)
    assert quote_has(quote, key) == (expected_version is not None)
    assert quote_has(
        quote_weather_history(plant, now, approval=plant.current_configuration), key
    ) == (expected_version is not None)
    if state == "mixed-deadlines":
        assert quote.deferred_until == now + 2 * HOUR
    token = uuid4()
    load = weather_feed(
        plant,
        "collecting",
        lease_token=token,
        lease_expires_at=now + 300 * SECOND,
    )
    assert load.opened_at == now
    load.refresh_from_db()
    if state == "uncovered":
        expected_version = 1
    assert (item in delivery_items(load, now)) == (expected_version is not None)
    before = allowance_used(now)
    result = reserve_weather_call(load.pk, token, item, now=lambda: now)
    if expected_version is None:
        assert result is ReservationDecision.SKIP
    else:
        assert isinstance(result, ReservedCall)
        load.refresh_from_db()
        assert load.pending_attempt_token == result.token
        assert result == ReservedCall(
            expected_version,
            now,
            result.token,
            now.date().replace(day=1),
            recheck=state == "exact-observation-at-expiry",
        )
    assert allowance_used(now) - before == int(expected_version is not None)


def test_mature_missing_run_rechecks_after_thirty_days_and_stores_a_later_repair(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_reconcile as planner

    # The plant's own past days would share the one background turn with the recheck.
    monkeypatch.setattr(retrospective, "missing_work", lambda *_: None)
    missing = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))
    repaired_elsewhere = WeatherKey(Model.GFS_GLOBAL, midnight(ENTRY_START))
    plant = missing_keys(weather, {missing, repaired_elsewhere})
    observe_missing_run(plant, repaired_elsewhere, AS_OF - 10 * DAY)
    first = new_load(weather, plant)
    ready = quote_history(plant, AS_OF).ready
    weather.answer = verified_absence
    weather.slice(first.pk)

    quote = quote_history(plant, AS_OF)
    assert not quote_has(quote, missing)
    assert (quote.ready, quote.awaiting_recheck, quote.deferred_until) == (
        ready,
        2,
        AS_OF + 20 * DAY,
    )
    first.refresh_from_db()
    assert first.entry_complete_at is not None
    assert (first.status, charged(first), allowance_used(AS_OF)) == ("active", 1, 1)

    seed_held(plant, {repaired_elsewhere}, fetched_at=AS_OF)
    first_deadline = AS_OF + RECHECK_INTERVAL
    quote = quote_history(plant, AS_OF)
    assert (quote.ready, quote.awaiting_recheck, quote.deferred_until) == (
        ready + 1,
        1,
        first_deadline,
    )
    weather.clock.now = AS_OF + DAY
    _hold_new_eligible_runs(weather, plant, ENTRY_START, TODAY)
    weather.reconcile()
    assert weather.publish() == []
    assert weather.feeds(plant).count() == len(weather.requests) == 1
    assert allowance_used(AS_OF) == 1

    last_seeded_day = weather.clock.now.date()
    for cycle in (1, 2):
        deadline = AS_OF + cycle * RECHECK_INTERVAL
        weather.clock.now = deadline - timedelta(microseconds=1)
        _hold_new_eligible_runs(weather, plant, ENTRY_START, last_seeded_day)
        last_seeded_day = weather.clock.now.date()
        connections.close_all()
        monkeypatch.setattr(planner, "_admissions", planner._Rotation())
        assert not quote_has(quote_history(plant, weather.clock.now), missing)
        weather.reconcile()
        assert weather.publish() == []
        assert weather.feeds(plant).count() == 1
        assert len(weather.requests) == cycle
        before = allowance_used(deadline)

        weather.clock.now = deadline
        connections.close_all()
        monkeypatch.setattr(planner, "_admissions", planner._Rotation())
        assert quote_has(quote_history(plant, weather.clock.now), missing)
        weather.reconcile()
        recheck = weather.feeds(plant).latest("pk")
        assert len(delivery_items(recheck, weather.clock.now)) == 1
        if cycle == 2:
            weather.answer = weather_answer
        weather.slice(recheck.pk)
        recheck.refresh_from_db()
        assert recheck.entry_complete_at is not None
        assert (recheck.status, charged(recheck), allowance_used(deadline) - before) == (
            "active",
            1,
            1,
        )
        assert len(weather.requests) == cycle + 1
        sent_at, request = weather.requests[-1]
        assert (sent_at, request_key(request)) == (deadline, missing)
        if cycle == 1:
            quote = quote_history(plant, weather.clock.now)
            assert quote.deferred_until == deadline + RECHECK_INTERVAL
            assert quote.awaiting_recheck == 1
            assert HostedRunRecheck.objects.get(model=missing.model).recorded_at == deadline

    run = HostedRun.objects.get(model=missing.model, first_hour=missing.first_hour)
    assert (run.version, run.dni, run.fetched_at) == (1, [15.0] * 72, weather.clock.now)
    quote = quote_history(plant, weather.clock.now)
    assert (quote.ready, quote.planned, quote.awaiting_recheck) == (quote.total, 0, 0)
    weather.reconcile()
    assert weather.publish() == []
    assert weather.feeds(plant).count() == 1
    assert len(weather.requests) == 3


def test_mature_miss_is_rechecked_even_after_the_private_history_start_changes(
    weather: WeatherScenario,
) -> None:
    weather.clock.now = datetime(2027, 3, 20, 8, tzinfo=UTC)
    first = date(2026, 4, 10)
    missing = WeatherKey(Model.ICON_GLOBAL, midnight(first))
    plant = missing_keys(weather, {missing}, first=first)
    load = new_load(weather, plant)
    observed = weather.clock.now
    weather.answer = verified_absence
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, charged(load)) == ("active", 1)
    assert quote_history(plant, observed).deferred_until == observed + RECHECK_INTERVAL

    weather.clock.now = observed + RECHECK_INTERVAL
    _hold_new_eligible_runs(weather, plant, first, observed.date())
    unchanged = quote_history(plant, weather.clock.now)
    assert unchanged.first_day == first
    assert quote_has(unchanged, missing)
    from pyracast.method_forecasts.operator import store_facts

    store_facts(
        weather.admin,
        plant,
        1000,
        first + 3 * DAY,
        "Corrected meter history",
        expected_revision=1,
        region_revision=plant.region.revision,
    )
    quote = quote_history(plant, weather.clock.now)
    assert quote.first_day is not None
    assert quote.first_day > first + 2 * DAY
    assert (quote.planned, quote.awaiting_recheck, quote.deferred_until) == (0, 0, None)
    weather.reconcile()
    weather.slice(load.pk)
    assert weather.feeds(plant).count() == 1
    assert [request_key(r) for _, r in weather.requests] == [missing, missing]
    assert allowance_used(observed) == 1
    assert allowance_used(weather.clock.now) == 1


@pytest.mark.parametrize("model", list(Model))
def test_missing_mature_run_defers_history_for_thirty_days(
    weather: WeatherScenario, model: Model
) -> None:
    shorten_history(weather)
    key = WeatherKey(model, datetime(2020, 1, 1, tzinfo=UTC))
    plant = _plant_for_recorded_answer(weather, key)
    load = new_load(weather, plant)
    now = weather.clock.now
    weather.answer = lambda _: httpx.Response(400, content=body(f"run-unavailable-{model}"))
    weather.slice(load.pk)

    assert [request_key(request) for _, request in weather.requests] == [key]
    attempt = WeatherPurchaseAttempt.objects.get()
    assert attempt.outcome == "verified_absence"
    assert attempt.refusal_reason_class == ""
    assert attempt.item.cause == "mature_confirmed_absence"
    assert attempt.item.due_at == now + RECHECK_INTERVAL
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.stop_reason, charged(load)) == ("active", "", 1)
    assert load.no_data_count == allowance_used(now) == 1


@pytest.mark.parametrize("legacy", [False, True], ids=["initial", "reopened"])
def test_all_null_previous_run_fills_the_fixed_slot_once(
    weather: WeatherScenario, legacy: bool
) -> None:
    shorten_history(weather)
    key = WeatherKey(Model.ICON_GLOBAL, datetime(2020, 1, 1, tzinfo=UTC), "fixed_24h")
    plant = _plant_for_recorded_answer(weather, key)
    now = weather.clock.now
    if legacy:
        HostedRunRecheck.objects.create(
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            mode="paid",
            model=key.model,
            kind=key.kind,
            first_hour=key.first_hour,
            contract_sha256=contract_sha256("paid", key.model, key.kind),
            cause="legacy_ambiguous_recheck",
            recorded_at=now - DAY,
            due_at=now,
        )
    load = new_load(weather, plant)
    weather.answer = lambda _: httpx.Response(
        200, content=body("previous-runs-before-archive-icon_global")
    )
    weather.slice(load.pk)

    attempt = WeatherPurchaseAttempt.objects.get()
    assert attempt.purpose == ("recheck" if legacy else "initial")
    assert attempt.outcome == "stored_unusable"
    assert attempt.stored_run is not None
    assert attempt.stored_run.ghi == [None] * 24
    assert (attempt.item.cause, attempt.item.due_at) == ("", None)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.stop_reason, charged(load)) == ("active", "", int(not legacy))
    assert history_rows("WeatherPointRepairAllowance").get().calls == int(legacy)
    assert load.no_data_count == int(not legacy)
    assert allowance_used(now) == 1
    assert quote_history(plant, now).planned == 0
    assert not quote_has(quote_history(plant, now + RECHECK_INTERVAL), key)
    weather.reconcile()
    assert weather.feeds(plant).count() == 1
    assert [request_key(request) for _, request in weather.requests] == [key]


@pytest.mark.parametrize("answer", ["reason-bearing-400", "readable-empty"])
def test_only_an_empty_fixed_lead_sets_a_shared_recheck(
    weather: WeatherScenario, answer: str
) -> None:
    first = date(2026, 4, 1)
    refused = WeatherKey(Model.ECMWF_IFS025, midnight(first), "fixed_24h")
    plant = missing_keys(weather, {refused}, first=first)
    load = new_load(weather, plant)
    ready = quote_history(plant, AS_OF).ready

    def respond(request: httpx.Request) -> httpx.Response:
        if answer == "readable-empty":
            return weather_answer(request, empty=True)
        return verified_absence(request)

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    if answer == "reason-bearing-400":
        assert (load.status, load.stop_reason, charged(load)) == ("stopped", "request_refused", 1)
        assert HostedRunRecheck.objects.get().due_at is None
        assert quote_has(quote_history(plant, AS_OF), refused)
        return
    assert load.entry_complete_at is not None
    assert (load.status, charged(load), load.failures) == ("active", 1, 0)
    deadline = AS_OF + RECHECK_INTERVAL
    assert HostedRunRecheck.objects.get().due_at == deadline

    weather.clock.advance(HOUR)
    quote = quote_history(plant, weather.clock.now)
    assert (quote.planned, quote.ready, quote.awaiting_recheck, quote.deferred_until) == (
        0,
        ready,
        1,
        deadline,
    )
    assert not quote_has(quote_history(plant, deadline - timedelta(microseconds=1)), refused)
    assert quote_has(quote_history(plant, deadline), refused)

    weather.deliver(load.pk)
    weather.reconcile()
    weather.clock.advance(HOUR)
    weather.reconcile()
    assert [(row.pk, row.status, charged(row)) for row in weather.feeds(plant)] == [
        (load.pk, "active", 1)
    ]
    assert weather.publish_weather() == []
    assert [request_key(request) for _, request in weather.requests] == [refused]
    assert HostedRunRecheck.objects.get().cause == "mature_confirmed_absence"
    assert allowance_used(AS_OF) == 1
    health = delivery_health(weather.clock.now)
    assert health.counts["weather_history_stopped"] == health.counts["weather_history_no_data"] == 0

    neighbor = plant_without_weather(
        weather, name="Another plant at the same point", history_from=first
    )
    neighbor_quote = quote_history(neighbor, weather.clock.now)
    assert not quote_has(neighbor_quote, refused)
    assert neighbor_quote.awaiting_recheck == 1


@pytest.mark.parametrize(
    ("kind", "order", "answer", "series"),
    [
        ("single_run", "miss-first", "unavailable", "stored"),
        ("single_run", "series-first", "invalid-variable", "stored"),
        ("single_run", "miss-first", "blank", "held"),
        ("single_run", "miss-first", "whitespace", "partial"),
        ("single_run", "miss-first", "sanitized-blank", "none"),
        ("single_run", "miss-first", "empty-absent-arrays", "stored"),
        ("fixed_24h", "miss-first", "unavailable", "held"),
        ("fixed_24h", "series-first", "blank", "stored"),
        ("fixed_24h", "miss-first", "invalid-variable", "stored"),
        ("fixed_24h", "miss-first", "empty-null-arrays", "stored"),
    ],
)
def test_a_mature_miss_gets_its_own_recheck_regardless_of_its_sibling(
    weather: WeatherScenario, kind: Kind, order: str, answer: str, series: str
) -> None:
    first = date(2026, 4, 1) if kind == "fixed_24h" else JUNE
    refused_hour = midnight(first) if kind == "fixed_24h" else midnight(first) + 18 * HOUR
    refused = WeatherKey(Model.ECMWF_IFS025, refused_hour, kind)
    if kind == "fixed_24h":
        success = WeatherKey(
            Model.ICON_GLOBAL,
            midnight(first + 5 * DAY) if order == "series-first" else midnight(first - DAY),
            "single_run" if order == "series-first" else "fixed_24h",
        )
    else:
        success = WeatherKey(
            Model.ICON_GLOBAL, midnight(first + DAY) if order == "series-first" else midnight(first)
        )
    expected = (
        [refused]
        if series == "none"
        else [refused, success]
        if order == "miss-first"
        else [success, refused]
    )
    plant = missing_keys(weather, set(expected), first=first)
    ready = quote_history(plant, AS_OF).ready
    load = new_load(weather, plant)
    before_sibling: list[tuple[bool, datetime | None, int]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request_key(request) == refused:
            if answer.startswith("empty-"):
                response = weather_answer(request, empty=True)
                if answer == "empty-absent-arrays":
                    payload = response.json()
                    payload["hourly"] = {"time": payload["hourly"]["time"]}
                    return httpx.Response(200, json=payload)
                return response
            if answer == "unavailable" and kind == "single_run":
                return verified_absence(request)
            reason = {
                "unavailable": REFUSED_RUN["reason"],
                "invalid-variable": "Invalid hourly variable",
                "blank": "",
                "whitespace": "   ",
                "sanitized-blank": "\u0001\u2063",
            }[answer]
            return httpx.Response(400, json={"error": True, "reason": reason})
        if order == "miss-first":
            quote = quote_history(plant, weather.clock.now)
            before_sibling.append((quote_has(quote, refused), quote.deferred_until, quote.ready))
        if series == "held":
            committed_elsewhere(lambda: store_answer(request, weather.clock.now))
        if series == "partial":
            payload = weather_answer(request).json()
            payload["hourly"]["direct_normal_irradiance"][13] = None
            return httpx.Response(200, json=payload)
        return weather_answer(request)

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    if not answer.startswith("empty-") and not (answer == "unavailable" and kind == "single_run"):
        sent_keys = expected[: expected.index(refused) + 1]
        assert (load.status, load.stop_reason, charged(load)) == (
            "stopped",
            "request_refused",
            len(sent_keys),
        )
        assert [request_key(r) for _, r in weather.requests] == sent_keys
        assert allowance_used(AS_OF) == len(sent_keys)
        assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
        assert quote_has(quote_history(plant, weather.clock.now), refused)
        assert not HostedRun.objects.filter(
            model=refused.model, first_hour=refused.first_hour, kind=kind
        ).exists()
        return
    assert load.entry_complete_at is not None
    assert (load.status, load.failures, charged(load)) == ("active", 0, len(expected))
    sent = {request_key(request): at for at, request in weather.requests}
    assert list(sent) == expected
    assert allowance_used(AS_OF) == len(expected)
    deadline = sent[refused] + RECHECK_INTERVAL
    if order == "miss-first" and series != "none":
        from pyracast.hosted_weather.coordination import ARMED_CLAIM_TTL

        assert before_sibling == [(False, sent[success] + ARMED_CLAIM_TTL, ready)]
        assert HostedRunRecheck.objects.get(cause="mature_confirmed_absence").due_at == deadline
    quote = quote_history(plant, weather.clock.now)
    assert (quote.deferred_until, quote.awaiting_recheck) == (deadline, 1)
    assert not quote_has(quote_history(plant, deadline - timedelta(microseconds=1)), refused)
    assert quote_has(quote_history(plant, deadline), refused)
    assert not HostedRun.objects.filter(
        model=refused.model, kind=refused.kind, first_hour=refused.first_hour
    ).exists()
    if series != "none":
        sibling = HostedRun.objects.get(
            model=success.model, kind=success.kind, first_hour=success.first_hour
        )
        assert sibling.version == 1
        assert sibling.dni[12] == (None if series == "partial" else 15.0)
    neighbor = weather.plant("Same point", first=first)
    weather.connect(neighbor)
    assert quote_has(quote_history(neighbor, weather.clock.now), refused) is False
    elsewhere = weather.plant("Different point", first=first, longitude=36)
    weather.connect(elsewhere)
    assert quote_has(quote_history(elsewhere, weather.clock.now), refused)
    if kind == "single_run":
        observation = HostedRunRecheck.objects.get(cause="mature_confirmed_absence")
        assert (observation.mode, observation.latitude, observation.longitude) == (
            "paid",
            Decimal("39.00"),
            Decimal("35.00"),
        )
        assert (
            observation.model,
            observation.kind,
            observation.first_hour,
            observation.recorded_at,
        ) == (
            refused.model,
            refused.kind,
            refused.first_hour,
            sent[refused],
        )
    else:
        assert HostedRunRecheck.objects.get(cause="mature_confirmed_absence").kind == kind


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("missing-reason", "request_refused"),
        ("null-reason", "request_refused"),
        ("non-string-reason", "request_refused"),
        ("non-boolean-error", "request_refused"),
        ("generic-refusal", "request_refused"),
    ],
)
def test_weather_permanent_faults_stop_without_recording_a_recheck(
    weather: WeatherScenario, failure: str, expected: str
) -> None:
    faulty = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + DAY))
    sibling = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))
    plant = missing_keys(weather, {faulty, sibling})
    load = new_load(weather, plant)

    def respond(request: httpx.Request) -> httpx.Response:
        if request_key(request) != faulty:
            return weather_answer(request)
        if failure == "generic-refusal":
            return httpx.Response(501)
        envelopes = {
            "missing-reason": {"error": True},
            "null-reason": {"error": True, "reason": None},
            "non-string-reason": {"error": True, "reason": 400},
            "non-boolean-error": {"error": 1, "reason": ""},
        }
        return httpx.Response(400, json=envelopes[failure])

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.stop_reason, charged(load)) == ("stopped", expected, 1)
    assert [request_key(request) for _, request in weather.requests] == [faulty]
    assert allowance_used(AS_OF) == 1
    assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
    assert quote_has(quote_history(plant, weather.clock.now), faulty)


@pytest.mark.parametrize("order", ["alone", "young-first", "series-first"])
@pytest.mark.parametrize("young_answer", ["empty", "reason-bearing-400"])
def test_young_weather_is_deferred_until_its_exact_publication_age(
    weather: WeatherScenario, order: str, young_answer: str
) -> None:
    first = TODAY - 5 * DAY
    icon = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    evening = WeatherKey(Model.ECMWF_IFS025, GATE_DAY - 6 * HOUR)
    if order == "series-first":
        success, young = icon, evening
        due_hour = 2
    else:
        success, young = evening, icon
        due_hour = 5
    keys = {young} if order == "alone" else {young, success}
    plant = missing_keys(weather, keys, first=first)
    load = new_load(weather, plant)

    def respond(request: httpx.Request) -> httpx.Response:
        if request_key(request) != young:
            return weather_answer(request)
        if young_answer == "reason-bearing-400":
            return verified_absence(request)
        return weather_answer(request, empty=True)

    weather.answer = respond
    weather.slice(load.pk)
    expected = {
        "alone": [young],
        "young-first": [young, success],
        "series-first": [success, young],
    }
    assert [request_key(request) for _, request in weather.requests] == expected[order]
    load.refresh_from_db()
    assert load.entry_complete_at is None
    assert delivery_items(load, weather.clock.now) == ()
    assert (load.status, load.failures, charged(load)) == ("active", 0, len(keys))
    assert HostedRunRecheck.objects.filter(cause="young_deferral").count() == 1
    assert not HostedRunRecheck.objects.filter(cause="mature_confirmed_absence").exists()
    assert "weather_history_stopped" not in delivery_health(weather.clock.now).alarms
    deadline = GATE_DAY + DAY + due_hour * HOUR
    for language, copy in (
        ("en", f"Next attempt: 11 Dec 2026, {due_hour + 3:02}:00"),
        ("tr", f"Sonraki deneme: 11 Ara 2026, {due_hour + 3:02}:00"),
    ):
        plain = re.sub(r"\s+", " ", strip_tags(weather.page(plant, language)))
        assert copy in plain

    newly_ready = {WeatherKey(model, GATE_DAY + 18 * HOUR) for model in EVENING_MODELS} - keys
    seed_held(
        plant,
        newly_ready - complete_horizon(first, weather.clock.now.date()),
        fetched_at=deadline - 60 * SECOND,
    )
    next_icon = WeatherKey(Model.ICON_GLOBAL, GATE_DAY + DAY)
    if order != "series-first":
        seed_held(plant, {next_icon}, fetched_at=deadline)
    weather.clock.now = deadline - SECOND
    connections.close_all()
    weather.reconcile()
    assert weather.publish() == []
    assert weather.feeds(plant).count() == 1
    assert allowance_used(AS_OF) == len(keys)
    weather.clock.now = deadline
    weather.answer = lambda request: weather_answer(request, empty=True)
    weather.reconcile()
    retry = weather.feeds(plant).latest("pk")
    assert retry.pk == load.pk
    weather.slice(retry.pk)
    retry.refresh_from_db()
    assert retry.entry_complete_at == deadline
    assert (retry.stop_reason, charged(retry), retry.status) == ("", len(keys) + 1, "active")
    assert (weather.requests[-1][0], request_key(weather.requests[-1][1])) == (deadline, young)
    assert allowance_used(AS_OF) == len(keys) + 1
    assert list(
        HostedRunRecheck.objects.filter(cause="mature_confirmed_absence").values_list(
            "model", "first_hour", "recorded_at"
        )
    ) == [(young.model, young.first_hour, deadline)]
    assert health_count("weather_history_stopped", deadline) == 0
    assert 'value="retry_weather_feed"' not in weather.page(plant)
    neighbor = new_load(
        weather, plant_without_weather(weather, name="Unblocked neighbor", longitude=36)
    )
    weather.answer = weather_answer
    weather.slice(neighbor.pk)
    neighbor.refresh_from_db()
    assert charged(neighbor) == 20
