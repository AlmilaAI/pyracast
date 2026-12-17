from datetime import timedelta
from html import unescape
from pathlib import Path

import pytest
from django.conf import LazySettings
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.errors import MESSAGES, ConflictError, ErrorCode
from pyracast.forecasts.models import CollectionJob
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
from pyracast.metering.plant_codes import propose_code
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.scheduler import pending_method_job_ids
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import _create_slot, enqueue_due
from pyracast.plants.approval import ReviewSnapshot, decide_review, declaration_fingerprint
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.operations import plant_edit_block, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from pyracast.regions.operations import configure_binding, correct_location, submit_region
from pyracast.regions.review import SETUP_CHANGED
from tests.support.approvals import approve_region
from tests.support.domain import declared_start
from tests.support.metering import PROVIDER_PLANT, FixtureClient, verify_queued_meter
from tests.support.method_email import issue
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.notifications import LOCAL_MAIL, member_set, prepare_without_wait
from tests.support.ob4 import (
    APPROVED_AT,
    MORNING,
    SiteFree,
    approve_without_site,
    site_free_approval,
)
from tests.support.ob4 import site_free as site_free
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def test_approval_saves_the_submitted_plant_and_sends_one_notice(site_free: SiteFree) -> None:
    region = site_free.region
    url = reverse("admin:workspace_plant", args=(region.pk,))
    approval = site_free_approval(region)
    with CaptureQueriesContext(connection) as queries:
        response = site_free.client.post(url, approval, follow=True)

    assert response.redirect_chain == [(f"{url}#weather-history", 302)]
    assert [str(message) for message in response.context["weather_history_notices"]] == [
        "Plant approved."
    ]
    assert response.content.count(b'role="status">Plant approved.</p>') == 1
    assert [str(message) for message in response.context["messages"]] == ["Plant approved."]
    region.refresh_from_db()
    assert (region.status, region.approved_revision, region.approved_at) == (
        RegionStatus.APPROVED,
        1,
        APPROVED_AT,
    )
    assert region.approved_binding_id is None
    configuration = site_free.plant.configurations.get()
    assert (configuration.revision, configuration.region_revision) == (1, 1)
    assert (configuration.latitude, configuration.longitude, configuration.timezone) == (
        39,
        35,
        "Europe/Istanbul",
    )
    assert configuration.binding_id is None
    events = AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED)
    mail = OutboundMail.objects.filter(kind=OutboundMailKind.PLANT_APPROVED)
    assert events.get().details == {"binding_id": None, "market_code": None}
    assert list(mail.values_list("recipient", flat=True)) == [site_free.member.email]
    assert not CollectionJob.objects.exists()
    assert not any(
        query["sql"].lstrip().startswith(("INSERT", "UPDATE", "DELETE"))
        and '"connections_' in query["sql"]
        for query in queries.captured_queries
    )

    repeated = site_free.client.post(url, approval, follow=True)

    assert repeated.redirect_chain == [(f"{url}#weather-history", 302)]
    assert [str(message) for message in repeated.context["messages"]] == [
        "This plant is already approved."
    ]
    assert repeated.content.count(b'role="status">This plant is already approved.</p>') == 1
    assert [str(message) for message in repeated.context["weather_history_notices"]] == [
        "This plant is already approved."
    ]
    assert events.count() == mail.count() == 1


def test_a_location_without_a_plant_cannot_be_approved(site_free: SiteFree) -> None:
    region = submit_region(
        Member(site_free.member),
        site_free.tenant.pk,
        name="Empty location",
        latitude=40,
        longitude=35,
    )
    url = reverse("admin:workspace_plant", args=(region.pk,))
    page = site_free.client.get(url)
    assert 'value="approve"' not in page.content.decode()

    response = site_free.client.post(url, site_free_approval(region))

    assert response.status_code == 400
    assert str(MESSAGES[ErrorCode.PLANT_SUBMISSION_REQUIRED]) in unescape(response.content.decode())
    region.refresh_from_db()
    assert region.status == RegionStatus.PENDING
    assert not AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED).exists()
    assert not OutboundMail.objects.filter(kind=OutboundMailKind.PLANT_APPROVED).exists()


def test_an_earlier_location_page_cannot_approve_a_reapproved_plant(site_free: SiteFree) -> None:
    region = site_free.region
    seen = ReviewSnapshot(region.status, region.revision, declaration_fingerprint(region.pk))
    approval = approve_without_site(site_free)
    assert approval.status_code == 302
    correct_location(
        Platform(site_free.operator),
        region.pk,
        expected_revision=1,
        latitude=40,
        longitude=36,
        reason="Correct the plant location.",
    )
    region.refresh_from_db()
    reapproval = approve_without_site(site_free)
    assert reapproval.status_code == 302
    before = Region.objects.filter(pk=region.pk).values().get()

    with pytest.raises(ConflictError) as refusal:
        approve_region(
            site_free.operator, region.pk, None, APPROVED_AT, seen=seen, verified_market_code=False
        )

    assert refusal.value.code == ErrorCode.CONFLICT
    assert refusal.value.messages == [str(SETUP_CHANGED)]
    assert Region.objects.filter(pk=region.pk).values().get() == before
    assert AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED).count() == 2
    assert OutboundMail.objects.filter(kind=OutboundMailKind.PLANT_APPROVED).count() == 2
    assert site_free.plant.configurations.count() == 2
    assert not CollectionJob.objects.exists()


