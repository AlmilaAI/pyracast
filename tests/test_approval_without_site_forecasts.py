from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from astral import Observer
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.change_requests.operations import submit_production
from pyracast.forecasts.validation import validate_binding
from pyracast.incidents.capacity_in_service import capacity_in_service
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts import runtime as method_runtime
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.outage_sources import (
    ReferenceHours,
    comparable_day,
    satellite_request,
    solcast_hours,
)
from pyracast.method_forecasts.scheduler import (
    _schedule,
    _schedule_enrolled,
    dispatch_method_issues,
    regions_missing_tomorrow,
    regions_with_stopped_forecasts,
)
from pyracast.notifications.jobs import _authorize, _locked_delivery, process_notification
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders, recipient_limit
from pyracast.notifications.preparation import compose
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER, OUTAGE_DETECTION
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.method_outlook import method_outlook
from pyracast.plants.models import MethodIssue, MethodIssueStatus, Plant, PlantMethodFacts
from pyracast.plants.production_changes import ProductionChange
from pyracast.regions.operations import (
    approve_location_change,
    configure_binding,
    correct_location,
    request_location_change,
)
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import FakeAdapter
from tests.support.method_email import issue
from tests.support.method_issues import (
    HISTORY_FROM,
    capacity_of,
    enrol_capacity,
    fake_version,
    recorded_access,
    weather_transport,
)
from tests.support.morning import weather
from tests.support.notifications import LOCAL_MAIL, attached_sheet, freeze, member_set
from tests.support.ob4 import APPROVED_AT, MORNING, SiteFree, approve_without_site
from tests.support.ob4 import site_free as site_free
from tests.support.outage_scan import decision_evidence
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

FORECAST_DAY = MORNING.date()
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
REMINDER_SLOT = MORNING.replace(hour=6, minute=30)
MORNING_TICK = MORNING + timedelta(seconds=5)
REMINDER_TICK = REMINDER_SLOT + timedelta(seconds=5)
OUTAGE_TICK = MORNING.replace(hour=21, minute=5)


def _approve_ob4_plant(site_free: SiteFree, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: APPROVED_AT)
    response = approve_without_site(site_free)
    assert response.status_code == 302, response.context["action_form"].errors
    site_free.region.refresh_from_db()
    site_free.plant.refresh_from_db()


def _forecast_facts(plant: Plant, operator: User) -> PlantMethodFacts:
    enrol_capacity(plant, operator, APPROVED_AT.replace(hour=12))
    return PlantMethodFacts.objects.create(
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        plant=plant,
        revision=1,
        altitude_m=1000,
        history_from=HISTORY_FROM,
        recorded_at=APPROVED_AT.replace(hour=12),
        actor=operator,
        reason="Use the dated capacity declaration",
    )


def _enable_forecast_reminder(member: User, plant: Plant, at: datetime) -> None:
    configure_reminders(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        expected_member_set=member_set(plant.region.tenant_id),
        language="en",
        enabled=True,
        recipients=["forecast@example.com"],
        now=at,
    )


def test_a_morning_job_cannot_claim_the_previous_location_configuration(
    site_free: SiteFree, monkeypatch: pytest.MonkeyPatch
) -> None:
    _approve_ob4_plant(site_free, monkeypatch)
    facts = _forecast_facts(site_free.plant, site_free.operator)
    approval_time = MORNING - timedelta(seconds=1)
    activation_time = MORNING + timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: activation_time)
    correct_location(
        Platform(site_free.operator),
        site_free.region.pk,
        expected_revision=1,
        latitude=40,
        longitude=36,
        reason="Correct the plant location.",
    )
    approve_region(
        site_free.operator, site_free.region.pk, None, approval_time, verified_market_code=False
    )
    site_free.plant.refresh_from_db()
    site_free.region.refresh_from_db()
    assert site_free.region.approved_at == approval_time
    configuration = site_free.plant.current_configuration
    assert configuration is not None
    assert configuration.region_revision == 2
    assert configuration.created_at == activation_time
    assert site_free.plant.configurations.get(created_at__lte=MORNING).region_revision == 1

    relocated_facts = PlantMethodFacts.objects.create(
        latitude=site_free.region.latitude,
        longitude=site_free.region.longitude,
        plant=site_free.plant,
        revision=facts.revision + 1,
        altitude_m=1000,
        history_from=HISTORY_FROM,
        recorded_at=approval_time,
        actor=site_free.operator,
        reason="Method facts at the corrected location",
    )
    _schedule(relocated_facts, MORNING_TICK)
    job = MethodSlotJob.objects.get(plant=site_free.plant, slot_at=MORNING)
    scope = method_runtime.Scope(
        job.pk, site_free.plant.pk, site_free.region.pk, site_free.tenant.pk
    )
    monkeypatch.setattr(timezone, "now", lambda: MORNING_TICK)

    assert method_runtime._claim(scope) is None
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.STALE, "region_changed")
    assert not MethodIssue.objects.filter(plant=site_free.plant).exists()


