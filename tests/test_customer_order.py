from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.background.admission import lock_admission
from pyracast.errors import CONTACT_EMAIL
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.metering import official_schedules
from pyracast.metering.market_priority import PLAN, leading
from pyracast.metering.models import (
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    OfficialScheduleJob,
)
from pyracast.method_forecasts import morning_turns
from pyracast.method_forecasts.background_admission import Resource
from pyracast.method_forecasts.background_candidates import ranked_background_candidates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.scheduler import pending_method_job_ids
from pyracast.notifications.models import (
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import ForecastUpdateLane, ForecastUpdateState, Plant
from pyracast.plants.production_import_jobs import upload
from pyracast.regions.customer_order import CustomerRank, plant_rank
from pyracast.regions.models import Region
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System
from tests.support.meter_acquisition import install_store
from tests.support.method_issues import LIVE_SLOT, pending_slot
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
MINUTE = timedelta(minutes=1)


def only_pyracast_looks(system: System) -> None:
    User.objects.filter(pk=system.member.pk).update(email=CONTACT_EMAIL)


def mail_to(plant: Plant, *, enabled: bool = True) -> ReminderRecipient:
    schedule = ReminderSchedule.objects.create(
        region=plant.region, enabled=enabled, effective_from=NOW
    )
    return ReminderRecipient.objects.create(
        schedule=schedule, address="plant@example.com", key="plant@example.com"
    )


def untied(_: System, plant: Plant) -> None:
    mail_to(plant)


def switched_off(_: System, plant: Plant) -> None:
    mail_to(plant, enabled=False)


def tied_to_a_member(system: System, plant: Plant) -> None:
    membership = Membership.objects.get(user=system.member)
    ReminderRecipientTie.objects.create(recipient=mail_to(plant), membership_id=membership.pk)


def tied_to_someone_who_left(_: System, plant: Plant) -> None:
    ReminderRecipientTie.objects.create(recipient=mail_to(plant), membership_id=999_999)


def members_with(*, verified: bool) -> Callable[[System, Plant], None]:
    def include(system: System, plant: Plant) -> None:
        User.objects.filter(pk=system.member.pk).update(email="member@example.com")
        EmailAddress.objects.update_or_create(
            user=system.member,
            email="Member@example.com",
            defaults={"verified": verified, "primary": True},
        )
        ReminderSchedule.objects.create(
            region=plant.region, enabled=True, include_workspace_members=True, effective_from=NOW
        )

    return include


@pytest.mark.parametrize(
    ("recipient", "rank"),
    [
        (untied, CustomerRank.MAILED),
        (tied_to_a_member, CustomerRank.MAILED),
        (members_with(verified=True), CustomerRank.MAILED),
        (switched_off, CustomerRank.VISIBLE),
        (tied_to_someone_who_left, CustomerRank.VISIBLE),
        (members_with(verified=False), CustomerRank.VISIBLE),
        (lambda system, _: only_pyracast_looks(system), CustomerRank.SILENT),
    ],
    ids=["address", "member", "members", "off", "left", "unverified", "pyracast-only"],
)
def test_the_rank_follows_the_recipients_and_members_on_record(
    monkeypatch: pytest.MonkeyPatch,
    recipient: Callable[[System, Plant], None],
    rank: CustomerRank,
) -> None:
    system, plant = make_plant(monkeypatch)
    recipient(system, plant)
    job = pending_slot(plant)

    assert MethodSlotJob.objects.values_list(plant_rank("plant"), flat=True).get(pk=job.pk) == rank


# The clocks go back in Berlin on 25 October 2026.
@pytest.mark.parametrize("slot", [LIVE_SLOT, datetime.fromisoformat("2026-10-25T05:40+00:00")])
def test_a_mailed_plant_leads_48_silent_ones_although_its_weather_comes_last(
    monkeypatch: pytest.MonkeyPatch, slot: datetime
) -> None:
    silent_system, first = make_plant(monkeypatch, label="silent")
    only_pyracast_looks(silent_system)
    others = [sibling_plant(silent_system) for _ in range(47)]
    silent = [pending_slot(plant, slot) for plant in (first, *others)]
    _, visible_plant = make_plant(monkeypatch, label="visible")
    _, mailed_plant = make_plant(monkeypatch, label="mailed")
    mail_to(mailed_plant)
    Region.objects.update(timezone="Europe/Berlin")
    visible, mailed = pending_slot(visible_plant, slot), pending_slot(mailed_plant, slot)
    later = slot + 30 * MINUTE
    MethodSlotJob.objects.filter(pk=mailed.pk).update(available_at=later)
    delivered: list[int] = []
    held: set[int] = set()

    def deliver(job_id: int, *, started: float) -> bool:
        delivered.append(job_id)
        return job_id not in held

    monkeypatch.setattr(morning_turns, "deliver_method_issue", deliver)

    assert pending_method_job_ids(slot)[0] == visible.pk
    assert mailed.pk not in pending_method_job_ids(slot)
    assert pending_method_job_ids(later)[:2] == [mailed.pk, visible.pk]

    # These messages waited in the queue before the mailed plant's weather arrived.
    monkeypatch.setattr(timezone, "now", lambda: later)
    morning_turns.deliver_slot_in_turn(silent[0].pk)
    assert delivered == [mailed.pk]
    delivered.clear()
    morning_turns.deliver_slot_in_turn(mailed.pk)
    assert delivered == [mailed.pk]

    points: list[int] = []
    monkeypatch.setattr(
        morning_turns, "deliver_morning_opportunity", lambda pk, *, started: points.append(pk)
    )
    region = silent[0].plant.region
    point = MorningOpportunity.objects.create(
        latitude=coordinate_decimal(region.latitude),
        longitude=coordinate_decimal(region.longitude + 1),
        mode=Mode.PAID,
        feed_contract_sha256=feed_contract_sha256(Mode.PAID),
        reference_at=slot,
        check_at=slot,
        timezone="Europe/Berlin",
        available_at=slot,
    )
    delivered.clear()
    morning_turns.deliver_point_in_turn(point.pk)
    assert (delivered, points) == ([mailed.pk], [])

    # A second worker leaves the plant that the first one holds and takes the next.
    delivered.clear()
    held.add(mailed.pk)
    morning_turns.deliver_slot_in_turn(silent[0].pk)
    assert delivered == [mailed.pk, visible.pk]
    delivered.clear()
    held.add(visible.pk)
    morning_turns.deliver_slot_in_turn(silent[0].pk)
    assert delivered == [mailed.pk, visible.pk, silent[0].pk]
    morning_turns.deliver_point_in_turn(point.pk)
    assert points == [point.pk]


def test_past_plans_wait_for_readings_and_a_customers_plans_lead_silent_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    silent_system, silent_plant = make_plant(monkeypatch, label="silent")
    only_pyracast_looks(silent_system)
    customer_system, customer_plant = make_plant(monkeypatch, label="customer")
    provider = JobProvider()
    provider.known_units = (*provider.known_units, MOVED_UNIT)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    install_store(monkeypatch)
    _, customer_plan = [
        OfficialScheduleJob.objects.create(
            mapping=mapping, target_date=TODAY - timedelta(days=9), available_at=NOW
        )
        for mapping in (
            manual_mapping(silent_system, silent_plant),
            manual_mapping(customer_system, customer_plant, MOVED_UNIT),
        )
    ]
    feed = MeterCollection.objects.create(
        eic="40W000000000001A",
        provider_plant_id=1,
        source_kind="realtime_generation",
        opened_at=NOW,
    )
    period = MeterPeriod.objects.create(
        collection=feed,
        period_start=TODAY - timedelta(days=9),
        period_end=TODAY - timedelta(days=9),
    )
    reading = MeterRequirement.objects.create(
        period=period,
        check_key="initial",
        reason="initial",
        background=True,
        scheduled_for=NOW,
        available_at=NOW,
    )

    assert leading(NOW) is None
    reading_first = leading(NOW, background_meter_id=reading.pk)
    assert reading_first
    assert reading_first.work_id == reading.pk
    MeterRequirement.objects.filter(pk=reading.pk).update(available_at=NOW + MINUTE)
    plan = leading(NOW)
    assert plan
    assert (plan.kind, plan.work_id) == (PLAN, customer_plan.pk)


def test_a_file_before_approval_lets_other_work_of_its_rank_pass_for_an_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readings = b"Start,End,MW\n2026-10-01 12:00,2026-10-01 13:00,10\n"
    jobs = []
    for label in ("waiting", "approved"):
        system, plant = make_plant(monkeypatch, label=label)
        job, _ = upload(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            SimpleUploadedFile("meter.csv", readings),
        )
        jobs.append(job.pk)
        if label == "waiting":
            Region.objects.filter(pk=system.region.pk).update(
                status="pending", approved_binding=None
            )

    def files(at: datetime) -> list[tuple[int, int]]:
        candidates = ranked_background_candidates(at, Resource.COMPUTATION)
        return [(candidate.job_id, candidate.tier) for candidate in candidates]

    waiting, approved = jobs
    assert files(NOW) == [(approved, -1), (waiting, 3)]
    assert set(files(NOW + 60 * MINUTE)) == {(approved, -1), (waiting, -1)}


def test_two_past_day_updates_cannot_both_pass_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    state = ForecastUpdateState.objects.create(
        plant=plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope="ahead",
        target_call_fingerprint="0" * 64,
        lane=ForecastUpdateLane.BACKGROUND,
        priority_band=2,
        focus_date=LIVE_SLOT.date(),
        due_since=NOW,
        available_at=NOW,
    )

    behind_open_transaction(
        lock_admission, lambda: deliver_forecast_update(state.pk), expect_waiter="blocks"
    )
