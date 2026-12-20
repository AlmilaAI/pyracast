import logging
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, timedelta
from queue import Queue
from threading import Event
from typing import Any, cast

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, SupportChange, Tenant, WorkspaceRole
from pyracast.errors import ErrorCode
from pyracast.irradiance import local_day_bounds
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.capacity import Values
from pyracast.plants.models import PlantEvent, PlantEventAction
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.concurrency import _backend_pid, _waits_for, behind_open_transaction
from tests.support.domain import NOW, make_system
from tests.support.invariants import stored_again
from tests.support.method_email import MORNING, TODAY, TOMORROW, enroll_reminder, issue
from tests.support.notifications import SLOT, configured, member_set
from tests.support.plant_operations import make_plant
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)


def _interval_url(tenant_id: int, region_id: int, plant_id: int) -> str:
    return f"/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast-interval/"


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def test_migration_defaults_existing_plants_and_enforces_check_constraint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    assert plant.forecast_interval_minutes == 60

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_name = 'plants_plant' AND column_name = 'forecast_interval_minutes'"
        )
        default_row = cursor.fetchone()
    assert default_row is not None
    assert "60" in str(default_row[0])
    assert default_row[1] == "NO"

    # Raw SQL insert omitting forecast_interval_minutes uses DB DEFAULT 60.
    raw_system = make_system(approved=True, label="raw-default")
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO plants_plant "
            "(region_id, name, parameters_revision, created_at, automatic_calibration_enabled) "
            "VALUES (%s, %s, 1, NOW(), FALSE) RETURNING id, forecast_interval_minutes",
            [raw_system.region.pk, "Raw default plant"],
        )
        raw_row = cursor.fetchone()
    assert raw_row is not None
    assert raw_row[1] == 60

    # Invalid values and NULL are rejected by PostgreSQL check and NOT NULL constraints.
    for bad in (30, 0, None):
        with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "UPDATE plants_plant SET forecast_interval_minutes = %s WHERE id = %s",
                [bad, plant.pk],
            )

    # PlantEvent action check admits forecast_interval_changed.
    event = PlantEvent.objects.create(
        plant=plant,
        actor=system.member,
        action=PlantEventAction.FORECAST_INTERVAL_CHANGED,
        details={"previous_minutes": 60, "forecast_interval_minutes": 15},
    )
    assert event.action == "forecast_interval_changed"


