import re
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from html import unescape
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.conf import LazySettings
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import QuerySet
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation

from pyracast import trash
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import OutboundMail, OutboundMailKind, Tenant
from pyracast.errors import ConflictError, ForbiddenError
from pyracast.method_forecasts.models import (
    MethodCheck,
    MethodSlotJob,
    RetrospectiveRequest,
    RetrospectiveUnit,
)
from pyracast.method_forecasts.retrospective_runtime import UnitScope
from pyracast.method_forecasts.runtime import Scope, deliver_method_issue
from pyracast.method_forecasts.scheduler import _schedule_enrolled
from pyracast.notifications.models import DeliveryRecipient, NotificationDelivery, ReminderSchedule
from pyracast.notifications.retention import trim_rendered_mail
from pyracast.notifications.scheduler import enqueue_due
from pyracast.outreach.models import (
    Comparison,
    OutreachKind,
    OutreachMail,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
)
from pyracast.plant_reset import last_reset, reset_plant
from pyracast.plants.models import MethodIssue, Plant, ProductionObservation
from pyracast.plants.production_import_jobs import lock_job, upload
from pyracast.regions.models import Region, RegionStatus
from tests.support.api import expired_admin, verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, make_system
from tests.support.metering import connected
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import (
    LIVE_SLOT,
    capacity_of,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.notifications import SLOT
from tests.support.offers import sent_offer
from tests.support.trash_operations import PURGED, revised_observation
from tests.support.updated_forecast_mail import MINUTE, Morning, lowered_version, mail_plant
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)
# Purged with a plant that is deleted, kept when a plant is only emptied.
KEPT = frozenset(
    {
        "incidents.PriceStopSetting",
        "links.Device",
        "links.DeviceDay",
        "links.HourUse",
        "links.LinkedHour",
        "links.SourceAccount",
        "links.SourceGrant",
        "links.SourceInvite",
        "links.SourceReply",
        "metering.EicVerification",
        "metering.EpiasConnection",
        "metering.EpiasConnectionRevision",
        "metering.EpiasMeterEvidence",
        "metering.MeterSubscription",
        "metering.OfficialInput",
        "metering.OfficialScheduleBasis",
        "metering.OfficialScheduleHour",
        "metering.OfficialScheduleJob",
        "metering.OfficialScheduleMapping",
        "metering.OfficialScheduleSnapshot",
        "metering.OfficialScheduleUnit",
        "metering.OfficialSubscription",
        "metering.PlantCodeProposal",
        "metering.ScheduleDiscoveryJob",
        "metering.ScheduleKnowledge",
        "metering.ScheduleReceipt",
        "metering.ScheduleState",
        "notifications.ReminderMemberRole",
        "notifications.ReminderRecipient",
        "notifications.ReminderRecipientTie",
        "notifications.ReminderSchedule",
        "outreach.LastMailDay",
        "plants.Plant",
        "plants.PlantCapacity",
        "plants.PlantCapacityArray",
        "plants.PlantCapacityRow",
        "plants.PlantCapacityStation",
        "plants.PlantConfiguration",
        "plants.PlantEvent",
        "plants.PlantFactsValidity",
        "plants.PlantMethodFacts",
        "plants.PlantRegime",
        "plants.PlantRegimeEvidence",
        "plants.PlantRegimeRow",
        "plants.PlantSubmission",
        "plants.WithdrawalIssueImpact",
        "regions.AuditEvent",
        "regions.Region",
        "regions.RegionLocationChangeRequest",
    }
)


def rows() -> set[tuple[str, object]]:
    return {
        (model._meta.label, pk)
        for model in apps.get_models()
        for pk in model._base_manager.values_list("pk", flat=True)
    }


def make_internal(plant: Plant, *, internal: bool = True) -> Plant:
    Tenant.objects.filter(region__plant=plant).update(is_internal=internal)
    return Plant.objects.select_related("region__tenant").get(pk=plant.pk)


def filled(m: Morning) -> Plant:
    """Production with a correction, an outage and a mailed forecast with a later version."""
    member = m.system.member
    EmailAddress.objects.create(user=member, email=f"{member}@example.com", verified=True)
    m.configure(NOW, addresses=(f"{member}@example.com",))
    lowered_version(m.publish(SLOT - 20 * MINUTE), SLOT - 10 * MINUTE)
    m.sent()
    m.outage(SLOT + HOUR)
    plant = make_internal(m.facts.plant)
    revised_observation(m.system, plant, 1)
    return plant


def reset(plant: Plant, operator: User) -> bool:
    return reset_plant(Platform(operator), plant, last_reset(plant))


