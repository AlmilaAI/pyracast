from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.accounts.fairness import advance_turn
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import OutboundMail, OutboundMailKind, ServiceCursor, Tenant
from pyracast.accounts.operations import set_workspace_designation
from pyracast.errors import ConflictError, ForbiddenError
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import RestoreHold
from pyracast.hosted_weather.models import WeatherFeed, WeatherPointSpend, WeatherPurchaseAttempt
from pyracast.mail.send import send
from pyracast.metering import official_schedules
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import PLAN
from pyracast.metering.models import OfficialScheduleJob
from pyracast.metering.official_schedule_runtime import claim_official_schedule
from pyracast.method_forecasts import fetching
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_feeds import (
    PointFields,
    new_feed,
    ordinary_qualifying_point_exists,
)
from pyracast.notifications import jobs, runtime
from pyracast.notifications.mail import render_message
from pyracast.notifications.management.commands import preview_forecast_email
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.outbox import publish_due_mail, send_outbound_mail
from pyracast.notifications.preparation import compose
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import ModelSeries
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from tests.support.api import verified_admin
from tests.support.concurrency import row_locked_elsewhere
from tests.support.domain import NOW, System
from tests.support.lock_order import lock_order
from tests.support.method_email import method_email as method_email
from tests.support.method_issues import enroll, fake_version, neutral_plant, pending_slot
from tests.support.morning import (
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    WINDOW,
    Morning,
    hold_run,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.support.notifications import SLOT, attached_sheet, candidates, ready
from tests.support.ob4 import APPROVED_AT, SiteFree, approve_without_site
from tests.support.ob4 import site_free as site_free
from tests.support.official_schedule_jobs import (
    MOVED_UNIT,
    TODAY,
    UNIT,
    JobProvider,
    manual_mapping,
)
from tests.support.plant_operations import make_plant
from tests.support.weather_loads import AS_OF, WeatherScenario, weather_feed
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
ADDRESS = "operator@example.com"


def test_designation_cancels_the_reserved_purchase_at_the_transport_boundary(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    for member in Member:
        if member != ICON:
            hold_run(member, gate_run(member, REFERENCE), REFERENCE - TICK)
    morning.cycle(WINDOW[-1] + TICK, deliver=False)

    def intervene(*args: Any, **kwargs: Any) -> ModelSeries:
        assert WeatherPurchaseAttempt.objects.get().status == "reserved"
        set_workspace_designation(
            Platform(morning.system.admin),
            morning.system.tenant.pk,
            is_internal=True,
            expected_revision=1,
        )
        return fetch_run(*args, **kwargs)

    morning.monkeypatch.setattr(fetching, "fetch_run", intervene)
    deliver_method_issue(morning.job().pk)
    assert not morning.received
    assert WeatherPurchaseAttempt.objects.get().status == "cancelled_unsent"


def test_a_shared_internal_reader_preserves_ordinary_inputs_weather_cost_and_mail(
    morning: Morning,
) -> None:
    from pyracast.method_forecasts.inputs import prepare_recorded_issue, recorded_inputs_match
    from pyracast.method_forecasts.operator import store_facts
    from pyracast.trash import RETENTION, purge_expired, trash_region
    from tests.support.workspace_isolation import database_fingerprint, rows_as_json

    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 4
    rows = list(morning.rows().values_list("inputs", "payloads"))
    assert len(rows) == 3
    when = REFERENCE + 20 * MINUTE
    morning.cycle(when)
    delivery = NotificationDelivery.objects.get(
        schedule__region_id=morning.system.region.pk, scheduled_for=when
    )

    def rendered() -> tuple[object, ...]:
        delivery.refresh_from_db()
        content = compose(delivery, when).context
        message = render_message(delivery, content, prepared_at=when, stale=False)
        return (
            message.subject,
            message.body,
            message.alternatives,
            list(attached_sheet(message).values),
            candidates(delivery),
        )

    before = rendered()
    ordinary = database_fingerprint()

    def unchanged() -> None:
        assert len(morning.received) == 4
        assert list(morning.rows().values_list("inputs", "payloads")) == rows
        for issue in morning.rows():
            assert recorded_inputs_match(issue, prepare_recorded_issue(issue))
        assert rendered() == before
        after = database_fingerprint()
        assert {key: after[key] for key in ordinary} == ordinary

    with morning.monkeypatch.context() as clock:
        system, peer = neutral_plant(clock, label="internal")
        facts = enroll(system, peer, clock, at=REFERENCE - timedelta(days=4))
    Tenant.objects.filter(pk=peer.region.tenant_id).update(is_internal=True)
    job = pending_slot(peer, REFERENCE)
    deliver_method_issue(job.pk)
    assert MethodIssue.objects.filter(plant=peer, status="issued").count() == 3
    assert (
        ServiceCursor.objects.get(
            scope="method:internal", workspace_id=system.tenant.pk
        ).last_item_id
        == peer.pk
    )
    unchanged()

    sentinel = f"survey-{uuid4().hex}"
    corrected = store_facts(
        system.admin,
        peer,
        facts.altitude_m + 1,
        facts.history_from,
        sentinel,
        expected_revision=facts.revision,
        region_revision=peer.region.revision,
    )
    assert corrected.revision == 2
    assert sentinel in str(rows_as_json(frozenset(database_fingerprint().keys() - ordinary.keys())))
    unchanged()
    trash_region(WorkspaceMember(system.member), system.tenant.pk, peer.region_id)
    assert purge_expired(when + RETENTION) == {"regions": 1, "plants": 1}
    assert not Plant.objects.filter(pk=peer.pk).exists()
    assert not MethodIssue.objects.filter(plant=peer).exists()
    unchanged()
    assert sentinel not in str(rows_as_json(frozenset(database_fingerprint())))


def test_only_ordinary_qualifying_plants_require_continuity(weather: WeatherScenario) -> None:
    plant = weather.plant()
    feed = weather_feed(plant)
    assert ordinary_qualifying_point_exists(feed, AS_OF)
    Tenant.objects.filter(pk=plant.region.tenant_id).update(is_internal=True)
    assert not ordinary_qualifying_point_exists(feed, AS_OF)
    weather.plant("Customer")
    assert ordinary_qualifying_point_exists(feed, AS_OF)


def test_an_ordinary_history_plan_displaces_a_reserved_internal_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, plant = make_plant(monkeypatch, label="a")
    b, other = make_plant(monkeypatch, label="b")
    provider = JobProvider()
    provider.known_units = (UNIT, MOVED_UNIT)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    first_map = manual_mapping(a, plant)
    peer_map = manual_mapping(b, other, MOVED_UNIT)
    Tenant.objects.filter(pk=a.tenant.pk).update(is_internal=True)
    urgent = OfficialScheduleJob.objects.create(
        mapping=first_map,
        target_date=TODAY,
        available_at=NOW,
        retry_until=NOW + timedelta(minutes=5),
    )
    assert reserve(NOW) == (PLAN, urgent.pk)
    history = OfficialScheduleJob.objects.create(
        mapping=peer_map, target_date=TODAY - timedelta(days=3), available_at=NOW
    )
    assert not claim_official_schedule(urgent.pk, NOW)
    assert not ServiceCursor.objects.exists()
    assert reserve(NOW) == (PLAN, history.pk)


def test_approval_already_queued_is_suppressed_after_designation(site_free: SiteFree) -> None:
    with lock_order() as order:
        assert approve_without_site(site_free).status_code == 302
    assert order.late == []
    assert [locks[:2] for locks in order.row_locks if "regions_region" in locks] == [
        ["accounts_tenant", "regions_region"]
    ]
    event = OutboundMail.objects.get(kind=OutboundMailKind.PLANT_APPROVED)
    published: list[int] = []
    assert publish_due_mail(published.append, APPROVED_AT) == 1
    assert published == [event.pk]
    Tenant.objects.filter(pk=site_free.region.tenant_id).update(is_internal=True)
    with lock_order() as order:
        assert not send_outbound_mail(event.pk, APPROVED_AT)
    assert order.late == []
    assert order.row_locks == [
        ["accounts_tenant", "notifications_outboundmail"],
        [
            "account_emailaddress",
            "auth_user",
            "accounts_tenant",
            "regions_region",
            "plants_plant",
            "notifications_outboundmail",
        ],
    ]
    event.refresh_from_db()
    assert event.last_error == "recipient_unavailable"
    assert not mail.outbox


def test_demotion_before_transmission_removes_the_last_authorized_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    delivery = ready((ADDRESS,))
    _, actor = verified_admin()
    EmailAddress.objects.create(user=actor, email=ADDRESS, primary=True, verified=True)
    Tenant.objects.filter(pk=delivery.schedule.region.tenant_id).update(is_internal=True)

    def demote(*args: Any, **kwargs: Any) -> None:
        actor.is_superuser = False
        actor.save(update_fields=["is_superuser"])
        send(*args, **kwargs)

    monkeypatch.setattr(jobs, "send", demote)
    assert not jobs.process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "skipped"
    assert delivery.transmit_started_at is None
    assert not mail.outbox


def test_preview_rechecks_platform_authority_at_transmission(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _, _ = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    EmailAddress.objects.create(user=system.admin, email=ADDRESS, primary=True, verified=True)

    def demote(*args: Any, **kwargs: Any) -> None:
        system.admin.is_superuser = False
        system.admin.save(update_fields=["is_superuser"])
        send(*args, **kwargs)

    monkeypatch.setattr(preview_forecast_email, "send", demote)
    with pytest.raises(CommandError, match="platform administrator"):
        call_command(
            preview_forecast_email.Command(),
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            "--to",
            ADDRESS,
        )
    assert not mail.outbox


def test_a_thousand_points_still_require_only_a_bounded_locked_probe(
    weather: WeatherScenario,
) -> None:
    points = [
        PointFields(latitude=Decimal("39"), longitude=Decimal(i) / 100, mode=Mode.PAID)
        for i in range(1000)
    ]
    WeatherPointSpend.objects.bulk_create([WeatherPointSpend(**point) for point in points])
    feeds = WeatherFeed.objects.bulk_create(
        [new_feed(point, "Europe/Istanbul", AS_OF) for point in points]
    )
    with (
        row_locked_elsewhere(WeatherFeed, feeds[0].pk),
        CaptureQueriesContext(connection) as queries,
    ):
        assert [m.args[0] for m in weather.publish()] == [feeds[1].pk]
    selects = [q["sql"] for q in queries if "hosted_weather_weatherfeed" in q["sql"]]
    assert sum("SKIP LOCKED" in sql for sql in selects) == 2
    assert any("LIMIT 5" in sql for sql in selects)
    WeatherFeed.objects.filter(pk=feeds[1].pk).update(dispatched_at=None)
    assert [m.args[0] for m in weather.publish()] == [feeds[0].pk]


def test_a_locked_market_leader_leaves_the_permit_available_to_its_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    jobs = [
        OfficialScheduleJob.objects.create(
            mapping=mapping,
            target_date=TODAY - timedelta(days=i),
            available_at=NOW,
            retry_until=NOW + timedelta(minutes=15),
        )
        for i in range(2)
    ]
    with row_locked_elsewhere(OfficialScheduleJob, jobs[0].pk):
        assert reserve(NOW, PLAN) == (PLAN, jobs[1].pk)
        assert claim_official_schedule(jobs[1].pk, NOW)
    assert ServiceCursor.objects.get(workspace_id=0).ordinary_claims == 1


def test_restored_actor_messages_cannot_bypass_the_archive_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: SLOT))
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    reminder = ready()
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "archived@example.com",
        language="en",
        code="123456",
        now=SLOT,
        expires_at=SLOT + timedelta(minutes=5),
    )
    archived = OutboundMail.objects.get(kind=OutboundMailKind.LOGIN_CODE)
    RestoreHold.objects.create(
        archive="archive",
        recovery=uuid4(),
        held_since=SLOT,
        restored_at=SLOT,
        archive_last_mail_id=archived.pk,
    )
    runtime.deliver_outbound_mail(archived.pk)
    runtime.deliver_notification(reminder.pk)
    assert not mail.outbox
    reminder.refresh_from_db()
    assert reminder.attempts == 0


