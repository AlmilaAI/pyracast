import contextlib
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from django.core.management import CommandError, call_command
from django.db.models.signals import pre_save
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast import trash
from pyracast.accounts.authorization import Member, Platform
from pyracast.background.deadlines import QUEUE_DEPTH_LIMIT
from pyracast.background.failures import ItemsFailedError
from pyracast.epias import AUTH_URL, BASE_URL, EpiasClient
from pyracast.forecasts.models import DispatcherPhase, DispatcherStatus, ForecastSnapshot
from pyracast.metering import scheduler as metering_scheduler
from pyracast.metering import subscriptions
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_directory import (
    run_market_directory_refresh,
)
from pyracast.metering.market_priority import DIRECTORY, METER, due_directory_refreshes
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    MarketAccount,
    MeterRequirement,
    MeterSubscription,
    ScheduleDiscoveryJob,
)
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from pyracast.orchestration import dispatcher as command
from pyracast.orchestration.kinds import (
    METER_ACQUISITION,
    METERING,
    OFFICIAL_SCHEDULE_DISCOVERY,
    register_actors,
)
from pyracast.plants import automation
from pyracast.plants.models import CalibrationRun, Plant, PlantEvent
from pyracast.plants.operations import request_calibration
from pyracast.plants.preparation import prepare_calibration
from pyracast.regions.models import Region
from pyracast.trash import RETENTION, restore_region, trash_region
from tests.support.concurrency import paused_in
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.errors import raises_code
from tests.support.job_states import complete_meter_requirements
from tests.support.market_directory import UNRELATED, publish
from tests.support.market_prices import leave_out_prices
from tests.support.meter_acquisition import install_store, ready_projection
from tests.support.meter_periods import Meter, seed_activation
from tests.support.metering import NEXT_NIGHT, PROVIDER_PLANT, connect, connected, day_data
from tests.support.plant_operations import make_plant, make_provider_plant, snapshot_for
from tests.support.trash_operations import (
    provider_sibling_plant,
    remaining_purge_work,
    revised_observation,
    sibling,
    sibling_plant,
)
from tests.support.workspace_isolation import sample_meter_horizon

pytestmark = pytest.mark.django_db(transaction=True)

LIST_URL = f"{BASE_URL}/injection-quantity-powerplant-list"


def dispatch_once(monkeypatch: pytest.MonkeyPatch) -> StubBroker:
    broker = StubBroker()
    monkeypatch.setattr(command, "make_broker", lambda: broker)
    with contextlib.suppress(CommandError):
        call_command("dispatch")
    return broker


def published(broker: StubBroker, queue: str) -> list[int]:
    return [Message.decode(data).args[0] for data in broker.queues[queue].queue]


def automate(plant: Plant, system: System, due: datetime) -> None:
    Plant.objects.filter(pk=plant.pk).update(
        automatic_calibration_enabled=True,
        automatic_calibration_enabled_by=system.member,
        next_calibration_check_at=due,
    )