def test_a_reset_empties_one_plant_and_leaves_every_other_row(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = filled(morning)
    before = rows()
    other = filled(mail_plant(monkeypatch, label="other"))
    others = rows() - before

    assert reset(plant, morning.system.admin)

    after = rows()
    assert others <= after
    gone = {label for label, _ in before - after}
    assert gone == {
        "incidents.IncidentRevision",
        "incidents.PlantIncident",
        "method_forecasts.MethodSlotJob",
        "notifications.DeliveryRecipient",
        "notifications.NotificationDelivery",
        "plants.ForecastUpdateState",
        "plants.MethodIssue",
        "plants.MethodIssueVersion",
        "plants.ProductionObservation",
    }
    assert {row for row in before & after if row[0] in gone} == set()
    assert {label for label, _ in after - before - others} == {"admin.LogEntry"}
    plant.refresh_from_db()
    assert plant.forecast_updates_dirty_since is None
    assert plant.forecast_incident_revision_id is None
    (entry,) = LogEntry.objects.all()
    assert (entry.user, entry.object_id) == (morning.system.admin, str(plant.pk))
    assert entry.change_message == (
        "Emptied test plant: 1 production values, 0 files, 1 outages, 1 forecast days, "
        "1 forecast emails deleted."
    )
    assert MethodIssue.objects.filter(plant=other).exists()


def test_every_purged_model_is_either_emptied_or_kept_on_purpose(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = make_internal(morning.facts.plant)
    emptied: set[str] = set()
    delete = trash._delete

    def recorded(queryset: QuerySet[Any], budget: trash._Budget) -> None:
        emptied.add(queryset.model._meta.label)
        delete(queryset, budget)

    monkeypatch.setattr(trash, "_delete", recorded)

    assert reset(plant, morning.system.admin)

    assert emptied == PURGED - KEPT


def test_an_interrupted_reset_leaves_everything(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = filled(morning)
    before = rows()
    delete = trash._delete

    def broken(queryset: QuerySet[Any], budget: trash._Budget) -> None:
        if queryset.model is ProductionObservation:
            raise RuntimeError
        delete(queryset, budget)

    monkeypatch.setattr(trash, "_delete", broken)

    with pytest.raises(RuntimeError):
        reset(plant, morning.system.admin)

    assert rows() == before


def test_the_second_of_two_presses_deletes_nothing(morning: Morning) -> None:
    plant = filled(morning)
    seen, access = last_reset(plant), Platform(morning.system.admin)

    def press() -> bool:
        return reset_plant(access, plant, seen)

    assert behind_open_transaction(press, press, expect_waiter="blocks") == (True, False)
    assert LogEntry.objects.count() == 1


def test_a_running_calculation_stores_nothing_and_the_planner_starts_the_day_again(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    recorded_access(monkeypatch, settings)
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: LIVE_SLOT)
    done: list[bool] = []

    def once() -> None:
        if not done:
            done.append(reset(make_internal(plant), system.admin))

    fake_version(monkeypatch, before_return=once)
    first = pending_slot(plant)

    deliver_method_issue(first.pk)

    assert done == [True]
    for model in (MethodIssue, MethodCheck, MethodSlotJob):
        assert not model.objects.exists()

    _schedule_enrolled(LIVE_SLOT)
    (again,) = MethodSlotJob.objects.filter(plant=plant)
    assert (again.slot_at, again.status) == (first.slot_at, "pending")
    deliver_method_issue(again.pk)
    assert MethodIssue.objects.filter(plant=plant, status="issued").count() == 3


def _import_job(m: Morning) -> Callable[[], object]:
    job, _ = upload(
        Member(m.system.member),
        m.system.tenant.pk,
        m.system.region.pk,
        m.facts.plant_id,
        SimpleUploadedFile("meter.csv", b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"),
    )
    return partial(lock_job, job.pk)


def _morning_job(m: Morning) -> Callable[[], object]:
    job = MethodSlotJob.objects.get(plant=m.facts.plant)
    return Scope(job.pk, job.plant_id, m.system.region.pk, m.system.tenant.pk).lock


def _past_day(m: Morning) -> Callable[[], object]:
    day = LIVE_SLOT.date()
    request = RetrospectiveRequest.objects.create(
        plant=m.facts.plant,
        facts=m.facts,
        capacity=capacity_of(m.facts.plant),
        actor=m.system.admin,
        origin="manual",
        first_day=day,
        last_day=day,
        times=["08:40"],
        created_at=LIVE_SLOT,
    )
    unit = RetrospectiveUnit.objects.create(
        request=request, target_date=day, slot_at=LIVE_SLOT - 24 * HOUR, available_at=LIVE_SLOT
    )
    place = m.system.region
    return UnitScope(unit.pk, request.pk, m.facts.plant_id, place.pk, m.system.tenant.pk).lock


@pytest.mark.parametrize("queued", [_import_job, _morning_job, _past_day])
def test_work_that_waited_for_the_reset_finds_its_row_gone(
    morning: Morning, queued: Callable[[Morning], Callable[[], object]]
) -> None:
    lock = queued(morning)
    plant = make_internal(morning.facts.plant)

    def start() -> object:
        with transaction.atomic():
            return lock()

    assert start() is not None
    press = partial(reset, plant, morning.system.admin)
    assert behind_open_transaction(press, start, expect_waiter="blocks") == (True, None)


def test_the_meter_is_read_again_from_the_shared_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant, link = connected(monkeypatch)
    plant = make_internal(plant)
    jobs = link.epiascollectionjob_set
    before = set(jobs.values_list("source_kind", "target_date"))
    old = set(jobs.values_list("pk", flat=True))
    assert before
    revised_observation(system, plant, 1)

    assert reset(plant, system.admin)

    assert set(jobs.values_list("source_kind", "target_date")) == before
    assert old.isdisjoint(jobs.values_list("pk", flat=True))
    link.refresh_from_db()
    assert link.enabled


def test_a_day_already_mailed_gets_no_second_email(morning: Morning) -> None:
    plant = filled(morning)

    assert reset(plant, morning.system.admin)

    assert ReminderSchedule.objects.get().effective_from == timezone.now()
    assert enqueue_due(timezone.now() + MINUTE) == []


def test_an_email_on_its_way_holds_the_reset_back(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = filled(morning)
    NotificationDelivery.objects.update(
        status="sending", lease_token="0" * 32, lease_expires_at=SLOT + HOUR
    )
    monkeypatch.setattr(trash, "try_lock_delivery_sender", lambda _pk: False)
    before = rows()

    with pytest.raises(ConflictError, match="is being sent"):
        reset(plant, morning.system.admin)

    assert rows() == before


def _ordinary(m: Morning) -> None:
    make_internal(m.facts.plant, internal=False)


def _suspended(m: Morning) -> None:
    Region.objects.filter(plant=m.facts.plant).update(status=RegionStatus.SUSPENDED)


def _offered(m: Morning) -> None:
    sent_offer(m.facts.plant, m.system.admin, SLOT)


def _compared(m: Morning, status: OutreachStatus = OutreachStatus.PLANNED) -> None:
    comparison = Comparison.objects.create(
        plant=m.facts.plant,
        plant_name="Site",
        first_month=NOW.date(),
        last_month=NOW.date(),
        public=False,
        statement={"blocks": []},
        table=b"hourly output",
        table_name="table.xlsx",
        created_at=NOW,
    )
    mail = OutreachMail.objects.create(
        kind=OutreachKind.COMPARISON,
        submission="0" * 32,
        tenant=m.system.tenant,
        firm_name="Firm",
        subject="Comparison",
        text="Comparison",
        html="<p>Comparison</p>",
        comparison=comparison,
        status=status,
        planned_at=None if status == OutreachStatus.DRAFT else SLOT,
        author=m.system.admin,
        created_at=NOW,
    )
    OutreachRecipient.objects.create(
        mail=mail, role=RecipientRole.TO, address="plan@santral.example"
    )


def _mailed_outside(m: Morning) -> None:
    m.configure(NOW)
    make_internal(m.facts.plant, internal=False)
    m.publish(SLOT - 20 * MINUTE)
    m.sent()
    make_internal(m.facts.plant)


def _asked_outside(m: Morning) -> None:
    enqueue_mail(
        OutboundMailKind.ZERO_PRICE_HOURS,
        "plan@santral.example",
        language="tr",
        context={"subject_id": str(m.facts.plant_id)},
        now=NOW,
        expires_at=NOW + HOUR,
    )
    OutboundMail.objects.update(status="sent", transmit_started_at=NOW, finished_at=NOW)


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        (_ordinary, "internal workspace"),
        (_suspended, "an approved plant"),
        (_offered, "an offer"),
        (_compared, "A comparison"),
        (_mailed_outside, "outside the workspace"),
        (_asked_outside, "outside the workspace"),
    ],
)
def test_a_plant_that_a_company_saw_is_not_emptied(
    morning: Morning, prepare: Callable[[Morning], None], reason: str
) -> None:
    plant = make_internal(morning.facts.plant)
    prepare(morning)
    before = rows()

    with pytest.raises(ConflictError, match=reason):
        reset(plant, morning.system.admin)

    assert rows() == before


def test_a_plant_that_emailed_an_outsider_cannot_be_reset_after_retention(morning: Morning) -> None:
    _mailed_outside(morning)
    assert DeliveryRecipient.objects.exists()
    assert trim_rendered_mail(SLOT + timedelta(days=91), 10) == 1
    assert not DeliveryRecipient.objects.exists()

    with pytest.raises(ConflictError, match="recipient addresses to check"):
        reset(morning.facts.plant, morning.system.admin)


def test_our_own_addresses_and_unsent_comparisons_hold_nothing_back(morning: Morning) -> None:
    admin = morning.system.admin
    EmailAddress.objects.create(user=admin, email="us@example.com", verified=True, primary=True)
    morning.configure(NOW, addresses=("us@example.com",))
    plant = make_internal(morning.facts.plant)
    morning.publish(SLOT - 20 * MINUTE)
    morning.sent()
    _compared(morning, OutreachStatus.DRAFT)

    assert reset(plant, admin)

    assert not NotificationDelivery.objects.exists()


def test_a_plant_in_the_recycle_bin_is_not_emptied(morning: Morning) -> None:
    plant = make_internal(morning.facts.plant)
    trash.trash_region(Member(morning.system.member), morning.system.tenant.pk, plant.region_id)
    with pytest.raises(ConflictError):
        reset(plant, morning.system.admin)
    assert MethodSlotJob.objects.filter(plant=plant).exists()


def test_only_a_platform_administrator_empties_a_plant(morning: Morning) -> None:
    plant = make_internal(morning.facts.plant)
    with pytest.raises(ForbiddenError):
        reset(plant, morning.system.member)


def _posted(client: Client, page: str, name: str) -> Any:
    shown = client.get(page).content.decode()
    seen = re.search(r'name="reset-seen_reset" value="(\d+)"', shown)
    assert seen, shown
    return client.post(
        page,
        {"action": "reset_test_data", "reset-seen_reset": seen[1], "reset-plant_name": name},
    )


def test_the_page_names_what_goes_and_asks_for_the_name(morning: Morning) -> None:
    plant = filled(morning)
    page = reverse("admin:workspace_plant", args=(plant.region_id,))
    client, _ = verified_admin()

    refused = _posted(client, page, "Another")

    assert refused.status_code == 400
    assert "Type the name exactly like this: Site" in unescape(refused.content.decode())
    assert MethodIssue.objects.filter(plant=plant).exists()

    client.cookies["django_language"] = "tr"
    with translation.override("tr"):
        shown = unescape(client.get(page, HTTP_ACCEPT_LANGUAGE="tr").content.decode())
    assert "Test verilerini sıfırla" in shown  # noqa: RUF001 -- Turkish copy.
    assert "Bu işlem geri alınamaz." in shown  # noqa: RUF001 -- Turkish copy.

    done = _posted(client, page, "Site")
    assert done.status_code == 302
    assert not MethodIssue.objects.filter(plant=plant).exists()

    client.post(
        page, {"action": "reset_test_data", "reset-seen_reset": 0, "reset-plant_name": "Site"}
    )
    assert "already emptied" in unescape(
        client.get(page, HTTP_ACCEPT_LANGUAGE="en").content.decode()
    )
    assert LogEntry.objects.count() == 1


def test_the_page_says_why_a_plant_cannot_be_emptied(morning: Morning) -> None:
    plant = make_internal(morning.facts.plant)
    _offered(morning)
    client, _ = verified_admin()
    page = reverse("admin:workspace_plant", args=(plant.region_id,))

    shown = client.get(page).content.decode()

    assert "There is an offer for this plant." in shown
    assert "reset_test_data" not in shown
    make_internal(plant, internal=False)
    assert "There is an offer for this plant." not in client.get(page).content.decode()


def test_a_plant_suspended_after_the_page_opened_says_why_it_was_not_emptied(
    morning: Morning,
) -> None:
    plant = filled(morning)
    client, _ = verified_admin()
    page = reverse("admin:workspace_plant", args=(plant.region_id,))
    _suspended(morning)

    assert "Reset the test data" not in client.get(page).content.decode()
    refused = client.post(
        page, {"action": "reset_test_data", "reset-seen_reset": 0, "reset-plant_name": "Site"}
    )

    assert refused.status_code == 400
    assert "Only an approved plant of an internal workspace" in refused.content.decode()
    assert MethodIssue.objects.filter(plant=plant).exists()


def test_a_reset_needs_a_current_console_proof(morning: Morning) -> None:
    plant = filled(morning)
    before = MethodIssue.objects.count()
    client, _ = expired_admin()

    response = client.post(
        reverse("admin:workspace_plant", args=(plant.region_id,)),
        {"action": "reset_test_data", "reset-seen_reset": 0, "reset-plant_name": plant.name},
    )

    assert response.status_code == 403
    assert MethodIssue.objects.count() == before
    assert not LogEntry.objects.exists()


def test_a_location_without_a_plant_has_nothing_to_empty() -> None:
    system = make_system(approved=True)
    client, _ = verified_admin()
    response = client.post(
        reverse("admin:workspace_plant", args=(system.region.pk,)), {"action": "reset_test_data"}
    )
    assert response.status_code == 400
