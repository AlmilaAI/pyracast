import json
from decimal import Decimal
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from pyracast.accounts.authorization import Platform
from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRunRecheck,
    IncidentKind,
    WeatherHistorySettings,
    WeatherIncident,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.hosted_weather.settlement import classify_fault
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts import weather_history_reservations as reservations
from pyracast.method_forecasts.weather_accounts import (
    change_weather_credential,
    record_weather_opening_balance,
    update_weather_terms,
)
from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.series import Model
from tests.support.concurrency import behind_open_transaction, paused_in
from tests.support.weather_accounts import deny_access, history_calls, refused, seed_calls
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    HOUR,
    SECOND,
    TODAY,
    WeatherScenario,
    charged,
    midnight,
    request_key,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]


def _verified_period(weather: WeatherScenario, spent: int) -> None:
    operator = Platform(weather.admin)
    update_weather_terms(
        operator,
        expected_version=1,
        monthly_allowance=Decimal(10_000),
        reset_day=1,
        reset_hour_utc=0,
        max_processing_slots=2,
        max_pending_queue=4,
        weight_rules={"single_runs": 2},
        reference="December terms",
    )
    start = AS_OF.replace(day=1, hour=0, second=0)
    record_weather_opening_balance(
        operator,
        expected_revision=2,
        starts_at=start,
        ends_at=start.replace(year=2027, month=1),
        opening_calls=spent,
        opening_weight=Decimal(spent),
        opening_lag_buffer=Decimal(0),
        opening_evidence_at=AS_OF,
        reference="December statement",
    )


@pytest.mark.parametrize(
    ("spent", "stop"), [(None, "missing monthly allowance"), (10_000, "no operational capacity")]
)
def test_rehearsal_reports_missing_or_exhausted_capacity(
    weather: WeatherScenario, spent: int | None, stop: str
) -> None:
    if spent is None:
        WeatherService.objects.filter(mode="paid").update(active_terms=None)
    else:
        _verified_period(weather, spent)
    output = StringIO()
    with pytest.raises(CommandError) as error:
        call_command("rehearse_weather_feeds", username=weather.admin.username, stdout=output)
    assert error.value.returncode == 2
    assert json.loads(output.getvalue())["stops"] == [stop]
    assert not weather.requests


def test_local_limits_cannot_supply_missing_terms_for_approval(weather: WeatherScenario) -> None:
    pending = weather.plant(approved=False)
    WeatherService.objects.filter(mode="paid").update(active_terms=None)
    set_weather_history_limits(
        Platform(weather.admin), 2000, 400, 8000, expected=(2500, 500, 10_000)
    )
    assert WeatherHistorySettings.objects.get().calls_per_month == 8000
    page = weather.page(pending)
    assert "Weather needs cannot be estimated, so approval is refused." in page
    assert not weather.requests


def test_approval_shows_the_refusal_even_with_verified_capacity(weather: WeatherScenario) -> None:
    pending = weather.plant(approved=False)
    _verified_period(weather, spent=0)
    deny_access(AS_OF)
    page = weather.page(pending)
    assert "Weather requests are stopped (The weather service refused access)" in page
    assert not weather.requests


def test_last_history_unit_goes_to_a_feed_with_an_affordable_request(
    weather: WeatherScenario,
) -> None:
    _verified_period(weather, spent=7999)
    forward = weather_feed(weather.plant(), calls=2500, entry_limit_reached=True)
    weather.clock.advance(DAY)
    cold = weather.feeds(weather.plant("East", longitude=36)).get()
    weather.slice(cold.pk)
    forward.refresh_from_db()
    assert forward.dispatched_at is forward.last_served_at is None
    assert [request_key(request).kind for _, request in weather.requests] == ["fixed_24h"]
    assert charged(cold) == history_calls() == 1
    assert WeatherReceipt.objects.get().billed_weight == 1


def test_dispatch_does_not_wait_for_the_account_and_a_pause_preserves_the_turn(
    weather: WeatherScenario,
) -> None:
    feed = weather.feeds(weather.plant()).get()
    _, messages = behind_open_transaction(
        lambda: change_weather_credential(Platform(weather.admin), "pause", ""),
        weather.publish,
        expect_waiter="returns",
    )
    assert [message.args[0] for message in messages] == [feed.pk]
    weather.deliver(feed.pk)
    feed.refresh_from_db()
    assert not weather.requests
    assert feed.dispatched_at is feed.last_served_at is None
    assert charged(feed) == history_calls() == 0
    assert not WeatherReceipt.objects.exists()
    change_weather_credential(Platform(weather.admin), "resume", "")
    assert [message.args[0] for message in weather.publish()] == [feed.pk]