def test_forecast_interval_endpoint_roles_validation_noop_and_audit(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["admin@example.com"],
        times=["09:00"],
        now=NOW,
    )
    delivery_ids = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_ids[0])
    admin_client = _client_for(system.member)
    url = _interval_url(system.tenant.pk, system.region.pk, plant.pk)
    before_revision = plant.parameters_revision
    before_config = plant.current_configuration_id

    # Workspace admin saves 15 on approved plant.
    resp_15 = admin_client.put(
        url,
        {"forecast_interval_minutes": 15},
        content_type="application/json",
    )
    assert resp_15.status_code == 200, resp_15.content
    assert resp_15.json()["forecast_interval_minutes"] == 15
    assert resp_15.json()["parameters_revision"] == before_revision
    plant.refresh_from_db()
    assert plant.forecast_interval_minutes == 15
    assert plant.parameters_revision == before_revision
    assert plant.current_configuration_id == before_config
    assert ReminderSchedule.objects.get(pk=schedule.pk).enabled is True
    assert NotificationDelivery.objects.get(pk=delivery.pk).status == delivery.status

    events = list(
        PlantEvent.objects.filter(
            plant=plant, action=PlantEventAction.FORECAST_INTERVAL_CHANGED
        ).order_by("pk")
    )
    assert len(events) == 1
    assert events[0].actor_id == system.member.pk
    assert events[0].details == {
        "previous_minutes": 60,
        "forecast_interval_minutes": 15,
    }

    # Repeat no-op save skips Plant.save() and PlantEvent creation.
    with CaptureQueriesContext(connection) as noop_queries:
        noop = admin_client.put(
            url,
            {"forecast_interval_minutes": 15},
            content_type="application/json",
        )
    assert noop.status_code == 200, noop.content
    assert noop.json()["forecast_interval_minutes"] == 15
    assert not any('UPDATE "plants_plant"' in q["sql"] for q in noop_queries)
    assert (
        PlantEvent.objects.filter(
            plant=plant, action=PlantEventAction.FORECAST_INTERVAL_CHANGED
        ).count()
        == 1
    )

    # Workspace admin can switch back to 60.
    resp_60 = admin_client.put(
        url,
        {"forecast_interval_minutes": 60},
        content_type="application/json",
    )
    assert resp_60.status_code == 200, resp_60.content
    assert resp_60.json()["forecast_interval_minutes"] == 60
    assert (
        PlantEvent.objects.filter(
            plant=plant, action=PlantEventAction.FORECAST_INTERVAL_CHANGED
        ).count()
        == 2
    )

    # Validation rejects 30, null, bool, float, blank, missing, and extra keys.
    for bad_body in (
        {"forecast_interval_minutes": 30},
        {"forecast_interval_minutes": None},
        {"forecast_interval_minutes": True},
        {"forecast_interval_minutes": 15.0},
        {"forecast_interval_minutes": ""},
        {},
        {"forecast_interval_minutes": 15, "extra": 1},
    ):
        bad_resp = admin_client.put(url, bad_body, content_type="application/json")
        assert bad_resp.status_code == 400, (bad_body, bad_resp.content)

    # Viewer is refused with 403.
    viewer = User.objects.create_user(username="interval-viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    viewer_resp = _client_for(viewer).put(
        url,
        {"forecast_interval_minutes": 15},
        content_type="application/json",
    )
    assert viewer_resp.status_code == 403
    assert viewer_resp.json()["code"] == ErrorCode.WORKSPACE_ADMIN_REQUIRED

    # An admitted admin demoted between view admission and the locked recheck is refused
    # with zero plant and zero audit writes.
    demote_system, demote_plant = make_plant(monkeypatch, label="demote-interval")
    demote_url = _interval_url(demote_system.tenant.pk, demote_system.region.pk, demote_plant.pk)
    demoted_client = _client_for(demote_system.member)
    assert demote_plant.forecast_interval_minutes == 60
    events_before = PlantEvent.objects.filter(
        plant=demote_plant, action=PlantEventAction.FORECAST_INTERVAL_CHANGED
    ).count()

    def demote_under_tenant_lock() -> None:
        Tenant.objects.select_for_update().get(pk=demote_system.tenant.pk)
        Membership.objects.filter(user=demote_system.member, tenant=demote_system.tenant).update(
            role=WorkspaceRole.VIEWER
        )

    def attempt_put() -> Any:
        return demoted_client.put(
            demote_url,
            {"forecast_interval_minutes": 15},
            content_type="application/json",
        )

    _, demoted_resp = behind_open_transaction(
        demote_under_tenant_lock, attempt_put, expect_waiter="blocks"
    )
    assert demoted_resp.status_code == 403, demoted_resp.content
    assert demoted_resp.json()["code"] == ErrorCode.WORKSPACE_ADMIN_REQUIRED
    demote_plant.refresh_from_db()
    assert demote_plant.forecast_interval_minutes == 60
    assert (
        PlantEvent.objects.filter(
            plant=demote_plant, action=PlantEventAction.FORECAST_INTERVAL_CHANGED
        ).count()
        == events_before
    )

    # Foreign tenant receives 404.
    other = make_system(approved=True, label="foreign-interval")
    foreign_resp = _client_for(other.member).put(
        _interval_url(other.tenant.pk, system.region.pk, plant.pk),
        {"forecast_interval_minutes": 15},
        content_type="application/json",
    )
    assert foreign_resp.status_code == 404

    # Read-only support visit is refused with 403 support_read_only even on a no-op save.
    op_client, visit = operator_in_visit(system.tenant)
    ro_headers = support_headers(op_client, visit)
    ro_resp = op_client.put(
        url,
        {"forecast_interval_minutes": 60},
        content_type="application/json",
        headers=ro_headers,
    )
    assert ro_resp.status_code == 403, ro_resp.content
    assert ro_resp.json()["code"] == ErrorCode.SUPPORT_READ_ONLY
    assert SupportChange.objects.filter(visit=visit).count() == 0

    # Editing support visit succeeds and records SupportChange, SUPPORT_CHANGED, and PlantEvent.
    editing_on(op_client, visit)
    ed_headers = support_headers(op_client, visit)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="pyracast.accounts.audit"):
        ed_resp = op_client.put(
            url,
            {"forecast_interval_minutes": 15},
            content_type="application/json",
            headers=ed_headers,
        )
    assert ed_resp.status_code == 200, ed_resp.content
    assert ed_resp.json()["forecast_interval_minutes"] == 15
    assert SupportChange.objects.filter(
        visit=visit, method="PUT", resource="regions/plants/forecast-interval"
    ).exists()
    assert any(
        "support_changed" in record.getMessage()
        and "regions/plants/forecast-interval" in record.getMessage()
        for record in caplog.records
    )
    visit_page = op_client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/")
    assert visit_page.status_code == 200
    assert "Forecast interval saved" in visit_page.content.decode()

    # Pending (unapproved, pre-first-forecast) plant stays editable.
    pending_system = make_system(approved=False, label="pending-interval")
    pending_plant = create_plant(
        Member(pending_system.member),
        pending_system.tenant.pk,
        pending_system.region.pk,
        PlantParameters(production_start=date(2025, 10, 23), name="Pending Plant"),
        Values(10, 12, date(2025, 10, 23), mounting_type="fixed"),
    )
    pending_resp = _client_for(pending_system.member).put(
        _interval_url(pending_system.tenant.pk, pending_system.region.pk, pending_plant.pk),
        {"forecast_interval_minutes": 15},
        content_type="application/json",
    )
    assert pending_resp.status_code == 200, pending_resp.content
    assert pending_resp.json()["forecast_interval_minutes"] == 15

    # Suspended plant refuses edits with 400 plant_edit_blocked.
    decide_review(
        system.admin,
        system.region.pk,
        ReviewDecision.SUSPEND,
        reason="Verification suspended",
    )
    suspended_resp = admin_client.put(
        url,
        {"forecast_interval_minutes": 60},
        content_type="application/json",
    )
    assert suspended_resp.status_code == 400, suspended_resp.content
    assert suspended_resp.json()["code"] == ErrorCode.PLANT_EDIT_BLOCKED