def test_designation_rechecks_the_actor_and_the_revision_and_ignores_a_noop(
    weather: WeatherScenario,
) -> None:
    tenant = weather.plant().region.tenant
    access = Platform(weather.admin)
    assert not set_workspace_designation(
        access, tenant.pk, is_internal=False, expected_revision=1
    ).changed
    assert set_workspace_designation(
        access, tenant.pk, is_internal=True, expected_revision=1
    ).changed
    with pytest.raises(ConflictError):
        set_workspace_designation(access, tenant.pk, is_internal=False, expected_revision=1)
    type(weather.admin).objects.filter(pk=weather.admin.pk).update(is_staff=False)
    with pytest.raises(ForbiddenError):
        set_workspace_designation(access, tenant.pk, is_internal=False, expected_revision=2)
    tenant.refresh_from_db()
    assert tenant.is_internal
    assert tenant.designation_revision == 2


def test_rollback_returns_both_the_workspace_and_plant_turn(weather: WeatherScenario) -> None:
    plant = weather.plant()
    with transaction.atomic():
        advance_turn(
            "method:internal",
            workspace_id=plant.region.tenant_id,
            item_id=plant.pk,
            is_internal=True,
            now=AS_OF,
        )
        assert ServiceCursor.objects.filter(scope="method:internal").count() == 2
        transaction.set_rollback(True)
    assert not ServiceCursor.objects.filter(scope="method:internal").exists()


