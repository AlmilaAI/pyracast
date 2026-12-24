from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.background.admission import lock_admission
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.metering import official_schedules
from pyracast.metering.market_admission import may_claim
from pyracast.metering.market_priority import PLAN, leading
from pyracast.metering.models import (
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    OfficialScheduleJob,
)
from pyracast.method_forecasts import morning_turns
from pyracast.method_forecasts.background_admission import (
    BackgroundKind,
    Resource,
    admit_production_import,
)
from pyracast.method_forecasts.background_candidates import ranked_background_candidates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.scheduler import (
    OTHER_METHOD_MESSAGES,
    dispatch_method_issues,
    pending_method_job_ids,
)
from pyracast.notifications.models import (
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.openmeteo.access import Mode
from pyracast.orchestration.background import dispatch_background
from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER, register_actors
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    Plant,
    ProductionImportJob,
)
from pyracast.plants.production_import_jobs import upload
from pyracast.regions.customer_order import CustomerRank, plant_rank
from pyracast.regions.models import Region
from tests.support.concurrency import behind_open_transaction
from tests.support.customer_ranks import only_pyracast_looks
from tests.support.domain import NOW, System
from tests.support.meter_acquisition import install_store
from tests.support.method_issues import LIVE_SLOT, enroll, pending_slot
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
MINUTE = timedelta(minutes=1)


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


def test_a_mailed_plant_leads_48_silent_ones_although_its_weather_comes_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    silent_system, first = make_plant(monkeypatch, label="silent")
    only_pyracast_looks(silent_system)
    others = [sibling_plant(silent_system) for _ in range(47)]
    silent = [pending_slot(plant) for plant in (first, *others)]
    system, plant = make_plant(monkeypatch, label="mailed")
    enroll(system, plant, monkeypatch)
    mail_to(plant)
    mailed = pending_slot(plant)
    later = LIVE_SLOT + 30 * MINUTE
    MethodSlotJob.objects.filter(pk=mailed.pk).update(available_at=later)
    assert mailed.pk not in pending_method_job_ids(LIVE_SLOT)

    # The silent plant's message waited in the queue before the mailed plant's weather arrived.
    monkeypatch.setattr(timezone, "now", lambda: later)
    morning_turns.deliver_slot_in_turn(silent[0].pk)

    started = MethodSlotJob.objects.exclude(started_check_at=None)
    assert list(started.values_list("pk", flat=True)) == [mailed.pk]


def _mailed_visible_and_silent(monkeypatch: pytest.MonkeyPatch) -> list[MethodSlotJob]:
    jobs: list[MethodSlotJob] = []
    for label in ("silent", "visible", "mailed"):
        system, plant = make_plant(monkeypatch, label=label)
        if label == "silent":
            only_pyracast_looks(system)
        if label == "mailed":
            mail_to(plant)
        Region.objects.filter(pk=plant.region_id).update(longitude=30 + len(jobs))
        jobs.append(pending_slot(plant))
    return jobs[::-1]


def _weather_check(job: MethodSlotJob) -> MorningOpportunity:
    region = Region.objects.get(pk=job.plant.region_id)
    return MorningOpportunity.objects.create(
        latitude=coordinate_decimal(region.latitude),
        longitude=coordinate_decimal(region.longitude),
        mode=Mode.PAID,
        feed_contract_sha256=feed_contract_sha256(Mode.PAID),
        reference_at=LIVE_SLOT,
        check_at=LIVE_SLOT,
        timezone="Europe/Istanbul",
        available_at=LIVE_SLOT,
    )


