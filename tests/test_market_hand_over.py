"""A market job whose message failed to reach the queue is handed over again in the next turn."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

import pytest
from django.db import OperationalError
from django.utils import timezone
from dramatiq import Actor, Message
from dramatiq.brokers.stub import StubBroker
from dramatiq.errors import ConnectionClosed
from pika.exceptions import AMQPConnectionError  # type: ignore[import-untyped]

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.epias import TIMEZONE, EpiasDay, EpiasPlant
from pyracast.metering import acquisition, market_admission, market_directory, official_schedules
from pyracast.metering.market_admission import reserve, withdraw_reservation
from pyracast.metering.market_priority import DIRECTORY, METER, PLAN
from pyracast.metering.models import (
    DirectoryRefresh,
    EpiasSourceKind,
    MarketAccount,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    OfficialScheduleJob,
)
from pyracast.metering.official_schedule_runtime import claim_official_schedule
from pyracast.metering.official_schedule_scheduler import DAY
from pyracast.orchestration.dispatcher import _publish_market, _publish_market_turn
from pyracast.orchestration.kinds import MARKET_KINDS, register_actors
from tests.support.concurrency import behind_open_transaction
from tests.support.meter_acquisition import FixtureMeter, install_store
from tests.support.metering import PROVIDER_PLANT, FixtureClient, day_data
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

# Four minutes before the day-ahead market closes its bids.
AT = datetime.combine(TODAY, time(12, 26), TIMEZONE)
TURN = timedelta(seconds=2)
DUE_SINCE = AT - timedelta(minutes=1)


class FaultyBroker(StubBroker):
    """Loses the next message, or only the broker's answer that the message has arrived."""

    loses: Literal["message", "answer"] | None = None

    def enqueue(self, message: Message[Any], *, delay: int | None = None) -> Message[Any]:
        loses, self.loses = self.loses, None
        if loses != "message":
            super().enqueue(message, delay=delay)
        if loses is not None:
            raise ConnectionClosed(AMQPConnectionError())  # type: ignore[no-untyped-call]
        return message


@dataclass
class Market:
    monkeypatch: pytest.MonkeyPatch
    broker: FaultyBroker
    actors: dict[str, Actor[[int], None]]
    plans: JobProvider = field(default_factory=JobProvider)
    calls: list[date | str] = field(default_factory=list)

    def turn(self, at: datetime) -> None:
        self.monkeypatch.setattr(timezone, "now", lambda: at)
        _publish_market_turn(self.actors)

    def cycle(self, at: datetime) -> None:
        self.monkeypatch.setattr(timezone, "now", lambda: at)
        _publish_market(self.actors, at)

    def deliver(self) -> list[str]:
        """Runs the messages that wait in the queue, as its single worker thread does."""
        queue = self.broker.queues["epias"]
        delivered = []
        while not queue.empty():
            message = Message.decode(queue.get_nowait())
            queue.task_done()
            self.actors[message.actor_name].fn(*message.args)
            delivered.append(message.actor_name)
        return delivered

    def plan(self) -> int:
        system, plant = make_plant(self.monkeypatch)
        self.plans.before_reply = lambda: self.calls.append(TODAY)
        self.monkeypatch.setattr(official_schedules, "get_epias_client", lambda: self.plans)
        mapping = manual_mapping(system, plant)
        return OfficialScheduleJob.objects.create(
            mapping=mapping, target_date=TODAY, available_at=DUE_SINCE
        ).pk

    def reading(self) -> int:
        install_store(self.monkeypatch)

        def read(plant: EpiasPlant, day: date) -> EpiasDay:
            self.calls.append(day)
            return day_data(plant, day)

        self.monkeypatch.setattr(acquisition, "get_epias_client", lambda: FixtureMeter(read))
        assert PROVIDER_PLANT.eic is not None
        feed = MeterCollection.objects.create(
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            eic=PROVIDER_PLANT.eic,
            provider_plant_id=PROVIDER_PLANT.id,
            opened_at=AT - 90 * DAY,
        )
        period = MeterPeriod.objects.create(
            collection=feed, period_start=TODAY - DAY, period_end=TODAY - DAY
        )
        return MeterRequirement.objects.create(
            period=period,
            check_key=f"nightly:{TODAY.isoformat()}",
            reason="nightly",
            scheduled_for=DUE_SINCE,
            available_at=DUE_SINCE,
            retry_until=AT + timedelta(hours=1),
        ).pk

    def directory(self) -> int:
        market = self

        class Directory(FixtureClient):
            def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
                market.calls.append(DIRECTORY)
                return super().list_plants()

        self.monkeypatch.setattr(market_directory, "get_epias_client", Directory)
        return DirectoryRefresh.objects.create(
            scope="realtime", requested_at=DUE_SINCE, available_at=DUE_SINCE
        ).pk


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> Market:
    monkeypatch.setattr(timezone, "now", lambda: AT)
    broker = FaultyBroker()
    actors = register_actors(broker)
    return Market(monkeypatch, broker, {kind.actor: actors[kind.actor] for kind in MARKET_KINDS})


