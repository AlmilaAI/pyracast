import hashlib
import json
from calendar import monthrange
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.db import connection as database
from django.test import Client
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import OutboundMail
from pyracast.background.clock import Clock
from pyracast.epias import (
    AUTH_URL,
    BASE_URL,
    TIMEZONE,
    EpiasClient,
    EpiasDay,
    EpiasPlant,
    EpiasPmsPlant,
    EpiasScheduleUnit,
)
from pyracast.forecasts.validation import validate_binding
from pyracast.irradiance import local_day_bounds
from pyracast.metering import jobs as metering_jobs
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_controls import stop_official_resource
from pyracast.metering.market_priority import (
    DIRECTORY,
    DISCOVERY,
    METER,
    due_directory_refreshes,
    due_requirements,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterRequirement,
    OfficialResource,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedules import OfficialScheduleUnitInput, revoke_official_schedule
from pyracast.metering.scheduler import (
    enqueue_connection,
    enqueue_due_epias_jobs,
    repair_connection,
)
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import Row, Values
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import MethodIssue, PlantConfiguration
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.operations import submit_region
from pyracast.trash import trash_region
from tests.support.approvals import approve_region
from tests.support.concurrency import behind_open_transaction, committed_elsewhere
from tests.support.domain import NOW, FakeAdapter, System, make_system
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.job_states import (
    complete_meter_requirements,
    fail_meter_requirements,
    succeed_schedule_discovery_job,
)
from tests.support.market_directory import UNRELATED, publish
from tests.support.meter_acquisition import install_store, ready_projection
from tests.support.meter_acquisition import run_meter_job as run_epias_job
from tests.support.meter_periods import seed_activation
from tests.support.metering import PROVIDER_PLANT, day_data, run_admitted_epias_job
from tests.support.metering_settlement import SETTLEMENT, month_data
from tests.support.method_issues import enroll
from tests.support.official_schedule_jobs import JobProvider
from tests.support.retrospective import held_issue
from tests.support.support_visits import changes, editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)

MARKET_DAY = date(2026, 12, 10)
AFTERNOON = datetime(2026, 12, 10, 15, tzinfo=TIMEZONE)
JUNE = date(2026, 6, 1)
JUNE_END = date(2026, 6, 30)
NOVEMBER = date(2026, 11, 1)
REALTIME = EpiasSourceKind.REALTIME_GENERATION
SETTLEMENT_INJECTION = EpiasSourceKind.SETTLEMENT_INJECTION


def dates(first: date, last: date) -> set[date]:
    return {first + timedelta(days=offset) for offset in range((last - first).days + 1)}


def month_slots(months: set[date]) -> set[tuple[date, date]]:
    return {(month, month.replace(day=monthrange(month.year, month.month)[1])) for month in months}


def complete_plan_discovery(*connections: EpiasConnection) -> None:
    revisions = list(
        EpiasConnectionRevision.objects.filter(connection__in=connections)
        .select_related("connection__connected_by")
        .order_by("pk")
    )
    plants = tuple(EpiasPmsPlant(rev.provider_plant_id, rev.eic) for rev in revisions)
    units_by_pms = {
        rev.provider_plant_id: OfficialScheduleUnitInput(
            31, 10_000 + rev.connection.plant_id, f"40W{rev.connection.plant_id:012d}Z"
        )
        for rev in revisions
    }

    class _BatchDiscoveryProvider(JobProvider):
        def _catalog(self, organization_id: int) -> tuple[EpiasScheduleUnit, ...]:
            return tuple(
                EpiasScheduleUnit(u.uevcb_id, u.uevcb_eic, "Verified solar block")
                for u in units_by_pms.values()
                if u.organization_id == organization_id
            )

        def pms_plants(
            self, target_date: date, *, deadline: float | None = None
        ) -> tuple[EpiasPmsPlant, ...]:
            return plants

        def pms_schedule_units(
            self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
        ) -> tuple[EpiasScheduleUnit, ...]:
            unit = units_by_pms[pms_plant_id]
            return (EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, "Verified solar block"),)

        def schedule_organizations(
            self, target_date: date, *, deadline: float | None = None
        ) -> tuple[int, ...]:
            return (31,)

        def bulk_schedule_units(
            self,
            organization_ids: Sequence[int],
            target_date: date,
            *,
            deadline: float | None = None,
        ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
            return tuple(
                (org_id, unit) for org_id in organization_ids for unit in self._catalog(org_id)
            )

    provider = _BatchDiscoveryProvider()
    provider.retrieved_at = AFTERNOON
    jobs = ScheduleDiscoveryJob.objects.bulk_create(
        ScheduleDiscoveryJob(connection_revision=revision, available_at=AFTERNOON)
        for revision in revisions
    )
    for idx, job in enumerate(jobs):
        remaining = jobs[idx + 1 :]
        succeed_schedule_discovery_job(
            job,
            now=AFTERNOON,
            provider=provider,
            competing=[(DISCOVERY, row.pk) for row in remaining],
            expect_next=(DISCOVERY, remaining[0].pk) if remaining else None,
        )
    actor = next(conn.connected_by for conn in connections if conn.connected_by is not None)
    for mapping in OfficialScheduleMapping.objects.filter(
        connection_revision__in=revisions, revoked_at__isnull=True
    ):
        revoke_official_schedule(mapping.pk, actor=actor)
    for resource in OfficialResource.objects.all():
        stop_official_resource(
            resource.pk,
            actor=actor,
            expected_revision=resource.revision,
            reason="Clear unrelated official resource",
        )


def enabled_feed(
    monkeypatch: pytest.MonkeyPatch,
    start: date,
    *,
    first_capacity: date = MARKET_DAY,
    settlement_id: int | None = SETTLEMENT.id,
    now: datetime = AFTERNOON,
) -> tuple[System, EpiasConnection]:
    monkeypatch.setattr(timezone, "now", lambda: now)
    system = make_system()
    system.member.email = "member@example.com"
    system.member.save(update_fields=("email",))
    EmailAddress.objects.create(user=system.member, email=system.member.email, verified=True)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=start, name="Plant"),
        Values(100, 130, first_capacity),
    )
    assert plant.current_configuration_id is not None
    assert PROVIDER_PLANT.eic is not None
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=PROVIDER_PLANT.id,
        settlement_plant_id=settlement_id,
        eic=PROVIDER_PLANT.eic,
        name=PROVIDER_PLANT.name,
        connected_by=system.admin,
    )
    seed_activation(connection, now, code_run_start=connection.revision)
    return system, connection