def test_ordinary_work_displaces_internal_claims_in_secondary_lanes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecasts.jobs.claim import claim
    from pyracast.forecasts.jobs.ready import pending_job_ids
    from pyracast.forecasts.models import CollectionJob
    from pyracast.incidents.detection_state import DetectionDataStatus, OutageDetectionScan
    from pyracast.method_forecasts import outage_runtime, outage_shadow_runtime
    from pyracast.method_forecasts.models import OutageShadowSample
    from pyracast.plants import training
    from pyracast.plants.models import CalibrationRun

    internal = make_plant(monkeypatch, label="private")
    ordinary = make_plant(monkeypatch, label="customer")
    Tenant.objects.filter(pk=internal[0].tenant.pk).update(is_internal=True)
    for system, plant in (internal, ordinary):
        assert CollectionJob.objects.filter(binding=system.binding, scheduled_for=NOW).exists()
        CalibrationRun.objects.create(
            plant=plant,
            configuration=plant.current_configuration,
            binding=system.binding,
            requested_by=system.member,
            window_start=NOW.date() - timedelta(days=1),
            window_end=NOW.date() - timedelta(days=1),
            cutoff_at=NOW,
        )
        OutageDetectionScan.objects.create(
            plant=plant,
            configuration=plant.current_configuration,
            next_scan_at=NOW,
            data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        )
        OutageShadowSample.objects.create(
            plant=plant,
            target_date=NOW.date() - timedelta(days=3),
            next_attempt_at=NOW,
            reserved_until=NOW + timedelta(seconds=1) if plant == internal[1] else None,
        )
    system, plant = internal
    private = CollectionJob.objects.get(binding=system.binding, scheduled_for=NOW)
    assert private.pk not in pending_job_ids(NOW)
    assert not claim(private.pk, NOW)
    assert training.pending_calibration_ids(NOW) == [
        CalibrationRun.objects.get(plant=ordinary[1]).pk
    ]
    assert not training.run_calibration(CalibrationRun.objects.get(plant=plant).pk, NOW)
    scan = OutageDetectionScan.objects.get(plant=plant)
    assert outage_runtime._claim(scan.pk, NOW) is None
    sample = OutageShadowSample.objects.get(plant=plant)
    assert outage_shadow_runtime._claim(sample.pk, NOW) is None
    sample.refresh_from_db()
    assert sample.attempts == 0
    assert sample.reserved_until is None