KINDS = pytest.mark.parametrize(
    ("job", "kind"),
    [(Market.plan, PLAN), (Market.reading, METER), (Market.directory, DIRECTORY)],
    ids=["plan", "reading", "directory"],
)


@KINDS
@pytest.mark.parametrize("hand_over", [Market.cycle, Market.turn], ids=["cycle", "between_cycles"])
def test_a_lost_message_is_sent_again_in_the_next_turn_before_the_bids_close(
    market: Market,
    job: Callable[[Market], int],
    kind: str,
    hand_over: Callable[[Market, datetime], None],
) -> None:
    job(market)
    market.broker.loses = "message"
    with pytest.raises(ConnectionClosed):
        hand_over(market, AT)
    assert market.deliver() == []

    hand_over(market, AT + TURN)
    assert market.deliver() == [kind]
    assert len(market.calls) == 1


@KINDS
@pytest.mark.parametrize("delivered", ["before_the_next_turn", "with_the_second_message"])
def test_a_message_that_arrived_unconfirmed_makes_one_provider_call(
    market: Market, job: Callable[[Market], int], kind: str, delivered: str
) -> None:
    job(market)
    market.broker.loses = "answer"
    with pytest.raises(ConnectionClosed):
        market.turn(AT)
    if delivered == "before_the_next_turn":
        assert market.deliver() == [kind]
    market.turn(AT + TURN)
    market.deliver()
    assert len(market.calls) == 1

    market.turn(AT + 2 * TURN)
    assert market.deliver() == []
    assert len(market.calls) == 1


def test_a_running_provider_call_keeps_the_account_when_its_hand_over_fails_late(
    market: Market,
) -> None:
    job_id = market.plan()
    assert reserve(AT) == (PLAN, job_id)

    def fail_late() -> None:
        market.calls.append(TODAY)
        withdraw_reservation(PLAN, job_id, AT)
        market.turn(AT + TURN)

    market.plans.before_reply = fail_late
    market.actors[PLAN].fn(job_id)
    assert market.deliver() == []
    assert market.calls == [TODAY]
    assert OfficialScheduleJob.objects.get().status == "succeeded"


def test_a_claim_that_comes_first_keeps_its_permit(market: Market) -> None:
    job_id = market.plan()
    assert reserve(AT) == (PLAN, job_id)
    lease, _ = behind_open_transaction(
        lambda: claim_official_schedule(job_id, AT),
        lambda: withdraw_reservation(PLAN, job_id, AT),
        expect_waiter="blocks",
    )
    assert lease is not None
    account = MarketAccount.objects.get()
    assert (account.kind, account.work_id, account.lease_token) == (PLAN, job_id, lease.token)
    assert OfficialScheduleJob.objects.get().lease_token == lease.token
    assert reserve(AT + TURN) is None


def test_a_claim_that_comes_second_is_refused_and_the_job_returns_at_once(market: Market) -> None:
    job_id = market.plan()
    assert reserve(AT) == (PLAN, job_id)
    _, lease = behind_open_transaction(
        lambda: withdraw_reservation(PLAN, job_id, AT),
        lambda: claim_official_schedule(job_id, AT),
        expect_waiter="returns",
    )
    assert lease is None
    assert reserve(AT + TURN) == (PLAN, job_id)


def test_a_later_reservation_of_the_same_job_stays(market: Market) -> None:
    job_id = market.plan()
    assert reserve(AT) == (PLAN, job_id)
    later = AT + DISPATCH_RESERVATION
    assert reserve(later) == (PLAN, job_id)
    withdraw_reservation(PLAN, job_id, AT)
    account = MarketAccount.objects.get()
    assert (account.kind, account.work_id) == (PLAN, job_id)
    assert account.reserved_until == later + DISPATCH_RESERVATION
    assert OfficialScheduleJob.objects.get().dispatched_at == later


def test_a_reservation_that_fails_before_its_confirmation_is_made_again_in_the_next_turn(
    market: Market,
) -> None:
    job_id = market.plan()

    def fail(*_: object) -> bool:
        raise OperationalError("canceling statement due to lock timeout")

    with market.monkeypatch.context() as patch:
        patch.setattr(market_admission, "_set_dispatch_time", fail)
        with pytest.raises(OperationalError):
            reserve(AT)
    assert reserve(AT + TURN) == (PLAN, job_id)
