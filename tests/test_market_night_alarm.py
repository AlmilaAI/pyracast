from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from dramatiq import Actor, Message
from dramatiq.brokers.stub import StubBroker

from pyracast.background.deadlines import DISPATCH_POLL_SECONDS
from pyracast.epias import EpiasDay, EpiasPlant
from pyracast.errors import CONTACT_EMAIL
from pyracast.metering.collection_models import ANSWERED, CollectionState, Fault
from pyracast.metering.market_admission import may_claim
from pyracast.metering.market_priority import METER, daily_meter
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    MeterCollection,
    MeterPeriod,
    MeterRequest,
    MeterRequirement,
    OfficialAttempt,
    OfficialRequest,
    ScheduleDiscoveryJob,
)
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import register_actors
from tests.support.customer_ranks import mail_to
from tests.support.delivery_health import alarm_count
from tests.support.market_prices import leave_out_prices
from tests.support.meter_acquisition import FixtureMeter
from tests.support.metering import FixtureClient, connect, day_data, shorten_meter_history
from tests.support.plant_operations import make_plant
from tests.support.prepared_rows import prepared

pytestmark = pytest.mark.django_db(transaction=True)

MIDNIGHT = datetime(2026, 11, 10, 21, tzinfo=UTC)
NIGHT_ENDS = datetime(2026, 11, 11, 6, tzinfo=UTC)
CYCLE = timedelta(seconds=DISPATCH_POLL_SECONDS)
PLANTS = 8
EIC_CHARACTERS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-"


def _market_plant(index: int) -> EpiasPlant:
    body = f"40X{index:012d}"
    total = sum(EIC_CHARACTERS.index(char) * (16 - place) for place, char in enumerate(body))
    eic = body + EIC_CHARACTERS[36 - ((total - 1) % 37)]
    return EpiasPlant(100 + index, eic, f"Plant {index}", f"Plant {index}")


def _older_days(reads: QuerySet[MeterRequirement]) -> int:
    """Reads that follow all of yesterday's, so they are the first that no longer fit."""
    return reads.filter(background=False).exclude(daily_meter()).count()


@dataclass
class Night:
    clock: datetime = MIDNIGHT
    asked: list[tuple[int, date]] = field(default_factory=list)
    answered: int = 0
    broker: StubBroker = field(default_factory=StubBroker)
    answers_held: bool = False

    def __post_init__(self) -> None:
        self.actors: dict[str, Actor[[int], None]] = register_actors(self.broker)

    def fetch(self, plant: EpiasPlant, day: date) -> EpiasDay:
        self.answered += 1
        self.asked.append((plant.id, day))
        return replace(day_data(plant, day), collected_at=self.clock)

    def dispatch(self) -> None:
        dispatcher.dispatch_epias(
            self.actors, now=self.clock, extra_live_due=lambda *_: self.answers_held
        )

    def cycle(self) -> None:
        from pyracast.metering.acquisition import acquire_meter_period

        self.dispatch()
        while not self.broker.queues["epias"].empty():
            message = Message.decode(self.broker.queues["epias"].get_nowait())
            if message.actor_name == METER:
                acquire_meter_period(message.args[0], now=self.clock)
            else:
                self.actors[message.actor_name].fn(*message.args, **message.kwargs)
            self.broker.queues["epias"].task_done()

    def serve(self, cycles: int, look: Callable[[], None] = lambda: None) -> None:
        for _ in range(cycles):
            self.cycle()
            look()
            self.clock += CYCLE

    def read_plan(self) -> None:
        request = OfficialRequest.objects.create(
            product="plant_list",
            purpose="daily",
            scope_key="b" * 64,
            target_date=date(2026, 11, 11),
            available_at=self.clock,
            status="succeeded",
        )
        OfficialAttempt.objects.create(request=request, started_at=self.clock)

    def overdue(self) -> int:
        return alarm_count("overdue_market_acquisitions", self.clock)

    def overdue_answers(self) -> int:
        return alarm_count("overdue_metering", self.clock)

    def oldest_answer_waits(self) -> timedelta:
        oldest = self.answers().first()
        return self.clock - oldest.available_at if oldest else timedelta(0)

    def answers(self) -> QuerySet[EpiasCollectionJob]:
        return EpiasCollectionJob.objects.filter(
            requirement__status__in=ANSWERED, status="pending"
        ).order_by("available_at", "pk")

    def waiting(self) -> int:
        return MeterRequirement.objects.filter(status="pending", background=False).count()


