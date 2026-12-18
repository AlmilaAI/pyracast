import json
from io import StringIO
from typing import Any

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader

from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    AttemptOutcome,
    HostedRunRecheck,
    WeatherFeed,
    WeatherHistorySettings,
    WeatherIncident,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherUsage,
)
from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds
from pyracast.openmeteo.series import Model
from pyracast.regions.models import Region
from tests.support.migrations import forward, migrate_schema
from tests.support.weather_accounts import history_calls, refused, seed_calls
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    DAY,
    HOUR,
    TODAY,
    WeatherScenario,
    midnight,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def monthly_totals() -> list[tuple[object, int]]:
    return [
        (day.replace(day=1), calls)
        for day, calls in WeatherUsage.objects.order_by("utc_date").values_list("utc_date", "calls")
    ]


def test_conversion_keeps_charges_and_the_latest_response_state(weather: WeatherScenario) -> None:
    first = weather.plant()
    weather.connect(first)
    weather.answer = lambda _: httpx.Response(401)
    # The pre-account schema recorded every 401 as access_refused.
    with pytest.MonkeyPatch.context() as legacy:
        legacy.setattr(
            "pyracast.hosted_weather.settlement.classify_fault",
            lambda _: AttemptOutcome.ACCESS_REFUSED,
        )
        weather.slice(weather.feeds(first).get().pk)
    attempt = WeatherPurchaseAttempt.objects.get()
    assert attempt.outcome == "access_refused"
    peer = weather.plant("Peer", latitude=39.004)
    Region.objects.filter(pk=peer.region_id).update(status="suspended", deleted_at=AS_OF - DAY)
    moved = weather.plant("Moved", longitude=36)
    Region.objects.filter(pk=moved.region_id).update(status="pending", revision=2)
    weather.limits(200, 300)
    WeatherUsage.objects.update(calls=99, billed_weight=99)
    month = monthly_totals()
    prior = WeatherPurchaseAttempt.objects.values().get()
    marker = HostedRunRecheck.objects.create(
        latitude=39,
        longitude=35,
        mode="paid",
        kind="single_run",
        model=Model.ICON_GLOBAL,
        first_hour=midnight(TODAY - 60 * DAY),
        contract_sha256=contract_sha256("paid", Model.ICON_GLOBAL, "single_run"),
        cause="legacy_ambiguous_recheck",
        recorded_at=AS_OF - 30 * DAY,
        due_at=AS_OF,
    )
    try:
        apps = migrate_schema(("hosted_weather", "0006_weather_acquisition_coordination"))
        loads = apps.get_registered_model("hosted_weather", "WeatherHistoryLoad")._default_manager
        common: dict[str, Any] = dict(
            latitude=39,
            longitude=35,
            mode="paid",
            region_revision=1,
            first_day=ANNUAL_FLOOR,
            until=AS_OF,
            planned=200,
        )
        loads.create(
            **common,
            plant_id=first.pk,
            calls=40,
            status="finished",
            created_at=AS_OF - DAY,
            no_data_count=20,
            next_trial_at=AS_OF + HOUR,
            finished_at=AS_OF,
        )
        loads.create(
            **common, plant_id=peer.pk, calls=30, status="cancelled", created_at=AS_OF - HOUR
        )
        loads.create(
            **common,
            plant_id=first.pk,
            calls=16,
            status="queued",
            created_at=AS_OF,
            pending_attempt_token=attempt.token,
            next_attempt_at=AS_OF + HOUR,
        )
        loads.create(
            **(common | {"longitude": 36}),
            plant_id=moved.pk,
            calls=13,
            status="cancelled",
            created_at=AS_OF,
        )
    finally:
        forward()
    migration = MigrationLoader(connection).get_migration("hosted_weather", "0007_weather_feeds")
    assert not all(op.reversible for op in migration.operations)
    feed = WeatherFeed.objects.get()
    assert (float(feed.latitude), float(feed.longitude)) == (39, 35)
    assert (feed.opened_at, feed.forward_cursor, feed.entry_first_day, feed.entry_until_day) == (
        AS_OF,
        AS_OF,
        ANNUAL_FLOOR,
        TODAY,
    )
    assert (feed.no_data_count, feed.next_trial_at, feed.next_work_at) == (0, None, AS_OF + HOUR)
    assert (feed.pending_attempt_token, feed.pending_attempt_bucket) == (attempt.token, "entry")
    assert not any(field.is_relation for field in feed._meta.fields)
    assert list(
        WeatherPointSpend.objects.order_by("longitude").values_list("entry_calls", flat=True)
    ) == [86, 13]
    assert monthly_totals() == month
    assert WeatherPurchaseAttempt.objects.values().get() == prior
    marker.refresh_from_db()
    assert marker.due_at == AS_OF
    limits = WeatherHistorySettings.objects.get()
    assert (
        limits.calls_per_point_entry,
        limits.calls_per_point_repair_month,
        limits.calls_per_month,
    ) == (200, 200, 300)
    hold = WeatherIncident.objects.get()
    assert (refused(), hold.opened_at, hold.generation) == (
        True,
        AS_OF,
        1,
    )
    reconcile_weather_feeds(AS_OF)
    feed.refresh_from_db()
    assert feed.pending_attempt_token is None
    assert len(weather.requests) == 1
    assert monthly_totals() == month
    assert WeatherPurchaseAttempt.objects.values().get() == prior