def test_one_dispatch_run_publishes_other_plants_and_backs_off_a_failing_plant(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    system, failing = make_provider_plant(monkeypatch)
    healthy = provider_sibling_plant(system)
    assert healthy.current_configuration_id is not None
    run = request_calibration(
        Platform(system.admin),
        system.tenant.pk,
        healthy.region_id,
        healthy.pk,
        configuration_id=healthy.current_configuration_id,
        start_date=NOW.date() - timedelta(days=7),
        end_date=NOW.date() - timedelta(days=1),
    )
    automate(failing, system, NOW - timedelta(hours=2))
    automate(healthy, system, NOW - timedelta(hours=1))
    attempts: list[int] = []

    def prepare(plant_id: int, now: datetime | None = None) -> CalibrationRun | None:
        attempts.append(plant_id)
        if plant_id == failing.pk:
            raise ValueError("private preparation detail")
        return prepare_calibration(plant_id, now)

    monkeypatch.setattr("pyracast.plants.automation.prepare_calibration", prepare)
    broker = dispatch_once(monkeypatch)

    assert published(broker, "calibration") == [run.pk]
    assert attempts == [failing.pk, healthy.pk]
    status = DispatcherStatus.objects.get(phase="calibration")
    assert status.last_error == "items_failed:1"
    assert status.published == 1
    assert set(
        DispatcherStatus.objects.exclude(phase="calibration")
        .filter(last_error="")
        .values_list("phase", flat=True)
    ) == set(DispatcherPhase.values) - {"calibration"}
    failing.refresh_from_db()
    assert failing.next_calibration_check_at is not None
    assert failing.next_calibration_check_at > datetime.now(UTC)
    skipped = PlantEvent.objects.filter(plant=failing, action="calibration_automatic_skipped").get()
    assert skipped.details["reason"] == "preparation_failed"
    assert f"item=plant:{failing.pk}" in pyracast_logs.text
    assert "origin=" in pyracast_logs.text
    assert "private preparation detail" not in pyracast_logs.text

    dispatch_once(monkeypatch)
    assert attempts == [failing.pk, healthy.pk]


def test_a_failing_region_purge_does_not_stop_later_regions_and_is_deferred(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    system, _ = make_plant(monkeypatch)
    other = sibling(system)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    trash_region(Member(system.member), system.tenant.pk, other.pk)
    Region.objects.update(deleted_at=NOW - RETENTION - timedelta(days=1))
    attempts: list[int] = []
    original = trash._purge_region

    def purge(region: Region, plants: list[Plant], budget: trash._Budget) -> None:
        attempts.append(region.pk)
        if region.pk == system.region.pk:
            raise RuntimeError("private purge detail")
        original(region, plants, budget)

    monkeypatch.setattr("pyracast.trash._purge_region", purge)
    dispatch_once(monkeypatch)

    assert attempts == [system.region.pk, other.pk]
    assert Region.objects.filter(pk=system.region.pk).exists()
    assert not Region.objects.filter(pk=other.pk).exists()
    assert DispatcherStatus.objects.get(phase="retention").last_error == "items_failed:1"
    assert f"item=region:{system.region.pk}" in pyracast_logs.text
    assert "private purge detail" not in pyracast_logs.text

    dispatch_once(monkeypatch)
    assert attempts == [system.region.pk, other.pk]


def test_a_purge_beyond_its_budget_resumes_next_run_and_later_phases_still_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    for offset in range(3):
        snapshot_for(system, NOW.date() - timedelta(days=offset + 1))
    revised_observation(system, plant, 2)
    started = sibling_plant(system)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    trash_region(Member(system.member), system.tenant.pk, started.region_id)
    deleted_at = NOW - RETENTION - timedelta(days=1)
    Region.objects.filter(pk=started.region_id).update(deleted_at=deleted_at)
    monkeypatch.setattr("pyracast.trash.PURGE_CHUNK_SIZE", 1)
    monkeypatch.setattr("pyracast.trash.PURGE_STATEMENT_BUDGET", 2)
    work = remaining_purge_work()

    dispatch_once(monkeypatch)

    partial = Region.objects.get(pk=started.region_id)
    assert (partial.deleted_at, partial.purge_started_at is not None) == (deleted_at, True)
    assert Region.objects.get(pk=system.region.pk).purge_started_at is None
    assert set(DispatcherStatus.objects.values_list("phase", "last_error")) >= {
        ("retention", ""),
        ("metering", ""),
    }
    monkeypatch.setattr(timezone, "now", lambda: deleted_at + timedelta(days=1))
    with raises_code("trash_retention_expired"):
        restore_region(Member(system.member), system.tenant.pk, started.region_id)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    Region.objects.filter(pk=system.region.pk).update(deleted_at=deleted_at)
    assert remaining_purge_work() < work
    work = remaining_purge_work()

    for _ in range(work):
        if not Region.objects.filter(pk__in=(system.region.pk, started.region_id)).exists():
            break
        dispatch_once(monkeypatch)
        left = remaining_purge_work()
        assert left < work, "every cycle commits progress"
        work = left
        assert not (
            Region.objects.filter(pk=started.region_id).exists()
            and Region.objects.filter(pk=system.region.pk, purge_started_at__isnull=False).exists()
        ), "the started region finishes before a lower-numbered one starts"

    assert not Region.objects.filter(pk__in=(system.region.pk, started.region_id)).exists()
    assert not Plant.objects.filter(pk__in=(plant.pk, started.pk)).exists()
    assert not ForecastSnapshot.objects.exists()


@pytest.mark.parametrize(
    ("moment", "bounded"), [(NOW, False), (NEXT_NIGHT + timedelta(days=11), True)]
)
def test_a_failing_connection_does_not_stop_other_connections_or_publication(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    moment: datetime,
    bounded: bool,
) -> None:
    leave_out_prices(monkeypatch)
    system, _, failing = connected(monkeypatch)
    other_meter = Meter(realtime=8, code="40X0000000000002")
    healthy = connect(
        sibling_plant(system), system.admin, other_meter, identity=other_meter.identity
    )
    EpiasCollectionJob.objects.filter(connection=healthy).update(background=False)
    monkeypatch.setattr(timezone, "now", lambda: moment)
    from pyracast.metering.requirements import schedule_night

    failing_feed = MeterSubscription.objects.get(connection=failing).collection_id

    def enqueue(feed_id: int, now: datetime) -> list[int]:
        if feed_id == failing_feed:
            raise RuntimeError("private metering detail")
        return schedule_night(feed_id, now)

    monkeypatch.setattr(metering_scheduler, "schedule_night", enqueue)
    EpiasCollectionJob.objects.filter(connection=failing).delete()
    broker = dispatch_once(monkeypatch)

    pending = list(
        EpiasCollectionJob.objects.filter(connection=healthy, status="pending", background=False)
        .order_by("available_at", "pk")
        .values_list("pk", flat=True)
    )
    assert (len(pending) > 100) is bounded
    messages = [Message.decode(data) for data in broker.queues[METERING.queue].queue]
    if bounded:
        daily = EpiasCollectionJob.objects.get(
            connection=healthy,
            target_date=moment.date() - timedelta(days=1),
            retry_until__isnull=False,
        )
        expected = (METER_ACQUISITION.actor, daily.requirement_id)
    else:
        discovery = ScheduleDiscoveryJob.objects.get(dispatched_at=moment)
        expected = (OFFICIAL_SCHEDULE_DISCOVERY.actor, discovery.pk)
    assert [(message.actor_name, message.args[0]) for message in messages] == [expected]
    phase = DispatcherStatus.objects.get(phase="metering")
    assert phase.last_error == "items_failed:1"
    assert phase.published == 1
    assert f"item=collection:{failing_feed}" in pyracast_logs.text
    assert "private metering detail" not in pyracast_logs.text


def test_a_full_market_queue_leaves_acquisition_and_projection_due_until_it_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _linked = connected(monkeypatch)
    other_meter = Meter(realtime=8, code="40X0000000000002")
    other = connect(sibling_plant(system), system.admin, other_meter, identity=other_meter.identity)
    enqueue_due_epias_jobs(now=NEXT_NIGHT)
    job = EpiasCollectionJob.objects.get(
        connection=other, target_date=NOW.date(), source_kind="realtime_generation"
    )
    assert job.requirement_id is not None
    siblings = list(
        MeterRequirement.objects.filter(status="pending", background=False)
        .exclude(pk=job.requirement_id)
        .order_by("available_at", "pk")
    )
    urgent = (
        MeterRequirement.objects.filter(period__period_start=NOW.date(), status="pending")
        .exclude(pk=job.requirement_id)
        .get()
    )
    ready_projection(
        install_store(monkeypatch),
        job,
        day_data(other_meter.identity, job.target_date),
        NEXT_NIGHT,
        competing=[(METER, req.pk) for req in siblings],
        expect_next=(METER, urgent.pk),
    )
    broker = StubBroker()
    actors = register_actors(broker)
    for _ in range(QUEUE_DEPTH_LIMIT):
        actors[METERING.actor].send(0)

    assert command.dispatch_epias(actors, now=NEXT_NIGHT) == 0
    assert broker.queues[METERING.queue].qsize() == QUEUE_DEPTH_LIMIT
    assert not MarketAccount.objects.filter(reserved_until__isnull=False).exists()
    urgent = MeterRequirement.objects.get(period__period_start=NOW.date(), status="pending")

    broker.flush(METERING.queue)
    assert command.dispatch_epias(actors, now=NEXT_NIGHT) == 2
    messages = [Message.decode(data) for data in broker.queues[METERING.queue].queue]
    assert [(message.actor_name, message.args) for message in messages] == [
        (METER_ACQUISITION.actor, (urgent.pk,)),
        (METERING.actor, (job.pk,)),
    ]


def test_a_broken_market_scheduling_step_still_publishes_work_and_records_the_failure(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    _, _, linked = connected(monkeypatch)
    EpiasCollectionJob.objects.filter(connection=linked).update(background=False)

    def unavailable() -> None:
        raise RuntimeError("fixture failure")

    monkeypatch.setattr(command, "reconcile_production", unavailable)
    broker = dispatch_once(monkeypatch)
    phase = DispatcherStatus.objects.get(phase="metering")
    assert (phase.last_error, phase.published) == ("items_failed:1", 1)
    assert len(published(broker, METERING.queue)) == 1
    assert "metering_scheduling_failed" in pyracast_logs.text


def epias_client(handler: httpx.MockTransport) -> EpiasClient:
    return EpiasClient(httpx.Client(transport=handler), username=USERNAME, password=PASSWORD)


@pytest.mark.parametrize("feed_count", [25, 26, 51])
def test_each_group_of_due_feeds_downloads_the_settlement_directory_once(
    monkeypatch: pytest.MonkeyPatch, feed_count: int
) -> None:
    system, first = make_plant(monkeypatch)
    for identifier in range(1, feed_count + 1):
        feed = EpiasConnection.objects.create(
            plant=first if identifier == 1 else sibling_plant(system),
            provider_plant_id=identifier,
            eic=f"40X{identifier:013}",
            name=f"Meter {identifier}",
            connected_by=system.admin,
        )
        seed_activation(feed)
    first_cycle = NOW + timedelta(hours=9)
    now = first_cycle
    monkeypatch.setattr(timezone, "now", lambda: now)
    directory_requests: list[datetime] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert request.method == "GET"
        if str(request.url) == LIST_URL:
            directory_requests.append(timezone.now())
            return httpx.Response(
                200,
                json={
                    "items": [{"id": 7001, "eic": UNRELATED.eic, "name": "Other", "shortName": "S"}]
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": i, "eic": f"40X{i:013}", "name": "M", "shortName": "S"}
                    for i in range(1, feed_count + 1)
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        reconcile_market_directory(now)
        for scope in DirectoryScope:
            assert publish(scope, client, now).status == "succeeded"
        for cycle, expected_checked in enumerate((min(50, feed_count), feed_count, feed_count)):
            now = first_cycle + timedelta(seconds=30 * cycle)
            reconcile_market_directory(now)
            assert not due_directory_refreshes(now).exists()
            assert (
                EpiasConnection.objects.filter(settlement_checked_at__isnull=False).count()
                == expected_checked
            )
    assert directory_requests == [first_cycle]


def test_due_connections_share_one_settlement_list_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_meter_horizon(monkeypatch)
    system, _, first = connected(monkeypatch)
    second = EpiasConnection.objects.create(
        plant=sibling_plant(system),
        provider_plant_id=8,
        eic="40X0000000000002",
        name="Other provider plant",
        connected_by=system.admin,
    )
    seed_activation(second)
    EpiasConnection.objects.update(settlement_checked_at=None)
    lists: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if str(request.url) != LIST_URL:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": item.provider_plant_id,
                            "eic": item.eic,
                            "name": "RT",
                            "shortName": "R",
                        }
                        for item in (first, second)
                    ]
                },
            )
        assert str(request.url) == LIST_URL
        lists.append(request)
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": 7001, "eic": PROVIDER_PLANT.eic, "name": "n", "shortName": "s"},
                    {"id": 7002, "eic": second.eic, "name": "n", "shortName": "s"},
                ]
            },
        )

    client = epias_client(httpx.MockTransport(handler))
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: client)
    now = NEXT_NIGHT + timedelta(hours=1)
    enqueue_due_epias_jobs(now=now)
    assert lists == []
    due_dirs = list(due_directory_refreshes(now).order_by("available_at", "pk"))
    complete_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=now,
        extra_live_due=lambda *_: False,
        competing=[(DIRECTORY, row.pk) for row in due_dirs],
        expect_next=(DIRECTORY, due_dirs[0].pk) if due_dirs else None,
    )
    EpiasCollectionJob.objects.update(status="succeeded")
    monkeypatch.setattr(timezone, "now", lambda: now)
    reconcile_market_directory(now)
    for scope in DirectoryScope:
        publish(scope, client, now)
    reconcile_market_directory(now)
    assert len(lists) == 1
    assert set(
        EpiasConnection.objects.filter(pk__in=(first.pk, second.pk)).values_list(
            "settlement_plant_id", flat=True
        )
    ) == {7001, 7002}


