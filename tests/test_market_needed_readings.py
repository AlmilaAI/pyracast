from datetime import date, timedelta
from uuid import uuid4

import pytest
from pytest_django import DjangoAssertNumQueries

from pyracast.epias import TIMEZONE
from pyracast.metering.collection_models import (
    Coverage,
    EpiasSourceKind,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
)
from pyracast.metering.market_priority import (
    METER,
    PLAN,
    covered_by_settlement,
    leading,
    past_plan_turn,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    OfficialRequest,
    OfficialScheduleJob,
)
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.meter_acquisition import install_store
from tests.support.meter_periods import job_for
from tests.support.official_schedule import automatic_mapping
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
TODAY = NOW.astimezone(TIMEZONE).date()
SETTLED_LAST = TODAY.replace(day=1) - DAY
SETTLED_FIRST = SETTLED_LAST.replace(day=1)
SETTLED_DAY = SETTLED_FIRST + DAY
OPEN_DAY = TODAY - 2 * DAY


def feed(kind: EpiasSourceKind, number: int) -> MeterCollection:
    return MeterCollection.objects.get_or_create(
        source_kind=kind,
        eic="40W000000000788C",
        provider_plant_id=number,
        defaults={"opened_at": NOW - 90 * DAY},
    )[0]


def reads(plant: Plant, connection: EpiasConnection, collection: MeterCollection) -> None:
    MeterSubscription.objects.create(
        plant=plant,
        connection=connection,
        collection=collection,
        meter_period_start=1,
        source_kind=collection.source_kind,
        entry_market_day=TODAY,
        entry_floor_day=TODAY - 90 * DAY,
        entered_at=NOW,
    )


def month(collection: MeterCollection, coverage: Coverage = Coverage.COMPLETE) -> None:
    MeterPeriod.objects.create(
        collection=collection,
        period_start=SETTLED_FIRST,
        period_end=SETTLED_LAST,
        coverage_state=coverage,
    )
    for subscription in collection.metersubscription_set.all():
        own_copy(subscription)


def own_copy(subscription: MeterSubscription, status: str = "succeeded") -> None:
    configuration = subscription.plant.current_configuration
    assert configuration is not None
    job = job_for(
        subscription.connection,
        configuration,
        subscription.source_kind,
        SETTLED_FIRST,
        NOW,
        status=status,
        period_end_day=SETTLED_LAST,
    )
    EpiasCollectionJob.objects.filter(pk=job.pk).update(subscription=subscription)


def waiting(collection: MeterCollection, day: date) -> MeterRequirement:
    return MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(collection=collection, period_start=day, period_end=day),
        check_key="initial",
        reason="initial",
        background=True,
        scheduled_for=NOW,
        available_at=NOW,
    )


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, EpiasConnection]:
    """A plant that a customer sees, on a realtime and a settlement feed, with past plans."""
    install_store(monkeypatch)
    system, configured = make_plant(monkeypatch)
    mapping = automatic_mapping(system, configured, SETTLED_FIRST, NOW)
    enqueue_official_schedule_jobs(NOW)
    OfficialScheduleJob.objects.filter(target_date=TODAY).update(available_at=NOW + DAY)
    OfficialRequest.objects.all().delete()
    connection = EpiasConnection.objects.get(plant=mapping.plant)
    reads(configured, connection, feed(EpiasSourceKind.REALTIME_GENERATION, 1))
    reads(configured, connection, feed(EpiasSourceKind.SETTLEMENT_INJECTION, 2))
    return system, configured, connection


def turn() -> bool:
    return (
        past_plan_turn(OfficialScheduleJob.objects.filter(status="pending"), NOW, False) is not None
    )


def offered() -> list[int]:
    plans = list(OfficialScheduleJob.objects.values_list("pk", flat=True))
    seen: list[int] = []
    while (choice := leading(NOW, skipped={PLAN: plans, METER: seen})) and choice.kind == METER:
        seen.append(choice.work_id)
    return seen


def test_a_day_of_a_complete_settled_month_waits_behind_every_other_reading(
    plant: tuple[System, Plant, EpiasConnection],
) -> None:
    realtime = feed(EpiasSourceKind.REALTIME_GENERATION, 1)
    month(feed(EpiasSourceKind.SETTLEMENT_INJECTION, 2))
    covered = waiting(realtime, SETTLED_DAY)
    # Nobody sees this one, so by rank alone it would come last.
    silent = waiting(feed(EpiasSourceKind.REALTIME_GENERATION, 3), SETTLED_DAY)
    needed = waiting(realtime, OPEN_DAY)

    assert offered() == [needed.pk, silent.pk, covered.pk]