def test_local_configuration_errors_are_access_refusals() -> None:
    with pytest.raises(OpenMeteoError) as error:
        access_for("bad key", production=True)
    assert classify_fault(error.value) == "access_refused"


def test_free_access_after_claim_releases_the_paid_feed_without_spending(
    weather: WeatherScenario,
) -> None:
    feed = weather.feeds(weather.plant()).get()
    weather.monkeypatch.setattr(
        delivery, "configured_access", lambda: access_for("", production=False)
    )
    weather.slice(feed.pk)
    feed.refresh_from_db()
    assert (feed.attempts, feed.status, feed.failures) == (1, "active", 0)
    assert feed.lease_token is None
    assert feed.dispatched_at is None
    assert not refused()
    assert not weather.requests
    assert charged(feed) == history_calls() == 0
    assert not WeatherReceipt.objects.exists()


@pytest.mark.parametrize("boundary", ["morning", "actor"])
def test_a_deadline_reached_during_the_item_check_prevents_reservation(
    weather: WeatherScenario, boundary: str
) -> None:
    feed = weather.feeds(weather.plant()).get()
    elapsed = LAST_REQUEST_START
    if boundary == "morning":
        weather.clock.now = (AS_OF + DAY).replace(hour=5, minute=29, second=59)
        elapsed = SECOND
    paused_in(
        weather.monkeypatch,
        reservations,
        "pending_purchase",
        lambda: weather.slice(feed.pk),
        lambda: weather.clock.advance(elapsed),
        after=True,
    )
    feed.refresh_from_db()
    assert feed.status == "active"
    assert feed.pending_attempt_token is feed.lease_token is None
    assert charged(feed) == history_calls() == 0
    assert not WeatherReceipt.objects.exists()
    assert not weather.requests