@pytest.mark.parametrize("known_settlement", [True, False], ids=["settlement", "realtime-only"])
@pytest.mark.parametrize(
    ("start", "realtime_start", "months"),
    [
        (JUNE, date(2026, 9, 11), {date(2026, month, 1) for month in range(6, 12)}),
        (date(2026, 11, 20), date(2026, 11, 20), {NOVEMBER}),
        (
            date(2025, 1, 1),
            date(2026, 9, 11),
            {date(2025, 12, 1), *(date(2026, month, 1) for month in range(1, 12))},
        ),
        (MARKET_DAY, MARKET_DAY, set()),
    ],
    ids=["june", "november", "established", "today"],
)
def test_initial_collection_only_enqueues_eligible_days_and_months(
    monkeypatch: pytest.MonkeyPatch,
    known_settlement: bool,
    start: date,
    realtime_start: date,
    months: set[date],
) -> None:
    _, connection = enabled_feed(
        monkeypatch, start, settlement_id=SETTLEMENT.id if known_settlement else None
    )
    job_ids = set(enqueue_connection(connection, AFTERNOON, initial=True))
    repeated_ids = set(enqueue_connection(connection, AFTERNOON, initial=True))
    assert repeated_ids == job_ids
    jobs = EpiasCollectionJob.objects.filter(connection=connection)
    assert set(jobs.values_list("pk", flat=True)) == job_ids
    assert set(jobs.filter(source_kind=REALTIME).values_list("target_date", flat=True)) == dates(
        realtime_start, date(2026, 12, 9)
    )
    assert set(
        jobs.filter(source_kind=SETTLEMENT_INJECTION).values_list("target_date", "period_end_day")
    ) == month_slots(months if known_settlement else set())


def assert_complete_settlement(job: EpiasCollectionJob, first: date, last: date) -> None:
    snapshots = list(EpiasSnapshot.objects.filter(job=job).order_by("target_date"))
    assert [row.target_date for row in snapshots] == sorted(dates(first, last))
    for snapshot in snapshots:
        assert snapshot.complete
        assert snapshot.configuration_id == job.configuration_id
        assert snapshot.provider_plant["id"] == SETTLEMENT.id
        first_interval = datetime.combine(snapshot.target_date, datetime.min.time(), TIMEZONE)
        timestamps = [first_interval + timedelta(hours=index) for index in range(24)]
        assert [item["date"] for item in snapshot.raw_payload["items"]] == [
            stamp.isoformat() for stamp in timestamps
        ]
        assert [item["total"] for item in snapshot.raw_payload["items"]] == [1.5] * 24
        assert [row["period_start"] for row in snapshot.readings] == [
            stamp.isoformat() for stamp in timestamps
        ]
        assert [row["period_end"] for row in snapshot.readings] == [
            (stamp + timedelta(hours=1)).isoformat() for stamp in timestamps
        ]
        assert [Decimal(row["total_mwh"]) for row in snapshot.readings] == [Decimal("1.5")] * 24
        encoded = json.dumps(snapshot.raw_payload, sort_keys=True, separators=(",", ":")).encode()
        assert snapshot.content_sha256 == hashlib.sha256(encoded).hexdigest()