def _connect_plants(monkeypatch: pytest.MonkeyPatch) -> None:
    identities = tuple(_market_plant(index) for index in range(1, PLANTS + 1))

    class Directory(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return identities

    for index, identity in enumerate(identities, 1):
        system, plant = make_plant(monkeypatch, label=f"p{index}")
        connect(plant, system.admin, Directory(), identity=identity)
    # The first history is collected; only this night's own reads remain.
    MeterRequirement.objects.exclude(status="complete").update(
        status="superseded", dispatched_at=None
    )
    MeterPeriod.objects.filter(period_start__lt=date(2026, 11, 4)).update(coverage_state="complete")
    ScheduleDiscoveryJob.objects.update(status="failed", last_error="unmatched")


@pytest.fixture
def night(monkeypatch: pytest.MonkeyPatch) -> Night:
    """Eight plants whose reads of this night take the market account longer than the lag."""
    shorten_meter_history(monkeypatch)
    leave_out_prices(monkeypatch)
    prepared("eight plants of one market account", lambda: _connect_plants(monkeypatch))
    served = Night()
    monkeypatch.setattr(timezone, "now", lambda: served.clock)
    monkeypatch.setattr(
        "pyracast.metering.acquisition.get_epias_client", lambda: FixtureMeter(served.fetch)
    )
    return served


def test_a_night_queue_is_overdue_only_while_the_market_account_starts_no_request(
    night: Night,
) -> None:
    seen: list[int] = []

    def look() -> None:
        if night.answered % 4 == 0:
            seen.append(night.overdue())

    night.serve(16, look)
    assert night.answered == 16
    assert seen == [0] * 4
    assert night.waiting() > 10

    # The dispatcher or the worker stops with the queue half served.
    night.clock += timedelta(minutes=4)
    assert night.overdue() == 0
    night.clock += timedelta(minutes=2)
    assert night.overdue() == night.waiting()

    night.serve(1)
    assert night.overdue() == 0


def test_a_market_account_that_never_started_a_request_is_overdue(night: Night) -> None:
    night.dispatch()
    assert not MeterRequest.objects.exists()

    night.clock += timedelta(minutes=6)
    assert night.overdue() == night.waiting() > 0


def test_a_plan_read_counts_as_a_request_of_the_market_account(night: Night) -> None:
    night.serve(1)
    night.clock += timedelta(minutes=6)
    assert night.overdue() == night.waiting()

    night.read_plan()
    assert night.overdue() == 0


def test_a_served_night_queue_that_no_longer_fits_before_its_end_is_overdue(night: Night) -> None:
    night.serve(2)
    waiting = night.waiting()
    fits = NIGHT_ENDS - waiting * CYCLE
    MeterRequirement.objects.filter(status="pending").update(
        available_at=fits - timedelta(minutes=10)
    )

    night.clock = fits - CYCLE
    night.serve(1)
    assert night.waiting() == waiting - 1
    assert night.overdue() == 0

    # Two cycles go by without a read.
    night.clock += 2 * CYCLE
    assert night.overdue() == _older_days(MeterRequirement.objects.filter(status="pending"))


@pytest.fixture
def mailed_last(night: Night) -> int:
    """Only the plant connected last has a mail, and nobody but Pyracast looks at the others."""
    User.objects.exclude(is_superuser=True).update(email=CONTACT_EMAIL)
    connection = EpiasConnection.objects.latest("pk")
    mail_to(connection.plant)
    return connection.provider_plant_id


def test_a_mailed_plants_reads_go_before_those_of_every_other_plant(
    night: Night, mailed_last: int
) -> None:
    yesterday = date(2026, 11, 10)

    night.serve(PLANTS + 6)

    first, *others = night.asked[:PLANTS]
    assert first == (mailed_last, yesterday)
    assert {day for _, day in others} == {yesterday}
    assert {plant for plant, _ in night.asked[PLANTS:]} == {mailed_last}


def test_a_late_message_reads_no_silent_plant_ahead_of_a_mailed_one(
    night: Night, mailed_last: int
) -> None:
    night.serve(PLANTS + 1)
    older = MeterRequirement.objects.filter(status="pending", background=False)
    mailed = older.filter(period__collection__provider_plant_id=mailed_last).latest("pk")
    silent = older.exclude(period__collection__provider_plant_id=mailed_last).earliest("pk")

    with transaction.atomic():
        assert not may_claim(METER, silent.pk, night.clock)
        assert may_claim(METER, mailed.pk, night.clock)


def test_only_reads_that_somebody_waits_for_must_fit_before_the_night_ends(
    night: Night, mailed_last: int
) -> None:
    night.serve(2)
    pending = MeterRequirement.objects.filter(status="pending", background=False)
    mailed = pending.filter(period__collection__provider_plant_id=mailed_last).count()
    yesterday = pending.filter(daily_meter())
    ahead = yesterday.count()
    assert 0 < mailed < mailed + ahead < night.waiting()
    night.clock = NIGHT_ENDS - (mailed + ahead) * CYCLE
    due = night.clock - timedelta(minutes=10)
    pending.update(available_at=due)
    night.read_plan()
    assert night.overdue() == 0

    night.clock += CYCLE
    assert night.overdue() == mailed

    # Yesterday is not published yet, so the reads that ask again later hold nothing up.
    yesterday.update(available_at=night.clock + CYCLE)
    assert night.overdue() == 0
    yesterday.update(available_at=due)

    night.clock += timedelta(minutes=5)
    assert night.overdue() == night.waiting()


def test_a_paused_feed_takes_no_place_in_the_night_queue(night: Night) -> None:
    night.serve(2)
    pending = MeterRequirement.objects.filter(status="pending", background=False)
    paused = pending.values_list("period__collection_id", flat=True).order_by("-pk")[0]
    MeterCollection.objects.filter(pk=paused).update(
        status=CollectionState.BLOCKED_DIRECTORY, block_reason=Fault.OMITTED
    )
    served = pending.exclude(period__collection_id=paused)
    assert 0 < served.count() < night.waiting()

    night.clock = NIGHT_ENDS - served.count() * CYCLE
    pending.update(available_at=night.clock - timedelta(minutes=10))
    night.read_plan()
    assert night.overdue() == 0

    night.clock += CYCLE
    assert night.overdue() == _older_days(served)


@pytest.fixture
def older_days(night: Night, monkeypatch: pytest.MonkeyPatch) -> Night:
    """The same night, whose next fourteen reads are all of days before yesterday and the only
    live work."""
    monkeypatch.setattr(dispatcher, "enqueue_discovery", lambda _: None)
    night.serve(1)
    pending = MeterRequirement.objects.filter(status="pending", background=False)
    older = pending.filter(period__period_start__lt=date(2026, 11, 10)).order_by("pk")
    kept = list(older.values_list("pk", flat=True)[:14])
    pending.exclude(pk__in=kept).update(
        available_at=NIGHT_ENDS - timedelta(hours=1), dispatched_at=None
    )
    night.answered = 0
    return night


def _serve_older_days(night: Night, cycles: int, *, answers_held: bool = False) -> None:
    """The reads start from the same state in every test, so a worker makes them once."""
    night.answers_held = answers_held

    def serve() -> tuple[datetime, int]:
        night.serve(cycles)
        return night.clock, night.answered

    night.clock, night.answered = prepared(f"{cycles} older reads, {answers_held}", serve)


def test_answers_of_older_days_are_not_overdue_while_the_night_is_read(older_days: Night) -> None:
    night = older_days
    waits: list[timedelta] = []

    def look() -> None:
        waits.append(night.oldest_answer_waits())
        assert night.overdue_answers() == 0

    night.serve(17, look)
    assert night.answered == 14
    assert max(waits) > timedelta(minutes=5)
    assert not night.answers().exists()


def test_answers_are_overdue_once_the_market_account_stands_still(older_days: Night) -> None:
    night = older_days
    _serve_older_days(night, 12)
    assert night.answered == 12
    assert night.oldest_answer_waits() > timedelta(minutes=5)

    # The dispatcher or the worker stops.
    night.clock += timedelta(minutes=4)
    assert night.overdue_answers() == 0
    night.clock += timedelta(minutes=1)
    assert night.overdue_answers() > 0


def test_answers_nobody_takes_after_the_last_read_are_overdue(older_days: Night) -> None:
    night = older_days
    _serve_older_days(night, 14, answers_held=True)
    assert night.answered == 14
    night.read_plan()
    assert night.overdue_answers() == 0

    night.clock += timedelta(minutes=5)
    night.read_plan()
    assert night.overdue_answers() > 0

    night.answers_held = False
    night.serve(3)
    assert night.overdue_answers() == 0


def test_answers_of_older_days_wait_for_the_mornings_forecasts(older_days: Night) -> None:
    night = older_days
    _serve_older_days(night, 14, answers_held=True)
    morning = datetime(2026, 11, 11, 5, 40, tzinfo=UTC)
    night.clock = morning + timedelta(minutes=30)
    assert night.overdue_answers() == 0

    night.clock += timedelta(minutes=15)
    assert night.overdue_answers() > 0

    MethodSlotJob.objects.create(
        plant=EpiasConnection.objects.earliest("pk").plant,
        slot_at=morning,
        available_at=morning,
        status=SlotStatus.SUCCEEDED,
        finished_at=night.clock,
    )
    assert night.overdue_answers() == 0

    night.clock += timedelta(minutes=5, seconds=1)
    assert night.overdue_answers() > 0


def test_an_answer_for_yesterday_does_not_wait_for_the_reads_of_older_days(
    older_days: Night,
) -> None:
    night = older_days
    _serve_older_days(night, 12)
    assert night.overdue_answers() == 0

    late = night.answers()[0]
    EpiasCollectionJob.objects.filter(pk=late.pk).update(target_date=date(2026, 11, 10))
    assert night.overdue_answers() == 1