@pytest.mark.parametrize("coverage", [Coverage.PARTIAL, Coverage.WITHDRAWN, Coverage.UNKNOWN])
def test_a_day_of_an_incomplete_month_is_still_needed(
    plant: tuple[System, Plant, EpiasConnection], coverage: Coverage
) -> None:
    month(feed(EpiasSourceKind.SETTLEMENT_INJECTION, 2), coverage)
    waiting(feed(EpiasSourceKind.REALTIME_GENERATION, 1), SETTLED_DAY)

    assert not MeterRequirement.objects.filter(covered_by_settlement(NOW)).exists()
    assert not turn()


@pytest.mark.parametrize("status", ["pending", "failed"])
def test_a_month_covers_nothing_without_the_plants_own_copy(
    plant: tuple[System, Plant, EpiasConnection], status: str
) -> None:
    month(feed(EpiasSourceKind.SETTLEMENT_INJECTION, 2))
    EpiasCollectionJob.objects.filter(source_kind="settlement_injection").update(status=status)
    waiting(feed(EpiasSourceKind.REALTIME_GENERATION, 1), SETTLED_DAY)

    assert not MeterRequirement.objects.filter(covered_by_settlement(NOW)).exists()
    assert not turn()


def test_a_shared_day_is_needed_until_every_plant_on_it_holds_the_month(
    plant: tuple[System, Plant, EpiasConnection],
) -> None:
    system, _, connection = plant
    realtime = feed(EpiasSourceKind.REALTIME_GENERATION, 1)
    month(feed(EpiasSourceKind.SETTLEMENT_INJECTION, 2))
    covered = waiting(realtime, SETTLED_DAY)
    other = sibling_plant(system)
    second = EpiasConnection.objects.create(
        plant=other,
        provider_plant_id=1,
        eic=connection.eic,
        name="Second",
        connected_by=connection.connected_by,
    )
    reads(other, second, realtime)

    assert not MeterRequirement.objects.filter(covered_by_settlement(NOW)).exists()

    settled = feed(EpiasSourceKind.SETTLEMENT_INJECTION, 2)
    reads(other, second, settled)

    assert not MeterRequirement.objects.filter(covered_by_settlement(NOW)).exists()

    own_copy(settled.metersubscription_set.get(plant=other))

    assert list(MeterRequirement.objects.filter(covered_by_settlement(NOW))) == [covered]


def test_past_plans_wait_only_for_needed_readings_of_their_rank_or_better(
    plant: tuple[System, Plant, EpiasConnection],
) -> None:
    realtime = feed(EpiasSourceKind.REALTIME_GENERATION, 1)
    month(feed(EpiasSourceKind.SETTLEMENT_INJECTION, 2))
    waiting(realtime, SETTLED_DAY)
    waiting(feed(EpiasSourceKind.REALTIME_GENERATION, 3), OPEN_DAY)

    assert turn()

    waiting(realtime, OPEN_DAY)

    assert not turn()


def test_the_covered_by_settlement_cost_two_questions_however_many_feeds_wait(
    plant: tuple[System, Plant, EpiasConnection], django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    month(feed(EpiasSourceKind.SETTLEMENT_INJECTION, 2))
    for number in range(10, 30):
        waiting(feed(EpiasSourceKind.REALTIME_GENERATION, number), SETTLED_DAY)

    with django_assert_num_queries(2):
        covered_by_settlement(NOW)


@pytest.mark.parametrize("state", ["sent", "running"])
def test_collecting_a_past_plan_is_not_live_work(
    plant: tuple[System, Plant, EpiasConnection], state: str
) -> None:
    job = OfficialScheduleJob.objects.filter(target_date__lt=TODAY).first()
    assert job is not None
    held = OfficialScheduleJob.objects.filter(pk=job.pk)
    assert not live_work_open(NOW)

    if state == "sent":
        held.update(dispatched_at=NOW, available_at=NOW)
    else:
        held.update(status="running", lease_token=uuid4(), lease_expires_at=NOW + DAY)

    assert not live_work_open(NOW)

    held.update(recheck_requested_at=NOW)

    assert live_work_open(NOW)