def test_a_plant_without_initial_work_ages_into_its_first_day_and_month(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, connection = enabled_feed(monkeypatch, MARKET_DAY)
    enqueue_connection(connection, AFTERNOON, initial=True)

    first_night = datetime(2026, 12, 11, 1, tzinfo=TIMEZONE)
    scheduled = set(enqueue_due_epias_jobs(now=first_night))
    jobs = EpiasCollectionJob.objects.filter(connection=connection)
    assert list(jobs.filter(pk__in=scheduled).values_list("source_kind", "target_date")) == [
        (REALTIME, MARKET_DAY)
    ]
    first = jobs.get(pk__in=scheduled)
    assert first.retry_until == first_night.replace(hour=9)
    assert set(enqueue_due_epias_jobs(now=first_night + timedelta(minutes=1))) == scheduled

    enqueue_due_epias_jobs(now=datetime(2027, 1, 1, 1, tzinfo=TIMEZONE))
    settlement_jobs = jobs.filter(source_kind=SETTLEMENT_INJECTION)
    assert set(settlement_jobs.values_list("target_date", "period_end_day")) == {
        (date(2026, 12, 1), date(2026, 12, 31))
    }


def test_nightly_collection_preserves_its_rolling_slots_and_monday_month(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, connection = enabled_feed(monkeypatch, date(2025, 1, 1))
    enqueue_connection(connection, AFTERNOON, initial=True)
    for market_day, months in (
        (date(2026, 12, 11), {date(2026, 10, 1), NOVEMBER}),
        (date(2026, 12, 14), {date(2026, 9, 1), date(2026, 10, 1), NOVEMBER}),
    ):
        night = datetime.combine(market_day, datetime.min.time(), TIMEZONE)
        scheduled = enqueue_due_epias_jobs(now=night + timedelta(hours=1))
        jobs = EpiasCollectionJob.objects.filter(pk__in=scheduled, connection=connection)
        assert set(
            jobs.filter(source_kind=REALTIME).values_list("target_date", flat=True)
        ) == dates(market_day - timedelta(days=7), market_day - timedelta(days=1))
        assert set(
            jobs.filter(source_kind=SETTLEMENT_INJECTION).values_list(
                "target_date", "period_end_day"
            )
        ) == month_slots(months)
        assert set(jobs.values_list("retry_until", flat=True)) == {night + timedelta(hours=9)}


def test_a_meter_connected_after_midnight_waits_until_the_next_settlement_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import cast

    from tests.support.metering import FixtureClient

    night = datetime(2026, 12, 11, tzinfo=TIMEZONE)
    connected_at = night + timedelta(minutes=1)
    enabled_feed(monkeypatch, JUNE, settlement_id=None, now=connected_at)
    for scope in DirectoryScope:
        assert (
            publish(scope, cast(EpiasClient, FixtureClient()), connected_at).status == "succeeded"
        )

    reconcile_market_directory(night + timedelta(hours=1))
    assert (
        not due_directory_refreshes(night + timedelta(hours=1))
        .filter(scope=DirectoryScope.SETTLEMENT)
        .exists()
    )
    reconcile_market_directory(night + timedelta(days=1))
    assert (
        due_directory_refreshes(night + timedelta(days=1))
        .filter(scope=DirectoryScope.SETTLEMENT)
        .exists()
    )


@pytest.mark.parametrize("interleaving", ["none", "trash", "replacement"])
def test_one_settlement_directory_read_enriches_only_current_eligible_feeds(
    monkeypatch: pytest.MonkeyPatch, interleaving: str
) -> None:
    system, first = enabled_feed(monkeypatch, date(2026, 6, 15), settlement_id=None)
    region = submit_region(
        Member(system.member), system.tenant.pk, name="Other site", latitude=39, longitude=28
    )
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        region.pk,
        PlantParameters(production_start=date(2026, 11, 20), name="Other"),
        Values(100, 130, MARKET_DAY),
    )
    approve_region(system.admin, region.pk, None, AFTERNOON, verified_market_code=False)
    plant.refresh_from_db()
    assert plant.current_configuration_id is not None
    second = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=8,
        eic="40X0000000000002",
        name="Other provider plant",
        connected_by=system.admin,
    )
    seed_activation(second, AFTERNOON, code_run_start=second.revision)
    complete_plan_discovery(first, second)
    second_match = EpiasPlant(7002, second.eic, second.name, "Other")
    initial_realtime = set(enqueue_connection(first, AFTERNOON, initial=True))
    enqueue_connection(second, AFTERNOON, initial=True)
    revision, updated_at = first.revision, first.updated_at
    night = datetime(2026, 12, 11, 1, tzinfo=TIMEZONE)
    monkeypatch.setattr(timezone, "now", lambda: night)
    calls: list[datetime] = []

    class Directory:
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return tuple(
                EpiasPlant(item.provider_plant_id, item.eic, item.name, "RT")
                for item in (first, second)
            )

        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            assert not database.in_atomic_block
            calls.append(timezone.now())
            if interleaving == "trash":
                committed_elsewhere(
                    lambda: trash_region(Member(system.member), system.tenant.pk, region.pk)
                )
            if interleaving == "replacement":
                committed_elsewhere(
                    lambda: EpiasConnection.objects.filter(pk=second.pk).update(
                        eic="40X0000000000003",
                        provider_plant_id=9,
                        revision=second.revision + 1,
                        updated_at=night,
                    )
                )
            return SETTLEMENT, second_match

    monkeypatch.setattr("pyracast.metering.client._cached_client", Directory)
    realtime_jobs = EpiasCollectionJob.objects.filter(source_kind=REALTIME)
    realtime_jobs.update(status=EpiasJobStatus.SUCCEEDED)
    enqueue_due_epias_jobs(now=night)
    assert calls == []
    nightly_jobs = realtime_jobs.filter(retry_until__isnull=False)
    assert nightly_jobs.exists()
    nightly_jobs.update(status=EpiasJobStatus.SUCCEEDED)
    complete_meter_requirements(
        MeterRequirement.objects.filter(background=False, status="pending"),
        now=night,
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    broker = StubBroker()
    actors = register_actors(broker)
    metering = dict(dispatcher.phases(actors, night))["metering"]
    assert metering().error == ""
    assert calls == []
    assert DIRECTORY in actors
    queue = broker.queues["epias"]
    [message] = [Message.decode(queue.get_nowait()) for _ in range(queue.qsize())]
    assert message.actor_name == DIRECTORY
    actors[message.actor_name](*message.args)
    actors[message.actor_name](*message.args)
    assert calls == []
    assert metering().error == ""
    message = Message.decode(queue.get_nowait())
    assert message.actor_name == DIRECTORY
    actors[message.actor_name](*message.args)
    actors[message.actor_name](*message.args)
    assert calls == [night]
    assert metering().error == ""
    assert all(Message.decode(data).actor_name != DIRECTORY for data in queue.queue)

    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.settlement_plant_id, first.revision, first.updated_at) == (
        SETTLEMENT.id,
        revision,
        updated_at,
    )
    jobs = EpiasCollectionJob.objects.filter(connection=first)
    assert (
        set(jobs.filter(pk__in=initial_realtime).values_list("pk", flat=True)) == initial_realtime
    )
    assert set(
        jobs.filter(source_kind=SETTLEMENT_INJECTION).values_list("target_date", "period_end_day")
    ) == month_slots({date(2026, month, 1) for month in range(6, 12)})
    assert second.settlement_plant_id == (second_match.id if interleaving == "none" else None)
    assert set(
        EpiasCollectionJob.objects.filter(
            connection=second, source_kind=SETTLEMENT_INJECTION
        ).values_list("target_date", "period_end_day")
    ) == (month_slots({NOVEMBER}) if interleaving == "none" else set())