def test_dispatch_closes_a_waiting_morning_job_after_location_approval_changes(
    site_free: SiteFree, monkeypatch: pytest.MonkeyPatch
) -> None:
    _approve_ob4_plant(site_free, monkeypatch)
    facts = _forecast_facts(site_free.plant, site_free.operator)
    _schedule(facts, MORNING_TICK)
    job = MethodSlotJob.objects.get(plant=site_free.plant, slot_at=MORNING)
    monkeypatch.setattr(timezone, "now", lambda: MORNING_TICK)
    correct_location(
        Platform(site_free.operator),
        site_free.region.pk,
        expected_revision=1,
        latitude=40,
        longitude=36,
        reason="Correct the plant location.",
    )
    site_free.region.refresh_from_db()
    assert approve_without_site(site_free).status_code == 302
    broker = StubBroker()
    point_actor = MORNING_WEATHER.make_actor(broker)
    actor = METHOD_ISSUE.make_actor(broker)

    assert dispatch_method_issues(point_actor, actor, MORNING_TICK).published == 2
    point, message = (
        Message.decode(broker.queues[actor.queue_name].get_nowait()) for _ in range(2)
    )
    assert (point.actor_name, message.actor_name) == (point_actor.actor_name, actor.actor_name)
    assert message.args == (job.pk,)
    actor(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.STALE, "region_changed")
    assert not MethodIssue.objects.filter(plant=site_free.plant).exists()


def test_a_queued_forecast_email_for_a_slot_before_approval_is_skipped(
    site_free: SiteFree, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    slot = MORNING.replace(hour=9, minute=0)
    approval_time = slot + timedelta(minutes=7)
    monkeypatch.setattr(timezone, "now", lambda: approval_time)
    assert approve_without_site(site_free).status_code == 302
    schedule, _ = ReminderSchedule.objects.update_or_create(
        region=site_free.region,
        defaults={
            "enabled": True,
            "effective_from": APPROVED_AT,
            "include_workspace_members": True,
        },
    )
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=1,
        scheduled_for=slot,
        preparation_deadline=slot + timedelta(minutes=15),
        available_at=slot + timedelta(minutes=8),
    )
    freeze(delivery, [site_free.member.email])
    settings.MAILERS = LOCAL_MAIL

    assert not process_notification(delivery.pk, slot + timedelta(minutes=16))
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error, delivery.transmit_started_at) == (
        NotificationDeliveryStatus.SKIPPED,
        NotificationDeliveryError.SCHEDULE_OR_AUTHORITY_CHANGED,
        None,
    )