def test_a_security_code_displaces_internal_notices_and_reminders_at_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Member as WorkspaceMember
    from pyracast.accounts.invitations import invite_workspace_member
    from pyracast.accounts.models import Membership

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    reminder = ready()
    member = Membership.objects.get(role="admin")
    invitation = invite_workspace_member(
        WorkspaceMember(member.user), member.tenant_id, "guest@example.com"
    )
    notice = OutboundMail.objects.get(invitation=invitation)
    Tenant.objects.filter(pk=member.tenant_id).update(is_internal=True)
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "login@example.com",
        language="en",
        code="123456",
        now=SLOT,
        expires_at=SLOT + timedelta(minutes=5),
    )
    assert not jobs.pending_notification_ids(SLOT)
    assert not send_outbound_mail(notice.pk, SLOT)
    assert not jobs.process_notification(reminder.pk, SLOT)
    notice.refresh_from_db()
    reminder.refresh_from_db()
    assert notice.attempts == reminder.attempts == 0
    assert not mail.outbox


def test_an_internal_import_rechecks_ordinary_demand_at_reservation_and_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import Client

    from pyracast.forecasts.models import CollectionJob
    from pyracast.method_forecasts.background_admission import admit_production_import
    from pyracast.method_forecasts.background_candidates import (
        ranked_background_candidates,
        reserve_background_candidate,
    )
    from pyracast.plants.models import ProductionImportJob
    from pyracast.plants.production_import_runtime import claim_import

    def upload(label: str, *, internal: bool) -> ProductionImportJob:
        system, plant = make_plant(monkeypatch, label=label)
        Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=internal)
        CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
        client = Client()
        client.force_login(system.member)
        url = (
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
            f"plants/{plant.pk}/production/imports/"
        )
        data = b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"
        assert (
            client.post(url, {"file": SimpleUploadedFile("history.csv", data)}).status_code == 201
        )
        return ProductionImportJob.objects.get(plant=plant)

    internal = upload("internal", internal=True)
    candidate = next(ranked_background_candidates(NOW))
    assert candidate.job_id == internal.pk
    assert admit_production_import(internal.pk, NOW)
    ordinary = upload("ordinary", internal=False)
    with transaction.atomic():
        assert not reserve_background_candidate(candidate, NOW)
    assert claim_import(internal.pk, admit_production_import) is None
    assert next(ranked_background_candidates(NOW)).job_id == ordinary.pk
    assert claim_import(ordinary.pk, admit_production_import)
    assert ServiceCursor.objects.get(workspace_id=0).ordinary_claims == 1