def test_a_failed_settlement_lookup_is_retried_after_a_short_delay(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    sample_meter_horizon(monkeypatch)
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.update(settlement_checked_at=None)
    lists: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        lists.append(request)
        return httpx.Response(503)

    client = epias_client(httpx.MockTransport(handler))
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: client)
    failed_at = NEXT_NIGHT + timedelta(hours=1)
    enqueue_due_epias_jobs(now=failed_at)
    assert lists == []
    due_dirs = list(due_directory_refreshes(failed_at).order_by("available_at", "pk"))
    complete_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=failed_at,
        extra_live_due=lambda *_: False,
        competing=[(DIRECTORY, row.pk) for row in due_dirs],
        expect_next=(DIRECTORY, due_dirs[0].pk) if due_dirs else None,
    )
    EpiasCollectionJob.objects.update(status="succeeded")
    monkeypatch.setattr(timezone, "now", lambda: failed_at)
    refresh = publish(DirectoryScope.SETTLEMENT, client, failed_at)
    assert refresh.last_call_status == "503"
    assert len(lists) == 1
    assert "market_directory_refresh_failed" in pyracast_logs.text
    linked.refresh_from_db()
    assert linked.settlement_plant_id is None
    assert linked.settlement_checked_at is None
    retry_at = refresh.available_at
    assert not due_directory_refreshes(retry_at - timedelta(microseconds=1)).exists()
    assert len(lists) == 1
    assert due_directory_refreshes(retry_at).get() == refresh
    assert reserve(retry_at) == (DIRECTORY, refresh.pk)
    failed_at = retry_at
    assert not run_market_directory_refresh(refresh.pk, now=retry_at, require_reservation=True)
    assert len(lists) == 2


