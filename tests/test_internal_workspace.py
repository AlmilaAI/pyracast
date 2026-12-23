from datetime import timedelta

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import WeatherFeed, WeatherPurchaseAttempt
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.scheduler import pending_method_job_ids
from pyracast.method_forecasts.slots import open_method_slots
from pyracast.method_forecasts.weather_history_progress import weather_history_progress
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.approval import declarations
from pyracast.plants.morning_work import method_work_due
from pyracast.platform_admin.read_models import overview_context
from pyracast.platform_admin.weather_history import approval_estimate
from pyracast.regions.models import RegionLocationChangeRequest
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.concurrency import behind_open_transaction
from tests.support.late_morning import plant_at_the_same_point
from tests.support.lock_order import lock_order
from tests.support.method_issues import pending_slot
from tests.support.morning import (
    CATCH_UP,
    REFERENCE,
    TICK,
    WINDOW,
    Morning,
    hold_run,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.support.support_visits import operator_in_visit
from tests.support.weather_loads import AS_OF, WeatherScenario, weather_feed
from tests.support.weather_loads import weather as weather
from tests.support.workspace_isolation import build_pair, database_fingerprint, tenant

pytestmark = pytest.mark.django_db(transaction=True)


def designate(actor: User, pk: int, *, internal: bool = True, revision: int = 1) -> None:
    from pyracast.accounts.operations import set_workspace_designation

    result = set_workspace_designation(
        Platform(actor), pk, is_internal=internal, expected_revision=revision
    )
    assert result.changed


def test_workspace_designation_is_platform_only_audited_guarded_and_hidden_from_customers(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(approved=False)
    workspace = plant.region.tenant
    assert not workspace.is_internal
    path = f"/admin/workspaces/{workspace.pk}/designation/"
    data = {"is_internal": "1", "expected_revision": 1}
    visiting, _ = operator_in_visit(workspace)
    refused = visiting.post(path, data)
    assert refused.status_code == 400
    assert b"End the active support visit before changing workspace type." in refused.content
    assert not Tenant.objects.get(pk=workspace.pk).is_internal
    unconfirmed, _ = verified_admin(confirmed=False)
    refused = unconfirmed.post(path, data)
    assert refused.status_code == 403
    assert "X-Console-Confirmation" in refused.headers
    assert not Tenant.objects.get(pk=workspace.pk).is_internal
    csrf, _ = verified_admin(enforce_csrf_checks=True)
    assert csrf.post(path, data).status_code == 403
    client = Client()
    for user in [
        User.objects.get(username=f"workspace-{workspace.pk}"),
        User.objects.create_user(username="staff", is_staff=True),
    ]:
        client.force_login(user)
        assert client.get(path).status_code == 302
        assert client.post(path, data).status_code == 302
    for language, label in [
        ("tr", "Çal\u0131şma alan\u0131 türünü değiştir"),
        ("en", "Change workspace type"),
    ]:
        weather.client.cookies["pyracast_language"] = language
        assert label in weather.client.get(path).content.decode()
    assert weather.client.post(path, data).status_code == 302
    workspace.refresh_from_db()
    assert (workspace.is_internal, workspace.designation_revision) == (True, 2)
    assert (
        LogEntry.objects.filter(
            user=weather.admin,
            object_id=str(workspace.pk),
            change_message="Marked workspace internal.",
        ).count()
        == 1
    )
    stale = weather.client.post(path, {**data, "is_internal": "0"})
    assert stale.status_code == 400
    assert (
        b"This workspace changed after you opened this page. Reload and try again." in stale.content
    )
    assert Tenant.objects.get(pk=workspace.pk).is_internal
    assert b"Internal" in weather.client.get("/admin/workspaces/?type=internal").content
    assert b"Internal workspace" in weather.client.get(f"/admin/workspaces/{workspace.pk}/").content


def test_internal_work_runs_only_on_residual_capacity_and_does_not_veto_ordinary_work(
    morning: Morning,
) -> None:
    peer = plant_at_the_same_point(morning)
    designate(morning.system.admin, morning.system.tenant.pk)
    private = pending_slot(morning.plant, REFERENCE)
    morning.now = REFERENCE + TICK
    assert not method_work_due(REFERENCE, REFERENCE)
    assert not open_method_slots(REFERENCE, REFERENCE).exists()
    assert pending_method_job_ids(REFERENCE) == [private.pk]
    ordinary = pending_slot(peer, REFERENCE)
    assert pending_method_job_ids(REFERENCE) == [ordinary.pk]
    deliver_method_issue(private.pk)
    private.refresh_from_db()
    assert private.attempts == 0
    assert MethodSlotJob.objects.get(pk=ordinary.pk).attempts == 0


def test_internal_morning_job_uses_held_data_only_and_makes_zero_provider_requests(
    morning: Morning,
) -> None:
    from pyracast.hosted_weather.models import MorningOpportunity
    from pyracast.method_forecasts.morning_opportunities import (
        OpportunityBusy,
        deliver_morning_opportunity,
        ensure_sealed_opportunity,
    )
    from pyracast.method_forecasts.morning_schedule import (
        opportunity,
        schedule_morning_opportunities,
    )
    from pyracast.openmeteo.access import Mode, configured_access
    from tests.support.hosted_weather import POINT

    morning_version(morning)
    assert WeatherFeed.objects.exists()
    designate(morning.system.admin, morning.system.tenant.pk)
    morning.transport()
    morning.hold_previous()
    job = pending_slot(morning.plant, REFERENCE)
    for at in WINDOW:
        morning.now = at + TICK
        deliver_method_issue(job.pk)
    assert not MorningOpportunity.objects.exists()
    assert not morning.received
    assert not WeatherPurchaseAttempt.objects.exists()

    morning.now = CATCH_UP[0] + TICK
    schedule_morning_opportunities(morning.now)
    pending = MorningOpportunity.objects.get(check_at=CATCH_UP[0])
    assert pending.status == "pending"
    deliver_method_issue(job.pk)
    key = opportunity(POINT, Mode.PAID, morning.system.region.timezone, REFERENCE, CATCH_UP[0])
    busy = ensure_sealed_opportunity(key, configured_access(), lambda: 0.0, may_collect=False)
    assert isinstance(busy, OpportunityBusy)
    pending.refresh_from_db()
    assert (pending.status, pending.paid_budget_spent) == ("pending", False)
    assert not morning.received
    assert not WeatherPurchaseAttempt.objects.exists()

    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), CATCH_UP[0])
    deliver_morning_opportunity(pending.pk)
    deliver_method_issue(job.pk)
    assert not morning.received
    assert not WeatherPurchaseAttempt.objects.exists()
    assert (
        list(morning.rows().filter(slot_at=CATCH_UP[0]).values_list("status", flat=True))
        == ["issued"] * 3
    )