def test_approved_plant_without_site_issues_and_shares_its_morning_forecast(
    site_free: SiteFree, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _approve_ob4_plant(site_free, monkeypatch)
    facts = _forecast_facts(site_free.plant, site_free.operator)
    _enable_forecast_reminder(site_free.member, site_free.plant, APPROVED_AT)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch, weather)
    fake_version(monkeypatch)
    settings.MAILERS = LOCAL_MAIL

    monkeypatch.setattr(timezone, "now", lambda: MORNING_TICK)
    _schedule(facts, MORNING_TICK)
    job = MethodSlotJob.objects.get(plant=site_free.plant, slot_at=MORNING)
    method_runtime.deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.SUCCEEDED
    forecasts = list(MethodIssue.objects.filter(plant=site_free.plant).order_by("target_date"))
    assert [(row.target_date, row.status) for row in forecasts] == [
        (FORECAST_DAY + offset * DAY, MethodIssueStatus.ISSUED) for offset in range(3)
    ]

    monkeypatch.setattr(timezone, "now", lambda: REMINDER_TICK)
    (delivery_id,) = enqueue_due(REMINDER_TICK)
    assert process_notification(delivery_id, REMINDER_TICK)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert delivery.region_revision == 1
    assert delivery.scheduled_for == REMINDER_SLOT
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.forecast_kind == PreparedMessageKind.CURRENT
    assert delivery.method_issue_id == forecasts[1].pk
    (message,) = mail.outbox
    assert message.recipients() == ["forecast@example.com"]
    sheet = attached_sheet(message)
    assert sheet["C7"].value is not None
    assert sheet["C8"].value is not None

    viewer = User.objects.create_user(username="forecast-viewer")
    Membership.objects.create(user=viewer, tenant=site_free.tenant, role=WorkspaceRole.VIEWER)
    configuration_id = site_free.plant.current_configuration_id
    assert configuration_id is not None
    proposal = submit_production(
        Member(viewer),
        site_free.tenant.pk,
        site_free.region.pk,
        site_free.plant.pk,
        configuration_id=configuration_id,
        unit="MWh",
        changes=[
            ProductionChange(APPROVED_AT + HOUR, APPROVED_AT + 2 * HOUR, None, "set", Decimal(12))
        ],
        reason="Verified meter reading",
        idempotency_key=uuid4(),
    )
    workspace = f"/api/tenants/{site_free.tenant.pk}"
    plant_path = f"{workspace}/regions/{site_free.region.pk}/plants/{site_free.plant.pk}"
    for member in (site_free.member, viewer):
        reader = Client()
        reader.force_login(member)
        for day, workbook_total in ((FORECAST_DAY, "C8"), (FORECAST_DAY + DAY, "C7")):
            forecast = reader.get(
                f"{plant_path}/forecast/", {"date": day.isoformat(), "resolution_minutes": "60"}
            )
            assert forecast.status_code == 200, forecast.content
            assert forecast.json()["result"]["energy_mwh"] == pytest.approx(
                sheet[workbook_total].value
            )
        yesterday = (FORECAST_DAY - DAY).isoformat()
        production = reader.get(
            f"{plant_path}/production/", {"start_date": yesterday, "end_date": yesterday}
        )
        assert production.status_code == 200, production.content
        assert production.json()["configuration_id"] == configuration_id
        review = reader.get(f"{workspace}/change-requests/{proposal.pk}/")
        assert review.status_code == 200, review.content
        assert bool(review.json()["review_fingerprint"]) is (member == site_free.member)


@pytest.mark.parametrize("reader", ["day_selection", "email", "console", "missing_alert"])
def test_move_excludes_the_old_location_from_upcoming_forecasts(
    monkeypatch: pytest.MonkeyPatch,
    reader: Literal["day_selection", "email", "console", "missing_alert"],
) -> None:
    system, plant = make_plant(monkeypatch)
    facts = _forecast_facts(plant, system.admin)
    yesterday, tomorrow = FORECAST_DAY - DAY, FORECAST_DAY + DAY
    old_past = issue(facts, yesterday, MORNING - 2 * DAY, 10)
    # A reference older than the new approval's morning would not test the alert's location filter.
    old_upcoming = issue(facts, tomorrow, MORNING, 20)
    monkeypatch.setattr(timezone, "now", lambda: MORNING)
    move = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=1,
        latitude=39.0,
        longitude=35.0,
    )
    approve_location_change(system.admin, move.pk, expected_revision=1)
    binding = configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="relocated",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), MORNING)
    approve_region(system.admin, system.region.pk, binding.pk, MORNING, verified_market_code=False)
    plant.refresh_from_db()
    system.region.refresh_from_db()
    facts = PlantMethodFacts.objects.create(
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        plant=plant,
        revision=facts.revision + 1,
        altitude_m=1000,
        history_from=HISTORY_FROM,
        recorded_at=MORNING,
        actor=system.admin,
        site_location_change=move,
        reason="Method facts at the relocated site",
    )
    facts.plant = plant
    _enable_forecast_reminder(system.member, plant, MORNING)
    (delivery_id,) = enqueue_due(REMINDER_TICK)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    client, _ = verified_admin()
    plant_url = reverse("admin:workspace_plant", args=(system.region.pk,))

    def assert_current_issue(expected: MethodIssue | None) -> None:
        match reader:
            case "day_selection":
                choices = chosen_days(plant, yesterday, tomorrow, now=REMINDER_TICK)
                assert choices[yesterday].issue == old_past
                assert choices[tomorrow].issue == expected
            case "email":
                forecast = compose(delivery, REMINDER_TICK)
                assert forecast.issue == expected
                assert forecast.kind == (
                    PreparedMessageKind.CURRENT if expected else PreparedMessageKind.UNAVAILABLE
                )
            case "console":
                response = client.get(plant_url)
                assert response.status_code == 200
                heading = "<dt>Latest forecast</dt>"
                content = response.content.decode()
                assert heading in content
                value = content.split(heading, 1)[1].split("</dd>", 1)[0]
                if expected is None:
                    assert "No forecast yet." in value
                else:
                    issued = timezone.localtime(expected.issued_at, ZoneInfo("Europe/Istanbul"))
                    assert f'datetime="{issued.isoformat()}"' in value
            case "missing_alert":
                assert list(regions_missing_tomorrow(REMINDER_TICK)) == (
                    [] if expected else [system.region.pk]
                )

    if reader == "missing_alert":
        assert list(regions_missing_tomorrow(REMINDER_TICK)) == []
        assert list(regions_with_stopped_forecasts(REMINDER_TICK)) == [system.region.pk]
        issue(facts, FORECAST_DAY, MORNING - DAY, 15)
        assert list(regions_with_stopped_forecasts(REMINDER_TICK)) == []
    assert_current_issue(None)
    new_issue = issue(facts, tomorrow, MORNING + timedelta(minutes=5), 30, reference=MORNING)
    assert new_issue.configuration_id != old_upcoming.configuration_id
    assert_current_issue(new_issue)