def test_a_due_check_backs_off_only_a_plant_that_is_still_automated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    automation._defer_due_check((plant.pk, plant.region_id, system.tenant.pk), NOW)
    plant.refresh_from_db()
    assert plant.next_calibration_check_at is None
    assert not PlantEvent.objects.filter(
        plant=plant, action="calibration_automatic_skipped"
    ).exists()


@pytest.mark.parametrize("change", ["feed_removed", "save_failed"])
def test_one_unwritable_feed_cannot_discard_the_shared_directory_result(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    change: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    first, second = [
        EpiasConnection.objects.create(
            plant=target, provider_plant_id=index, eic=f"40X{index:013}", connected_by=system.admin
        )
        for index, target in enumerate((plant, sibling_plant(system)), start=1)
    ]
    seed_activation(first)
    seed_activation(second)
    now = NEXT_NIGHT + timedelta(hours=1)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if str(request.url) != LIST_URL:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": item.provider_plant_id,
                            "eic": item.eic,
                            "name": "RT",
                            "shortName": "R",
                        }
                        for item in (first, second)
                    ]
                },
            )
        if change == "feed_removed":
            EpiasMeterEvidence.objects.filter(connection=first).delete()
            EpiasConnectionRevision.objects.filter(connection=first).delete()
            EpiasConnection.objects.filter(pk=first.pk).delete()
        return httpx.Response(
            200,
            json={"items": [{"id": 7001, "eic": UNRELATED.eic, "name": "Other", "shortName": "S"}]},
        )

    def reject_first_save(instance: EpiasConnection, **kwargs: object) -> None:
        if instance.pk == first.pk and change == "save_failed":
            raise RuntimeError("settlement write failed")

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
        pre_save.connect(reject_first_save, sender=EpiasConnection)
        try:
            monkeypatch.setattr(timezone, "now", lambda: now)
            reconcile_market_directory(now)
            for scope in DirectoryScope:
                assert publish(scope, provider, now).status == "succeeded"
            if change == "save_failed":
                with pytest.raises(ItemsFailedError) as caught:
                    reconcile_market_directory(now)
                assert caught.value.count == 1
            else:
                reconcile_market_directory(now)
        finally:
            pre_save.disconnect(reject_first_save, sender=EpiasConnection)
    assert requests == [AUTH_URL, LIST_URL.replace("injection-quantity-", ""), LIST_URL]
    second.refresh_from_db()
    assert second.settlement_checked_at == now
    if change == "save_failed":
        first.refresh_from_db()
        assert first.settlement_checked_at is None
        assert "market_directory_application_failed" in pyracast_logs.text
    else:
        assert not EpiasConnection.objects.filter(pk=first.pk).exists()
    assert MarketAccount.objects.get().lease_token is None