@pytest.mark.parametrize("moved", [False, True], ids=["first_approval", "after_move"])
def test_forecast_email_starts_with_the_first_slot_at_or_after_approval(
    site_free: SiteFree, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    region = site_free.region
    slot = MORNING.replace(hour=9, minute=0)
    approval_time = slot + timedelta(minutes=7)
    if moved:
        approval = approve_without_site(site_free)
        assert approval.status_code == 302
    ReminderSchedule.objects.create(
        region=region,
        enabled=True,
        times=["12:00"],
        effective_from=APPROVED_AT,
        include_workspace_members=True,
    )
    if moved:
        correct_location(
            Platform(site_free.operator),
            region.pk,
            expected_revision=1,
            latitude=40,
            longitude=36,
            reason="Correct the plant location.",
        )
        region.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: approval_time)
    approval = approve_without_site(site_free)
    assert approval.status_code == 302

    queued_ids = enqueue_due(slot + timedelta(minutes=8))
    assert queued_ids == []
    assert not NotificationDelivery.objects.filter(schedule__region=region).exists()
    next_slot = slot + timedelta(days=1)
    (delivery_id,) = enqueue_due(next_slot + timedelta(minutes=8))
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert (delivery.scheduled_for, delivery.region_revision, delivery.status) == (
        next_slot,
        region.revision,
        "pending",
    )
    assert NotificationDelivery.objects.filter(schedule__region=region).count() == 1


def test_the_only_send_after_a_reapproval_on_its_day_is_not_an_edition(
    site_free: SiteFree, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    settings.MAILERS = LOCAL_MAIL
    region = site_free.region
    approval = approve_without_site(site_free)
    assert approval.status_code == 302
    configure_reminders(
        Member(site_free.member),
        site_free.tenant.pk,
        region.pk,
        expected_member_set=member_set(site_free.tenant.pk),
        language="en",
        enabled=True,
        recipients=["forecast@example.com"],
        times=["09:00", "10:00"],
        now=APPROVED_AT,
    )
    nine = MORNING.replace(hour=6, minute=0)
    monkeypatch.setattr(timezone, "now", lambda: nine - timedelta(hours=1))
    correct_location(
        Platform(site_free.operator),
        region.pk,
        expected_revision=1,
        latitude=39.1,
        longitude=35,
        reason="Correct the plant location.",
    )
    region.refresh_from_db()
    reapproved_at = nine + timedelta(minutes=30)
    monkeypatch.setattr(timezone, "now", lambda: reapproved_at)
    reapproval = approve_without_site(site_free)
    assert reapproval.status_code == 302
    plant = Plant.objects.get(pk=site_free.plant.pk)
    enrol_capacity(plant, site_free.operator, reapproved_at)
    facts = PlantMethodFacts.objects.create(
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        plant=plant,
        revision=1,
        altitude_m=1000,
        history_from=HISTORY_FROM,
        recorded_at=reapproved_at,
        actor=site_free.operator,
        reason="Use the dated capacity declaration",
    )
    issue(facts, MORNING.date() + timedelta(days=1), reapproved_at, 50)

    ten = nine + timedelta(hours=1)
    (delivery_id,) = enqueue_due(ten + timedelta(minutes=8))
    assert NotificationDelivery.objects.get(pk=delivery_id).scheduled_for == ten
    delivered = process_notification(delivery_id, ten + timedelta(minutes=8))
    assert delivered
    (message,) = mail.outbox
    assert message.subject == f"Solar plant: forecast for Fri 11 Dec · {region.tenant.name}"
    assert (
        message.attachments[0][0]
        == f"pyracast-w{region.tenant_id}-solar-workspace-p{region.pk}-solar-plant-2026-12-11.xlsx"
    )


def test_delivery_creation_refuses_a_slot_before_the_locked_regions_approval(
    site_free: SiteFree, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = MORNING.replace(hour=9, minute=0)
    schedule = ReminderSchedule.objects.create(
        region=site_free.region,
        enabled=True,
        times=["12:00"],
        effective_from=APPROVED_AT,
        include_workspace_members=True,
    )
    monkeypatch.setattr(timezone, "now", lambda: slot + timedelta(minutes=7))
    approval = approve_without_site(site_free)
    assert approval.status_code == 302

    created_slot = _create_slot(schedule, 1, "12:00", slot, slot + timedelta(minutes=8))
    assert created_slot is None
    assert not NotificationDelivery.objects.filter(schedule=schedule).exists()


def test_reapproval_keeps_its_time_until_the_location_changes(
    site_free: SiteFree, monkeypatch: pytest.MonkeyPatch
) -> None:
    approval = approve_without_site(site_free)
    assert approval.status_code == 302
    region = site_free.region
    decide_review(site_free.operator, region.pk, "suspend", reason="Check the location.")
    region.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: APPROVED_AT + timedelta(hours=6))

    repeated = approve_without_site(site_free)
    assert repeated.status_code == 302
    approvals = Region.objects.filter(pk=region.pk).values_list("approved_revision", "approved_at")
    assert approvals.get() == (1, APPROVED_AT)

    job = MethodSlotJob.objects.create(plant=site_free.plant, slot_at=MORNING, available_at=MORNING)
    configure_reminders(
        Member(site_free.member),
        site_free.tenant.pk,
        region.pk,
        expected_member_set=member_set(site_free.tenant.pk),
        language="en",
        enabled=True,
        recipients=["forecast@example.com"],
        times=["09:00"],
        now=APPROVED_AT,
    )
    reminder = MORNING.replace(hour=6, minute=0)
    (delivery_id,) = enqueue_due(reminder)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, reminder + timedelta(minutes=15))

    moved_at = MORNING.replace(hour=8, minute=0)
    monkeypatch.setattr(timezone, "now", lambda: moved_at)
    correct_location(
        Platform(site_free.operator),
        region.pk,
        expected_revision=1,
        latitude=39.1,
        longitude=35,
        reason="Correct the plant location.",
    )
    region.refresh_from_db()
    assert (region.status, region.revision, region.approved_binding_id, approvals.get()) == (
        RegionStatus.PENDING,
        2,
        None,
        (None, None),
    )
    assert job.pk in pending_method_job_ids(moved_at)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.STALE, "region_changed")
    delivered = process_notification(delivery_id, moved_at)
    assert not delivered
    delivery.refresh_from_db()
    assert delivery.region_revision == 1
    assert (delivery.status, delivery.last_error) == ("skipped", "schedule_or_authority_changed")
    assert delivery.transmit_started_at is None

    next_approval = moved_at + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: next_approval)
    reapproval = approve_without_site(site_free)
    assert reapproval.status_code == 302
    assert approvals.get() == (2, next_approval)