def _without_provider_queries(operation: Callable[[], object]) -> None:
    with CaptureQueriesContext(connection) as queries:
        operation()
    for row in queries.captured_queries:
        sql = row["sql"].lower()
        assert "connections_sitebinding" not in sql, sql
        assert "connections_provideraccount" not in sql, sql


@pytest.mark.parametrize(
    ("operation", "at"),
    [
        pytest.param(_schedule_enrolled, MORNING_TICK, id="method_scheduler"),
        pytest.param(enqueue_due, REMINDER_TICK, id="reminder_scheduler"),
        pytest.param(
            lambda now: list(regions_missing_tomorrow(now)), REMINDER_TICK, id="missing_alert"
        ),
    ],
)
def test_forecast_schedulers_do_not_join_provider_tables_for_pending_plants(
    site_free: SiteFree,
    operation: Callable[[datetime], object],
    at: datetime,
) -> None:
    _forecast_facts(site_free.plant, site_free.operator)
    _without_provider_queries(lambda: operation(at))


def test_method_claim_does_not_read_provider_tables_for_an_approved_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    facts = _forecast_facts(plant, system.admin)
    monkeypatch.setattr(timezone, "now", lambda: MORNING_TICK)
    _schedule(facts, MORNING_TICK)
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MORNING)
    scope = method_runtime.Scope(job.pk, plant.pk, system.region.pk, system.tenant.pk)

    def claim() -> None:
        assert method_runtime._claim(scope) is not None

    _without_provider_queries(claim)