@pytest.mark.parametrize("initial_match", [False, True], ids=["empty", "match"])
def test_the_first_month_discovers_the_settlement_identity_before_collecting_readings(
    monkeypatch: pytest.MonkeyPatch,
    initial_match: bool,
) -> None:
    install_store(monkeypatch)
    start = date(2026, 12, 1)
    system, linked = enabled_feed(monkeypatch, start, settlement_id=None)
    complete_plan_discovery(linked)
    night = datetime(2026, 12, 11, 1, tzinfo=TIMEZONE)
    next_check = night + timedelta(days=1)
    first_collection = datetime(2027, 1, 1, 1, tzinfo=TIMEZONE)
    now = night
    monkeypatch.setattr(timezone, "now", lambda: now)
    directory_requests: list[datetime] = []
    reading_pages: list[int] = []
    month = json.loads(month_data(SETTLEMENT, start, date(2026, 12, 31)).raw_payload)["items"]
    match = {
        "id": SETTLEMENT.id,
        "eic": linked.eic,
        "name": linked.name,
        "shortName": SETTLEMENT.short_name,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if request.method == "GET":
            if str(request.url) == f"{BASE_URL}/powerplant-list":
                return httpx.Response(
                    200, json={"items": [{**match, "id": linked.provider_plant_id}]}
                )
            assert str(request.url) == f"{BASE_URL}/injection-quantity-powerplant-list"
            directory_requests.append(now)
            items = (
                [match] if initial_match or now >= next_check else [{**match, "eic": UNRELATED.eic}]
            )
            return httpx.Response(200, json={"items": items})
        assert (request.method, str(request.url)) == ("POST", f"{BASE_URL}/injection-quantity")
        body = json.loads(request.content)
        assert body["powerplantId"] == SETTLEMENT.id
        number, size = body["page"]["number"], body["page"]["size"]
        reading_pages.append(number)
        return httpx.Response(
            200,
            json={
                "items": month[(number - 1) * size : number * size],
                "page": {"number": number, "size": size, "total": len(month)},
            },
        )

    def check_directory() -> None:
        reconcile_market_directory(now)
        for scope in DirectoryScope:
            refresh = publish(scope, provider, now)
            assert refresh.status == "succeeded"
        reconcile_market_directory(now)
        linked.refresh_from_db()
        assert linked.settlement_checked_at == (night if initial_match else now)
        assert refresh.published_edition is not None
        assert refresh.published_edition.acquired_at == now

    jobs = EpiasCollectionJob.objects.filter(connection=linked)
    settlement = jobs.filter(source_kind=SETTLEMENT_INJECTION)
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        provider = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr("pyracast.metering.client._cached_client", lambda: provider)
        enqueue_due_epias_jobs(now=now)
        jobs.filter(source_kind=REALTIME).update(status=EpiasJobStatus.SUCCEEDED)
        complete_meter_requirements(
            MeterRequirement.objects.filter(
                period__collection__source_kind=REALTIME, status="pending"
            ),
            now=now,
            extra_live_due=lambda *_: False,
            competing=(),
            expect_next=None,
        )
        check_directory()
        assert directory_requests == [night]
        assert linked.settlement_plant_id == (SETTLEMENT.id if initial_match else None)
        member = Client()
        member.force_login(system.member)
        response = member.get(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
            f"plants/{linked.plant_id}/production-source/"
        )
        assert response.status_code == 200
        assert response.json() == {"connected": True, "update_failed": False}
        reconcile_market_directory(night + timedelta(hours=1))
        assert not due_directory_refreshes(next_check - timedelta(microseconds=1)).exists()
        now = next_check
        check_directory()
        assert linked.settlement_plant_id == SETTLEMENT.id
        assert not settlement.exists()
        assert not EpiasSnapshot.objects.filter(connection=linked).exists()
        now = first_collection
        enqueue_due_epias_jobs(now=now)
        jobs.filter(source_kind=REALTIME).update(status=EpiasJobStatus.SUCCEEDED)
        job = settlement.get()
        assert job.requirement_id is not None
        complete_meter_requirements(
            due_requirements(now).filter(
                period__collection__source_kind=REALTIME, background=False
            ),
            now=now,
            extra_live_due=lambda *_: False,
            competing=[(METER, job.requirement_id)],
            expect_next=(METER, job.requirement_id),
        )
        assert (job.target_date, job.period_end_day) == (start, date(2026, 12, 31))
        assert reserve(now) == (METER, job.requirement_id)
        assert run_epias_job(job.pk, now=now)
    assert directory_requests == [night, next_check]
    assert reading_pages == list(range(1, 9))
    snapshots = EpiasSnapshot.objects.filter(job=job, complete=True).order_by("target_date")
    assert list(snapshots.values_list("target_date", flat=True)) == sorted(
        dates(start, date(2026, 12, 31))
    )
    for snapshot in snapshots:
        assert len(snapshot.readings) == 24
        assert {reading["total_mwh"] for reading in snapshot.readings} == {"1.5"}


def test_the_nightly_missing_oldest_probe_recovers_the_declaration_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = date(2026, 11, 20)
    _, connection = enabled_feed(monkeypatch, start)
    enqueue_connection(connection, AFTERNOON, initial=True)
    initial = EpiasCollectionJob.objects.filter(connection=connection, scheduled_for=AFTERNOON)
    initial.filter(source_kind=REALTIME, target_date=start).delete()
    initial.filter(source_kind=SETTLEMENT_INJECTION, target_date=NOVEMBER).delete()

    night = datetime(2026, 12, 11, 1, tzinfo=TIMEZONE)
    enqueue_due_epias_jobs(now=night)

    assert set(initial.filter(source_kind=REALTIME).values_list("target_date", flat=True)) == dates(
        start, date(2026, 12, 9)
    )
    assert set(
        EpiasCollectionJob.objects.filter(
            connection=connection, source_kind=SETTLEMENT_INJECTION
        ).values_list("target_date", "period_end_day")
    ) == month_slots({NOVEMBER})


def test_repairs_respect_the_production_start_and_each_nights_retry_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = date(2026, 10, 20)
    _, connection = enabled_feed(monkeypatch, start, settlement_id=None)
    configuration = connection.plant.current_configuration
    assert configuration is not None
    enqueue_connection(connection, AFTERNOON, initial=True)
    jobs = EpiasCollectionJob.objects.filter(connection=connection)
    jobs.update(status=EpiasJobStatus.FAILED, attempts=3)
    fail_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=AFTERNOON,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    previously_failed: dict[date, int] = {}
    for offset in range(31):
        night = datetime(2026, 12, 11, 1, tzinfo=TIMEZONE) + timedelta(days=offset)
        first = night.date() - timedelta(days=90)
        last = night.date() - timedelta(days=8)
        expected = [
            day
            for day in sorted(dates(first, last), reverse=True)
            if previously_failed.get(day, 0) < 3
        ][:31]
        ids = repair_connection(connection, configuration, night)
        assert repair_connection(connection, configuration, night) == ids
        repaired = jobs.filter(pk__in=ids)
        assert list(repaired.order_by("-target_date").values_list("target_date", flat=True)) == [
            target for target in expected if target >= start
        ]
        public = MeterRequirement.objects.filter(reason="repair", retry_until=night.replace(hour=9))
        assert (
            list(
                public.order_by("-period__period_start").values_list(
                    "period__period_start", flat=True
                )
            )
            == expected
        )
        assert all(job.retry_until == night.replace(hour=9) for job in repaired)
        fail_meter_requirements(
            MeterRequirement.objects.filter(status="pending"),
            now=night,
            mode="sent_failure",
            extra_live_due=lambda *_: False,
            competing=(),
            expect_next=None,
        )
        repaired.update(status=EpiasJobStatus.FAILED, attempts=3)
        for day in expected:
            previously_failed[day] = previously_failed.get(day, 0) + 1
    assert max(previously_failed.values()) == 3


@pytest.mark.parametrize(
    ("start", "month", "first_day"),
    [
        (date(2026, 6, 15), JUNE, date(2026, 6, 15)),
        (date(2025, 1, 1), date(2025, 12, 1), AFTERNOON.date() - timedelta(days=366)),
    ],
    ids=["june-start", "clipped-oldest-month"],
)
def test_settlement_publication_keeps_only_days_after_the_configuration_start(
    monkeypatch: pytest.MonkeyPatch, start: date, month: date, first_day: date
) -> None:
    _, connection = enabled_feed(monkeypatch, start)
    enqueue_connection(connection, AFTERNOON, initial=True)
    job = EpiasCollectionJob.objects.get(
        connection=connection, source_kind=SETTLEMENT_INJECTION, target_date=month
    )
    month_end = month.replace(day=monthrange(month.year, month.month)[1])
    data = month_data(SETTLEMENT, month, month_end)

    assert run_admitted_epias_job(job.pk, fetch=lambda *_: data, now=AFTERNOON)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (EpiasJobStatus.SUCCEEDED, "")
    assert_complete_settlement(job, first_day, month_end)


@pytest.mark.parametrize("keep_some_admitted_rows", [True, False], ids=["partial", "unpublished"])
def test_settlement_completion_uses_only_readings_since_production_started(
    monkeypatch: pytest.MonkeyPatch, keep_some_admitted_rows: bool
) -> None:
    start = date(2026, 6, 29)
    _, connection = enabled_feed(monkeypatch, start)
    enqueue_connection(connection, AFTERNOON, initial=True)
    job = EpiasCollectionJob.objects.get(
        connection=connection, source_kind=SETTLEMENT_INJECTION, target_date=JUNE
    )
    complete = month_data(SETTLEMENT, JUNE, JUNE_END)
    retained = [row for row in complete.readings if row.timestamp.date() < start]
    if keep_some_admitted_rows:
        retained.append(complete.readings[-24])
    data = replace(
        complete,
        readings=tuple(retained),
        raw_payload=json.dumps(
            {"items": [{"date": row.timestamp.isoformat(), "total": 1.5} for row in retained]}
        ),
    )

    assert not run_admitted_epias_job(job.pk, fetch=lambda *_: data, now=AFTERNOON)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.AWAITING_PUBLICATION
    assert job.last_error == (
        EpiasJobError.PARTIAL_DATA if keep_some_admitted_rows else EpiasJobError.UNPUBLISHED_DATA
    )
    assert list(
        EpiasSnapshot.objects.filter(job=job)
        .order_by("target_date")
        .values_list("target_date", "complete")
    ) == [(start, False), (JUNE_END, False)]


@pytest.mark.parametrize("linked", [False, True], ids=["legacy", "projection"])
def test_realtime_publication_excludes_pre_start_days_even_for_preexisting_jobs(
    monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    start = date(2026, 12, 8)
    _, connection = enabled_feed(monkeypatch, start, settlement_id=None)
    enqueue_connection(connection, AFTERNOON, initial=True)
    eligible = EpiasCollectionJob.objects.get(connection=connection, target_date=start)
    pre_start = start - timedelta(days=1)
    configuration = connection.plant.current_configuration
    assert configuration is not None
    older, _ = EpiasCollectionJob.objects.get_or_create(
        connection=connection,
        plant=connection.plant,
        connection_revision=connection.revision,
        configuration=configuration,
        source_kind=REALTIME,
        target_date=pre_start,
        scheduled_for=eligible.scheduled_for,
        defaults={
            "available_at": eligible.available_at,
            "provider_plant": eligible.provider_plant,
            "subscription": eligible.subscription if linked else None,
            "requirement": MeterRequirement.objects.get(period__period_start=pre_start)
            if linked
            else None,
        },
    )

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        with timezone.override(TIMEZONE):
            data = day_data(plant, day)
        return replace(
            data,
            raw_payload=json.dumps(
                {
                    "items": [
                        {"date": row.timestamp.isoformat(), "total": 1.5} for row in data.readings
                    ]
                }
            ),
        )

    assert run_admitted_epias_job(eligible.pk, fetch=fetch, now=AFTERNOON)
    assert not run_admitted_epias_job(older.pk, fetch=fetch, now=AFTERNOON)

    snapshots = list(EpiasSnapshot.objects.filter(connection=connection))
    assert [row.target_date for row in snapshots] == [start]
    assert snapshots[0].complete
    assert snapshots[0].readings[0]["period_start"] == "2026-12-08T00:00:00+03:00"
    assert snapshots[0].raw_payload["items"][0]["date"] == "2026-12-08T00:00:00+03:00"
    older.refresh_from_db()
    assert older.status == EpiasJobStatus.SUPERSEDED
    assert older.attempts == int(linked)
    assert older.last_error not in {EpiasJobError.PARTIAL_DATA, EpiasJobError.UNPUBLISHED_DATA}


def save_start(system: System, connection: EpiasConnection, day: date) -> PlantConfiguration:
    plant = connection.plant
    client = Client()
    client.force_login(system.member)
    response = client.put(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/",
        {
            "name": plant.name,
            "mounting_type": "fixed",
            "production_start": day.isoformat(),
            "expected_revision": plant.parameters_revision,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    assert configuration.production_start == day
    return configuration


def test_repair_ignores_a_replaced_configuration_even_when_the_current_one_has_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, connection = enabled_feed(monkeypatch, JUNE, settlement_id=None)
    previous = connection.plant.current_configuration
    assert previous is not None
    enqueue_connection(connection, AFTERNOON, initial=True)
    gap = date(2026, 11, 20)
    fail_meter_requirements(
        MeterRequirement.objects.filter(period__period_start=gap, status="pending"),
        now=AFTERNOON,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    current = save_start(system, connection, NOVEMBER)
    night = datetime(2026, 12, 11, 1, tzinfo=TIMEZONE)

    assert repair_connection(connection, previous, night) == []
    assert not MeterRequirement.objects.filter(reason="repair").exists()
    repaired = repair_connection(connection, current, night)
    job = EpiasCollectionJob.objects.get(pk__in=repaired)
    assert (job.configuration_id, job.target_date) == (current.pk, gap)


def test_a_start_date_edit_after_claim_supersedes_the_projection_and_releases_its_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, connection = enabled_feed(monkeypatch, NOVEMBER, settlement_id=None)
    enqueue_connection(connection, AFTERNOON, initial=True)
    job = EpiasCollectionJob.objects.get(connection=connection, target_date=NOVEMBER)
    ready_projection(
        install_store(monkeypatch),
        job,
        day_data(PROVIDER_PLANT, NOVEMBER),
        AFTERNOON,
        competing=(),
        expect_next=None,
    )
    lease = metering_jobs.claim_epias_job(job.pk, AFTERNOON)
    assert lease is not None

    save_start(system, connection, MARKET_DAY)
    job.refresh_from_db()
    assert (job.status, job.lease_token) == (EpiasJobStatus.RUNNING, lease.token)
    assert not metering_jobs._publish(lease, Clock(AFTERNOON + timedelta(seconds=1)))

    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    assert job.lease_token is None
    assert job.lease_expires_at is None
    assert not EpiasSnapshot.objects.filter(job=job).exists()


def test_a_support_start_date_edit_records_the_change_and_collects_the_new_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_start, new_start = date(2026, 12, 8), date(2026, 12, 6)
    system, connection = enabled_feed(monkeypatch, old_start, settlement_id=None)
    plant = connection.plant
    previous_id = plant.current_configuration_id
    client, visit = operator_in_visit(system.tenant)
    headers = support_headers(client, visit)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    payload = {
        "name": plant.name,
        "mounting_type": "fixed",
        "production_start": new_start.isoformat(),
        "expected_revision": plant.parameters_revision,
    }
    refused = client.put(url, payload, content_type="application/json", headers=headers)
    assert (refused.status_code, refused.json()["code"]) == (403, "support_read_only")
    plant.refresh_from_db()
    assert plant.current_configuration_id == previous_id
    assert not changes().objects.filter(visit=visit).exists()
    assert not EpiasCollectionJob.objects.filter(connection=connection).exists()

    editing_on(client, visit)
    saved = client.put(url, payload, content_type="application/json", headers=headers)
    assert saved.status_code == 200, saved.content
    plant.refresh_from_db()
    assert plant.current_configuration_id != previous_id
    assert list(
        changes().objects.filter(visit=visit).values_list("method", "resource", "site_id")
    ) == [("PUT", "regions/plants", plant.region_id)]
    assert list(
        EpiasCollectionJob.objects.filter(
            connection=connection, configuration_id=plant.current_configuration_id
        )
        .order_by("target_date")
        .values_list("source_kind", "target_date")
    ) == [(REALTIME, day) for day in sorted(dates(new_start, MARKET_DAY - timedelta(days=1)))]
    assert client.get(url + "production-source/", headers=headers).json() == {
        "connected": True,
        "update_failed": False,
    }


def test_moving_a_recent_start_earlier_creates_one_new_batch_during_a_scheduler_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_start = date(2026, 11, 30)
    new_start = date(2026, 11, 20)
    system, connection = enabled_feed(
        monkeypatch, old_start, first_capacity=old_start, settlement_id=None
    )
    old_id = connection.plant.current_configuration_id
    enqueue_connection(connection, AFTERNOON, initial=True)
    issues = set(MethodIssue.objects.values_list("pk", flat=True))
    mail = set(OutboundMail.objects.values_list("pk", flat=True))
    assert mail

    revised, _ = behind_open_transaction(
        lambda: save_start(system, connection, new_start),
        lambda: enqueue_due_epias_jobs(now=AFTERNOON),
    )
    connection.plant.refresh_from_db()
    new_jobs = EpiasCollectionJob.objects.filter(connection=connection, configuration=revised)
    before_replay = set(new_jobs.values_list("pk", flat=True))
    assert save_start(system, connection, new_start).pk == revised.pk
    enqueue_due_epias_jobs(now=AFTERNOON + timedelta(minutes=1))
    assert set(new_jobs.values_list("pk", flat=True)) == before_replay
    assert set(OutboundMail.objects.values_list("pk", flat=True)) == mail
    assert set(MethodIssue.objects.values_list("pk", flat=True)) == issues
    assert revised.pk != old_id
    assert list(new_jobs.order_by("target_date").values_list("source_kind", "target_date")) == [
        (REALTIME, day) for day in sorted(dates(new_start, date(2026, 12, 9)))
    ]


def test_moving_a_settlement_start_earlier_recollects_the_new_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_start = date(2026, 6, 15)
    new_start = date(2026, 6, 5)
    system, connection = enabled_feed(monkeypatch, old_start, first_capacity=old_start)
    enqueue_connection(connection, AFTERNOON, initial=True)
    july, july_end = date(2026, 7, 1), date(2026, 7, 31)
    older_july = EpiasCollectionJob.objects.get(
        connection=connection, source_kind=SETTLEMENT_INJECTION, target_date=july
    )
    july_response = month_data(SETTLEMENT, july, july_end)
    assert run_admitted_epias_job(older_july.pk, fetch=lambda *_: july_response, now=AFTERNOON)
    held_july = set(EpiasSnapshot.objects.filter(job=older_july).values_list("pk", flat=True))
    old_configuration = older_july.configuration
    facts = enroll(
        system,
        connection.plant,
        monkeypatch,
        at=AFTERNOON,
        rows=(Row(1, old_start, 100, 130),),
    )
    evidence_cutoff = AFTERNOON + timedelta(minutes=1)
    issued = held_issue(
        facts,
        day=MARKET_DAY + timedelta(days=1),
        slot=AFTERNOON,
        cutoff_at=evidence_cutoff,
        issued_at=evidence_cutoff,
        inputs={"meter_snapshot_ids": sorted(held_july)},
    )
    mail = set(OutboundMail.objects.values_list("pk", flat=True))
    revised = save_start(system, connection, new_start)
    new_jobs = EpiasCollectionJob.objects.filter(connection=connection, configuration=revised)
    current_june = new_jobs.get(source_kind=SETTLEMENT_INJECTION, target_date=JUNE)
    june_response = month_data(SETTLEMENT, JUNE, JUNE_END)
    assert run_admitted_epias_job(current_june.pk, fetch=lambda *_: june_response, now=AFTERNOON)
    assert not run_admitted_epias_job(
        current_june.pk, fetch=lambda *_: pytest.fail("Duplicate fetch"), now=AFTERNOON
    )
    assert (
        set(EpiasSnapshot.objects.filter(job=older_july).values_list("pk", flat=True)) == held_july
    )
    july_start, _ = local_day_bounds(july, old_configuration.timezone)
    _, july_finish = local_day_bounds(july_end, old_configuration.timezone)
    assert select_measurements(revised, july_start, july_finish, evidence_cutoff) == ([], [])
    _, old_snapshot_ids = select_measurements(
        old_configuration, july_start, july_finish, evidence_cutoff
    )
    assert set(old_snapshot_ids) == held_july
    issued.refresh_from_db()
    assert issued.configuration_id == old_configuration.pk
    assert issued.inputs == {"meter_snapshot_ids": sorted(held_july)}
    assert list(MethodIssue.objects.values_list("pk", flat=True)) == [issued.pk]
    assert set(OutboundMail.objects.values_list("pk", flat=True)) == mail
    assert set(
        new_jobs.filter(source_kind=REALTIME).values_list("target_date", flat=True)
    ) == dates(date(2026, 9, 11), date(2026, 12, 9))
    assert set(
        new_jobs.filter(source_kind=SETTLEMENT_INJECTION).values_list(
            "target_date", "period_end_day"
        )
    ) == month_slots({date(2026, month, 1) for month in range(6, 12)})
    assert_complete_settlement(current_june, new_start, JUNE_END)


def test_moving_the_start_later_fences_a_running_month_and_clips_its_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, connection = enabled_feed(
        monkeypatch, date(2026, 6, 15), first_capacity=date(2026, 6, 25)
    )
    enqueue_connection(connection, AFTERNOON, initial=True)
    running = EpiasCollectionJob.objects.get(
        connection=connection, source_kind=SETTLEMENT_INJECTION, target_date=JUNE
    )
    from pyracast.metering.jobs import run_epias_job as project

    store = install_store(monkeypatch)
    current_start = date(2026, 6, 20)
    data = month_data(SETTLEMENT, JUNE, JUNE_END)

    def fetch(_plant: EpiasPlant, _day: date) -> EpiasDay:
        assert MeterRequirement.objects.get(epiascollectionjob=running).status == "running"
        assert EpiasCollectionJob.objects.get(pk=running.pk).status == EpiasJobStatus.PENDING
        committed_elsewhere(lambda: save_start(system, connection, current_start))
        return data

    assert not run_admitted_epias_job(running.pk, fetch=fetch, now=AFTERNOON)
    running.refresh_from_db()
    assert running.status == EpiasJobStatus.SUPERSEDED
    assert not EpiasSnapshot.objects.filter(job=running).exists()
    connection.plant.refresh_from_db()
    replacement = EpiasCollectionJob.objects.get(
        connection=connection,
        configuration_id=connection.plant.current_configuration_id,
        source_kind=SETTLEMENT_INJECTION,
        target_date=JUNE,
    )
    assert replacement.requirement_id == running.requirement_id
    assert len(store.receipts) == 1
    assert project(replacement.pk, now=AFTERNOON + timedelta(minutes=1))
    assert_complete_settlement(replacement, current_start, JUNE_END)


def test_moving_the_start_later_supersedes_pending_and_delayed_jobs_at_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, connection = enabled_feed(
        monkeypatch, date(2026, 6, 15), first_capacity=date(2026, 6, 25)
    )
    enqueue_connection(connection, AFTERNOON, initial=True)
    jobs = EpiasCollectionJob.objects.filter(
        connection=connection, configuration_id=connection.plant.current_configuration_id
    )
    delayed = jobs.filter(source_kind=REALTIME).earliest("target_date")
    jobs.filter(pk=delayed.pk).update(available_at=AFTERNOON + timedelta(hours=1), attempts=1)
    old_job_ids = set(jobs.values_list("pk", flat=True))

    save_start(system, connection, date(2026, 6, 20))

    assert set(jobs.values_list("pk", flat=True)) == old_job_ids
    assert set(jobs.values_list("status", flat=True)) == {EpiasJobStatus.SUPERSEDED}


def test_oldest_settlement_month_clips_private_days_to_366_days_before_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, link = enabled_feed(monkeypatch, date(2025, 1, 1))
    enqueue_connection(link, AFTERNOON, initial=True)
    first, last = date(2025, 12, 1), date(2025, 12, 31)
    job = EpiasCollectionJob.objects.get(
        connection=link, source_kind=SETTLEMENT_INJECTION, target_date=first
    )
    assert job.period_end_day == last
    assert run_admitted_epias_job(
        job.pk, fetch=lambda *_: month_data(SETTLEMENT, first, last), now=AFTERNOON
    )
    assert_complete_settlement(job, date(2025, 12, 9), last)


def test_settlement_keeps_the_complete_part_of_the_first_market_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.weather_history_eligibility import (
        MeterEvidenceWindow,
        batched_meter_evidence,
    )
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.meter_periods import job_for

    day = date(2026, 6, 15)
    _, link = enabled_feed(monkeypatch, day, first_capacity=day)
    config = link.plant.current_configuration
    assert config is not None
    PlantConfiguration.objects.filter(pk=config.pk).update(timezone="UTC")
    config.refresh_from_db()
    start, end = local_day_bounds(day, "Europe/Istanbul")
    window = MeterEvidenceWindow(config.pk, "net_export", config.code_run, day, day, start, end)
    month = month_data(SETTLEMENT, JUNE, JUNE_END)
    first = (day.day - 1) * 24
    for i, (readings, expected_len) in enumerate(
        (((), 0), (month.readings[first : first + 8], 5), (month.readings, 21))
    ):
        at = AFTERNOON + timedelta(minutes=i)
        job = job_for(
            link,
            config,
            SETTLEMENT_INJECTION,
            JUNE,
            at,
            period_end_day=JUNE_END,
            retry_until=at + timedelta(hours=1),
        )
        data = replace(
            month,
            collected_at=at,
            readings=readings,
            raw_payload=json.dumps(
                {"items": [{"date": r.timestamp.isoformat(), "total": 1.5} for r in readings]}
            ),
        )
        assert run_admitted_epias_job(job.pk, fetch=lambda *_, answer=data: answer, now=at) == (
            i == 2
        )
        snapshot = EpiasSnapshot.objects.get(job=job, target_date=day)
        assert (snapshot.complete, len(snapshot.readings)) == (i == 2, expected_len)
        if i == 2:
            original_id = snapshot.pk
    for i, readings in enumerate((month.readings[first : first + 8], ()), 3):
        at = AFTERNOON + timedelta(minutes=i)
        reread = job_for(
            link,
            config,
            SETTLEMENT_INJECTION,
            JUNE,
            at,
            period_end_day=JUNE_END,
            retry_until=at + timedelta(hours=1),
        )
        data = replace(
            month,
            collected_at=at,
            readings=readings,
            raw_payload=json.dumps(
                {"items": [{"date": r.timestamp.isoformat(), "total": 1.5} for r in readings]}
            ),
        )
        assert not run_admitted_epias_job(reread.pk, fetch=lambda *_, answer=data: answer, now=at)
        assert not EpiasSnapshot.objects.filter(job=reread).exists()
    cutoff = AFTERNOON + timedelta(hours=1)
    evidence = batched_meter_evidence({link.plant_id: window}, cutoff, {link.plant_id: link.plant})
    assert evidence[link.plant_id].expected == {day}
    rows, ids = select_measurements(config, start, end, cutoff)
    assert [r.starts_at for r in rows] == [start + timedelta(hours=h) for h in range(3, 24)]
    assert ids == [original_id]
    assert select_plant_meter(link.plant, start, end, cutoff) == (rows, 0)