def test_ready_weather_blocks_internal_background_work_only_when_allowed(
    weather: WeatherScenario,
) -> None:
    from django.core.files.uploadedfile import SimpleUploadedFile

    from pyracast.accounts.models import Membership
    from pyracast.background.deadlines import DISPATCH_RESERVATION
    from pyracast.method_forecasts.background_admission import BackgroundKind, ready_weather
    from pyracast.method_forecasts.background_candidates import (
        ranked_background_candidates,
        reserve_background_candidate,
    )
    from pyracast.orchestration.kinds import PRODUCTION_IMPORT, WEATHER_FEED
    from pyracast.plants.models import ProductionImportJob, ProductionImportJobStatus
    from pyracast.plants.production_import_jobs import upload
    from tests.support.approvals import approve_region
    from tests.support.weather_accounts import seed_calls
    from tests.support.weather_loads import SECOND

    internal = weather.plant("Internal", approved=False)
    set_workspace_designation(
        Platform(weather.admin),
        internal.region.tenant_id,
        is_internal=True,
        expected_revision=1,
    )
    approve_region(weather.admin, internal.region_id, None, AS_OF, verified_market_code=False)
    internal.refresh_from_db()
    assert not WeatherFeed.objects.exists()

    member = Membership.objects.get(tenant_id=internal.region.tenant_id).user
    job, created = upload(
        WorkspaceMember(member),
        internal.region.tenant_id,
        internal.region_id,
        internal.pk,
        SimpleUploadedFile("history.csv", b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"),
    )
    assert created
    assert isinstance(job, ProductionImportJob)
    (candidate,) = ranked_background_candidates(AS_OF)
    assert (candidate.kind, candidate.job_id) == (BackgroundKind.PRODUCTION_IMPORT, job.pk)

    ordinary = weather.plant()
    feed = weather.feeds(ordinary).get()
    assert ready_weather(AS_OF).filter(pk=feed.pk).exists()
    with transaction.atomic():
        assert not reserve_background_candidate(candidate, AS_OF)
    weather.actors[PRODUCTION_IMPORT.actor](job.pk)
    job.refresh_from_db()
    assert (job.status, job.dispatched_at) == (ProductionImportJobStatus.UPLOADED, None)
    assert not ServiceCursor.objects.exists()

    published = weather.publish()
    assert [(m.actor_name, tuple(m.args)) for m in published] == [(WEATHER_FEED.actor, (feed.pk,))]
    job.refresh_from_db()
    assert job.dispatched_at is None

    weather.clock.advance(DISPATCH_RESERVATION + SECOND)
    weather.limits(1, 1)
    seed_calls(weather.clock.now.date(), 1)
    assert ready_weather(weather.clock.now).filter(pk=feed.pk).exists()

    published = weather.publish()
    assert [(m.actor_name, tuple(m.args)) for m in published] == [
        (PRODUCTION_IMPORT.actor, (job.pk,))
    ]
    weather.actors[PRODUCTION_IMPORT.actor](job.pk)
    job.refresh_from_db()
    internal.refresh_from_db()
    assert (job.status, job.reviewed_at) == (ProductionImportJobStatus.REVIEW, weather.clock.now)
    assert internal.last_background_served_at == weather.clock.now
    assert (
        ServiceCursor.objects.get(
            scope="production_import:internal", workspace_id=internal.region.tenant_id
        ).last_item_id
        == internal.pk
    )
    assert weather.requests == []


def test_an_internal_retrospective_waits_for_a_live_point_opportunity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecasts.models import CollectionJob
    from pyracast.method_forecasts.background_admission import BackgroundKind, may_claim_background
    from pyracast.method_forecasts.background_candidates import ranked_background_candidates
    from pyracast.method_forecasts.retrospective import start_retrospective
    from tests.support import retrospective
    from tests.support.method_issues import capacity_of

    system, plant, facts = retrospective.retrospective_plant(monkeypatch)
    then = retrospective.NOW
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    request = start_retrospective(
        system.admin,
        plant.region_id,
        retrospective.DAY,
        retrospective.DAY,
        retrospective.TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(plant).pk,
        now=then,
    )
    assert [item.job_id for item in ranked_background_candidates(then)] == [request.units.get().pk]
    Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=True)
    (item,) = list(ranked_background_candidates(then))
    assert item.kind == BackgroundKind.PAST_DAY
    assert request.units.filter(pk=item.job_id).exists()
    assert not may_claim_background(
        then, item.kind, item.job_id, extra_live_due=lambda start, end: start <= then <= end
    )
    assert may_claim_background(then, item.kind, item.job_id, extra_live_due=lambda *_: False)