def test_site_free_forecast_mail_and_outage_paths_do_not_read_provider_tables(
    site_free: SiteFree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _approve_ob4_plant(site_free, monkeypatch)
    facts = _forecast_facts(site_free.plant, site_free.operator)
    _enable_forecast_reminder(site_free.member, site_free.plant, APPROVED_AT)
    monkeypatch.setattr(timezone, "now", lambda: MORNING_TICK)
    _without_provider_queries(lambda: _schedule_enrolled(MORNING_TICK))
    job = MethodSlotJob.objects.get(plant=site_free.plant, slot_at=MORNING)

    def schedule_and_claim() -> None:
        _schedule(PlantMethodFacts.objects.get(pk=facts.pk), MORNING_TICK)
        scope = method_runtime.Scope(
            job.pk, site_free.plant.pk, site_free.region.pk, site_free.tenant.pk
        )
        assert method_runtime._claim(scope) is not None

    _without_provider_queries(schedule_and_claim)
    _without_provider_queries(lambda: list(regions_missing_tomorrow(REMINDER_TICK)))
    tomorrow = FORECAST_DAY + DAY
    created_issue = issue(facts, tomorrow, MORNING, 25)
    MethodSlotJob.objects.filter(pk=job.pk).update(
        status=SlotStatus.SUCCEEDED,
        lease_token=None,
        lease_expires_at=None,
        finished_at=MORNING_TICK,
    )
    _without_provider_queries(lambda: enqueue_due(REMINDER_TICK))
    delivery = NotificationDelivery.objects.get(schedule__region=site_free.region)

    def authorize() -> None:
        with transaction.atomic():
            locked = _locked_delivery(delivery.pk)
            assert locked is not None
            resolved, reason = _authorize(locked, recipient_limit())
            assert resolved is not None
            assert reason == ""

    def compose_report() -> None:
        forecast = compose(NotificationDelivery.objects.get(pk=delivery.pk), REMINDER_TICK)
        assert forecast.issue == created_issue

    def read_outlook() -> None:
        plant = Plant.objects.get(pk=site_free.plant.pk)
        selected = chosen_days(plant, tomorrow, tomorrow, now=REMINDER_TICK)[tomorrow]
        assert selected.issue == created_issue
        outlook = method_outlook(
            plant,
            selected.issue,
            tomorrow,
            REMINDER_TICK,
            resolution_minutes=60,
            past=False,
            selection=selected.selection,
        )
        assert outlook["result"]["energy_mwh"] == 50

    _without_provider_queries(authorize)
    _without_provider_queries(compose_report)
    _without_provider_queries(read_outlook)
    actor = OUTAGE_DETECTION.make_actor(StubBroker())

    def scan_outage() -> None:
        assert outage_runtime.dispatch_outage_detection(actor, now=OUTAGE_TICK) == 1
        scan = OutageDetectionScan.objects.get(plant=site_free.plant)
        assert outage_runtime._claim(scan.pk, OUTAGE_TICK) is not None

    _without_provider_queries(scan_outage)


def test_site_free_plant_has_a_missing_forecast_alert_and_schedule_link(
    site_free: SiteFree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _approve_ob4_plant(site_free, monkeypatch)
    facts = _forecast_facts(site_free.plant, site_free.operator)
    monkeypatch.setattr(timezone, "now", lambda: REMINDER_TICK)
    assert list(regions_missing_tomorrow(REMINDER_TICK)) == []
    issue(facts, FORECAST_DAY, MORNING - DAY, 20)
    assert list(regions_missing_tomorrow(REMINDER_TICK)) == [site_free.region.pk]
    issue(facts, FORECAST_DAY + DAY, MORNING, 25, mode="free")
    assert list(regions_missing_tomorrow(REMINDER_TICK)) == [site_free.region.pk]
    issue(facts, FORECAST_DAY + DAY, MORNING + timedelta(minutes=5), 25, reference=MORNING)
    assert list(regions_missing_tomorrow(REMINDER_TICK)) == []

    response = site_free.client.get(reverse("admin:workspace_plant", args=(site_free.region.pk,)))
    assert response.status_code == 200
    schedule = reverse("admin:workspace_official_schedules", args=(site_free.region.pk,))
    assert f'href="{schedule}">Plant schedule (KGÜP)</a>' in response.content.decode()


def test_site_free_outage_scan_uses_its_approved_configuration_location(
    site_free: SiteFree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _approve_ob4_plant(site_free, monkeypatch)
    actor = OUTAGE_DETECTION.make_actor(StubBroker())
    assert outage_runtime.dispatch_outage_detection(actor, now=OUTAGE_TICK) == 1
    scan = OutageDetectionScan.objects.get(plant=site_free.plant)
    assert scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED

    monkeypatch.setattr(timezone, "now", lambda: OUTAGE_TICK)
    outage_runtime.deliver_outage_detection(scan.pk)
    scan.refresh_from_db()
    assert scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert scan.evaluated_at == OUTAGE_TICK
    OutageReferenceDecision.objects.create(
        configuration=scan.configuration,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(scan.configuration),
    )
    claim = outage_runtime._claim(scan.pk, scan.next_scan_at)
    assert claim is not None
    assert claim.today == FORECAST_DAY + DAY
    assert claim.reference_source == OutageReferenceSource.SATELLITE

    configuration = claim.configuration
    local_start = datetime.combine(FORECAST_DAY - DAY, time(21), UTC)
    local_end = local_start + DAY
    request = satellite_request(configuration, local_start, local_end)
    assert request is not None
    assert (request.latitude, request.longitude) == (39.0, 35.0)
    assert (request.start, request.end) == (local_start, local_end)

    def above_horizon(observer: Observer, _moment: datetime, *, with_refraction: bool) -> float:
        assert (observer.latitude, observer.longitude) == (39.0, 35.0)
        assert not with_refraction
        return 45.0

    monkeypatch.setattr("pyracast.method_forecasts.outage_sources.elevation", above_horizon)
    rows = capacity_rows(capacity_of(configuration.plant))
    hours = comparable_day(
        configuration,
        FORECAST_DAY,
        {},
        ReferenceHours({}, None),
        source=OutageReferenceSource.SATELLITE,
        dc_capacity_mw=130.0,
        rows=rows,
    )
    assert len(hours) == 24
    assert (hours[0].starts_at, hours[-1].ends_at) == (local_start, local_end)
    assert (
        solcast_hours(
            configuration,
            local_start,
            local_end,
            OUTAGE_TICK,
            capacity_in_service(rows, (), configuration.timezone),
            rows,
        )
        == {}
    )