def test_internal_workspace_never_opens_reopens_or_quotes_shared_weather_during_approval_race(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(approved=False)
    pk = plant.region.tenant_id
    _, operator = verified_admin()
    _, approval = behind_open_transaction(
        lambda: designate(operator, pk),
        lambda: approve_region(
            weather.admin, plant.region_id, None, AS_OF, verified_market_code=False
        ),
        expect_waiter="blocks",
    )
    assert approval.changed
    plant.refresh_from_db()
    weather.reconcile()
    assert not WeatherFeed.objects.exists()
    quote = approval_estimate(declarations(plant.region_id), AS_OF)
    assert quote
    assert "0 calls" in quote.notice
    assert weather_history_progress(plant, AS_OF).state == "not_needed"
    feed = weather_feed(plant, status="stopped")
    weather.reconcile()
    feed.refresh_from_db()
    assert feed.status == "stopped"
    assert weather_history_progress(plant, AS_OF).state == "not_needed"
    assert not weather.publish()
    assert not weather.requests


def test_internal_totals_and_alarms_stay_apart_from_the_ordinary_ones(
    weather: WeatherScenario,
) -> None:
    a = weather.plant()
    weather.plant("Other")
    designate(weather.admin, a.region.tenant_id)
    assert overview_context()["internal_counts"]["approved"] == 1
    pending_slot(a, REFERENCE)
    health = delivery_health(REFERENCE + timedelta(hours=1))
    assert health.counts["overdue_method_jobs"] == 0
    assert health.internal_counts["overdue_method_jobs"] == 1
    assert health.as_json()["internal"] == dict(health.internal_counts)
    assert b"Internal workspace status" in weather.client.get("/admin/operations/").content


def test_internal_location_changes_are_counted_apart_from_the_ordinary_queue(
    weather: WeatherScenario,
) -> None:
    ordinary, internal = weather.plant(), weather.plant("Other")
    for plant in (ordinary, internal):
        RegionLocationChangeRequest.objects.create(
            region=plant.region,
            requested_by=weather.admin,
            base_revision=plant.region.revision,
            latitude=41,
            longitude=30,
            timezone=plant.region.timezone,
            reason="Correct pin",
        )
    designate(weather.admin, internal.region.tenant_id)
    overview = overview_context()
    assert [change["name"] for change in overview["location_change_plants"]] == [
        ordinary.region.name
    ]
    assert ("Location changes", 1) in overview["internal_totals"]


def test_internal_workspace_designation_and_turns_leave_ordinary_workspace_and_replay_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import transaction

    from pyracast.accounts.fairness import advance_turn
    from pyracast.accounts.models import ServiceCursor

    pair = build_pair(monkeypatch)
    _, actor = verified_admin()
    client = pair.clients["administrator"]
    original = client.get("/api/tenants/")
    assert original.status_code == 200
    assert b"is_internal" not in original.content
    assert b"designation_revision" not in original.content
    queued = [pending_slot(workspace.screens.plant, REFERENCE) for workspace in (pair.a, pair.b)]
    existing_turns = set(ServiceCursor.objects.values_list("workspace_id", flat=True))
    before = database_fingerprint()
    for index, internal in enumerate((True, False), 1):
        designate(actor, tenant(pair.a), internal=internal, revision=index)
        with transaction.atomic():
            advance_turn(
                "method:internal" if internal else "method:ordinary",
                workspace_id=tenant(pair.a),
                item_id=pair.a.screens.plant.pk,
                is_internal=internal,
                now=AS_OF,
            )
        assert set(
            MethodSlotJob.objects.filter(status="pending", slot_at=REFERENCE).values_list(
                "pk", flat=True
            )
        ) >= {job.pk for job in queued}
        after = database_fingerprint()
        assert {k: after[k] for k in before.keys() - pair.a_rows} == {
            k: v for k, v in before.items() if k not in pair.a_rows
        }
        assert client.get("/api/tenants/").content == original.content
    assert set(ServiceCursor.objects.values_list("workspace_id", flat=True)) == existing_turns | {
        0,
        tenant(pair.a),
    }


def test_approval_locks_workspace_before_region(weather: WeatherScenario) -> None:
    plant = weather.plant(approved=False)
    with lock_order() as order, CaptureQueriesContext(connection) as statements:
        approve_region(weather.admin, plant.region_id, None, AS_OF, verified_market_code=False)
    locks = [
        q["sql"].split(" FROM ")[1].split()[0]
        for q in statements
        if " FOR " in q["sql"] and "UPDATE" in q["sql"] and " FROM " in q["sql"]
    ]
    assert order.late == []
    assert locks[:2] == ['"accounts_tenant"', '"regions_region"']
    assert '"auth_user"' not in locks


def test_designation_locks_the_operator_before_the_workspace(weather: WeatherScenario) -> None:
    plant = weather.plant()
    with lock_order() as order:
        designate(weather.admin, plant.region.tenant_id)
    assert order.late == []
    assert order.row_locks == [["auth_user", "accounts_tenant"]]