def test_workspaces_list_and_operations_show_claims_after_a_noop(weather: WeatherScenario) -> None:
    from pyracast.plants.approval import declarations
    from pyracast.platform_admin.weather_history import approval_estimate

    plant = weather.plant()
    other = weather.plant("Other", approved=False)
    tid = other.region.tenant_id
    Tenant.objects.filter(pk=tid).update(is_internal=True)
    quote = approval_estimate(declarations(other.region_id), AS_OF)
    assert quote
    assert "already active" in quote.notice
    path = f"/admin/workspaces/{tid}/designation/"
    response = weather.client.post(path, {"is_internal": "1", "expected_revision": 1}, follow=True)
    assert b"Workspace type is already Internal" in response.content
    assert b"Other" not in weather.client.get("/admin/workspaces/?type=ordinary").content
    assert b"Internal workspaces" in weather.client.get("/admin/workspaces/").content
    with transaction.atomic():
        advance_turn(
            "method:ordinary",
            workspace_id=plant.region.tenant_id,
            item_id=plant.pk,
            is_internal=False,
            now=AS_OF,
        )
    assert (
        b"Claimed turns"
        in weather.client.get("/admin/operations/?issue=overdue_method_jobs").content
    )


def test_an_exhausted_probe_budget_leaves_no_market_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import MarketAccount
    from tests.support.concurrency import behind_open_transaction

    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    jobs = [
        OfficialScheduleJob.objects.create(
            mapping=mapping,
            target_date=TODAY - timedelta(days=i),
            available_at=NOW,
            retry_until=NOW + timedelta(minutes=20),
        )
        for i in range(5)
    ]
    _, selection = behind_open_transaction(
        lambda: list(OfficialScheduleJob.objects.select_for_update()),
        lambda: reserve(NOW),
        expect_waiter="returns",
    )
    assert selection is None
    assert MarketAccount.objects.get().reserved_until is None
    assert reserve(NOW) == (PLAN, jobs[0].pk)
    with row_locked_elsewhere(OfficialScheduleJob, jobs[0].pk):
        assert claim_official_schedule(jobs[0].pk, NOW) is None
    assert MarketAccount.objects.get().reserved_until is None
    assert not ServiceCursor.objects.exists()