def test_a_plant_cannot_gain_its_first_provider_site(site_free: SiteFree) -> None:
    account = ProviderAccount.objects.create(provider="fixture", external_account_id="existing")

    with pytest.raises(ConflictError) as refusal:
        configure_binding(
            site_free.operator,
            site_free.region.pk,
            provider_account_id=account.pk,
            site_id="resource",
            capacity_kw=1000,
            capacity_semantics_verified=True,
        )

    assert (refusal.value.code, str(refusal.value.message)) == (
        ErrorCode.CONFLICT,
        str(SETUP_CHANGED),
    )
    assert not SiteBinding.objects.filter(region=site_free.region).exists()
    assert not AuditEvent.objects.filter(
        region=site_free.region, action=AuditAction.BINDING_CONFIGURED
    ).exists()


def test_a_replacement_site_reopens_a_plant_approved_after_a_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    region = system.region
    correct_location(
        Platform(system.admin),
        region.pk,
        expected_revision=region.revision,
        latitude=41,
        longitude=29,
    )
    approval = approve_region(
        system.admin, region.pk, None, timezone.now(), verified_market_code=False
    )
    assert approval.changed
    assert approval.job is None

    replacement = configure_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id="replacement",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )

    region.refresh_from_db()
    assert (region.status, region.revision, replacement.region_revision) == (
        RegionStatus.PENDING,
        3,
        3,
    )
    assert region.approved_at is None
    assert region.approved_revision is None
    assert region.approved_binding_id is None
    assert plant.configurations.get(revision=2).binding_id is None


def test_the_api_schema_has_no_provider_edit_block() -> None:
    schema = Path("web/openapi.json").read_text(encoding="utf-8")
    assert "connection_unavailable" not in schema


def test_approved_plant_can_save_technical_details_and_connect_metering(
    site_free: SiteFree,
) -> None:
    response = approve_without_site(site_free)
    assert response.status_code == 302, response.context["action_form"].errors
    site_free.region.refresh_from_db()
    assert plant_edit_block(site_free.region) is None

    assert PROVIDER_PLANT.eic is not None
    start = declared_start(site_free.plant) - timedelta(days=1)
    plant = revise_plant(
        Member(site_free.member),
        site_free.tenant.pk,
        site_free.region.pk,
        site_free.plant.pk,
        PlantParameters(
            production_start=start,
            name=site_free.plant.name,
        ),
    )
    propose_code(
        Member(site_free.member),
        site_free.tenant.pk,
        site_free.region.pk,
        plant.pk,
        code=PROVIDER_PLANT.eic,
        from_creation=True,
    )
    configuration = plant.configurations.get(revision=2)
    assert (
        configuration.region_revision,
        configuration.latitude,
        configuration.longitude,
        configuration.timezone,
        configuration.production_start,
    ) == (1, 39, 35, "Europe/Istanbul", start)
    assert configuration.binding_id is None

    metering = FixtureClient()
    verify_queued_meter(plant, site_free.operator, metering)
    connection = EpiasConnection.objects.get(plant=plant)
    assert connection.enabled
    assert metering.calls == 1
    assert list(
        EpiasCollectionJob.objects.filter(connection=connection).values_list(
            "target_date", flat=True
        )
    ) == [start]