@pytest.mark.parametrize("trial_owner", ["earlier", "latest", "live"])
def test_cutover_resolves_other_receipts_before_carrying_the_active_claim(
    weather: WeatherScenario,
    trial_owner: str,
) -> None:
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.openmeteo.client import OpenMeteoError
    from tests.support.weather_acquisitions import FIXED, NAMED, purchase

    plants = [weather.plant(str(i)) for i in range(3)]
    refused = purchase(NAMED, AS_OF - 3 * HOUR)
    settle_acquisition_attempt(
        refused.token,
        OpenMeteoError("provider_refused", retryable=False),
        clock=lambda: AS_OF - 3 * HOUR,
    )
    unsent = purchase(FIXED, AS_OF - 2 * HOUR, arm=False)
    live = purchase(NAMED, AS_OF, arm=False)
    try:
        apps = migrate_schema(("hosted_weather", "0006_weather_acquisition_coordination"))
        loads = apps.get_registered_model("hosted_weather", "WeatherHistoryLoad")._default_manager
        for plant, attempt in zip(plants, (refused, unsent, live), strict=True):
            trial = attempt == (live if trial_owner == "live" else unsent)
            earlier = attempt == live and trial_owner == "latest"
            loads.create(
                plant_id=plant.pk,
                latitude=39,
                longitude=35,
                mode="paid",
                region_revision=1,
                first_day=ANNUAL_FLOOR,
                until=AS_OF,
                planned=10,
                calls=1,
                status="queued",
                created_at=AS_OF - 4 * HOUR if earlier else attempt.reserved_at,
                pending_attempt_token=attempt.token,
                pending_attempt_trial=trial,
                pending_attempt_prev_trial_at=AS_OF - 3 * HOUR if trial else None,
                no_data_count=20,
                next_trial_at=AS_OF - HOUR,
            )
        with pytest.raises(RuntimeError, match="Reconcile outstanding"):
            forward()
        from django.db import transaction

        with transaction.atomic():
            apps.get_model("hosted_weather", "WeatherPurchaseAttempt")._default_manager.filter(
                pk=unsent.pk
            ).update(
                status="abandoned_unsent",
                settled_at=AS_OF,
                expired_at=AS_OF,
                charge_refunded_at=AS_OF,
            )
            apps.get_model("hosted_weather", "HostedRunRecheck")._default_manager.filter(
                pk=unsent.item_id
            ).update(active_claim_token=None, active_claim_expires_at=None)
            apps.get_registered_model(
                "hosted_weather", "WeatherHistoryAllowance"
            )._default_manager.update(calls=2)
        attempts = list(WeatherPurchaseAttempt.objects.order_by("pk").values())
    finally:
        forward()
    feed = WeatherFeed.objects.get()
    assert (feed.status, feed.stop_reason, feed.stop_generation) == (
        "stopped",
        "request_refused",
        1,
    )
    assert feed.stopped_at == AS_OF - 3 * HOUR
    expected_trial = AS_OF - (3 if trial_owner == "latest" else 1) * HOUR
    assert (feed.no_data_count, feed.next_trial_at) == (20, expected_trial)
    assert feed.pending_attempt_token == live.token
    assert WeatherPointSpend.objects.get().entry_calls == history_calls() == 2
    assert list(WeatherPurchaseAttempt.objects.order_by("pk").values()) == attempts
    weather.clock.now = live.claim_expires_at
    weather.reconcile()
    weather.reconcile()
    feed = WeatherFeed.objects.get(pk=feed.pk)
    assert feed.pending_attempt_token is None
    assert feed.status == "stopped"
    assert feed.next_trial_at == AS_OF - (1 if trial_owner == "earlier" else 3) * HOUR
    assert WeatherPointSpend.objects.get().entry_calls == history_calls() == 1
    assert not weather.requests


