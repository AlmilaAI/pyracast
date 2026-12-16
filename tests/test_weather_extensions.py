import json
from datetime import date
from io import StringIO

import httpx
import pytest
from django.core.management import call_command

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunRecheck,
    WeatherFeed,
    WeatherHistoryAllowance,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
)
from pyracast.method_forecasts.background_candidates import ranked_background_candidates
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.operator import store_facts
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_feeds import point_fields
from pyracast.method_forecasts.weather_history_eligibility import history_site
from pyracast.method_forecasts.weather_history_progress import weather_history_progress
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.regions.operations import request_location_change
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    DAY,
    MIDNIGHT_MODELS,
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
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
FIRST = ANNUAL_FLOOR - 2 * DAY
EARLY = WeatherKey(MIDNIGHT_MODELS[0], midnight(FIRST), "fixed_24h")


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


def _verified() -> None:
    for model in MIDNIGHT_MODELS:
        history_rows("WeatherArchiveFloor").update_or_create(
            mode="paid",
            model=model,
            kind="fixed_24h",
            defaults={
                "status": "verified",
                "floor_utc": date(2025, 1, 1),
                "evidence_kind": "archive_audit",
                "evidence_reference": "verified-archive",
                "verified_at": AS_OF,
            },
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
    plant = weather.plant(reference_days=(TODAY - 4 * DAY, FIRST))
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
    _verified()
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
    assert charged(feed) == WeatherHistoryAllowance.objects.get().calls == 8


def test_extension_refusal_and_twenty_absences_isolate_ordinary_feed_and_persist_day_evidence(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    feed = _ready(plant)
    _facts(weather, plant, FIRST - 5 * DAY)
    _verified()
    weather.reconcile()
    weather.answer = lambda _: httpx.Response(200, json={})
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
    _verified()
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
    _verified()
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
    _verified()
    weather.reconcile()
    candidate = next(ranked_background_candidates(AS_OF))
    assert candidate.tier == 3
    assert candidate.extension
    weather.slice(a.pk)
    assert len(weather.requests) == 20
    assert next(ranked_background_candidates(weather.clock.now)).job_id == b.pk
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
    assert "0 additional initial calls" in page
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


def test_extension_preserves_issued_editions_serves_new_issues_and_accounts_prospective_deltas(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(reference_days=(FIRST,))
    feed = _ready(plant)
    _facts(weather, plant)
    _verified()
    weather.reconcile()
    before = (RetrospectiveRequest.objects.count(), RetrospectiveUnit.objects.count())
    weather.slice(feed.pk)
    assert HostedRun.objects.filter(first_hour__lt=midnight(ANNUAL_FLOOR - DAY)).count() == 8
    assert (RetrospectiveRequest.objects.count(), RetrospectiveUnit.objects.count()) == before
    report = StringIO()
    call_command(
        "evaluate_earlier_weather",
        username=weather.admin.username,
        plant_id=plant.pk,
        prospective_slot=(AS_OF + DAY).isoformat(),
        stdout=report,
    )
    delta = json.loads(report.getvalue())
    assert delta["added_weather"] == 8
    assert delta["added_paired_hours"] > 0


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
    _verified()
    weather.reconcile()
    weather.slice(feed.pk)
    assert len(weather.requests) == 8
    assert WeatherPointSpend.objects.get().extension_revision == 1
    assert weather.publish() == []