@pytest.mark.parametrize("change", ["region_trashed", "feed_removed", "configuration_removed"])
def test_nightly_scheduling_rechecks_the_target_after_selecting_a_feed(
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    system, plant, meter = connected(monkeypatch)
    EpiasCollectionJob.objects.all().delete()
    feed = MeterSubscription.objects.get(connection=meter).collection_id

    def change_target() -> None:
        if change == "region_trashed":
            trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        elif change == "feed_removed":
            from pyracast.metering.models import EpiasMeterEvidence, ScheduleKnowledge

            MeterSubscription.objects.filter(connection=meter).delete()
            ScheduleKnowledge.objects.filter(plant=plant).delete()
            EpiasMeterEvidence.objects.filter(connection=meter).delete()
            EpiasConnectionRevision.objects.filter(connection=meter).delete()
            meter.delete()
        else:
            Plant.objects.filter(pk=plant.pk).update(current_configuration=None)

    jobs, _ = paused_in(
        monkeypatch,
        subscriptions,
        "project_held",
        lambda: enqueue_due_epias_jobs(now=NEXT_NIGHT),
        change_target,
    )
    assert MeterRequirement.objects.filter(period__collection_id=feed, reason="nightly").exists()
    assert jobs == []
    assert not EpiasCollectionJob.objects.exists()