def test_cutover_refund_keeps_the_charge_of_a_purged_load(weather: WeatherScenario) -> None:
    from pyracast.hosted_weather.coordination import expire_weather_claim
    from tests.support.weather_acquisitions import FIXED, NAMED, purchase

    # The old plant's load is gone, but its armed request still counts.
    sent = purchase(NAMED, AS_OF - 35 * DAY)
    assert expire_weather_claim(sent.pk, clock=lambda: AS_OF - 34 * DAY)
    plant = weather.plant()
    unsent = purchase(FIXED, AS_OF - HOUR, arm=False)
    assert expire_weather_claim(unsent.pk, clock=lambda: AS_OF)
    months = monthly_totals()
    try:
        apps = migrate_schema(("hosted_weather", "0006_weather_acquisition_coordination"))
        loads = apps.get_registered_model("hosted_weather", "WeatherHistoryLoad")._default_manager
        loads.create(
            plant_id=plant.pk,
            latitude=39,
            longitude=35,
            mode="paid",
            region_revision=1,
            first_day=ANNUAL_FLOOR,
            until=AS_OF,
            planned=10,
            calls=1,
            status="queued",
            created_at=AS_OF - 2 * HOUR,
            pending_attempt_token=unsent.token,
        )
    finally:
        forward()
    weather.reconcile()
    weather.reconcile()
    assert WeatherPointSpend.objects.get().entry_calls == 1
    assert WeatherFeed.objects.get().pending_attempt_token is None
    assert monthly_totals() == months
    assert not weather.requests


def test_capped_cutover_and_rollover_wait_for_the_morning_deadline(
    weather: WeatherScenario, caplog: pytest.LogCaptureFixture
) -> None:
    from django.db import transaction

    from pyracast.method_forecasts.weather_feeds import ensure_weather_feed

    weather.clock.now = AS_OF.replace(hour=3)
    plant = weather.plant()
    seed_calls(month=TODAY.replace(day=1), calls=2501)
    try:
        apps = migrate_schema(("hosted_weather", "0006_weather_acquisition_coordination"))
        loads = apps.get_registered_model("hosted_weather", "WeatherHistoryLoad")._default_manager
        loads.create(
            plant_id=plant.pk,
            latitude=39,
            longitude=35,
            mode="paid",
            region_revision=1,
            first_day=ANNUAL_FLOOR,
            until=weather.clock.now,
            planned=2500,
            calls=2500,
            status="finished",
            created_at=AS_OF - DAY,
            finished_at=weather.clock.now,
        )
    finally:
        forward()
    feed = WeatherFeed.objects.get()
    deadline = AS_OF.replace(hour=9, minute=25, second=0)
    assert feed.entry_limit_reached
    assert feed.next_work_at == deadline
    assert "Unattributed historic weather calls: 1" in caplog.messages
    WeatherFeed.objects.update(contract_sha256="d" * 64)
    with transaction.atomic():
        successor = ensure_weather_feed(39, 35, feed.timezone, weather.clock.now)
    assert successor.pk != feed.pk
    assert successor.entry_limit_reached
    assert successor.next_work_at == deadline
    assert WeatherPointSpend.objects.get().entry_calls == 2500
    assert history_calls() == 2501
    assert weather.requests == []


