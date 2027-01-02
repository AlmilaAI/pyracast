import json
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from itertools import count
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunRecheck,
    WeatherFeed,
    WeatherHistoryStop,
    WeatherIncident,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts import weather_history_spending, weather_lanes
from pyracast.method_forecasts.background_admission import Resource
from pyracast.method_forecasts.background_candidates import ranked_background_candidates
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.operator import store_facts
from pyracast.method_forecasts.weather_extension_estimate import estimate_point_weather
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_feeds import point_fields
from pyracast.method_forecasts.weather_history_attempts import stop_extension
from pyracast.method_forecasts.weather_history_delivery import DeliveryLease
from pyracast.method_forecasts.weather_history_eligibility import history_site
from pyracast.method_forecasts.weather_history_progress import weather_history_progress
from pyracast.method_forecasts.weather_history_reservations import ReservedCall, arm_history
from pyracast.openmeteo.series import Model
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.regions.operations import request_location_change
from tests.support.concurrency import (
    behind_open_transaction,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.morning import Morning
from tests.support.morning import morning as morning
from tests.support.weather_accounts import history_calls, refused, seed_calls
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    DAY,
    HOUR,
    MIDNIGHT_MODELS,
    SECOND,
    TODAY,
    WeatherKey,
    WeatherScenario,
    charged,
    complete_horizon,
    history_rows,
    midnight,
    missing_weather,
    request_key,
    seed_held,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
FIRST = ANNUAL_FLOOR - 2 * DAY
EARLY = WeatherKey(MIDNIGHT_MODELS[0], midnight(FIRST), "fixed_24h")


def _reading(plant: Plant, day: date) -> None:
    from pyracast.plants.production_changes import ObservationInput
    from tests.support.production_files import enter_observations

    assert plant.current_configuration_id
    actor = Membership.objects.get(tenant=plant.region.tenant).user
    at = midnight(day) + 9 * HOUR
    enter_observations(
        Member(actor),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        observations=[ObservationInput(at, at + HOUR, Decimal(1), "valid")],
    )


def _facts(weather: WeatherScenario, plant: Plant, first: date = FIRST) -> None:
    PlantMethodFacts.objects.create(
        plant=plant,
        revision=PlantMethodFacts.objects.filter(plant=plant).count() + 1,
        altitude_m=1000,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=first,
        recorded_at=AS_OF,
        actor=weather.admin,
        reason="Verified earlier records",
    )


def _ready(plant: Plant, calls: int = 0) -> WeatherFeed:
    return weather_feed(
        plant,
        calls=calls,
        recent_entry_complete_at=AS_OF,
        entry_complete_at=AS_OF,
        next_work_at=AS_OF + DAY,
    )


def _verified(weather: WeatherScenario) -> None:
    from pyracast.hosted_weather.models import WeatherArchiveFloor
    from pyracast.method_forecasts.weather_history_operations import record_weather_archive_floor

    for model in MIDNIGHT_MODELS:
        floor, _ = WeatherArchiveFloor.objects.get_or_create(
            mode="paid", model=model, kind="fixed_24h"
        )
        record_weather_archive_floor(
            Platform(weather.admin),
            "paid",
            model,
            "fixed_24h",
            date(2025, 1, 1),
            "archive_audit",
            "verified-archive",
            expected_revision=floor.revision,
            now=AS_OF,
        )


def _repair(feed: WeatherFeed, key: WeatherKey) -> None:
    HostedRunRecheck.objects.create(
        **point_fields(feed),
        model=key.model,
        kind=key.kind,
        first_hour=key.first_hour,
        contract_sha256=contract_sha256("paid", key.model, key.kind),
        cause="mature_confirmed_absence",
        recorded_at=AS_OF - 30 * DAY,
        due_at=AS_OF,
    )


def test_earlier_recorded_history_start_is_not_clamped_by_approval_window(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    site = history_site(plant, AS_OF)
    assert site
    assert site.first == ANNUAL_FLOOR
    store_facts(
        weather.admin,
        plant,
        1000,
        FIRST,
        "Verified start",
        expected_revision=0,
        region_revision=plant.region.revision,
    )
    site = history_site(plant, AS_OF)
    assert site
    assert site.first == FIRST


def test_extension_discovery_and_dispatch_acquire_earlier_verified_runs_at_existing_feed(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    _reading(plant, TODAY - 4 * DAY)
    _reading(plant, FIRST)
    seed_held(plant, complete_horizon(ANNUAL_FLOOR))
    weather.reconcile()
    feed = weather.feeds(plant).get()
    assert feed.entry_complete_at
    assert feed.next_work_at
    assert feed.next_work_at > AS_OF
    _facts(weather, plant)
    weather.reconcile()
    assert history_rows("WeatherExtensionSpan").get().first_day == FIRST
    assert weather.publish() == []
    _verified(weather)
    weather.reconcile()
    weather.slice(feed.pk)
    assert {request_key(req) for _, req in weather.requests} == complete_horizon(
        FIRST
    ) - complete_horizon(ANNUAL_FLOOR)
    assert len(weather.requests) == 8
    updated = WeatherFeed.objects.get()
    assert (
        updated.opened_at,
        updated.entry_first_day,
        updated.entry_until_day,
        updated.entry_complete_at,
        updated.forward_cursor,
    ) == (
        feed.opened_at,
        feed.entry_first_day,
        feed.entry_until_day,
        feed.entry_complete_at,
        feed.forward_cursor,
    )
    assert weather_history_progress(plant, weather.clock.now).state == "ready"
    assert charged(feed) == history_calls() == 8


def test_extension_refusal_and_twenty_absences_isolate_ordinary_feed_and_persist_day_evidence(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant, FIRST - 5 * DAY)
    _verified(weather)
    weather.reconcile()
    weather.answer = lambda _: httpx.Response(400, json={"error": True})
    weather.slice(feed.pk)
    spend = WeatherPointSpend.objects.get()
    assert spend.extension_status == "stopped"
    failures = history_rows("WeatherExtensionDay").filter(status="request_refused")
    assert failures.exists()
    from pyracast.method_forecasts.weather_history_operations import retry_weather_extension

    assert retry_weather_extension(
        Platform(weather.admin),
        feed.pk,
        expected_generation=spend.extension_stop_generation,
        now=AS_OF,
    )
    assert failures.exists()
    weather.answer = missing_weather
    weather.slice(feed.pk)
    spend.refresh_from_db()
    assert spend.extension_no_data_count == 20
    assert spend.extension_next_trial_at
    feed.refresh_from_db()
    assert (feed.status, feed.failures, feed.no_data_count, feed.next_trial_at) == (
        "active",
        0,
        0,
        None,
    )
    assert history_rows("WeatherExtensionDay").filter(status="confirmed_absence").exists()


def test_extension_origin_recheck_stays_out_of_ordinary_tier1_repairs_and_obeys_floor_gate(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    feed = _ready(plant)
    _repair(feed, EARLY)
    assert delivery_items(feed, AS_OF) == ()
    _facts(weather, plant)
    weather.reconcile()
    assert weather.publish() == []
    _verified(weather)
    weather.reconcile()
    weather.slice(feed.pk)
    assert charged(feed) == 7
    assert WeatherPointRepairAllowance.objects.get().calls == 1


def test_extension_protects_local_entry_unrefreshed_feeds_remaining_month_forward_and_repairs(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    feed = _ready(plant, 1992)
    _facts(weather, plant, ANNUAL_FLOOR - 128 * DAY)
    _verified(weather)
    weather.reconcile()
    from pyracast.method_forecasts.weather_extension_estimate import estimate_point_weather

    estimate = estimate_point_weather(point_fields(feed), AS_OF)
    assert (estimate.marginal_calls, estimate.admissible_calls, estimate.deferred_calls) == (
        512,
        508,
        4,
    )
    assert estimate.estimated_days_to_finish is None
    other = weather.plant("Other", longitude=36)
    weather.feeds(other).update(entry_remaining_items=None)
    weather.limits(2500, 2700)
    assert estimate_point_weather(point_fields(feed), AS_OF).admissible_calls == 0
    assert weather.requests == []


def test_extension_yields_globally_through_dispatch_claim_reserve_and_arming_and_rotates(
    weather: WeatherScenario,
) -> None:
    first = weather.plant()
    other = weather.plant("Second", longitude=36)
    a, b = _ready(first), _ready(other)
    for plant in first, other:
        _facts(weather, plant, FIRST - 5 * DAY)
    _verified(weather)
    weather.reconcile()
    candidate = next(ranked_background_candidates(AS_OF, Resource.WEATHER))
    assert candidate.tier == 3
    assert candidate.extension
    weather.slice(a.pk)
    assert len(weather.requests) == 20
    assert next(ranked_background_candidates(weather.clock.now, Resource.WEATHER)).job_id == b.pk
    _repair(a, WeatherKey(MIDNIGHT_MODELS[0], midnight(TODAY - 10 * DAY)))
    weather.deliver(b.pk)
    assert len(weather.requests) == 20


def test_approval_and_move_review_quote_extension_demand_and_reject_concealed_growth(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    _ready(plant)
    pending = weather.plant("Pending", approved=False)
    page = weather.page(pending)
    assert "weather_preview_token" in page
    member = Membership.objects.get(tenant_id=plant.region.tenant_id)
    request_location_change(
        Member(member.user),
        plant.region_id,
        plant.region.tenant_id,
        expected_revision=plant.region.revision,
        latitude=40,
        longitude=35,
    )
    assert "Saved weather history at the current location is kept." in weather.page(plant)
    assert "Mevcut konumdaki kay\u0131tl\u0131 hava verisi geçmişi korunur." in weather.page(
        plant, "tr"
    )


def test_extension_purchases_request_no_recomputed_past_forecasts(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    _reading(plant, FIRST)
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    before = (RetrospectiveRequest.objects.count(), RetrospectiveUnit.objects.count())
    weather.slice(feed.pk)
    assert HostedRun.objects.filter(first_hour__lt=midnight(ANNUAL_FLOOR - DAY)).count() == 8
    assert (RetrospectiveRequest.objects.count(), RetrospectiveUnit.objects.count()) == before


def test_inventory_command_counts_records_separates_inactive_demand_and_preserves_rehearsal(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant("Private active")
    _ready(plant)
    _facts(weather, plant)
    weather.plant("Private pending", approved=False)
    output = StringIO()
    call_command("inventory_earlier_weather", username=weather.admin.username, stdout=output)
    assert "Private" not in output.getvalue()
    assert "plant_id" not in output.getvalue()
    report = json.loads(output.getvalue())
    assert len(report["records"]) == len(report["inactive_demand"]) == len(report["points"]) == 1
    assert report["points"][0]["days_unverified_floor"] == 2
    assert report["points"][0]["admissible_calls"] == 0
    assert report["guard_room"]["forward"] > 0


def test_earlier_extension_preserves_neighbor_isolation_and_leaves_shared_records_anonymous(
    weather: WeatherScenario,
) -> None:
    a = weather.plant("Northern site")
    feed = _ready(a)
    b = weather.plant("Southern site")
    _facts(weather, b)
    weather.reconcile()
    rows = history_rows("WeatherExtensionSpan")
    assert list(rows.values_list("first_day", "until_day")) == [(FIRST, ANNUAL_FLOOR)]
    assert "Southern" not in weather.page(a)
    assert not PlantMethodFacts.objects.filter(plant=a).exists()
    _verified(weather)
    weather.reconcile()
    weather.slice(feed.pk)
    assert len(weather.requests) == 8
    assert WeatherPointSpend.objects.get().extension_revision == 1
    assert weather.publish() == []


def test_disjoint_interval_plan_and_april_marginal_costs() -> None:
    from zoneinfo import ZoneInfo

    from pyracast.hosted_weather.plan import candidate_days, interval_plan

    zone = ZoneInfo("Europe/Istanbul")
    start = date(2026, 4, 10)
    end = start + 10 * DAY
    items = interval_plan(start, end, zone, AS_OF)
    assert len(set(items)) == len(items) == 68
    assert {item.window.start.date() for item in items} == {start + n * DAY for n in range(-2, 10)}
    assert all(any(start <= d < end for d in candidate_days(item, zone)) for item in items)
    for offset, cost in enumerate((10, 10, 8, 10, 10, 6, 6)):
        day = date(2026, 4, 1) + offset * DAY
        added = set(interval_plan(day, end, zone, AS_OF)) - set(
            interval_plan(day + DAY, end, zone, AS_OF)
        )
        assert len(added) == cost
    for day in (date(2025, 3, 30), date(2025, 10, 26)):
        berlin = ZoneInfo("Europe/Berlin")
        two_days = set(interval_plan(day, day + 2 * DAY, berlin, AS_OF))
        assert len(two_days) == 12
        assert two_days == set(interval_plan(day, day + DAY, berlin, AS_OF)) | set(
            interval_plan(day + DAY, day + 2 * DAY, berlin, AS_OF)
        )
    with pytest.raises(ValueError, match="nonempty"):
        interval_plan(end, start, zone, AS_OF)


def test_unverified_fixed_floor_blocks_extension_spends_credits_held_and_preserves_ordinary_ready(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherArchiveFloor
    from pyracast.method_forecasts.weather_extension_estimate import estimate_point_weather

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    seed_held(plant, [EARLY])
    weather.reconcile()
    before = estimate_point_weather(point_fields(feed), AS_OF)
    assert before.admissible_calls == 0
    assert before.eta_reason == "unverified"
    assert weather.publish() == []
    floor, _ = WeatherArchiveFloor.objects.get_or_create(
        mode="paid", model=EARLY.model, kind="fixed_24h"
    )

    def record() -> None:
        call_command(
            "record_weather_archive_floor",
            username=weather.admin.username,
            model=EARLY.model,
            kind="fixed_24h",
            floor_utc=FIRST - DAY,
            evidence_kind="archive_audit",
            evidence_reference="audited",
            expected_revision=floor.revision,
        )

    record()
    with pytest.raises(CommandError, match="stale"):
        record()
    weather.reconcile()
    assert estimate_point_weather(point_fields(feed), AS_OF).admissible_calls == 1
    weather.slice(feed.pk)
    assert len(weather.requests) == 1
    assert WeatherFeed.objects.get().contract_sha256 == feed.contract_sha256
    assert WeatherFeed.objects.get().entry_complete_at == AS_OF


def _reservation(
    weather: WeatherScenario, feed: WeatherFeed
) -> tuple[DeliveryLease, HistoryItem, ReservedCall]:
    from pyracast.method_forecasts.weather_extension_planning import extension_delivery_items
    from pyracast.method_forecasts.weather_history_delivery import _claim
    from pyracast.method_forecasts.weather_history_reservations import reserve_weather_call

    lease = _claim(feed.pk, lambda: weather.clock.now)
    assert isinstance(lease, DeliveryLease)
    assert lease.extension
    item = extension_delivery_items(feed, weather.clock.now)[0]
    reservation = reserve_weather_call(
        feed.pk, lease.token, item, now=lambda: weather.clock.now, extension=True
    )
    assert isinstance(reservation, ReservedCall)
    return lease, item, reservation


def test_extension_reconciles_fulfilled_work_while_blocked_handles_armed_crash_and_rollover_carry(
    weather: WeatherScenario,
) -> None:
    from django.db import transaction

    from pyracast.hosted_weather.coordination import expire_weather_claim
    from pyracast.hosted_weather.models import WeatherPurchaseAttempt
    from pyracast.method_forecasts.weather_feeds import ensure_weather_feed

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    lease, item, reservation = _reservation(weather, feed)
    arm_history(feed.pk, lease.token, item, reservation, lambda: AS_OF, lambda: True)
    attempt = WeatherPurchaseAttempt.objects.get(token=reservation.token)
    WeatherFeed.objects.filter(pk=feed.pk).update(contract_sha256="b" * 64)
    with transaction.atomic():
        successor = ensure_weather_feed(39, 35, feed.timezone, AS_OF)
    assert successor.pending_attempt_is_extension
    assert successor.pending_attempt_token == reservation.token
    assert expire_weather_claim(attempt.pk, clock=lambda: attempt.claim_expires_at)
    assert charged(successor) == history_calls() == 1
    weather.clock.now = attempt.claim_expires_at
    weather.limits(1, 500)
    seed_held(plant, complete_horizon(FIRST) - complete_horizon(ANNUAL_FLOOR))
    weather.reconcile()
    assert WeatherPointSpend.objects.get().extension_complete_at
    assert not weather.requests


def test_concurrent_postgres_sessions_preserve_span_union_discovery_rollover_and_purge(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherDiscoveryCursor
    from pyracast.method_forecasts.weather_extension_discovery import (
        admit_extension_spans,
        admitted_spans,
        discover_weather_extensions,
    )

    plant = weather.plant()
    point = point_fields(_ready(plant))
    _facts(weather, plant)
    assert behind_open_transaction(
        lambda: admit_extension_spans(point, [(FIRST - DAY, FIRST + DAY)], AS_OF),
        lambda: admit_extension_spans(point, [(FIRST - 3 * DAY, FIRST)], AS_OF),
        expect_waiter="blocks",
    ) == (True, True)
    assert admitted_spans(point) == ((FIRST - 3 * DAY, FIRST + DAY),)
    assert WeatherPointSpend.objects.get().extension_revision == 2
    behind_open_transaction(
        lambda: Plant.objects.select_for_update().get(pk=plant.pk),
        lambda: discover_weather_extensions(AS_OF),
        expect_waiter="returns",
    )
    assert WeatherDiscoveryCursor.objects.get().last_key == plant.pk
    assert WeatherPointSpend.objects.get().extension_revision == 2
    discover_weather_extensions(AS_OF)
    assert admitted_spans(point) == ((FIRST - 3 * DAY, ANNUAL_FLOOR),)
    assert WeatherPointSpend.objects.get().extension_revision == 3
    assert not admit_extension_spans(point, [(FIRST, ANNUAL_FLOOR)], AS_OF)


@pytest.mark.parametrize("block", ["limit", "repair", "entry", "month"])
def test_concurrent_postgres_sessions_race_last_monthly_unit_against_entry_repair_and_limit_drop(
    weather: WeatherScenario, block: str
) -> None:
    from pyracast.hosted_weather.models import WeatherHistorySettings
    from pyracast.method_forecasts.weather_extension_budget import ordinary_commitments
    from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits
    from pyracast.method_forecasts.weather_history_spending import month_start, next_month_start
    from pyracast.openmeteo.client import RequestNotSentError
    from tests.support.weather_loads import SECOND

    plant = weather.plant()
    feed = _ready(plant, 1)
    other = _ready(weather.plant("Other", longitude=36))
    _facts(weather, plant)
    _verified(weather)
    if block == "repair":
        _repair(other, WeatherKey(EARLY.model, midnight(TODAY - 10 * DAY)))
        HostedRunRecheck.objects.update(due_at=AS_OF + SECOND)
    limits = WeatherHistorySettings.objects.get()
    committed = ordinary_commitments(feed, AS_OF, limits).total
    used = limits.calls_per_month - committed - 1
    seed_calls(month_start(AS_OF), used)
    weather.reconcile()
    lease, item, reservation = _reservation(weather, feed)
    assert history_calls() == used + 1

    def block_work() -> None:
        if block == "limit":
            settings = WeatherHistorySettings.objects.get()
            set_weather_history_limits(
                Platform(weather.admin),
                1,
                500,
                10000,
                expected=(
                    settings.calls_per_point_entry,
                    settings.calls_per_point_repair_month,
                    settings.calls_per_month,
                ),
            )
        elif block == "repair":
            WeatherHistorySettings.objects.select_for_update().get()
            weather.clock.now = AS_OF + SECOND
        elif block == "entry":
            WeatherHistorySettings.objects.select_for_update().get()
            WeatherFeed.objects.filter(pk=other.pk).update(
                entry_complete_at=None, entry_remaining_items=None, next_work_at=AS_OF
            )
        else:
            weather.clock.now = next_month_start(AS_OF)

    def send() -> None:
        with pytest.raises(RequestNotSentError):
            arm_history(
                feed.pk, lease.token, item, reservation, lambda: weather.clock.now, lambda: True
            )

    if block != "month":
        behind_open_transaction(block_work, send, expect_waiter="blocks")
    else:
        block_work()
        send()
    assert charged(feed) == 1
    assert history_calls() == used
    assert not weather.requests


def test_approval_signs_spans_and_rejects_concealed_growth_while_permitting_reductions(
    weather: WeatherScenario,
) -> None:
    from django.urls import reverse

    from pyracast.errors import ConflictError
    from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
    from pyracast.method_forecasts.weather_extension_preview import (
        initial_requests,
        sign_extension_preview,
        verify_extension_preview,
    )
    from pyracast.plants.approval import declarations
    from tests.support.ob4 import site_free_approval

    plant = weather.plant("Pending", approved=False)
    _facts(weather, plant)
    shown = declarations(plant.region_id)
    cold = initial_requests(shown, AS_OF)
    assert cold
    assert cold.calls
    assert cold.unverified
    feed = _ready(weather.plant("Active"))
    waiting = initial_requests(shown, AS_OF)
    assert waiting
    assert waiting.active
    token = sign_extension_preview(waiting)
    _verified(weather)
    quote = initial_requests(shown, AS_OF)
    assert quote
    assert quote.additional == 8
    with pytest.raises(ConflictError):
        verify_extension_preview(token, quote)
    token = sign_extension_preview(quote)
    with pytest.raises(ConflictError):
        verify_extension_preview(token + "changed", quote)
    seed_held(plant, [EARLY])
    reduced = initial_requests(shown, AS_OF)
    assert reduced
    assert reduced.additional == 7
    verify_extension_preview(token, reduced)
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    data = site_free_approval(plant.region)
    assert admit_extension_spans(point_fields(feed), [(FIRST - 3 * DAY, FIRST - 2 * DAY)], AS_OF)
    with pytest.raises(ConflictError):
        verify_extension_preview(token, initial_requests(shown, AS_OF))
    response = weather.client.post(url, data)
    assert b"Weather history requirements changed" in response.content
    plant.refresh_from_db()
    assert not plant.region.approved_at
    response = weather.client.post(url, site_free_approval(plant.region))
    assert response.status_code == 302
    plant.refresh_from_db()
    assert plant.region.approved_at


def test_retry_and_progress_are_only_available_to_verified_platform_administrators(
    weather: WeatherScenario,
) -> None:
    from django.contrib.auth.models import User
    from django.test import Client
    from django.urls import reverse

    from pyracast.accounts.models import WorkspaceRole

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    weather.answer = lambda _: httpx.Response(400, json={"error": True})
    weather.slice(feed.pk)
    spend = WeatherPointSpend.objects.get()
    url = reverse("admin:workspace_settings")
    data = {
        "action": "retry_weather_extension",
        "feed_id": feed.pk,
        "expected_generation": spend.extension_stop_generation,
    }
    for language, label in (
        ("en", "Earlier weather history"),
        ("tr", "Daha eski hava verisi geçmişi"),
    ):
        page = weather.client.get(url, headers={"Accept-Language": language}).content.decode()
        assert label in page
        assert "retry_weather_extension" in page
        assert label in weather.page(plant, language)
        assert "row-meta" in page
        assert all(
            name not in page
            for name in ("Open-Meteo", "fixed_24h", "ecmwf_ifs025", "history_sha256")
        )
    member = Membership.objects.get()
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(tenant=member.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    for user in (None, member.user, viewer, weather.admin):
        client = Client()
        if user:
            client.force_login(user)
        assert client.get(url).status_code in {302, 403, 404}
        assert client.post(url, data).status_code in {302, 403, 404}
        assert WeatherPointSpend.objects.get().extension_status == "stopped"
    assert weather.client.post(url, data).status_code == 302
    assert WeatherPointSpend.objects.get().extension_status == "active"
    assert weather.client.post(url, data).status_code == 302
    assert history_rows("WeatherExtensionDay").filter(status="request_refused").exists()


def test_unavailable_former_point_is_held_without_opening_a_feed(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts.management.commands.inventory_earlier_weather import inventory
    from pyracast.plants.models import PlantSubmission

    plant = weather.plant()
    feed = _ready(plant)
    for revision in (1, 2):
        PlantMethodFacts.objects.create(
            plant=plant,
            revision=revision,
            altitude_m=900,
            latitude=40,
            longitude=36,
            history_from=FIRST,
            recorded_at=AS_OF - (3 - revision) * DAY,
            actor=weather.admin,
            reason="Earlier location",
        )
    _facts(weather, plant)
    weather.reconcile()
    report = inventory(AS_OF)
    record = report["records"][0]
    assert len(record["former_sites"]) == 1
    assert record["former_sites"][0]["held_reason"] == "no_feed"
    assert record["former_sites"][0]["held_no_feed_days"] > 0
    assert record["former_sites"][0]["admissible_calls"] == 0
    assert record["sites"][0]["held_ambiguous_days"] > 0
    PlantSubmission.objects.update_or_create(
        plant=plant,
        defaults={
            "production_start": TODAY,
            "base_configuration": plant.current_configuration,
            "submitted_by": Membership.objects.get().user,
        },
    )
    amended = inventory(AS_OF)["records"][0]
    assert not any(site["admissible_calls"] for site in amended["former_sites"])
    assert WeatherFeed.objects.get() == feed
    assert not history_rows("WeatherExtensionSpan").exists()
    assert not weather.requests


@pytest.mark.parametrize("first_consumer", ["a", "b"])
def test_shared_coverage_survives_inverse_purge_and_repeated_discovery(
    weather: WeatherScenario, first_consumer: str
) -> None:
    from pyracast.method_forecasts.weather_extension_discovery import (
        admitted_spans,
        discover_weather_extensions,
    )
    from pyracast.method_forecasts.weather_extension_estimate import estimate_point_weather
    from pyracast.trash import purge_expired, trash_region
    from tests.support.workspace_isolation import observation_digests

    plants = {
        name: weather.plant(name)
        for name in ([first_consumer, "b" if first_consumer == "a" else "a"])
    }
    feed = _ready(plants["a"])
    point = point_fields(feed)
    _verified(weather)
    assert estimate_point_weather(point, AS_OF).eta_status == "zero"
    _facts(weather, plants["a"], ANNUAL_FLOOR)
    _facts(weather, plants["b"])
    discover_weather_extensions(AS_OF)
    weather.reconcile()
    assert admitted_spans(point) == ((FIRST, ANNUAL_FLOOR),)
    estimate = estimate_point_weather(point, AS_OF)
    assert estimate.marginal_calls == 8
    assert estimate.eta_status == "scheduled"
    weather.slice(feed.pk)
    assert {request_key(r) for _, r in weather.requests} == complete_horizon(
        FIRST
    ) - complete_horizon(ANNUAL_FLOOR)
    after = estimate_point_weather(point, weather.clock.now)
    assert after.days_bought == after.days_usable == 2
    before = observation_digests()
    for plant in plants.values():
        member = Membership.objects.get(tenant=plant.region.tenant)
        trash_region(Member(member.user), plant.region.tenant_id, plant.region_id)
        assert purge_expired(weather.clock.now + 31 * DAY)["plants"] == 1
        assert observation_digests() == before
        assert admitted_spans(point) == ((FIRST, ANNUAL_FLOOR),)
    assert not weather.publish()


@pytest.mark.parametrize("late", [False, True])
def test_armed_expiry_and_replacement_preserve_both_charges_and_one_result(
    weather: WeatherScenario, late: bool
) -> None:
    from pyracast.hosted_weather.coordination import expire_weather_claim
    from pyracast.hosted_weather.models import WeatherPurchaseAttempt
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.method_forecasts.weather_history_delivery import _claim
    from pyracast.method_forecasts.weather_history_reservations import reserve_weather_call
    from tests.support.weather_acquisitions import series

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    lease, item, original = _reservation(weather, feed)
    arm_history(feed.pk, lease.token, item, original, lambda: AS_OF, lambda: True)
    attempt = WeatherPurchaseAttempt.objects.get(token=original.token)
    assert lease.feed.lease_expires_at
    later = lease.feed.lease_expires_at
    assert expire_weather_claim(attempt.pk, clock=lambda: later)
    weather.clock.now = later
    second = _claim(feed.pk, lambda: later)
    assert isinstance(second, DeliveryLease)
    purchase = reserve_weather_call(feed.pk, second.token, item, now=lambda: later, extension=True)
    assert isinstance(purchase, ReservedCall)
    arm_history(feed.pk, second.token, item, purchase, lambda: later, lambda: True)
    ordered = [(original, AS_OF), (purchase, later)]
    if late:
        ordered.reverse()
    for call, at in ordered:
        settle_acquisition_attempt(call.token, series(item, at), clock=lambda: later)
    assert charged(feed) == history_calls() == 2
    assert HostedRun.objects.count() == 1
    assert WeatherPurchaseAttempt.objects.filter(status="settled").count() == 2


def test_move_preview_rechecks_growth_and_keeps_earlier_coverage_at_original_point(
    weather: WeatherScenario,
) -> None:
    from django.urls import reverse

    from pyracast.method_forecasts.weather_extension_discovery import (
        admit_extension_spans,
        admitted_spans,
    )
    from pyracast.plants.approval import declarations
    from pyracast.platform_admin.weather_history import move_estimate
    from pyracast.regions.models import RegionLocationChangeRequest

    a = weather.plant()
    source = _ready(a)
    _facts(weather, a)
    b = weather.plant("New location", longitude=36)
    target = _ready(b)
    weather.reconcile()
    request_location_change(
        Member(Membership.objects.get(tenant=a.region.tenant).user),
        a.region_id,
        a.region.tenant_id,
        expected_revision=a.region.revision,
        latitude=39,
        longitude=36,
    )
    change = RegionLocationChangeRequest.objects.get()
    assert not move_estimate([], change, AS_OF).notice
    assert "0 additional calls" in move_estimate(declarations(b.region_id), change, AS_OF).notice

    def preview() -> str:
        return move_estimate(declarations(a.region_id), change, AS_OF).token

    data = {
        "action": "approve_location",
        "location_change_id": change.pk,
        "expected_revision": a.region.revision,
        "expected_status": a.region.status,
        "weather_preview_token": preview(),
    }
    url = reverse("admin:workspace_decision", args=(a.region_id,))
    assert admit_extension_spans(point_fields(target), [(FIRST, ANNUAL_FLOOR)], AS_OF)
    assert weather.client.post(url, data).status_code == 302
    change.refresh_from_db()
    assert change.status == "pending"
    data["weather_preview_token"] = preview()
    with CaptureQueriesContext(connection) as queries:
        assert weather.client.post(url, data).status_code == 302
    assert _weather_locks(queries) == [["weatherfeed", "weatherpointspend"]]
    change.refresh_from_db()
    assert change.status == "approved"
    from pyracast.method_forecasts.weather_extension_discovery import site_intervals

    a.refresh_from_db()
    declared = a.current_configuration
    assert declared
    site = history_site(a, AS_OF, approval=declared)
    assert site
    assert not site_intervals(a, site).spans
    assert admitted_spans(point_fields(source)) == ((FIRST, ANNUAL_FLOOR),)


def test_estimates_keep_repairs_and_entry_separate_and_measure_the_monthly_wait(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherArchiveFloor, WeatherHistorySettings
    from pyracast.method_forecasts.weather_extension_estimate import (
        estimate_point_weather,
        simulated_arrivals,
    )
    from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits
    from pyracast.method_forecasts.weather_history_spending import month_start, next_month_start

    plant = weather.plant()
    feed = _ready(plant, 1992)
    point = point_fields(feed)
    _facts(weather, plant, ANNUAL_FLOOR - 30 * DAY)
    _verified(weather)
    weather.reconcile()
    assert estimate_point_weather(point, AS_OF).marginal_calls == 120
    _repair(feed, EARLY)
    settings = WeatherHistorySettings.objects.get()
    seed_calls(month_start(AS_OF), settings.calls_per_month - 1)
    WeatherPointRepairAllowance.objects.create(
        **point, month=month_start(AS_OF), calls=settings.calls_per_point_repair_month
    )
    weather.reconcile()
    estimate = estimate_point_weather(point, AS_OF)
    assert estimate.repairs == 1
    assert estimate.eta_status == "monthly_wait"
    assert estimate.estimated_days_to_finish
    assert estimate.estimated_days_to_finish > (next_month_start(AS_OF) - AS_OF).days
    assert estimate.admissible_calls == 0
    spend = WeatherPointSpend.objects.get()
    assert (
        spend.extension_monthly_blocked_month
        == spend.extension_repair_limit_month
        == month_start(AS_OF)
    )
    assert not weather.publish()
    weather.limits(1992, settings.calls_per_month)
    weather.reconcile()
    assert estimate_point_weather(point, AS_OF).eta_status == "lifetime_exhausted"
    set_weather_history_limits(
        Platform(weather.admin),
        2500,
        501,
        settings.calls_per_month + 1,
        expected=(1992, 500, settings.calls_per_month),
    )
    spend.refresh_from_db()
    assert not spend.extension_limit_reached
    assert spend.extension_monthly_blocked_month is None
    assert spend.extension_repair_limit_month is None
    WeatherArchiveFloor.objects.filter(kind="fixed_24h").update(floor_utc=ANNUAL_FLOOR)
    assert estimate_point_weather(point, AS_OF).eta_status == "permanent_gap"
    assert not simulated_arrivals(
        AS_OF, 10, monthly=1, committed=4, points=1, rotation=1, earliest=AS_OF
    )
    assert not weather.requests


@pytest.mark.usefixtures("paid_road_only")
def test_extension_transient_backoff_and_access_refusal_do_not_trip_the_ordinary_point(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_accounts import resolve_weather_incident
    from pyracast.method_forecasts.weather_history_operations import retry_weather_extension

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    weather.answer = lambda _: httpx.Response(503)
    for failures in range(1, 7):
        weather.slice(feed.pk)
        spend = WeatherPointSpend.objects.get()
        assert spend.extension_failures == failures
        assert weather.publish() == []
        if failures < 6:
            assert spend.extension_next_attempt_at
            weather.clock.now = spend.extension_next_attempt_at
    assert spend.extension_status == "stopped"
    feed.refresh_from_db()
    assert feed.status == "active"
    assert feed.failures == 0
    rows = history_rows("WeatherExtensionDay")
    assert rows.filter(status="transient_failure").exists()
    access = Platform(weather.admin)
    assert retry_weather_extension(
        access, feed.pk, expected_generation=spend.extension_stop_generation, now=weather.clock.now
    )
    weather.answer = lambda _: httpx.Response(403)
    weather.slice(feed.pk)
    assert refused()
    assert not weather.publish()
    incident = WeatherIncident.objects.get(status="open", scope="account")
    assert resolve_weather_incident(
        access,
        incident.pk,
        expected_generation=incident.generation,
        evidence_kind="provider_clarification",
        evidence_at=weather.clock.now,
        evidence_reference="Ticket 18",
        remedy_note="Provider confirmed access restored.",
    )
    assert rows.filter(status="request_refused").exists()
    weather.answer = weather_answer
    weather.slice(feed.pk)
    assert rows.filter(status="resolved").exists()
    assert not rows.exclude(status="resolved").exists()
    assert WeatherPointSpend.objects.get().extension_complete_at


def test_inventory_delta_uses_available_daylight_pairs_and_rejects_changed_evidence(
    weather: WeatherScenario, tmp_path: Path
) -> None:
    from pyracast.method_forecasts.management.commands.rehearse_weather_feeds import rehearsal

    plant = weather.plant()
    _reading(plant, FIRST)
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    report = StringIO()
    call_command("inventory_earlier_weather", username=weather.admin.username, stdout=report)
    before = json.loads(report.getvalue())
    site = before["records"][0]["sites"][0]
    assert site["potential_paired_daylight_hours"] == 1
    assert site["paired_daylight_hours"] == 0
    assert site["missing_buyable_days"] == 2
    snapshot = tmp_path / "inventory.json"
    snapshot.write_text(report.getvalue(), encoding="utf-8")
    assert "extension_summary" in str(rehearsal(AS_OF))
    weather.slice(feed.pk)
    report = StringIO()
    call_command(
        "inventory_earlier_weather",
        username=weather.admin.username,
        compare_before=snapshot,
        stdout=report,
    )
    assert json.loads(report.getvalue())["delta"] == {
        "already_usable_days": 2,
        "paired_daylight_hours": 1,
    }
    before["records"] = []
    snapshot.write_text(json.dumps(before), encoding="utf-8")
    with pytest.raises(CommandError, match="digest"):
        call_command(
            "inventory_earlier_weather", username=weather.admin.username, compare_before=snapshot
        )


def test_simulated_turns_wait_for_the_clock_and_do_not_offer_an_impossible_finish(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
    from pyracast.method_forecasts.weather_extension_estimate import (
        estimate_point_weather,
        simulated_arrivals,
    )
    from pyracast.method_forecasts.weather_extension_preview import (
        initial_requests,
        verify_extension_preview,
    )
    from pyracast.method_forecasts.weather_history_operations import retry_weather_extension
    from pyracast.method_forecasts.weather_history_progress import earlier_progress
    from pyracast.method_forecasts.weather_history_spending import next_month_start
    from pyracast.plants.approval import declarations
    from tests.support.weather_loads import SECOND

    until = next_month_start(AS_OF)
    arrivals = simulated_arrivals(
        AS_OF, 1, monthly=10000, committed=0, points=1, rotation=2, earliest=until - SECOND
    )
    assert arrivals[0] > until
    window = midnight(TODAY + DAY) + timedelta(hours=5, minutes=30)
    reopened = window + timedelta(minutes=40)
    arrivals = simulated_arrivals(
        AS_OF, 1, monthly=10000, committed=0, points=1, rotation=2, earliest=window - SECOND
    )
    assert timedelta() < arrivals[0] - reopened < timedelta(minutes=5)
    assert not initial_requests([], AS_OF)
    verify_extension_preview("", None)
    pending = weather.plant(approved=False)
    assert not earlier_progress(pending, AS_OF)
    assert not retry_weather_extension(Platform(weather.admin), 1, expected_generation=1, now=AS_OF)
    assert initial_requests(declarations(pending.region_id), AS_OF)
    plant = weather.plant("Active")
    feed = _ready(plant)
    point = point_fields(feed)
    assert not admit_extension_spans(
        {**point, "longitude": point["longitude"] + 1}, [(FIRST, TODAY)], AS_OF
    )
    assert (
        estimate_point_weather(
            {**point, "longitude": point["longitude"] + 1}, AS_OF, proposed_spans=((FIRST, TODAY),)
        ).eta_reason
        == "no_feed"
    )
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    weather.limits(8, 8)
    estimate = estimate_point_weather(point, AS_OF)
    assert estimate.estimated_days_to_finish is None
    assert estimate.eta_reason == "capacity"


@pytest.mark.parametrize("variant", ["unusable", "gap"])
def test_fixed_missing_daylight_is_a_terminal_gap_after_publication(
    weather: WeatherScenario, variant: str
) -> None:
    from zoneinfo import ZoneInfo

    from pyracast.hosted_weather.plan import interval_plan
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.method_forecasts.weather_extension_discovery import admitted_spans
    from pyracast.method_forecasts.weather_extension_estimate import estimate_point_weather
    from pyracast.method_forecasts.weather_extension_planning import (
        archive_floors,
        extension_purchase,
    )
    from tests.support.weather_acquisitions import series

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    lease, item, call = _reservation(weather, feed)
    spend = WeatherPointSpend.objects.get()
    assert not extension_purchase(feed, spend, item, AS_OF, {})
    for day in (FIRST - 10 * DAY, ANNUAL_FLOOR + DAY):
        different = interval_plan(day, day + DAY, ZoneInfo(feed.timezone), AS_OF)[0]
        assert not extension_purchase(feed, spend, different, AS_OF, archive_floors("paid"))
    assert admitted_spans(point_fields(feed))
    arm_history(feed.pk, lease.token, item, call, lambda: AS_OF, lambda: True)
    settle_acquisition_attempt(call.token, series(item, AS_OF, variant), clock=lambda: AS_OF)
    assert lease.feed.lease_expires_at
    weather.clock.now = lease.feed.lease_expires_at
    weather.reconcile()
    assert history_rows("WeatherExtensionDay").filter(status="permanent_gap").exists()
    weather.reconcile()
    assert estimate_point_weather(point_fields(feed), weather.clock.now).days_permanent_gap > 0
    assert not weather.requests


def test_new_ordinary_repair_preempts_discovery_dispatch_and_reservation(
    weather: WeatherScenario,
) -> None:
    from django.db import transaction

    from pyracast.method_forecasts.background_candidates import reserve_background_candidate
    from pyracast.method_forecasts.weather_extension_discovery import discover_weather_extensions
    from pyracast.method_forecasts.weather_extension_planning import extension_delivery_items
    from pyracast.method_forecasts.weather_history_delivery import _claim
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        reserve_weather_call,
    )

    plant = weather.plant()
    feed = _ready(plant)
    second = _ready(weather.plant("Competing point", longitude=36))
    _facts(weather, plant)
    _verified(weather)
    _repair(second, WeatherKey(EARLY.model, midnight(TODAY - 10 * DAY)))
    discover_weather_extensions(AS_OF)
    assert not history_rows("WeatherExtensionSpan").exists()
    HostedRunRecheck.objects.update(due_at=AS_OF + HOUR)
    weather.reconcile()
    candidate = next(ranked_background_candidates(AS_OF, Resource.WEATHER))
    assert candidate.extension
    HostedRunRecheck.objects.update(due_at=AS_OF)
    with transaction.atomic():
        assert not reserve_background_candidate(candidate, AS_OF)
    assert _claim(feed.pk, lambda: AS_OF) is None
    HostedRunRecheck.objects.update(due_at=AS_OF + HOUR)
    lease = _claim(feed.pk, lambda: AS_OF)
    assert isinstance(lease, DeliveryLease)
    item = extension_delivery_items(feed, AS_OF)[0]
    HostedRunRecheck.objects.update(due_at=AS_OF)
    assert (
        reserve_weather_call(feed.pk, lease.token, item, now=lambda: AS_OF, extension=True)
        == ReservationDecision.PAUSE
    )
    assert not weather.requests
    assert charged(feed) == 0


def test_purchases_recheck_each_spending_guard_before_creating_an_attempt(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherPurchaseAttempt
    from pyracast.method_forecasts.weather_extension_planning import extension_delivery_items
    from pyracast.method_forecasts.weather_history_delivery import _claim
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        reserve_weather_call,
    )
    from pyracast.method_forecasts.weather_history_spending import month_start

    plant = weather.plant()
    feed = _ready(plant, 1)
    _facts(weather, plant)
    _verified(weather)
    _repair(feed, EARLY)
    weather.reconcile()
    lease = _claim(feed.pk, lambda: AS_OF)
    assert isinstance(lease, DeliveryLease)
    items = extension_delivery_items(feed, AS_OF)

    def reserve(item: HistoryItem) -> object:
        return reserve_weather_call(feed.pk, lease.token, item, now=lambda: AS_OF, extension=True)

    weather.limits(1, 10000)
    assert reserve(items[0]) == ReservationDecision.EXTENSION_ENTRY_LIMIT
    month = month_start(AS_OF)
    WeatherPointRepairAllowance.objects.filter(month=month).update(calls=500)
    assert reserve(items[-1]) == ReservationDecision.EXTENSION_REPAIR_LIMIT
    seed_calls(month, 9999)
    assert reserve(items[0]) == ReservationDecision.EXTENSION_MONTH_LIMIT
    assert not WeatherPurchaseAttempt.objects.exists()
    assert not weather.requests


@pytest.mark.parametrize("fault", ["setup", "database", "processing"])
def test_local_delivery_faults_release_the_extension_lease_and_preserve_ordinary_health(
    weather: WeatherScenario, fault: str
) -> None:
    from django.db import IntegrityError

    from pyracast.method_forecasts import weather_history_delivery as delivery
    from pyracast.openmeteo.client import OpenMeteoError

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()

    def fail() -> None:
        if fault == "setup":
            raise OpenMeteoError("missing_access", retryable=False)
        if fault == "database":
            raise IntegrityError
        raise RuntimeError

    weather.monkeypatch.setattr(delivery, "configured_access", fail)
    weather.slice(feed.pk)
    feed.refresh_from_db()
    assert feed.status == "active"
    assert feed.failures == 0
    assert feed.lease_token is None
    assert not refused()
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_status == "stopped") == (fault == "database")
    assert spend.extension_failures == int(fault == "processing")
    assert not weather.requests


def test_extension_retries_a_locked_weather_service_on_its_own_schedule(
    weather: WeatherScenario,
    retry_jitter: Callable[[int], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    retry_jitter(7)
    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    service = WeatherService.objects.get(mode="paid")
    [message] = weather.publish_weather()
    assert tuple(message.args) == (feed.pk,)

    with row_locked_elsewhere(WeatherService, service.pk), short_lock_timeout():
        weather.deliver(feed.pk)

    assert "weather_history_delivery_failed" not in caplog.text
    feed.refresh_from_db()
    assert (feed.status, feed.lease_token, feed.next_attempt_at) == ("active", None, None)
    spend = WeatherPointSpend.objects.get()
    retry_at = AS_OF + 37 * SECOND
    assert (spend.extension_failures, spend.extension_next_attempt_at) == (0, retry_at)
    assert not weather.requests
    assert not weather.publish_weather()
    weather.clock.now = retry_at
    [message] = weather.publish_weather()
    assert tuple(message.args) == (feed.pk,)


def test_no_earlier_demand_removes_the_feed_binding_but_cannot_authorise_new_spans(
    weather: WeatherScenario,
) -> None:
    from pyracast.errors import ConflictError
    from pyracast.method_forecasts.weather_extension_preview import (
        initial_requests,
        sign_extension_preview,
        verify_extension_preview,
    )
    from pyracast.plants.approval import declarations

    plant = weather.plant("Applicant", approved=False)
    shown = declarations(plant.region_id)
    feed = _ready(weather.plant("Existing"))
    _facts(weather, plant)
    earlier = initial_requests(shown, AS_OF)
    assert earlier
    assert earlier.preview["feed"] == feed.pk
    _facts(weather, plant, ANNUAL_FLOOR)
    ordinary = initial_requests(shown, AS_OF)
    assert ordinary
    assert ordinary.preview["feed"] is None
    verify_extension_preview(sign_extension_preview(earlier), ordinary)
    with pytest.raises(ConflictError):
        verify_extension_preview(sign_extension_preview(ordinary), earlier)


@pytest.mark.parametrize("repair", [False, True])
def test_unsent_earlier_trial_restores_the_due_time_and_its_own_budget(
    weather: WeatherScenario, repair: bool
) -> None:
    from pyracast.openmeteo.client import RequestNotSentError

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    if repair:
        seed_held(plant, complete_horizon(FIRST) - complete_horizon(ANNUAL_FLOOR) - {EARLY})
        _repair(feed, EARLY)
    weather.reconcile()
    WeatherPointSpend.objects.update(extension_no_data_count=20, extension_next_trial_at=AS_OF)
    lease, item, reservation = _reservation(weather, feed)
    assert reservation.trial
    assert reservation.recheck == repair
    next_trial = WeatherPointSpend.objects.get().extension_next_trial_at
    assert next_trial
    assert next_trial > AS_OF
    with pytest.raises(RequestNotSentError):
        arm_history(feed.pk, lease.token, item, reservation, lambda: AS_OF, lambda: False)
    spend = WeatherPointSpend.objects.get()
    assert spend.extension_next_trial_at == AS_OF
    assert spend.extension_no_data_count == 20
    assert spend.entry_calls == WeatherPointRepairAllowance.objects.get().calls == 0
    assert history_calls() == 0
    assert not weather.requests


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("retry_after", [False, True])
def test_rate_limited_earlier_trial_preserves_failed_days_and_ordinary_health(
    weather: WeatherScenario, retry_after: bool
) -> None:
    from datetime import timedelta

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    WeatherPointSpend.objects.update(extension_no_data_count=20, extension_next_trial_at=AS_OF)
    headers = {"Retry-After": "120"} if retry_after else {}
    weather.answer = lambda _: httpx.Response(429, headers=headers)
    weather.slice(feed.pk)
    spend = WeatherPointSpend.objects.get()
    assert spend.extension_failures == 1
    assert WeatherService.objects.get(mode="paid").rate_limited_until == AS_OF + timedelta(
        seconds=120 if retry_after else 900
    )
    assert spend.extension_next_attempt_at == AS_OF + timedelta(seconds=120 if retry_after else 60)
    assert spend.extension_next_trial_at
    assert spend.extension_next_trial_at > AS_OF
    assert len(weather.requests) == 1
    assert history_rows("WeatherExtensionDay").filter(status="transient_failure").exists()
    feed.refresh_from_db()
    assert (feed.failures, feed.next_trial_at) == (0, None)


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("status", [429, 503])
def test_extension_retries_add_boundary_jitter(
    weather: WeatherScenario,
    retry_jitter: Callable[[int], None],
    status: int,
) -> None:
    retry_jitter(30)
    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    weather.answer = lambda _: httpx.Response(status)
    weather.slice(feed.pk)
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_failures, spend.extension_next_attempt_at) == (
        1,
        AS_OF + timedelta(minutes=1, seconds=30),
    )


def test_unserved_declarations_cannot_authorise_weather(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_extension_discovery import admit_plant
    from pyracast.method_forecasts.weather_extension_preview import initial_requests
    from pyracast.plants.approval import declarations

    plant = weather.plant()
    _ready(plant)
    pending = weather.plant("Proposed", approved=False)
    admit_plant(pending, AS_OF)
    assert not history_rows("WeatherExtensionSpan").exists()
    assert not initial_requests([(pending, None)], AS_OF)
    shown = declarations(plant.region_id)
    shown[0][0].region.timezone = "UTC"
    assert not initial_requests(shown, AS_OF)
    config = plant.current_configuration
    assert config
    config.timezone = "UTC"
    assert not initial_requests([(plant, config)], AS_OF)
    config.region_revision += 1
    assert initial_requests([(plant, config)], AS_OF)
    plant.region.deleted_at = AS_OF
    estimate = initial_requests([(plant, config)], AS_OF)
    assert estimate
    assert not estimate.additional
    assert not weather.requests


@pytest.mark.parametrize("compatible", [True, False])
def test_fixed_slot_filled_during_an_earlier_request_retains_the_original_answer(
    weather: WeatherScenario,
    compatible: bool,
) -> None:
    from pyracast.hosted_weather.rows import row_values
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from tests.support.weather_acquisitions import series

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    lease, item, call = _reservation(weather, feed)
    arm_history(feed.pk, lease.token, item, call, lambda: AS_OF, lambda: True)
    reply = series(item, AS_OF, "changed")
    if compatible:
        seed_held(plant, [WeatherKey(item.model, item.window.start, item.kind)])
    else:
        HostedRun.objects.create(**row_values(item, reply), sha256="0" * 64)
    before = HostedRun.objects.values().get()
    attempt = settle_acquisition_attempt(call.token, reply, clock=lambda: AS_OF)
    assert attempt.outcome == ("fixed_conflict_retained" if compatible else "slot_blocked")
    status = "conflict_blocked" if compatible else "permanent_gap"
    assert history_rows("WeatherExtensionDay").filter(status=status).exists()
    assert HostedRun.objects.values().get() == before
    assert charged(feed) == 1


def test_earlier_answer_waits_for_its_publication_and_is_not_bought_twice(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_extension_estimate import estimate_point_weather

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    seed_held(plant, [EARLY], fetched_at=AS_OF + HOUR)
    weather.reconcile()
    point = point_fields(feed)
    pending = estimate_point_weather(point, AS_OF)
    assert pending.marginal_calls == 7
    assert pending.eta_reason == "waiting"
    assert estimate_point_weather(point, AS_OF + HOUR).eta_status == "scheduled"
    assert not weather.requests


def test_additional_intervals_and_verified_floors_do_not_reopen_a_stopped_point(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherArchiveFloor
    from pyracast.method_forecasts.weather_history_operations import record_weather_archive_floor

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    weather.answer = lambda _: httpx.Response(400, json={"error": True})
    weather.slice(feed.pk)
    stopped = WeatherPointSpend.objects.get()
    _facts(weather, plant, FIRST - 3 * DAY)
    weather.reconcile()
    floor = WeatherArchiveFloor.objects.get(model=EARLY.model, kind=EARLY.kind)
    record_weather_archive_floor(
        Platform(weather.admin),
        feed.mode,
        floor.model,
        floor.kind,
        FIRST - 7 * DAY,
        "archive_audit",
        "complete daylight series",
        expected_revision=floor.revision,
        now=AS_OF,
    )
    after = WeatherPointSpend.objects.get()
    assert after.extension_revision == stopped.extension_revision + 1
    assert after.extension_stop_generation == stopped.extension_stop_generation
    assert after.extension_status == "stopped"
    assert after.extension_next_work_at is None
    assert not weather.publish()


@pytest.mark.parametrize("failure", [ValueError, OperationalError])
def test_discovery_failure_is_deferred_without_stalling_other_plants_or_feeds(
    weather: WeatherScenario, caplog: pytest.LogCaptureFixture, failure: type[Exception]
) -> None:
    from pyracast.background.failures import ItemsFailedError
    from pyracast.hosted_weather.models import WeatherDiscoveryCursor
    from pyracast.method_forecasts import weather_extension_discovery as discovery
    from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds
    from pyracast.plants.approval import approve_region

    broken = weather.plant("Broken")
    healthy = weather.plant("Healthy", longitude=36)
    for plant in broken, healthy:
        _ready(plant)
        _facts(weather, plant)
    old = weather.plant("Successor", longitude=37)
    weather.feeds(old).update(contract_sha256="f" * 64)
    new = weather.plant("New", longitude=38, approved=False)
    approve_region(
        weather.admin,
        new.region_id,
        AS_OF,
        verified_market_code=False,
        on_approved=lambda *_: None,
    )
    original = discovery.admit_plant
    failures = []

    def admit(plant: Plant, now: datetime, *, nowait: bool) -> None:
        original(plant, now, nowait=nowait)
        if plant.pk == broken.pk:
            failures.append(plant.pk)
            raise failure("private diagnostic")

    weather.monkeypatch.setattr(discovery, "admit_plant", admit)
    with pytest.raises(ItemsFailedError) as raised:
        reconcile_weather_feeds(AS_OF)
    assert raised.value.count == 1
    assert "weather_extension_discovery_failed" in caplog.text
    assert "private diagnostic" not in caplog.text
    assert WeatherDiscoveryCursor.objects.get().last_key == healthy.pk
    assert history_rows("WeatherExtensionSpan").get().longitude == 36
    for plant in old, new:
        feed = weather.feeds(plant).get()
        assert feed.entry_remaining_items
        _ready(plant)
    reconcile_weather_feeds(AS_OF)
    assert failures == [broken.pk]
    assert not weather.requests


def test_a_failing_search_for_earlier_days_fails_every_cycle_and_spares_the_other_weather_steps(
    weather: WeatherScenario,
) -> None:
    from django.db import OperationalError

    from pyracast.method_forecasts import weather_history_reconcile as reconciling

    plant = weather.plant()
    weather.feeds(plant).update(contract_sha256="f" * 64)
    search = MagicMock(side_effect=OperationalError("statement timeout"))
    weather.monkeypatch.setattr(reconciling, "discover_weather_extensions", search)
    for cycle in range(2):
        with pytest.raises(OperationalError):
            reconciling.reconcile_weather_feeds(AS_OF + timedelta(seconds=30 * cycle))
    assert weather.feeds(plant).exclude(contract_sha256="f" * 64).exists()
    search.side_effect = None
    for cycle in range(2, 4):
        reconciling.reconcile_weather_feeds(AS_OF + timedelta(seconds=30 * cycle))
    assert search.call_count == 3


@pytest.mark.parametrize("due_recheck", [False, True])
def test_unverified_only_point_waits_without_feed_writes_or_attention(
    weather: WeatherScenario,
    due_recheck: bool,
) -> None:
    from django.urls import reverse

    from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    if due_recheck:
        _repair(feed, EARLY)
    reconcile_weather_feeds(AS_OF)
    spend = WeatherPointSpend.objects.get()
    assert spend.extension_complete_at is None
    assert spend.extension_next_work_at is None
    with CaptureQueriesContext(connection) as queries:
        reconcile_weather_feeds(AS_OF)
    assert not [
        q["sql"]
        for q in queries
        if q["sql"].startswith(
            ('UPDATE "hosted_weather_weatherfeed"', 'UPDATE "hosted_weather_weatherpointspend"')
        )
    ]
    page = weather.client.get(reverse("admin:workspace_settings")).content.decode()
    assert "2 days waiting for archive verification" in page
    assert "No weather collection point needs attention." in page
    assert not weather.publish()


def test_last_pending_earlier_item_completes_when_published(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds

    plant = weather.plant()
    _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    items = complete_horizon(FIRST) - complete_horizon(ANNUAL_FLOOR)
    seed_held(plant, items, fetched_at=AS_OF + HOUR)
    reconcile_weather_feeds(AS_OF)
    assert WeatherPointSpend.objects.get().extension_complete_at is None
    assert not weather.publish()
    reconcile_weather_feeds(AS_OF + HOUR)
    assert WeatherPointSpend.objects.get().extension_complete_at == AS_OF + HOUR
    assert not weather.requests


def _weather_locks(queries: CaptureQueriesContext) -> list[list[str]]:
    import re

    groups: list[list[str]] = []
    current: list[str] = []
    for query in queries:
        sql = query["sql"]
        if sql == "BEGIN":
            current = []
        if "FOR UPDATE" in sql and (match := re.search(r'FROM "hosted_weather_(\w+)"', sql)):
            if not current:
                groups.append(current)
            current.append(match[1])
    return groups


@pytest.mark.parametrize("active", [False, True])
def test_signed_approval_takes_point_locks_before_shared_weather_locks(
    weather: WeatherScenario, active: bool
) -> None:
    from django.urls import reverse

    from tests.support.ob4 import site_free_approval

    if active:
        _ready(weather.plant("Existing"))
    plant = weather.plant("Pending", approved=False)
    _facts(weather, plant)
    payload = site_free_approval(plant.region)
    with CaptureQueriesContext(connection) as queries:
        response = weather.client.post(
            reverse("admin:workspace_plant", args=(plant.region_id,)), payload
        )
    assert response.status_code == 302
    [locks] = _weather_locks(queries)
    assert locks[:2] == ["weatherfeed", "weatherpointspend"]
    assert "weatherextensionspan" in locks
    assert not {"weatherhistorysettings", "weatherarchivefloor"}.intersection(
        locks[: locks.index("weatherextensionspan")]
    )
    assert history_rows("WeatherExtensionSpan").get().first_day == FIRST


def test_extension_locks_progress_from_point_to_policy_to_attempt_and_days(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.method_forecasts.weather_extension_discovery import discover_weather_extensions
    from tests.support.weather_acquisitions import series

    plant = weather.plant()
    feed = _ready(plant)
    point = ["weatherfeed", "weatherpointspend"]
    with CaptureQueriesContext(connection) as queries:
        store_facts(
            weather.admin,
            plant,
            1000,
            FIRST,
            "Verified start",
            expected_revision=0,
            region_revision=plant.region.revision,
        )
    assert _weather_locks(queries) == [[*point, "weatherextensionspan"]]
    with CaptureQueriesContext(connection) as queries:
        discover_weather_extensions(AS_OF)
    assert _weather_locks(queries) == [[*point, "weatherextensionspan"], ["weatherdiscoverycursor"]]
    with CaptureQueriesContext(connection) as queries:
        _verified(weather)
    assert _weather_locks(queries) == [
        ["weatherpointspend", "weatherarchivefloor"] for _ in MIDNIGHT_MODELS
    ]
    weather.reconcile()
    purchase = [
        *point,
        "weatherpointrepairallowance",
        "weatherservice",
        "weatherhistorysettings",
        "weatherarchivefloor",
        "hostedrunrecheck",
    ]
    with CaptureQueriesContext(connection) as queries:
        lease, item, reserved = _reservation(weather, feed)
    assert _weather_locks(queries) == [point, purchase]
    arm = [
        *point,
        "weatherpointrepairallowance",
        "weatherservice",
        "weatherreceipt",
        "weatherhistorysettings",
        "weatherarchivefloor",
        "hostedrunrecheck",
        "weatherpurchaseattempt",
    ]
    with CaptureQueriesContext(connection) as queries:
        arm_history(feed.pk, lease.token, item, reserved, lambda: AS_OF, lambda: True)
    assert _weather_locks(queries) == [arm]
    with CaptureQueriesContext(connection) as queries:
        settle_acquisition_attempt(reserved.token, series(item, AS_OF), clock=lambda: AS_OF)
    [settlement] = _weather_locks(queries)
    assert settlement[:4] == [
        "weatherservice",
        "weatherreceipt",
        "hostedrunrecheck",
        "weatherpurchaseattempt",
    ]
    assert set(settlement[4:]) == {"weatherextensionday"}


@pytest.mark.parametrize("order", ["alone", "equal", "a_first", "b_first", "concurrent"])
def test_shared_point_charges_only_the_union_across_workspaces(
    weather: WeatherScenario, order: str
) -> None:
    from pyracast.method_forecasts.weather_extension_discovery import admitted_spans
    from tests.support.api import verified_admin

    a = weather.plant("North")
    feed = _ready(a)
    _verified(weather)
    first = FIRST + DAY

    def admit_a() -> None:
        store_facts(
            weather.admin,
            a,
            1000,
            first,
            "Verified start",
            expected_revision=0,
            region_revision=a.region.revision,
        )

    if order == "alone":
        admit_a()
    else:
        b = weather.plant("South")
        assert a.region.tenant_id != b.region.tenant_id
        _, operator = verified_admin()

        def admit_b() -> None:
            store_facts(
                operator,
                b,
                1000,
                first if order == "equal" else FIRST,
                "Earlier record",
                expected_revision=0,
                region_revision=b.region.revision,
            )

        if order == "concurrent":
            behind_open_transaction(admit_a, admit_b, expect_waiter="blocks")
        elif order == "b_first":
            admit_b()
            admit_a()
        else:
            admit_a()
            admit_b()
    expected = first if order in {"alone", "equal"} else FIRST
    assert admitted_spans(point_fields(feed)) == ((expected, ANNUAL_FLOOR),)
    weather.reconcile()
    weather.slice(feed.pk)
    expected_items = complete_horizon(expected) - complete_horizon(ANNUAL_FLOOR)
    assert {request_key(request) for _, request in weather.requests} == expected_items
    assert len(weather.requests) == charged(feed) == len(expected_items)
    assert not weather.publish()


def test_unpaired_earlier_weather_and_a_neighbor_change_no_issued_or_future_forecast(
    morning: Morning,
) -> None:
    from base64 import b64decode
    from io import BytesIO

    from openpyxl import load_workbook

    from pyracast.method_forecasts.inputs import Prepared, prepare
    from pyracast.method_forecasts.retrospective_runtime import past_weather_site
    from pyracast.method_forecasts.status import export_inputs
    from pyracast.method_forecasts.weather_extension_discovery import admit_plant, admitted_spans
    from pyracast.notifications.jobs import process_notification
    from pyracast.notifications.mail import message_payload, render_message
    from pyracast.notifications.models import NotificationDelivery
    from pyracast.notifications.preparation import compose
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.comparison_figure import comparison_figure
    from tests.support.method_issues import (
        HISTORY_FROM,
        capacity_of,
        fake_version,
        neutral_plant,
    )
    from tests.support.morning import MINUTE, REFERENCE, TICK
    from tests.support.open_blend import base_output

    a = morning.plant
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK)
    when = REFERENCE + 20 * MINUTE
    morning.cycle(when)
    delivery = NotificationDelivery.objects.get(schedule__region=a.region, scheduled_for=when)
    assert process_notification(delivery.pk, when)
    feed = weather_feed(a)
    admit_plant(a, when)
    point = point_fields(feed)
    assert admitted_spans(point) == ((HISTORY_FROM, feed.entry_first_day),)
    earlier = HISTORY_FROM - 3 * DAY
    site = past_weather_site(
        a, morning.facts, capacity_of(a), REFERENCE + DAY, Mode.PAID, "net_export"
    )

    def results() -> tuple[Prepared, tuple[object, ...]]:
        delivery.refresh_from_db()
        assert delivery.prepared_message
        context = compose(delivery, when).context
        messages = []
        for language in ("en", "tr"):
            delivery.language = language
            message = render_message(delivery, context, prepared_at=when, stale=False)
            payload = message_payload(message)
            workbook = load_workbook(BytesIO(b64decode(payload.pop("attachment_base64"))))
            cells = [list(sheet.values) for sheet in workbook.worksheets]
            messages.append((payload, cells))
        assert messages[0][0]["subject"] != messages[1][0]["subject"]
        rows = list(morning.rows())
        assert len(rows) == 3
        figures = [comparison_figure(row, context="comparison") for row in rows]
        future = prepare(site, when, {}, meter_known_by=when)
        return future, (
            list(morning.rows().values()),
            export_inputs(a, rows[0].slot_at),
            figures,
            delivery.prepared_message,
            messages,
            base_output(future.inputs).days,
        )

    ordinary, unchanged = results()
    seed_held(
        a,
        [WeatherKey(EARLY.model, midnight(day), "fixed_24h") for day in (earlier, HISTORY_FROM)],
        fetched_at=when,
    )
    control = results()
    assert control[0] != ordinary
    assert control[1] == unchanged
    with morning.monkeypatch.context() as patch:
        system, b = neutral_plant(patch, label="neighbor")
    assert a.region.tenant_id != b.region.tenant_id
    store_facts(
        system.admin,
        b,
        1000,
        earlier,
        "Earlier record",
        expected_revision=0,
        region_revision=b.region.revision,
    )
    assert admitted_spans(point) == ((earlier, feed.entry_first_day),)
    assert results() == control


def test_disappearing_plant_advances_discovery_without_admitting_demand(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherDiscoveryCursor
    from pyracast.method_forecasts import weather_extension_discovery as discovery

    plant = weather.plant()
    _ready(plant)
    _facts(weather, plant)
    with weather.monkeypatch.context() as patch:
        patch.setattr(discovery, "lock_history_plant", lambda *args, **kwargs: None)
        discovery.discover_weather_extensions(AS_OF)
    assert WeatherDiscoveryCursor.objects.get().last_key == plant.pk
    assert not history_rows("WeatherExtensionSpan").exists()
    discovery.discover_weather_extensions(AS_OF)
    assert history_rows("WeatherExtensionSpan").count() == 1


def test_discovery_stops_when_the_quiet_time_ends_during_its_pass(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherDiscoveryCursor
    from pyracast.method_forecasts.weather_extension_discovery import discover_weather_extensions

    plants = [weather.plant("First"), weather.plant("Second", longitude=36)]
    for plant in plants:
        _ready(plant)
        _facts(weather, plant)
    quiet = iter((True, False))
    discover_weather_extensions(AS_OF, is_quiet=lambda _: next(quiet))
    assert WeatherDiscoveryCursor.objects.get().last_key == plants[0].pk
    assert history_rows("WeatherExtensionSpan").count() == 1


def test_settlement_during_contract_change_preserves_charge_without_crediting_days(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.method_forecasts.weather_history_progress import extension_progress_groups
    from tests.support.weather_acquisitions import series

    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    lease, item, call = _reservation(weather, feed)
    arm_history(feed.pk, lease.token, item, call, lambda: AS_OF, lambda: True)
    WeatherFeed.objects.filter(pk=feed.pk).update(contract_sha256="b" * 64)
    attempt = settle_acquisition_attempt(call.token, series(item, AS_OF), clock=lambda: AS_OF)
    assert attempt.stored_run_id == HostedRun.objects.get().pk
    assert charged(feed) == history_calls() == 1
    assert not history_rows("WeatherExtensionDay").exists()
    assert extension_progress_groups(AS_OF) == ([], [])


def test_raising_only_the_repair_limit_leaves_an_entry_only_point_capped(
    weather: WeatherScenario,
) -> None:
    from django.urls import reverse

    from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits

    weather.limits(1, 10000)
    plant = weather.plant()
    _ready(plant, calls=1)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    spend = WeatherPointSpend.objects.get()
    assert spend.extension_limit_reached
    assert spend.extension_next_work_at is None
    set_weather_history_limits(Platform(weather.admin), 1, 501, 10000, expected=(1, 500, 10000))
    spend.refresh_from_db()
    assert spend.extension_limit_reached
    assert spend.extension_next_work_at is None
    page = weather.client.get(reverse("admin:workspace_settings")).content.decode()
    assert "Earlier weather history" in page
    assert "retry_weather_extension" not in page
    assert not weather.publish()


def test_missing_recheck_does_not_count_as_a_new_earlier_absence(weather: WeatherScenario) -> None:
    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    seed_held(plant, complete_horizon(FIRST) - complete_horizon(ANNUAL_FLOOR) - {EARLY})
    _repair(feed, EARLY)
    weather.reconcile()
    weather.answer = missing_weather
    weather.slice(feed.pk)
    assert WeatherPointRepairAllowance.objects.get().calls == 1
    assert WeatherPointSpend.objects.get().extension_no_data_count == 0
    assert history_rows("WeatherExtensionDay").filter(status="confirmed_absence").exists()


def test_preview_locks_the_predecessor_before_an_approval_can_open_its_successor(
    weather: WeatherScenario,
) -> None:
    from django.db import transaction

    from pyracast.method_forecasts.weather_extension_preview import initial_requests
    from pyracast.plants.approval import declarations

    old = _ready(weather.plant())
    WeatherFeed.objects.filter(pk=old.pk).update(contract_sha256="f" * 64)
    pending = weather.plant("Pending", approved=False)
    shown = declarations(pending.region_id)

    @transaction.atomic
    def rollover() -> WeatherFeed:
        return WeatherFeed.objects.select_for_update().get(pk=old.pk)

    estimate, locked = behind_open_transaction(
        lambda: initial_requests(shown, AS_OF, lock=True), rollover, expect_waiter="blocks"
    )
    assert estimate
    assert not estimate.active
    assert locked == old


def test_named_day_with_a_repairable_daylight_gap_stays_open_after_publication(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherExtensionDayStatus
    from pyracast.method_forecasts.weather_extension_planning import extension_plan, reconcile_days

    plant = weather.plant()
    feed = _ready(plant)
    day = date(2026, 5, 5)
    feed.entry_first_day = day + 5 * DAY
    key = WeatherKey(EARLY.model, midnight(day))
    seed_held(plant, [key], fetched_at=midnight(day) + 8 * HOUR, missing_hour=9)
    rows = history_rows("WeatherExtensionDay")
    for date_wanted in (day, day + DAY):
        rows.create(
            **point_fields(feed),
            model=key.model,
            kind=key.kind,
            first_hour=key.first_hour,
            day=date_wanted,
            status=WeatherExtensionDayStatus.AWAITING_PUBLICATION,
            recorded_at=midnight(day) + 8 * HOUR,
        )
    plan = extension_plan(feed, ((day, day + DAY),), AS_OF, {})
    reconcile_days(feed, plan, AS_OF)
    assert rows.get(day=day).status == WeatherExtensionDayStatus.UNUSABLE_STORED
    assert rows.get(day=day + DAY).status == WeatherExtensionDayStatus.AWAITING_PUBLICATION
    assert not weather.requests


def test_inventory_preserves_unserved_and_no_feed_records_without_inventing_pairs(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.management.commands.inventory_earlier_weather import inventory

    weather.plant("Unsupported", mounting="fixed")
    plant = weather.plant("Pending rollover")
    _facts(weather, plant)
    _reading(plant, FIRST)
    weather.feeds(plant).update(contract_sha256="f" * 64)
    report = inventory(AS_OF)
    assert report["inactive_demand"][0]["sites"] == []
    site = report["records"][0]["sites"][0]
    assert site["potential_paired_daylight_hours"] == 1
    assert site["paired_daylight_hours"] == 0
    assert WeatherFeed.objects.count() == 1


def _stop_extensions(weather: WeatherScenario) -> None:
    WeatherPointSpend.objects.update(
        extension_status="stopped",
        extension_stop_reason="provider_unavailable",
        extension_stop_generation=1,
        extension_stopped_at=weather.clock.now,
        extension_failures=6,
        extension_next_work_at=None,
        extension_next_attempt_at=None,
    )


def test_earlier_histories_that_stopped_together_start_again_a_minute_apart(
    weather: WeatherScenario,
) -> None:
    feeds = []
    for n in range(3):
        plant = weather.plant(f"Plant {n}", latitude=37 + n)
        feeds.append(_ready(plant))
        _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    weather.answer = lambda _: httpx.Response(503)
    for feed in feeds:
        weather.slice(feed.pk)
    assert WeatherPointSpend.objects.filter(extension_failures=1).count() == 3
    _stop_extensions(weather)
    weather.clock.advance(60 * SECOND)
    elsewhere = weather.plant("Elsewhere", latitude=36.5, approved=False)
    seed_held(elsewhere, {EARLY}, fetched_at=weather.clock.now)
    weather.clock.advance(60 * SECOND)
    weather.reconcile()

    spends = WeatherPointSpend.objects.filter(extension_failures=6, extension_status="active")
    starts = sorted(at for at in spends.values_list("extension_next_work_at", flat=True) if at)
    assert starts == [weather.clock.now + n * 60 * SECOND for n in range(3)]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (lambda _: httpx.Response(503), ("stopped", 7)),
        (missing_weather, ("active", 0)),
        (weather_answer, ("active", 0)),
    ],
    ids=["down", "without-data", "back"],
)
def test_earlier_history_starts_again_after_hours(
    weather: WeatherScenario,
    answer: Callable[[httpx.Request], httpx.Response],
    expected: tuple[str, int],
) -> None:
    plant = weather.plant()
    _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    _stop_extensions(weather)
    weather.answer = answer
    weather.clock.advance(4 * HOUR - SECOND)
    weather.reconcile()
    assert WeatherPointSpend.objects.get().extension_status == "stopped"
    weather.clock.advance(SECOND)
    weather.reconcile()
    for message in weather.publish_weather():
        weather.deliver(message.args[0])
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_status, spend.extension_failures) == expected


def test_ordinary_work_ready_matches_ordinary_commitments_and_short_circuits(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import HISTORY_NO_DATA_THRESHOLD, WeatherHistorySettings
    from pyracast.method_forecasts.weather_extension_budget import (
        ordinary_commitments,
        ordinary_work_ready,
    )
    from pyracast.method_forecasts.weather_history_spending import month_start

    settings = WeatherHistorySettings.objects.get(pk=1)
    first = _ready(weather.plant("Ready A", latitude=37))
    second = _ready(weather.plant("Ready B", latitude=38))
    weather_feed(
        weather.plant("Stopped C", latitude=39),
        status="stopped",
        entry_complete_at=AS_OF,
        recent_entry_complete_at=AS_OF,
        forward_cursor=AS_OF - 2 * DAY,
    )

    # Stopped feed with stale forward_cursor must not count as ready.
    assert ordinary_work_ready(AS_OF, settings) is False
    assert ordinary_commitments(None, AS_OF, settings).ready is False

    # Stage 1 short-circuit via next_work_at <= now answers in 1 query.
    WeatherFeed.objects.filter(pk=first.pk).update(next_work_at=AS_OF)
    with CaptureQueriesContext(connection) as stage1_work:
        assert ordinary_work_ready(AS_OF, settings) is True
    assert len(stage1_work) == 1
    assert ordinary_commitments(None, AS_OF, settings).ready is True

    # Stage 1 short-circuit via stale forward_cursor alone (next_work_at in future) uses 1 query.
    WeatherFeed.objects.filter(pk=first.pk).update(
        next_work_at=AS_OF + HOUR, forward_cursor=AS_OF - 2 * DAY
    )
    with CaptureQueriesContext(connection) as stage1_cursor:
        assert ordinary_work_ready(AS_OF, settings) is True
    assert len(stage1_cursor) == 1
    assert ordinary_commitments(None, AS_OF, settings).ready is True

    # next_trial_at > now blocks an otherwise ready feed and skips Stage 2 when none remain.
    WeatherFeed.objects.filter(pk=first.pk).update(
        next_work_at=AS_OF,
        forward_cursor=AS_OF,
        no_data_count=HISTORY_NO_DATA_THRESHOLD,
        next_trial_at=AS_OF + HOUR,
    )
    WeatherFeed.objects.filter(pk=second.pk).update(repair_limit_month=month_start(AS_OF))
    with CaptureQueriesContext(connection) as trial_blocked:
        assert ordinary_work_ready(AS_OF, settings) is False
    assert len(trial_blocked) == 1
    assert ordinary_commitments(None, AS_OF, settings).ready is False

    # next_attempt_at > now also blocks an otherwise ready feed.
    WeatherFeed.objects.filter(pk=first.pk).update(
        no_data_count=0, next_trial_at=None, next_attempt_at=AS_OF + HOUR
    )
    with CaptureQueriesContext(connection) as attempt_blocked:
        assert ordinary_work_ready(AS_OF, settings) is False
    assert len(attempt_blocked) == 1
    assert ordinary_commitments(None, AS_OF, settings).ready is False

    # Stage 2: unblocked candidate with due repair vs future repair vs exhausted monthly allowance.
    WeatherFeed.objects.filter(pk=second.pk).update(repair_limit_month=None)
    _repair(second, WeatherKey(EARLY.model, midnight(TODAY - 10 * DAY)))
    assert ordinary_work_ready(AS_OF, settings) is True
    assert ordinary_commitments(None, AS_OF, settings).ready is True

    HostedRunRecheck.objects.update(due_at=AS_OF + HOUR)
    assert ordinary_work_ready(AS_OF, settings) is False
    assert ordinary_commitments(None, AS_OF, settings).ready is False

    HostedRunRecheck.objects.update(due_at=AS_OF)
    WeatherPointRepairAllowance.objects.update_or_create(
        **point_fields(second),
        month=month_start(AS_OF),
        defaults={"calls": settings.calls_per_point_repair_month},
    )
    assert ordinary_work_ready(AS_OF, settings) is False
    assert ordinary_commitments(None, AS_OF, settings).ready is False


def _lacks_earlier_days(weather: WeatherScenario, days: int, *, calls: int = 0) -> WeatherFeed:
    """A point that lacks so many earlier days of each model, with the free service alone."""
    plant = weather.plant()
    feed = _ready(plant, calls)
    _facts(weather, plant, ANNUAL_FLOOR - days * DAY)
    _verified(weather)
    weather.reconcile()
    WeatherService.objects.filter(mode="paid").update(in_use=False)
    weather.monkeypatch.setattr(weather_lanes, "FREE_HISTORY_AT_ONCE", 1)
    return feed


def _days_asked(weather: WeatherScenario) -> list[int]:
    """Of how many days each request asked for the weather."""
    asked = [request.url.params for _, request in weather.requests]
    ends = [
        [datetime.fromisoformat(params[name]) for name in ("start_hour", "end_hour")]
        for params in asked
    ]
    return [(last - first + HOUR) // DAY for first, last in ends]


def _earlier_days(feed: WeatherFeed) -> Counter[str]:
    rows = history_rows("WeatherExtensionDay").filter(**point_fields(feed))
    return Counter(rows.values_list("status", flat=True))


def test_earlier_days_share_their_calls_and_are_kept_one_by_one(
    weather: WeatherScenario,
) -> None:
    feed = _lacks_earlier_days(weather, 16, calls=2000)
    store = WeatherService.objects.filter(mode="store")
    for open_files_read in (False, True):
        store.update(in_use=open_files_read)
        assert estimate_point_weather(point_fields(feed), AS_OF).marginal_calls == 8
    weather.slice(feed.pk)
    assert sorted(_days_asked(weather)) == [2, 2, 2, 2, 14, 14, 14, 14]
    spend = WeatherPointSpend.objects.get()
    assert (spend.entry_calls, spend.extension_failures) == (2008, 0)
    assert spend.extension_complete_at
    assert HostedRun.objects.filter(kind="fixed_24h").count() == 4 * 16
    assert set(_earlier_days(feed)) == {"resolved"}
    feed.refresh_from_db()
    assert (feed.status, feed.lease_token, feed.pending_attempt_token) == ("active", None, None)


@pytest.mark.parametrize(
    ("status", "asked"),
    [(503, [5, 1, 1, 1, 1, 1, 5, 5, 5]), (429, [5, 5, 5, 5, 5])],
    ids=["failed", "too_many"],
)
def test_only_the_days_of_a_failed_call_are_asked_alone_and_by_the_next_turn(
    weather: WeatherScenario, status: int, asked: list[int]
) -> None:
    feed = _lacks_earlier_days(weather, 5)
    weather.answer = lambda _: httpx.Response(status)
    weather.slice(feed.pk)
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_failures, spend.entry_calls) == (1, 1)
    assert _earlier_days(feed)["transient_failure"] >= 5

    weather.answer = weather_answer
    weather.clock.advance(timedelta(minutes=30))
    weather.slice(feed.pk)
    assert sorted(_days_asked(weather)) == sorted(asked)
    spend.refresh_from_db()
    assert (spend.extension_failures, spend.entry_calls) == (0, len(asked))
    assert spend.extension_complete_at
    feed.refresh_from_db()
    assert (feed.failures, feed.next_attempt_at) == (0, None)


def test_weather_of_a_turn_ends_the_failures_before_it(weather: WeatherScenario) -> None:
    feed = _lacks_earlier_days(weather, 5)
    WeatherPointSpend.objects.update(extension_failures=4)
    weather.answer = lambda request: (
        httpx.Response(503) if len(weather.requests) > 1 else weather_answer(request)
    )
    weather.slice(feed.pk)
    assert _days_asked(weather) == [5, 5]
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_status, spend.extension_failures) == ("active", 1)


def test_the_first_weather_of_a_turn_ends_the_failures_before_it(weather: WeatherScenario) -> None:
    feed = _lacks_earlier_days(weather, 5)
    WeatherPointSpend.objects.update(extension_failures=5)
    start, started = weather_lanes.WeatherLanes.start, count(1)

    def once(*args: Any) -> None:
        if next(started) > 1:
            raise RuntimeError("no thread can start")
        start(*args)

    weather.monkeypatch.setattr(weather_lanes.WeatherLanes, "start", once)
    weather.slice(feed.pk)
    assert _days_asked(weather) == [5]
    assert HostedRun.objects.filter(kind="fixed_24h").count() == 5
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_status, spend.extension_failures) == ("active", 1)


def test_days_that_failed_under_an_earlier_contract_share_their_call(
    weather: WeatherScenario,
) -> None:
    feed = _lacks_earlier_days(weather, 5)
    weather.answer = lambda _: httpx.Response(503)
    weather.slice(feed.pk)
    HostedRunRecheck.objects.filter(kind="fixed_24h").update(contract_sha256="0" * 64)

    weather.answer = weather_answer
    weather.clock.advance(timedelta(minutes=30))
    weather.slice(feed.pk)
    assert _days_asked(weather) == [5] * 5
    assert WeatherPointSpend.objects.get().extension_complete_at


def test_a_wrong_answer_for_earlier_days_is_judged_day_by_day(weather: WeatherScenario) -> None:
    feed = _lacks_earlier_days(weather, 3)
    bad = f"{ANNUAL_FLOOR - 2 * DAY}T12:00"

    def answer(request: httpx.Request) -> httpx.Response:
        reply = weather_answer(request).json()
        hourly = reply["hourly"]
        hourly["shortwave_radiation_previous_day1"] = [
            5000.0 if hour == bad and request.url.params["models"].startswith("gfs") else 15.0
            for hour in hourly["time"]
        ]
        return httpx.Response(200, json=reply)

    weather.answer = answer
    weather.slice(feed.pk)
    assert 1 in _days_asked(weather)
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_status, spend.extension_failures) == ("active", 1)
    assert spend.entry_calls == len(weather.requests)
    held = HostedRun.objects.filter(kind="fixed_24h", model=Model.GFS_GLOBAL)
    assert midnight(ANNUAL_FLOOR - 2 * DAY) not in held.values_list("first_hour", flat=True)
    assert held.count() == 2


def test_earlier_days_stop_at_the_last_call_of_their_point(weather: WeatherScenario) -> None:
    feed = _lacks_earlier_days(weather, 5, calls=2498)
    weather.slice(feed.pk)
    assert _days_asked(weather) == [5, 5]
    spend = WeatherPointSpend.objects.get()
    assert (spend.entry_calls, spend.extension_limit_reached) == (2500, True)
    assert (spend.extension_complete_at, spend.extension_next_work_at) == (None, None)


def test_ordinary_weather_that_falls_due_ends_a_turn_for_earlier_days(
    weather: WeatherScenario,
) -> None:
    feed = _lacks_earlier_days(weather, 5)
    _ready(weather.plant("Second", longitude=36))

    def answer(request: httpx.Request) -> httpx.Response:
        # From the thread of the request, which has a connection of its own.
        WeatherFeed.objects.exclude(pk=feed.pk).update(next_work_at=AS_OF)
        connection.close()
        return weather_answer(request)

    weather.answer = answer
    weather.slice(feed.pk)
    assert _days_asked(weather) == [5]
    spend = WeatherPointSpend.objects.get(longitude=feed.longitude)
    assert (spend.entry_calls, spend.extension_failures) == (1, 0)
    assert spend.extension_next_work_at


def test_earlier_weather_that_is_stopped_meanwhile_asks_for_no_more(
    weather: WeatherScenario,
) -> None:
    feed = _lacks_earlier_days(weather, 5)

    def answer(request: httpx.Request) -> httpx.Response:
        spend = WeatherPointSpend.objects.get()
        stop_extension(spend, WeatherHistoryStop.PROCESSING_FAILED, AS_OF)
        spend.save()
        connection.close()
        return weather_answer(request)

    weather.answer = answer
    weather.slice(feed.pk)
    assert _days_asked(weather) == [5]
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_status, spend.extension_next_work_at) == ("stopped", None)
    # What was under way is kept.
    assert HostedRun.objects.filter(kind="fixed_24h").count() == 5


def test_weather_clears_the_count_of_empty_earlier_days(
    weather: WeatherScenario,
) -> None:
    feed = _lacks_earlier_days(weather, 3)
    WeatherPointSpend.objects.update(extension_no_data_count=19)
    weather.slice(feed.pk)
    assert WeatherPointSpend.objects.get().extension_no_data_count == 0


def test_earlier_runs_that_the_store_lacks_hold_back_no_ordinary_weather(
    weather: WeatherScenario,
) -> None:
    feed = _lacks_earlier_days(weather, 3)
    for module in (delivery, weather_history_spending):
        weather.monkeypatch.setattr(module, "open_file_items", lambda _, items, __: set(items))
    WeatherService.objects.filter(mode="free").update(rate_limited_until=AS_OF + 3 * HOUR)
    ordinary = WeatherFeed.objects.values("next_attempt_at", "next_work_at", "failures")
    before = ordinary.get()
    weather.slice(feed.pk)
    assert not weather.requests
    assert ordinary.get() == before
    spend = WeatherPointSpend.objects.get()
    assert spend.extension_next_attempt_at == AS_OF + delivery.STORE_MISS_RETRY