def test_concurrent_interval_save_serializes_with_mail_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.notifications.jobs import _locked_delivery
    from pyracast.notifications.preparation import compose
    from pyracast.plants.operations import set_plant_forecast_interval

    system, _schedule = configured()
    facts = enroll_reminder(system, monkeypatch)
    plant = facts.plant
    today_issue = issue(facts, TODAY, MORNING, 50)
    tomorrow_issue = issue(facts, TOMORROW, MORNING, 75)
    for item, target_day, power in ((today_issue, TODAY, 50.0), (tomorrow_issue, TOMORROW, 75.0)):
        assert item.payloads is not None
        hourly = deepcopy(item.payloads["60"])
        start, end = local_day_bounds(target_day, "Europe/Istanbul")
        step = timedelta(minutes=15)
        quarter_payload = deepcopy(hourly)
        quarter_payload["start"] = start.isoformat()
        quarter_payload["end"] = end.isoformat()
        quarter_payload["resolution_minutes"] = 15
        quarter_payload["intervals"] = [
            {
                "start": (start + idx * step).isoformat(),
                "end": (start + (idx + 1) * step).isoformat(),
                "mean_power_mw": power if 36 <= idx < 44 else 0.0,
                "energy_mwh": (power * 0.25) if 36 <= idx < 44 else 0.0,
                "partial_energy_mwh": (power * 0.25) if 36 <= idx < 44 else 0.0,
                "coverage_fraction": 1.0,
                "complete": True,
            }
            for idx in range((end - start) // step)
        ]
        stored_again(item, payloads={"15": quarter_payload, "60": hourly})

    delivery_ids = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_ids[0])

    locked = Event()
    writer_blocked = Event()
    holder_pid: Queue[int] = Queue()
    waiter_pid: Queue[int] = Queue()

    def hold_mail_lock() -> dict[str, Any]:
        close_old_connections()
        try:
            with transaction.atomic():
                holder_pid.put(_backend_pid())
                held = _locked_delivery(delivery.pk)
                assert held is not None
                locked.set()
                assert writer_blocked.wait(timeout=10)
                prepared = compose(held, SLOT)
                return cast(dict[str, Any], prepared.context)
        finally:
            connections.close_all()

    def save_interval() -> int:
        close_old_connections()
        try:
            assert locked.wait(timeout=10)
            waiter_pid.put(_backend_pid())
            updated = set_plant_forecast_interval(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                15,
            )
            return updated.forecast_interval_minutes
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        mail_future = pool.submit(hold_mail_lock)
        try:
            assert locked.wait(timeout=10), mail_future.exception(timeout=0)
            holder = holder_pid.get(timeout=5)
            save_future = pool.submit(save_interval)
            waiter = waiter_pid.get(timeout=5)
            assert holder != waiter
            deadline = time.monotonic() + 10
            blocked = False
            while not save_future.done():
                if blocked := _waits_for(holder, waiter):
                    break
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert blocked, "Expected interval save to block on the mail preparation lock."
            assert not save_future.done()
        finally:
            writer_blocked.set()
        context = mail_future.result(timeout=15)
        saved_minutes = save_future.result(timeout=15)

    assert context["resolution_minutes"] == 60
    days = cast(list[dict[str, Any]], context["days"])
    assert len(days) == 2
    for day in days:
        normal = cast(dict[str, Any], day["normal"])
        assert normal["resolution_minutes"] == 60
        assert len(normal["intervals"]) == 24
    assert saved_minutes == 15
    plant.refresh_from_db()
    assert plant.forecast_interval_minutes == 15