def test_inventory_reports_entry_room_and_stops_for_repair_and_month_limits(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    feed = weather.feeds(plant).get()
    WeatherPointSpend.objects.update(entry_calls=2500)
    WeatherHistorySettings.objects.update(calls_per_point_repair_month=1)
    seed_calls(month=TODAY.replace(day=1), calls=8017)
    for offset in (50, 51):
        HostedRunRecheck.objects.create(
            latitude=39,
            longitude=35,
            mode="paid",
            kind="single_run",
            model=Model.ICON_GLOBAL,
            first_hour=midnight(TODAY - offset * DAY),
            contract_sha256=contract_sha256("paid", Model.ICON_GLOBAL, "single_run"),
            cause="legacy_ambiguous_recheck",
            recorded_at=AS_OF - 30 * DAY,
            due_at=AS_OF,
        )

    def report() -> dict[str, Any]:
        call_command("rehearse_weather_feeds", username=weather.admin.username, stdout=output)
        return dict(json.loads(output.getvalue()))

    output = StringIO()
    with pytest.raises(CommandError) as error:
        report()
    assert error.value.returncode == 2
    data = json.loads(output.getvalue())
    assert data["stops"] == [
        f"entry limit at feed {feed.pk}",
        f"monthly repair limit at feed {feed.pk}",
        "monthly allowance",
    ]
    (point,) = data["points"]
    assert (point["entry_calls"], point["entry_limit"], point["monthly_room"]) == (2500, 2500, 1983)
    assert (point["marginal_entry_items"], point["due_repairs"], data["combined_calls"]) == (
        1982,
        2,
        1984,
    )
    assert (point["latitude"], point["longitude"], point["mode"], point["timezone"]) == (
        str(feed.latitude),
        str(feed.longitude),
        feed.mode,
        feed.timezone,
    )
    assert point["entry_first_day"] == feed.entry_first_day.isoformat()
    assert point["entry_until_day"] == feed.entry_until_day.isoformat()
    assert point["monthly_repair_room"] == 1
    assert point["first_utc"]
    assert point["until_utc"]
    assert point["reach"][0]["potential_training_days"] == 0
    assert history_calls() == 8017
    assert WeatherPointSpend.objects.get().entry_calls == 2500
    WeatherPointSpend.objects.update(entry_calls=86)
    WeatherHistorySettings.objects.update(calls_per_point_repair_month=2)
    WeatherUsage.objects.update(calls=8016, billed_weight=8016)
    output = StringIO()
    assert report()["stops"] == []
    WeatherPointRepairAllowance.objects.create(
        latitude=feed.latitude,
        longitude=feed.longitude,
        mode=feed.mode,
        month=TODAY.replace(day=1),
        calls=1,
    )
    output = StringIO()
    with pytest.raises(CommandError):
        report()
    assert json.loads(output.getvalue())["stops"] == [f"monthly repair limit at feed {feed.pk}"]
    assert weather.requests == []


def test_rehearsal_counts_only_daylight_inside_each_plants_private_history(
    weather: WeatherScenario,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.accounts.models import Membership
    from pyracast.plants.models import PlantMethodFacts
    from pyracast.plants.production_changes import ObservationInput
    from tests.support.production_files import enter_observations

    day = TODAY - 30 * DAY
    for label, first, hour in (
        ("Daylight", day, 9),
        ("Night", day, 0),
        ("Before history", day + DAY, 9),
        ("Future history", TODAY, 9),
    ):
        plant = weather.plant(label, reference_days=(day,))
        PlantMethodFacts.objects.create(
            plant=plant,
            revision=1,
            latitude=39,
            longitude=35,
            altitude_m=1000,
            recorded_at=AS_OF,
            history_from=first,
            actor=weather.admin,
            reason="Survey",
        )
        start = midnight(day) + hour * HOUR
        tenant_id = plant.region.tenant_id
        assert plant.current_configuration_id
        result = enter_observations(
            Member(Membership.objects.get(tenant_id=tenant_id).user),
            tenant_id,
            plant.region_id,
            plant.pk,
            configuration_id=plant.current_configuration_id,
            unit="MWh",
            observations=[ObservationInput(start, start + HOUR, 0, "valid")],
        )
        assert result["count"] == 1
    output = StringIO()
    call_command("rehearse_weather_feeds", username=weather.admin.username, stdout=output)
    (point,) = json.loads(output.getvalue())["points"]
    assert point["marginal_entry_items"] == 1984
    reach = point["reach"]
    assert [row["potential_training_days"] for row in reach] == [1, 0, 0, 0]
    assert [row["first_possible_target"] for row in reach] == [TODAY.isoformat(), None, None, None]
    assert all(row["pending_past_units"] == [] for row in reach)
    assert weather.requests == []


def test_cutover_retains_an_independent_stop_and_skips_expired_or_unserved_sites(
    weather: WeatherScenario,
) -> None:
    from pyracast.plants.models import PlantCapacity, PlantCapacityArray, PlantCapacityRow

    stopped = weather.plant()
    expired = weather.plant("Past retention", longitude=36)
    Region.objects.filter(pk=expired.region_id).update(deleted_at=AS_OF - 31 * DAY)
    weather.plant("Fixed", longitude=37, mounting="fixed")
    weather.plant("No previous history", longitude=38)
    missing = weather.plant("No capacity", longitude=39)
    empty = weather.plant("Empty capacity", longitude=40)
    PlantCapacityArray.objects.filter(row__capacity__plant__in=[missing, empty]).delete()
    PlantCapacityRow.objects.filter(capacity__plant__in=[missing, empty]).delete()
    PlantCapacity.objects.filter(plant=missing).delete()
    try:
        apps = migrate_schema(("hosted_weather", "0006_weather_acquisition_coordination"))
        loads = apps.get_registered_model("hosted_weather", "WeatherHistoryLoad")._default_manager
        loads.create(
            plant_id=stopped.pk,
            latitude=39,
            longitude=35,
            mode="paid",
            region_revision=1,
            first_day=ANNUAL_FLOOR,
            until=AS_OF,
            planned=100,
            calls=6,
            failures=6,
            status="stopped",
            stop_reason="provider_unavailable",
            created_at=AS_OF - DAY,
            finished_at=AS_OF - HOUR,
        )
    finally:
        forward()
    first, second = WeatherFeed.objects.order_by("longitude")
    assert (float(first.longitude), float(second.longitude)) == (35, 38)
    assert (first.status, first.failures, first.stop_generation, first.stopped_at) == (
        "stopped",
        6,
        1,
        AS_OF - HOUR,
    )
    assert first.stop_reason == "provider_unavailable"
    assert first.next_work_at is None
    assert first.next_work_tier is None
    assert (second.status, second.next_work_at, second.no_data_count) == ("active", AS_OF, 0)
    assert list(
        WeatherPointSpend.objects.order_by("longitude").values_list("entry_calls", flat=True)
    ) == [6, 0]
    assert weather.requests == []
