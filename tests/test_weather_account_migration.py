import json
from decimal import Decimal
from importlib import import_module
from io import StringIO

import pytest
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor

from pyracast.hosted_weather.coordination import expire_weather_claim, lock_item, reserve_attempt
from pyracast.hosted_weather.models import (
    AttemptPurpose,
    WeatherHistorySettings,
    WeatherIncident,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.method_forecasts.weather_requests import fetch_outage_satellite
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.satellite import SatelliteRequest
from pyracast.regions.models import Region
from tests.support.migrations import forward, migrate_schema
from tests.support.morning import REFERENCE, TICK, Morning, morning_version
from tests.support.morning import morning as morning
from tests.support.satellite import satellite_provider, steady
from tests.support.weather_acquisitions import FIXED, NAMED, POINT, purchase
from tests.support.weather_loads import AS_OF, DAY, HOUR, WeatherScenario, weather_feed
from tests.support.weather_loads import weather as weather

BEFORE = ("hosted_weather", "0013_weather_grid_changes")


@pytest.mark.django_db(transaction=True)
def test_migration_preserves_spend_mornings_holds_limits_and_cutover_continuity(
    weather: WeatherScenario, morning: Morning
) -> None:
    peer = weather.plant("Laboratory")
    Region.objects.filter(pk=peer.region_id).update(status="suspended", deleted_at=REFERENCE - DAY)
    morning_version(morning)
    morning.cycle(REFERENCE + TICK)
    sent = len(morning.received)
    assert sent > 0
    LogEntry.objects.create(
        user=weather.admin,
        content_type=ContentType.objects.get_for_model(WeatherHistorySettings),
        object_id="1",
        action_flag=CHANGE,
        change_message="Weather call limits (initial, repairs, monthly) changed from "
        "(2500, 500, 10000) to (2100, 500, 10000).",
    )
    try:
        apps = migrate_schema(BEFORE)
        feedback = apps.get_registered_model(
            "hosted_weather", "WeatherLiveFeedback"
        )._default_manager
        feedback.create(mode="paid", slot_at=REFERENCE - DAY, access_refused=True)
        feedback.create(mode="paid", slot_at=REFERENCE, access_refused=False)
        apps.get_registered_model(
            "hosted_weather", "WeatherHistoryAllowance"
        )._default_manager.update_or_create(
            month=REFERENCE.date().replace(day=1), defaults={"calls": 17}
        )
    finally:
        forward()
    service = WeatherService.objects.get(mode="paid")
    terms = service.active_terms
    assert terms
    assert not terms.verified
    assert terms.monthly_allowance == 5000000
    assert terms.reset_kind == "unverified"
    assert service.unverified_opening_weight == 100000
    assert not WeatherIncident.objects.exists()
    assert not WeatherReceipt.objects.exists()
    assert WeatherUsage.objects.get(usage_class="morning").calls == sent
    assert WeatherUsage.objects.get(usage_class="history_entry").calls == 17
    output = StringIO()
    call_command("rehearse_weather_feeds", username=weather.admin.username, stdout=output)
    data = json.loads(output.getvalue())
    assert data["incidents"] == data["stops"] == []
    assert data["history"]["monthly_guard_review"] == "seeded_default"
    assert data["history"]["calls_per_month"] == 10000
    assert Decimal(data["rolling_ops"]) == sent
    morning.transport()
    morning.cycle(REFERENCE + DAY + TICK)
    assert morning.received
    assert WeatherUsage.objects.get(
        usage_class="morning", utc_date=(REFERENCE + DAY).date()
    ).calls == len(morning.received)
    start = REFERENCE.replace(minute=0)
    series = fetch_outage_satellite(
        SatelliteRequest(39, 35, start, start + HOUR),
        configured_access(),
        now=lambda: morning.now,
        transport=satellite_provider(steady(15, 30)),
    )
    assert series.ghi_wm2[start] == 15
    assert WeatherUsage.objects.get(usage_class="satellite").calls == 1
    assert not {
        "hosted_weather_weatherhistoryhold",
        "hosted_weather_weatherhistoryallowance",
        "hosted_weather_weatherlivefeedback",
    }.intersection(connection.introspection.table_names())
    with pytest.raises(IrreversibleError):
        MigrationExecutor(connection).migrate([BEFORE])


@pytest.mark.django_db(transaction=True)
def test_latest_refusal_blocks_rehearsal_and_unlogged_lower_limit_needs_review(
    weather: WeatherScenario,
) -> None:
    WeatherHistorySettings.objects.update(calls_per_month=9000)
    try:
        apps = migrate_schema(BEFORE)
        feedback = apps.get_registered_model(
            "hosted_weather", "WeatherLiveFeedback"
        )._default_manager
        feedback.create(mode="paid", slot_at=AS_OF, access_refused=True, blocked_until=AS_OF + HOUR)
    finally:
        forward()
    assert WeatherService.objects.get(mode="paid").rate_limited_until == AS_OF + HOUR
    assert WeatherHistorySettings.objects.get().monthly_guard_review == "pending_review"
    output = StringIO()
    with pytest.raises(CommandError) as error:
        call_command("rehearse_weather_feeds", username=weather.admin.username, stdout=output)
    assert error.value.returncode == 2
    (incident,) = json.loads(output.getvalue())["incidents"]
    assert incident["kind"] == "unknown_denial"
    assert incident["id"] == WeatherIncident.objects.get().pk


def test_only_actual_monthly_edits_prove_a_deliberate_guard() -> None:
    changed = import_module("pyracast.hosted_weather.migrations.0014_weather_accounts").monthly_edit
    for template in (
        "Weather history call limits changed from 1 per load and 12 per month "
        "to 2 per load and {} per month.",
        "Weather call limits (initial, repairs, monthly) changed from (1, 1, 12) to (1, 2, {}).",
    ):
        assert changed(template.format(13))
        assert not changed(template.format(12))
    assert changed('[{"changed":{"fields":["calls_per_month"]}}]')
    assert not changed('[{"changed":{"fields":["calls_per_point_entry"]}}]')
    assert not changed("Another action.")


@pytest.mark.django_db(transaction=True)
def test_open_claims_keep_their_debit_once_and_preserve_the_deliberate_limit(
    weather: WeatherScenario,
) -> None:
    LogEntry.objects.create(
        user=weather.admin,
        content_type=ContentType.objects.get_for_model(WeatherHistorySettings),
        object_id="1",
        action_flag=CHANGE,
        change_message='[{"changed":{"fields":["calls_per_month"]}}]',
    )
    history = purchase(FIXED, AS_OF)
    with transaction.atomic():
        morning = reserve_attempt(
            lock_item(POINT, "paid", NAMED),
            1,
            AS_OF,
            purpose=AttemptPurpose.INITIAL,
            opportunity=AS_OF,
            slot=AS_OF,
        )
    try:
        apps = migrate_schema(BEFORE)
        apps.get_registered_model(
            "hosted_weather", "WeatherHistoryAllowance"
        )._default_manager.update_or_create(
            month=AS_OF.date().replace(day=1), defaults={"calls": 4}
        )
        apps.get_registered_model(
            "hosted_weather", "WeatherHistoryHold"
        )._default_manager.update_or_create(
            pk=1,
            defaults={
                "until": AS_OF + HOUR,
                "access_refused": True,
                "access_refused_at": AS_OF,
                "refusal_generation": 1,
            },
        )
    finally:
        forward()
    assert WeatherHistorySettings.objects.get().monthly_guard_review == "deliberate_lower"
    assert WeatherIncident.objects.get().opened_at == AS_OF
    assert WeatherService.objects.get(mode="paid").rate_limited_until == AS_OF + HOUR
    assert dict(WeatherReceipt.objects.values_list("token", "status")) == {
        history.token: "armed",
        morning.token: "reserved",
    }
    assert WeatherUsage.objects.get(usage_class="history_entry").calls == 4
    assert WeatherUsage.objects.get(usage_class="morning").calls == 1
    for claim in (history, morning):
        assert expire_weather_claim(claim.pk, clock=lambda: AS_OF + DAY)
        assert not expire_weather_claim(claim.pk, clock=lambda: AS_OF + DAY)
    assert WeatherUsage.objects.get(usage_class="morning").calls == 0
    paid = WeatherUsage.objects.get(usage_class="history_entry")
    assert paid.ambiguous_calls == 1
    assert paid.calls == paid.billed_weight == 4


@pytest.mark.django_db(transaction=True)
def test_migration_splits_an_open_forward_charge_out_of_the_legacy_total(
    weather: WeatherScenario,
) -> None:
    WeatherHistorySettings.objects.update_or_create(pk=1, defaults={"calls_per_month": 1000000})
    forward_claim = purchase(FIXED, AS_OF, arm=False, bucket="forward")
    weather_feed(
        weather.plant(), pending_attempt_bucket="forward", pending_attempt_token=forward_claim.token
    )
    try:
        apps = migrate_schema(BEFORE)
        apps.get_registered_model(
            "hosted_weather", "WeatherHistoryAllowance"
        )._default_manager.update_or_create(
            month=AS_OF.date().replace(day=1), defaults={"calls": 9}
        )
    finally:
        forward()
    assert WeatherHistorySettings.objects.get().monthly_guard_review == "reviewed"
    assert WeatherUsage.objects.get(usage_class="history_entry").calls == 8
    assert WeatherUsage.objects.get(usage_class="history_forward").calls == 1
    assert expire_weather_claim(forward_claim.pk, clock=lambda: AS_OF + DAY)
    assert WeatherUsage.objects.get(usage_class="history_entry").calls == 8
    assert WeatherUsage.objects.get(usage_class="history_forward").calls == 0