class Turns:
    """Records what a message runs; `held` is with another worker and `broken` raises."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.run: list[tuple[str, int]] = []
        self.held: set[tuple[str, int]] = set()
        self.broken: set[tuple[str, int]] = set()
        monkeypatch.setattr(timezone, "now", lambda: LIVE_SLOT)
        monkeypatch.setattr(
            morning_turns, "deliver_morning_opportunity", partial(self._deliver, "check")
        )
        monkeypatch.setattr(
            morning_turns, "deliver_method_issue", partial(self._deliver, "forecast")
        )
        monkeypatch.setattr(
            morning_turns,
            "deliver_forecast_update",
            lambda pk, lane: self.run.append((f"update {lane}", pk)),
        )

    def _deliver(self, kind: str, pk: int, *, started: float) -> bool:
        self.run.append((kind, pk))
        if (kind, pk) in self.broken:
            raise ValueError(kind)
        return (kind, pk) not in self.held

    def taken(self) -> list[tuple[str, int]]:
        run, self.run = self.run, []
        return run


def test_checks_and_forecasts_share_one_order_and_nothing_that_is_held_stops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mailed, visible, silent = _mailed_visible_and_silent(monkeypatch)
    silent_check, mailed_check = _weather_check(silent), _weather_check(mailed)
    turns = Turns(monkeypatch)
    in_order = [
        ("check", mailed_check.pk),
        ("forecast", mailed.pk),
        ("forecast", visible.pk),
        ("check", silent_check.pk),
        ("forecast", silent.pk),
    ]

    for place, turn in enumerate(in_order):
        morning_turns.deliver_point_in_turn(silent_check.pk)
        assert turns.taken() == in_order[: place + 1]
        turns.held.add(turn)
    morning_turns.deliver_point_in_turn(silent_check.pk)
    assert turns.taken() == in_order

    # A shadow slot is no morning work: its message runs it when nothing of the morning can run.
    morning_turns.deliver_slot_in_turn(0)
    assert turns.taken() == [*in_order, ("forecast", 0)]


def test_a_mailed_plants_update_goes_before_the_forecasts_that_were_announced_earlier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mailed, visible, silent = _mailed_visible_and_silent(monkeypatch)
    _past_day_update(mailed.plant)
    waiting = _past_day_update(mailed.plant, call_scope="today")
    # Its own message is already sent and stands behind those of every other plant.
    ForecastUpdateState.objects.filter(pk=waiting.pk).update(
        lane=ForecastUpdateLane.FORWARD, dispatched_at=LIVE_SLOT
    )
    turns = Turns(monkeypatch)
    turns.held = {("forecast", mailed.pk)}

    morning_turns.deliver_slot_in_turn(silent.pk)

    # The message still runs one forecast, so no plant loses its turn to the update.
    assert turns.taken() == [
        ("forecast", mailed.pk),
        ("update forward", waiting.pk),
        ("forecast", visible.pk),
    ]


def test_a_broken_plant_is_reported_and_the_next_one_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mailed, visible, _ = _mailed_visible_and_silent(monkeypatch)
    turns = Turns(monkeypatch)
    turns.broken = {("forecast", mailed.pk)}

    with pytest.raises(ValueError, match="forecast"):
        morning_turns.deliver_slot_in_turn(mailed.pk)
    assert turns.taken() == [("forecast", mailed.pk), ("forecast", visible.pk)]


def test_a_message_that_has_spent_its_time_starts_no_plant_of_a_lower_rank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mailed, _, silent = _mailed_visible_and_silent(monkeypatch)
    turns = Turns(monkeypatch)
    turns.held = {("forecast", mailed.pk)}
    monkeypatch.setattr(morning_turns, "LAST_REQUEST_START", 0.0)

    morning_turns.deliver_slot_in_turn(silent.pk)

    assert turns.taken() == [("forecast", mailed.pk)]


def test_waiting_morning_work_is_not_announced_again_while_its_messages_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = _mailed_visible_and_silent(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: LIVE_SLOT)
    broker = StubBroker()
    actors = register_actors(broker)
    queue = broker.queues[METHOD_ISSUE.queue]

    def cycle() -> int:
        before = int(queue.qsize())
        dispatch_method_issues(actors[MORNING_WEATHER.actor], actors[METHOD_ISSUE.actor], LIVE_SLOT)
        return int(queue.qsize()) - before

    assert cycle() == len(jobs)
    assert sum(cycle() for _ in range(10)) == OTHER_METHOD_MESSAGES

    while not queue.empty():
        queue.get_nowait()
    assert cycle() == len(jobs)
    broker.close()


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

    def morning(_now: datetime, _until: datetime) -> bool:
        return True

    assert leading(NOW, extra_live_due=morning) is None
    with transaction.atomic():
        assert not may_claim(PLAN, customer_plan.pk, NOW, extra_live_due=morning)
        assert may_claim(PLAN, customer_plan.pk, NOW)


def _past_day_update(plant: Plant, *, call_scope: str = "ahead") -> ForecastUpdateState:
    return ForecastUpdateState.objects.create(
        plant=plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope=call_scope,
        target_call_fingerprint="0" * 64,
        lane=ForecastUpdateLane.BACKGROUND,
        priority_band=2,
        focus_date=LIVE_SLOT.date(),
        due_since=NOW,
        available_at=NOW,
    )


def test_a_file_before_approval_waits_an_hour_and_then_leads_a_mailed_plants_past_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readings = b"Start,End,MW\n2026-10-01 12:00,2026-10-01 13:00,10\n"
    files = []
    for label in ("waiting", "approved"):
        system, plant = make_plant(monkeypatch, label=label)
        job, _ = upload(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            SimpleUploadedFile("meter.csv", readings),
        )
        ProductionImportJob.objects.filter(pk=job.pk).update(created_at=NOW)
        files.append((BackgroundKind.PRODUCTION_IMPORT, job.pk))
        if label == "waiting":
            only_pyracast_looks(system)
            Region.objects.filter(pk=system.region.pk).update(
                status="pending", approved_binding=None
            )
    _, mailed_plant = make_plant(monkeypatch, label="mailed")
    mail_to(mailed_plant)
    update = (BackgroundKind.FORECAST_UPDATE, _past_day_update(mailed_plant).pk)

    def order(at: datetime) -> list[tuple[BackgroundKind, int]]:
        candidates = ranked_background_candidates(at, Resource.COMPUTATION)
        return [(candidate.kind, candidate.job_id) for candidate in candidates]

    waiting, approved = files
    assert order(NOW) == [approved, update, waiting]
    assert order(NOW + 60 * MINUTE) == [approved, waiting, update]


def test_a_mailed_plants_file_is_read_in_the_morning_beside_the_forecasts_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mailed, visible, silent = _mailed_visible_and_silent(monkeypatch)
    now = LIVE_SLOT + 10 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: now)
    member = Membership.objects.filter(tenant=mailed.plant.region.tenant).first()
    assert member is not None
    file, _ = upload(
        Member(member.user),
        mailed.plant.region.tenant_id,
        mailed.plant.region_id,
        mailed.plant_id,
        SimpleUploadedFile("meter.csv", b"Start,End,MW\n2026-10-01 12:00,2026-10-01 13:00,10\n"),
    )
    _past_day_update(mailed.plant)
    sent: list[tuple[BackgroundKind, int]] = []
    actors: Any = {
        kind: SimpleNamespace(send=partial(lambda kind, pk: sent.append((kind, pk)), kind))
        for kind in BackgroundKind
    }

    # The plant's own forecast goes first, and past days wait until the morning is over.
    assert dispatch_background(actors, now=now) == 0
    assert not admit_production_import(file.pk, now)
    MethodSlotJob.objects.filter(pk=mailed.pk).delete()
    assert dispatch_background(actors, now=now) == 1
    assert sent == [(BackgroundKind.PRODUCTION_IMPORT, file.pk)]
    assert admit_production_import(file.pk, now)
    assert pending_method_job_ids(now) == [visible.pk, silent.pk]


def test_two_past_day_updates_cannot_both_pass_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    state = _past_day_update(plant)

    behind_open_transaction(
        lock_admission,
        lambda: deliver_forecast_update(state.pk, ForecastUpdateLane.BACKGROUND),
        expect_waiter="blocks",
    )


def test_the_live_actor_leaves_an_update_that_has_become_a_past_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    state = _past_day_update(plant)
    monkeypatch.setattr(timezone, "now", lambda: NOW)

    deliver_forecast_update(state.pk, ForecastUpdateLane.FORWARD)

    state.refresh_from_db()
    assert (state.status, state.attempts) == (ForecastUpdateStatus.PENDING, 0)