def test_missing_terms_and_account_refusals_guard_move_preview_and_extensions(
    weather: WeatherScenario,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.accounts.models import Membership
    from pyracast.errors import ConflictError
    from pyracast.hosted_weather.contracts import contract_sha256
    from pyracast.hosted_weather.models import (
        IncidentKind,
        WeatherArchiveFloor,
        WeatherExtensionStatus,
        WeatherIncident,
        WeatherPointSpend,
    )
    from pyracast.method_forecasts.background_admission import Resource
    from pyracast.method_forecasts.background_candidates import ranked_background_candidates
    from pyracast.method_forecasts.weather_accounts import resolve_weather_incident
    from pyracast.method_forecasts.weather_extension_budget import history_remaining_room
    from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
    from pyracast.method_forecasts.weather_extension_preview import (
        initial_requests,
        verify_extension_preview,
    )
    from pyracast.method_forecasts.weather_feeds import point_fields
    from pyracast.method_forecasts.weather_history_operations import (
        record_weather_archive_floor,
        retry_weather_extension,
    )
    from pyracast.plants.approval import declarations
    from pyracast.platform_admin.weather_history import ApprovalEstimate, move_estimate
    from pyracast.regions.models import RegionLocationChangeRequest
    from pyracast.regions.operations import request_location_change
    from tests.support.weather_loads import ANNUAL_FLOOR, MIDNIGHT_MODELS

    plant = weather.plant()
    feed = weather_feed(
        plant, recent_entry_complete_at=AS_OF, entry_complete_at=AS_OF, forward_cursor=AS_OF
    )
    floor, _ = WeatherArchiveFloor.objects.get_or_create(
        mode=feed.mode, model=MIDNIGHT_MODELS[0], kind="fixed_24h"
    )
    record_weather_archive_floor(
        Platform(weather.admin),
        floor.mode,
        floor.model,
        floor.kind,
        ANNUAL_FLOOR - 5 * DAY,
        "archive_audit",
        "Verified fixed coverage",
        expected_revision=floor.revision,
        now=AS_OF,
    )
    point = point_fields(feed)
    assert admit_extension_spans(point, [(ANNUAL_FLOOR - DAY, ANNUAL_FLOOR)], AS_OF)
    weather.reconcile()

    WeatherPointSpend.objects.filter(**point).update(
        extension_status=WeatherExtensionStatus.STOPPED,
        extension_stop_generation=1,
        extension_stop_reason="provider_unavailable",
        extension_stopped_at=AS_OF,
        extension_next_work_at=None,
    )
    incident = deny_access(AS_OF)
    assert not retry_weather_extension(
        Platform(weather.admin), feed.pk, expected_generation=1, now=AS_OF
    )
    assert resolve_weather_incident(
        Platform(weather.admin),
        incident.pk,
        expected_generation=incident.generation,
        evidence_kind="provider_clarification",
        evidence_at=AS_OF,
        evidence_reference="Ticket 18",
        remedy_note="Provider confirmed access restored.",
    )
    WeatherPointSpend.objects.filter(**point).update(
        extension_status=WeatherExtensionStatus.ACTIVE,
        extension_stop_reason="",
        extension_stopped_at=None,
        extension_next_work_at=AS_OF,
    )

    service = WeatherService.objects.get(mode="paid")
    service.incident_sequence += 1
    service.save(update_fields=["incident_sequence"])
    WeatherIncident.objects.create(
        service=service,
        kind=IncidentKind.POINT,
        scope="point_model",
        scope_key="point_model:39.00:36.00:icon_global",
        generation=service.incident_sequence,
        opened_at=AS_OF,
        last_observed_at=AS_OF,
        credential_generation=service.credential_generation,
        point_latitude=39,
        point_longitude=36,
        model=MIDNIGHT_MODELS[0],
        contract_sha256=contract_sha256("paid", MIDNIGHT_MODELS[0], "fixed_24h"),
    )
    ranked = ranked_background_candidates(AS_OF, Resource.WEATHER)
    candidates = [item for item in ranked if item.extension]
    assert [item.job_id for item in candidates] == [feed.pk]

    request_location_change(
        Member(Membership.objects.get(tenant=plant.region.tenant).user),
        plant.region_id,
        plant.region.tenant_id,
        expected_revision=plant.region.revision,
        latitude=39,
        longitude=36,
    )
    change = RegionLocationChangeRequest.objects.get(region=plant.region)
    WeatherService.objects.filter(mode="paid").update(active_terms=None)
    assert (
        history_remaining_room(
            WeatherService.objects.select_related("active_terms").get(mode="paid"), AS_OF
        )
        == 0
    )
    shown = declarations(plant.region_id)
    assert move_estimate(shown, change, AS_OF) == ApprovalEstimate("Estimate unavailable")
    with pytest.raises(ConflictError):
        verify_extension_preview("", initial_requests(shown, AS_OF, move=change))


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
        plant = weather.plant(label)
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
            observations=[ObservationInput(start, start + HOUR, Decimal(0), "valid")],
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


def test_rehearsal_reports_seeded_defaults_and_blocks_on_open_unknown_denial_incident(
    weather: WeatherScenario,
) -> None:
    service = WeatherService.objects.get(mode="paid")
    WeatherUsage.objects.create(
        service=service,
        utc_date=AS_OF.date(),
        usage_class="morning",
        calls=4,
        billed_weight=Decimal(4),
    )
    output = StringIO()
    call_command("rehearse_weather_feeds", username=weather.admin.username, stdout=output)
    data = json.loads(output.getvalue())
    assert data["incidents"] == data["stops"] == []
    assert data["history"]["monthly_guard_review"] == "seeded_default"
    assert data["history"]["calls_per_month"] == 10000
    assert Decimal(data["rolling_ops"]) == 4
    assert weather.requests == []

    service.incident_sequence += 1
    service.rate_limited_until = AS_OF + HOUR
    service.save(update_fields=["incident_sequence", "rate_limited_until"])
    opened = WeatherIncident.objects.create(
        service=service,
        kind=IncidentKind.DENIAL,
        scope="account",
        scope_key="account",
        generation=service.incident_sequence,
        opened_at=AS_OF,
        last_observed_at=AS_OF,
        credential_generation=service.credential_generation,
    )
    output = StringIO()
    with pytest.raises(CommandError) as error:
        call_command("rehearse_weather_feeds", username=weather.admin.username, stdout=output)
    assert error.value.returncode == 2
    (incident,) = json.loads(output.getvalue())["incidents"]
    assert incident["kind"] == "unknown_denial"
    assert incident["id"] == opened.pk
    assert weather.requests == []


def test_a_move_review_names_the_earlier_weather_it_would_buy_and_wait_for(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.weather_extension_preview import WeatherEstimate
    from pyracast.plants.approval import declarations
    from pyracast.platform_admin import weather_history
    from pyracast.regions.models import RegionLocationChangeRequest

    plant = weather.plant()
    estimate = WeatherEstimate(True, 0, 0, 8, 6, 2, 0, {})
    monkeypatch.setattr(weather_history, "initial_requests", lambda *_, **__: estimate)

    notice = weather_history.move_estimate(
        declarations(plant.region_id), RegionLocationChangeRequest(), AS_OF
    ).notice

    assert "8 additional calls (6 within limits)" in notice
    assert "waiting for archive verification" in notice
