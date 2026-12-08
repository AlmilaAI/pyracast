from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest
from django.db import connections

from pyracast.accounts.authorization import Platform
from pyracast.epias import EpiasError
from pyracast.metering.models import (
    EpiasConnectionRevision,
    EpiasJobStatus,
    MarketAccount,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
)
from pyracast.metering.official_schedules import (
    discover_official_schedule_mapping,
    revoke_official_schedule,
)
from pyracast.metering.operations import reconnect_epias
from pyracast.plants.models import PlantEvent
from tests.support.plan_link import (
    PLAN,
    RECONNECT_DAY,
    PlanLinkWorld,
    market_time,
)
from tests.support.plan_link import plan_link_world as plan_link_world

pytestmark = pytest.mark.django_db(transaction=True)


def _in_thread[T](action: Callable[[], T]) -> Callable[[], T]:
    def run() -> T:
        try:
            return action()
        finally:
            connections.close_all()

    return run


def _discovery(world: PlanLinkWorld, revision: int) -> Callable[[], OfficialScheduleMapping | None]:
    connection_id = world.connection().pk
    return _in_thread(
        lambda: discover_official_schedule_mapping(connection_id, revision, now=world.clock.now)
    )


def _open_automatic(world: PlanLinkWorld) -> list[OfficialScheduleMapping]:
    return list(
        OfficialScheduleMapping.objects.filter(
            plant=world.plant,
            source=OfficialScheduleSource.EPIAS_PMS,
            revoked_at__isnull=True,
            ends_before__isnull=True,
        )
    )


def test_a_discovery_of_a_replaced_revision_leaves_one_link_verified_by_the_current_one(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    reading, replaced = Event(), Event()

    def hold() -> None:
        reading.set()
        assert replaced.wait(timeout=20)

    world.server.before_directory = hold
    with ThreadPoolExecutor(1) as pool:
        stale = pool.submit(_discovery(world, 1))
        assert reading.wait(timeout=20)
        world.server.before_directory = lambda: None
        world.clock.at(market_time(RECONNECT_DAY, 11))
        world.disconnect()
        world.reconnect()
        replaced.set()
        assert stale.result(timeout=30) is None
    world.discover()

    current = EpiasConnectionRevision.objects.get(
        connection=world.connection(), revision=world.connection().revision
    )
    [mapping] = _open_automatic(world)
    assert mapping.verified_revision_id == current.pk


def test_a_removal_during_a_discovery_read_vetoes_the_discovered_identity(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    removed = OfficialScheduleMapping.objects.get()
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.disconnect()
    world.reconnect()
    reading, revoked = Event(), Event()

    def hold() -> None:
        reading.set()
        assert revoked.wait(timeout=20)

    world.server.before_directory = hold
    with ThreadPoolExecutor(1) as pool:
        discovery = pool.submit(_discovery(world, 2))
        assert reading.wait(timeout=20)
        assert revoke_official_schedule(removed.pk, actor=world.operator)
        revoked.set()
        with pytest.raises(EpiasError, match="epias_schedule_plan_link_revoked"):
            discovery.result(timeout=30)
    assert _open_automatic(world) == []


def test_a_removal_after_a_rediscovery_removes_both_periods(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    first = OfficialScheduleMapping.objects.get()
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.disconnect()
    world.reconnect()
    world.discover()
    assert revoke_official_schedule(first.pk, actor=world.operator)

    assert not OfficialScheduleMapping.objects.filter(revoked_by__isnull=True).exists()
    assert PlantEvent.objects.filter(action="plan_link_revoked").count() == len(
        OfficialScheduleMapping.objects.all()
    )


@pytest.mark.parametrize("revision", [1, 2], ids=["first", "reverified"])
def test_two_results_of_one_discovery_publish_one_link_and_one_event(
    plan_link_world: PlanLinkWorld, revision: int
) -> None:
    world = plan_link_world
    world.connect()
    if revision == 2:
        world.discover()
        world.clock.at(market_time(RECONNECT_DAY, 11))
        world.disconnect()
        world.reconnect()
    together = Barrier(2, timeout=20)
    world.server.before_directory = together.wait
    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(_discovery(world, revision)) for _ in range(2)]
        mappings = {future.result(timeout=30) for future in results}

    [mapping] = OfficialScheduleMapping.objects.filter(plant=world.plant)
    assert mappings == {mapping}
    assert (
        OfficialScheduleMapping.objects.values_list("verified_revision__revision", flat=True).get(
            pk=mapping.pk
        )
        == revision
    )
    action = "plan_link_started" if revision == 1 else "plan_link_reverified"
    assert PlantEvent.objects.filter(action=action).count() == 1


def test_a_collector_holding_the_market_permit_blocks_the_reverification(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    planning, release = Event(), Event()

    def hold() -> None:
        planning.set()
        assert release.wait(timeout=30)

    world.server.before_plan = hold
    world.clock.at(market_time(RECONNECT_DAY))
    with ThreadPoolExecutor(1) as pool:
        collecting = pool.submit(_in_thread(lambda: world.run(PLAN)))
        assert planning.wait(timeout=30)
        try:
            world.server.before_plan = lambda: None
            account = MarketAccount.objects.get(pk=1)
            held = (account.kind, account.work_id, account.lease_token)
            world.disconnect()
            revisions = EpiasConnectionRevision.objects.count()
            world.plant.refresh_from_db()
            assert reconnect_epias(
                world.plant.pk,
                access=Platform(world.operator),
                parameters_revision=world.plant.parameters_revision,
                connection_revision=world.connection().revision,
            )
            world.step_phase()
            account.refresh_from_db()
            assert (account.kind, account.work_id, account.lease_token) == held
            assert EpiasConnectionRevision.objects.count() == revisions
            mapping.refresh_from_db()
            assert (
                OfficialScheduleMapping.objects.values_list(
                    "verified_revision__revision", flat=True
                ).get(pk=mapping.pk)
                == 1
            )
        finally:
            release.set()
        collecting.result(timeout=30)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=RECONNECT_DAY)
    assert job.status != EpiasJobStatus.SUCCEEDED
    assert not OfficialScheduleSnapshot.objects.filter(target_date=RECONNECT_DAY).exists()
