from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connections

from pyracast.accounts.authorization import Platform
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS
from pyracast.epias import EpiasError
from pyracast.metering import official_schedules
from pyracast.metering.client import get_epias_client
from pyracast.metering.code_state import plant_code_state
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import METER
from pyracast.metering.models import (
    EpiasConnectionRevision,
    EpiasJobStatus,
    MarketAccount,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_acquisition import Acquisition
from pyracast.metering.official_publications import OfficialPublications
from pyracast.metering.official_schedules import (
    SchedulePublication,
    collect_official_schedule,
    discover_official_schedule_mapping,
    read_official_schedule,
    revoke_official_schedule,
)
from pyracast.metering.operations import reconnect_epias
from pyracast.metering.plant_codes import connect_proposal
from pyracast.plants.models import PlantEvent
from tests.support.plan_link import (
    DISCOVERY,
    LOOKUP,
    MARKET_ZONE,
    PLAN,
    PLANT_CODE,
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


def _drain_due_meter(world: PlanLinkWorld) -> None:
    due = world.step()
    assert due is not None
    assert due[0] == METER
    while (work := reserve(world.clock.now, METER)) is not None:
        world.actors[METER](work[1])


def test_a_discovery_of_a_replaced_revision_leaves_one_link_verified_by_the_current_one(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    _drain_due_meter(world)
    reading, replaced = Event(), Event()

    def hold() -> None:
        reading.set()
        assert replaced.wait(timeout=20)

    publish = official_schedules._publish_discovery

    def delayed(*args: Any) -> OfficialScheduleMapping | None:
        hold()
        return publish(*args)

    with (
        patch.object(official_schedules, "_publish_discovery", delayed),
        ThreadPoolExecutor(1) as pool,
    ):
        stale = pool.submit(_discovery(world, 1))
        if not reading.wait(timeout=20):
            stale.result(timeout=0)
            pytest.fail("Discovery thread did not reach _publish_discovery")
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


def test_a_removal_after_a_rediscovery_removes_the_reverified_link(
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

    [removed] = OfficialScheduleMapping.objects.all()
    assert (removed.pk, removed.revoked_by_id) == (first.pk, world.operator.pk)
    assert PlantEvent.objects.filter(action="plan_link_revoked").count() == 1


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
    else:
        _drain_due_meter(world)
    together = Barrier(2, timeout=20)
    publish = official_schedules._publish_discovery
    with patch.object(official_schedules, "_publish_discovery", return_value=None):
        assert _discovery(world, revision)() is None

    def simultaneous(*args: Any) -> OfficialScheduleMapping | None:
        together.wait()
        return publish(*args)

    with (
        patch.object(official_schedules, "_publish_discovery", simultaneous),
        ThreadPoolExecutor(2) as pool,
    ):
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
                expected_version=plant_code_state(world.plant).version,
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


def test_a_second_delivery_of_a_running_discovery_makes_no_provider_call(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    reading, release = Event(), Event()

    def hold() -> None:
        reading.set()
        assert release.wait(timeout=30)

    world.server.before_directory = hold
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(_in_thread(lambda: world.run(DISCOVERY)))
        assert reading.wait(timeout=30)
        try:
            world.server.before_directory = lambda: None
            calls = len(world.server.calls)
            world.actors[DISCOVERY](ScheduleDiscoveryJob.objects.get().pk)
            assert len(world.server.calls) == calls
        finally:
            release.set()
        running.result(timeout=30)

    assert OfficialScheduleMapping.objects.count() == 1
    assert PlantEvent.objects.filter(action="plan_link_started").count() == 1


def _job_outcome(job_id: int) -> tuple[object, ...]:
    return tuple(
        OfficialScheduleJob.objects.filter(pk=job_id)
        .values_list("status", "last_error", "attempts", "lease_token", "last_call")
        .get()
    )


def test_a_collector_whose_permit_lapsed_cannot_publish_after_its_link_is_checked_again(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    planning, release = Event(), Event()

    def hold() -> None:
        planning.set()
        assert release.wait(timeout=60)

    world.server.before_plan = hold
    world.clock.at(market_time(RECONNECT_DAY))
    with ThreadPoolExecutor(1) as pool:
        stale = pool.submit(_in_thread(lambda: world.run(PLAN)))
        assert planning.wait(timeout=30)
        try:
            world.server.before_plan = lambda: None
            stale_job = MarketAccount.objects.values_list("work_id", flat=True).get(pk=1)
            assert stale_job is not None
            world.disconnect()
            world.plant.refresh_from_db()
            assert reconnect_epias(
                world.plant.pk,
                access=Platform(world.operator),
                expected_version=plant_code_state(world.plant).version,
            )
            world.clock.at(market_time(RECONNECT_DAY) + ACTORS[PLAN].lease + timedelta(minutes=1))
            world.run(LOOKUP)
            world.verify_directory()
            proposal = PlantCodeProposal.objects.open().get(plant=world.plant)
            connect_proposal(
                Platform(world.operator),
                world.system.tenant.pk,
                world.system.region.pk,
                world.plant.pk,
                proposal_id=proposal.pk,
                expected_version=plant_code_state(world.plant).version,
            )
            world.discover()
            assert (
                OfficialScheduleMapping.objects.values_list(
                    "verified_revision__revision", flat=True
                ).get(pk=mapping.pk)
                == 2
            )
            before = _job_outcome(stale_job)
        finally:
            release.set()
        assert stale.result(timeout=30) == stale_job
    assert _job_outcome(stale_job) == before
    assert not OfficialScheduleSnapshot.objects.filter(target_date=RECONNECT_DAY).exists()

    world.run(PLAN)
    assert (
        OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=RECONNECT_DAY).count()
        == 1
    )


def test_a_publication_whose_permit_is_no_longer_current_writes_no_plan(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    world.clock.at(market_time(RECONNECT_DAY))
    publication = SchedulePublication(uuid4(), Clock(world.clock.now), lambda _: True)

    with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"):
        collect_official_schedule(mapping.pk, RECONNECT_DAY, publication=publication)
    assert not OfficialScheduleSnapshot.objects.filter(target_date=RECONNECT_DAY).exists()


def test_a_discovery_whose_permit_is_no_longer_current_writes_no_link_from_cached_catalogues(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    day = world.clock.now.astimezone(MARKET_ZONE).date()
    publications = OfficialPublications(get_epias_client(), Acquisition(Clock(world.clock.now)))
    pms_id = publications.pms_plant_id(PLANT_CODE, day)
    publications.pms_schedule_units(pms_id, day)
    organizations = publications.schedule_organizations(day)
    publications.bulk_schedule_units(organizations, day)
    world.connect()
    world.server.calls.clear()
    stale = SchedulePublication(uuid4(), Clock(world.clock.now), lambda _: True)
    assert (
        discover_official_schedule_mapping(
            world.connection().pk, 1, now=world.clock.now, publication=stale
        )
        is None
    )
    assert world.server.calls == []
    assert not OfficialScheduleMapping.objects.filter(plant=world.plant).exists()


def test_a_publication_whose_permit_is_no_longer_current_writes_no_plan_from_cached_editions(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    world.clock.at(market_time(RECONNECT_DAY))
    publications = OfficialPublications(get_epias_client(), Acquisition(Clock(world.clock.now)))
    read_official_schedule(mapping, RECONNECT_DAY, publications, None)
    world.server.calls.clear()
    stale = SchedulePublication(uuid4(), Clock(world.clock.now), lambda _: True)
    with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable") as refusal:
        collect_official_schedule(mapping.pk, RECONNECT_DAY, publication=stale)
    assert not refusal.value.retryable
    assert world.server.calls == []
    assert not OfficialScheduleSnapshot.objects.filter(target_date=RECONNECT_DAY).exists()


def _revoke_on_second_unit(world: PlanLinkWorld, failure: EpiasError) -> OfficialScheduleMapping:
    from tests.support.plan_link import ORGANIZATION, PLANT_CODE, SECOND_UNIT, UNIT

    world.server.plant_units(PLANT_CODE, (ORGANIZATION, *UNIT), (ORGANIZATION, *SECOND_UNIT))
    world.connect()
    world.discover()
    mapping = OfficialScheduleMapping.objects.get(plant=world.plant)

    def revoke_after_first_unit() -> None:
        if world.server.calls.count("dpp-first-version") == 2:
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(
                    _in_thread(lambda: revoke_official_schedule(mapping.pk, actor=world.operator))
                ).result()
            raise failure

    world.clock.at(market_time(RECONNECT_DAY))
    world.server.before_plan = revoke_after_first_unit
    return mapping


def test_revoke_during_failed_second_unit_prevents_partial_receipt_publication(
    plan_link_world: PlanLinkWorld,
) -> None:
    from pyracast.metering.models import OfficialEdition

    world = plan_link_world
    mapping = _revoke_on_second_unit(world, EpiasError("epias_request_failed"))
    job = OfficialScheduleJob.objects.get(pk=world.run(PLAN))
    assert world.server.calls.count("dpp-first-version") == 2
    assert job.status == EpiasJobStatus.SUPERSEDED
    assert not mapping.receipts.exists()
    assert not OfficialScheduleSnapshot.objects.filter(mapping=mapping).exists()
    assert OfficialEdition.objects.filter(product="plan").count() == 1


@pytest.mark.parametrize(("status", "minutes"), [(429, 15), (503, 60), (403, 15)])
def test_revocation_during_second_unit_refusal_still_pauses_the_shared_account(
    plan_link_world: PlanLinkWorld, status: int, minutes: int
) -> None:
    from pyracast.epias import CREDENTIALS_REJECTED, EpiasCall, EpiasCredentialsError

    world = plan_link_world
    refusal = (
        EpiasCredentialsError(CREDENTIALS_REJECTED, call=EpiasCall.SIGN_IN, http_status=status)
        if status == 403
        else EpiasError(
            "epias_request_failed",
            call=EpiasCall.PLAN,
            http_status=status,
            retry_after_seconds=3600 if status == 503 else None,
        )
    )
    mapping = _revoke_on_second_unit(world, refusal)
    job = OfficialScheduleJob.objects.get(pk=world.run(PLAN))
    assert world.server.calls.count("dpp-first-version") == 2
    assert not mapping.receipts.exists()
    assert job.status == EpiasJobStatus.SUPERSEDED
    assert (job.last_call, job.last_call_status) == (refusal.call, str(status))
    pause = MarketAccount.objects.get(pk=1).provider_pause_until
    assert pause is not None
    assert pause >= world.clock.now + timedelta(minutes=minutes)
    assert job.provider_pause_until == pause
    assert job.attempts == (1 if status == 503 else 0)