def test_designation_after_lease_blocks_the_first_purchase(morning: Morning) -> None:
    from pyracast.method_forecasts.fetching import Fetches, RunCheck

    morning_version(morning)
    morning.hold_previous()
    morning.cycle(REFERENCE + TICK, deliver=False)
    original = Fetches.run

    def designate(fetches: Fetches) -> tuple[RunCheck, ...]:
        set_workspace_designation(
            Platform(morning.system.admin),
            morning.system.tenant.pk,
            is_internal=True,
            expected_revision=1,
        )
        return original(fetches)

    morning.monkeypatch.setattr(Fetches, "run", designate)
    deliver_method_issue(morning.job().pk)
    assert not WeatherPurchaseAttempt.objects.exists()
    assert not morning.received


def test_ordinary_alarm_drilldown_excludes_an_internal_overdue_job(
    weather: WeatherScenario,
) -> None:
    from pyracast.orchestration.delivery_health import Window, check, listed

    private = weather.plant()
    ordinary = weather.plant("Other")
    Tenant.objects.filter(pk=private.region.tenant_id).update(is_internal=True)
    for plant in (private, ordinary):
        pending_slot(plant, REFERENCE)
    window = Window(REFERENCE + timedelta(hours=1), timedelta(minutes=1))
    assert list(listed(check("overdue_method_jobs"), window).values_list("pk", flat=True)) == [
        ordinary.region_id
    ]


def test_operations_can_show_claims_from_a_new_lane(weather: WeatherScenario) -> None:
    ServiceCursor.objects.create(scope="future_lane:ordinary", ordinary_claims=1, updated_at=AS_OF)
    assert b"future_lane" in weather.client.get("/admin/operations/").content
