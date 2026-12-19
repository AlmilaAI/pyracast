import json
import logging
from calendar import monthrange
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
from django.db import connection
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.background.clock import Clock
from pyracast.epias import (
    AUTH_URL,
    BASE_URL,
    EpiasClient,
    EpiasDay,
    EpiasError,
    EpiasPlant,
)
from pyracast.errors import DomainError, ForbiddenError
from pyracast.irradiance import local_day_bounds
from pyracast.metering import market_directory
from pyracast.metering.code_state import plant_code_state, workspace_code_state
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryScope
from pyracast.metering.directory_reconcile import _apply_proposal, reconcile_market_directory
from pyracast.metering.jobs import pending_epias_ids
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_directory import (
    deliver_market_directory,
    request_directory_refresh,
    run_market_directory_refresh,
)
from pyracast.metering.market_priority import DIRECTORY, METER, due_directory_refreshes
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    MarketAccount,
    MeterIncident,
    MeterRequirement,
    PlantCodeProposal,
)
from pyracast.metering.operations import reconnect_epias
from pyracast.metering.plant_codes import connect_proposal
from pyracast.metering.scheduler import (
    enqueue_due_epias_jobs,
    enqueue_initial_backfill,
    enqueue_settlement_backfill,
)
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.regions.models import Region
from tests.support.concurrency import (
    FirstRead,
    behind_open_transaction,
    committed_elsewhere,
    delivered_again_while_first_reads,
)
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.market_directory import UNRELATED, publish
from tests.support.meter_acquisition import install_store
from tests.support.meter_acquisition import run_meter_job as run_epias_job
from tests.support.meter_periods import CODE, Meter, attach
from tests.support.metering import (
    NEXT_NIGHT,
    connected,
    disconnect,
    run_admitted_epias_job,
    unconnected,
)
from tests.support.metering_settlement import (
    SETTLEMENT,
    SettlementClient,
    link_settlement,
    month_data,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_month_collection_splits_immutable_daily_sources_without_manual_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = link_settlement(monkeypatch)
    assert linked.settlement_plant_id == 7001
    jobs = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
    assert jobs.count() == 12
    assert EpiasCollectionJob.objects.filter(source_kind="realtime_generation").count() == 90
    assert jobs.earliest("target_date").target_date == date(2025, 11, 1)
    assert list(jobs.order_by("target_date").values_list("target_date", "period_end_day")) == [
        (date(year, month, 1), date(year, month, monthrange(year, month)[1]))
        for year, month in [(2025, 11), (2025, 12), *((2026, month) for month in range(1, 11))]
    ]
    job = jobs.get(target_date=date(2026, 9, 1))
    prepared: list[int] = []

    def prepare(plant_id: int, now: datetime | None = None) -> None:
        assert connection.in_atomic_block
        assert EpiasSnapshot.objects.filter(job=job).count() == 30
        prepared.append(plant_id)

    monkeypatch.setattr("pyracast.plants.preparation.prepare_calibration", prepare)
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", SettlementClient)
    assert run_admitted_epias_job(job.pk, now=NOW)
    assert not run_admitted_epias_job(job.pk, now=NOW)
    snapshots = EpiasSnapshot.objects.filter(job=job).order_by("target_date")
    assert snapshots.count() == 30
    assert prepared == [linked.plant_id]
    assert not ProductionObservation.objects.exists()
    for snapshot in snapshots:
        assert snapshot.source_kind == "settlement_injection"
        assert snapshot.provider_plant["id"] == 7001
        assert snapshot.provider_plant["eic"] == linked.eic
        assert snapshot.normalization_policy == "hour-start-istanbul-v1"
        assert snapshot.endpoint == f"{BASE_URL}/injection-quantity"
        assert snapshot.complete
        assert len(snapshot.readings) == len(snapshot.raw_payload["items"]) == 24
        assert snapshot.raw_payload["items"][10]["hour"] == 10
        assert snapshot.readings[10]["period_start"].endswith("T10:00:00+03:00")
        assert snapshot.readings[10]["period_end"].endswith("T11:00:00+03:00")
        assert {r["total_mwh"] for r in snapshot.readings} == {"1.5"}


@pytest.mark.parametrize("throttled_page", [1, 4, 8])
def test_a_throttled_settlement_page_pauses_the_account_before_another_request(
    monkeypatch: pytest.MonkeyPatch, throttled_page: int
) -> None:
    linked = link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.get(
        connection=linked, source_kind="settlement_injection", target_date=date(2026, 10, 1)
    )
    assert job.period_end_day is not None
    rows = json.loads(month_data(SETTLEMENT, job.target_date, job.period_end_day).raw_payload)[
        "items"
    ]
    pages: list[int] = []
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)

    def respond(request: httpx.Request) -> httpx.Response:
        from pyracast.metering.models import MeterTransmission

        assert not connection.in_atomic_block
        tx = MeterTransmission.objects.get(requirement_id=job.requirement_id, status="armed")
        assert tx.token == MarketAccount.objects.get().lease_token
        if str(request.url) == AUTH_URL:
            assert tx.call_kind == "sign_in"
            return httpx.Response(201, text=TICKET)
        assert (request.method, str(request.url)) == ("POST", f"{BASE_URL}/injection-quantity")
        page = json.loads(request.content)["page"]
        number, size = page["number"], page["size"]
        assert (tx.call_kind, tx.page_number) == ("data_page", number)
        pages.append(number)
        if number == throttled_page and len(pages) == throttled_page:
            return httpx.Response(429, headers={"Retry-After": "75"})
        return httpx.Response(
            200,
            json={
                "items": rows[(number - 1) * size : number * size],
                "page": {**page, "total": len(rows)},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: client)
        assert not run_admitted_epias_job(job.pk, now=NOW)
        deadline = NOW + timedelta(seconds=75)
        assert MarketAccount.objects.get().provider_pause_until == deadline
        assert reserve(deadline - timedelta(microseconds=1)) is None
        job.refresh_from_db()
        assert job.requirement
        assert (job.requirement.status, job.requirement.attempts, job.requirement.available_at) == (
            "pending",
            0,
            deadline,
        )
        assert not EpiasSnapshot.objects.filter(job=job).exists()
        assert pages == list(range(1, throttled_page + 1))
        assert run_admitted_epias_job(job.pk, now=deadline)
        assert pages == list(range(1, throttled_page + 1)) + list(range(1, 9))
        job.refresh_from_db()
        assert job.requirement
        assert job.requirement.generation == 2
        assert job.requirement.attempts == 1


@pytest.mark.parametrize("empty", [True, False])
def test_unpublished_or_partial_rereads_preserve_complete_settlement_until_reconciled(
    monkeypatch: pytest.MonkeyPatch,
    empty: bool,
) -> None:
    link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.get(
        source_kind="settlement_injection", target_date=date(2026, 9, 1)
    )
    full = month_data(SETTLEMENT, job.target_date, date(2026, 9, 30))
    assert run_admitted_epias_job(job.pk, fetch=lambda *_: full, now=NOW)
    original = EpiasSnapshot.objects.get(job=job, target_date=date(2026, 9, 1))
    identifiers = enqueue_due_epias_jobs(now=NEXT_NIGHT)
    assert len(identifiers) == 9
    revised = EpiasCollectionJob.objects.get(
        pk__in=identifiers, source_kind="settlement_injection", target_date=job.target_date
    )
    EpiasCollectionJob.objects.filter(pk__in=identifiers, source_kind="realtime_generation").update(
        status="succeeded"
    )
    rows = (
        ()
        if empty
        else (replace(full.readings[0], total=Decimal(0)), replace(full.readings[1], total=None))
    )
    raw = {
        "items": []
        if empty
        else [
            {"date": full.readings[0].timestamp.isoformat(), "hour": 0, "total": 0},
            {"date": full.readings[1].timestamp.isoformat(), "hour": 1, "total": None},
        ]
    }
    store = install_store(monkeypatch)
    from tests.support.job_states import complete_meter_requirements

    realtime_checks = MeterRequirement.objects.filter(
        epiascollectionjob__pk__in=identifiers,
        period__collection__source_kind="realtime_generation",
        status="pending",
    )
    settlement_checks = list(
        MeterRequirement.objects.filter(
            epiascollectionjob__pk__in=identifiers,
            period__collection__source_kind="settlement_injection",
            status="pending",
        ).order_by("available_at", "pk")
    )
    complete_meter_requirements(
        realtime_checks,
        now=NEXT_NIGHT,
        extra_live_due=lambda *_: False,
        competing=[(METER, req.pk) for req in settlement_checks],
        expect_next=(METER, settlement_checks[0].pk),
    )
    partial = replace(full, readings=rows, raw_payload=json.dumps(raw))
    assert not run_epias_job(revised.pk, fetch=lambda *_: partial, now=NEXT_NIGHT)
    revised.refresh_from_db()
    assert revised.status == "superseded"
    assert revised.requirement
    assert revised.requirement.status == ("completed_empty" if empty else "completed_partial")
    assert revised.requirement.attempts == 1
    assert revised.pk not in pending_epias_ids(NOW + timedelta(days=2))
    assert not run_epias_job(revised.pk, fetch=lambda *_: full, now=NOW + timedelta(days=2))
    latest = store.held(revised.requirement)
    assert latest
    assert latest.data.readings == rows
    assert latest.data.raw_payload != full.raw_payload
    assert MeterIncident.objects.get().fault_kind == "withdrawal_conflict"
    assert not EpiasSnapshot.objects.filter(job=revised).exists()
    original.refresh_from_db()
    assert original.complete
    assert len(original.readings) == 24
    configuration = original.configuration
    start, end = local_day_bounds(original.target_date, configuration.timezone)
    selected, ids = select_measurements(configuration, start, end, latest.available_at)
    shown = [(row.starts_at, row.energy_mwh, row.source) for row in selected]
    assert shown == [
        (start + timedelta(hours=hour), 1.5, "settlement_injection") for hour in range(24)
    ]
    assert ids == [original.pk]
    next_ids = enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(days=1))
    assert len(next_ids) == 9
    monday_ids = enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(days=6))
    assert len(monday_ids) == 10
    assert enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(days=6)) == monday_ids


@pytest.mark.parametrize(
    "outcome", ["resolved", "missing", "failure", "revision_changed", "permit_expired"]
)
def test_existing_connections_resolve_eic_outside_locks_with_daily_bound_and_revision_check(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(settlement_checked_at=None)
    calls: list[str] = []

    class Resolver(SettlementClient):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            assert not connection.in_atomic_block
            calls.append("list")
            if outcome == "permit_expired":
                MarketAccount.objects.update(lease_expires_at=NOW)
            if outcome == "failure":
                raise EpiasError("request_failed")
            return (UNRELATED,) if outcome == "missing" else (SETTLEMENT,)

    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", Resolver)
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    now = NEXT_NIGHT + timedelta(hours=1)
    identifiers = enqueue_due_epias_jobs(now=now)
    assert len(identifiers) == 7
    assert calls == []
    from tests.support.job_states import complete_meter_requirements

    complete_meter_requirements(
        MeterRequirement.objects.filter(epiascollectionjob__pk__in=identifiers, status="pending"),
        now=now,
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    EpiasCollectionJob.objects.filter(pk__in=identifiers).update(status="succeeded")
    monkeypatch.setattr(timezone, "now", lambda: now)
    reconcile_market_directory(now)
    for scope in DirectoryScope:
        refresh = publish(scope, cast(EpiasClient, Resolver()), now)
    if outcome == "revision_changed":
        from pyracast.metering import directory_reconcile

        apply = directory_reconcile._apply_connection

        def replace_before_lock(request: EpiasConnection) -> None:
            EpiasConnection.objects.filter(pk=linked.pk).update(revision=2, eic="40W000000000123R")
            apply(request)

        monkeypatch.setattr(directory_reconcile, "_apply_connection", replace_before_lock)
    reconcile_market_directory(now)
    linked.refresh_from_db()
    assert linked.settlement_plant_id == (7001 if outcome == "resolved" else None)
    if outcome == "resolved":
        settlement_jobs = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
        assert settlement_jobs.count() == 12
        assert settlement_jobs.earliest("target_date").target_date == date(2025, 11, 1)
        assert settlement_jobs.latest("target_date").period_end_day == date(2026, 10, 31)
        assert EpiasCollectionJob.objects.filter(source_kind="realtime_generation").count() == 97
    assert calls == ["list"]
    if outcome == "failure":
        assert linked.settlement_checked_at is None
        retry_at = refresh.available_at
        assert retry_at == now + timedelta(minutes=5)
        assert not due_directory_refreshes(retry_at - timedelta(microseconds=1)).exists()
        assert due_directory_refreshes(retry_at).get() == refresh
        now = retry_at
        assert not run_market_directory_refresh(refresh.pk, now=retry_at)
        assert calls == ["list", "list"]
    if outcome in {"resolved", "missing"}:
        reconcile_market_directory(now + timedelta(hours=2))
        assert not due_directory_refreshes(now + timedelta(hours=2)).exists()
    assert (linked.settlement_checked_at is None) == (
        outcome in {"revision_changed", "permit_expired", "failure"}
    )


def reserved_settlement_batch(monkeypatch: pytest.MonkeyPatch) -> tuple[EpiasConnection, datetime]:
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(settlement_checked_at=None)
    now = NEXT_NIGHT + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: now)
    identifiers = enqueue_due_epias_jobs(now=now)
    from tests.support.job_states import complete_meter_requirements

    complete_meter_requirements(
        MeterRequirement.objects.filter(epiascollectionjob__pk__in=identifiers, status="pending"),
        now=now,
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    EpiasCollectionJob.objects.filter(pk__in=identifiers).update(status="succeeded")
    reconcile_market_directory(now)
    publish(DirectoryScope.REALTIME, cast(EpiasClient, SettlementClient()), now)
    item = DirectoryRefresh.objects.get(scope="settlement")
    assert reserve(now, DIRECTORY) == (DIRECTORY, item.pk)
    return linked, now


def settlement_state(linked: EpiasConnection) -> tuple[Any, ...]:
    account = MarketAccount.objects.get(pk=1)
    return (
        (account.kind, account.work_id, account.lease_token, account.reserved_until),
        EpiasConnection.objects.values().get(pk=linked.pk),
        list(
            EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
            .order_by("pk")
            .values()
        ),
    )


def test_a_second_delivery_of_a_settlement_batch_in_flight_reads_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    linked, now = reserved_settlement_batch(monkeypatch)
    item = DirectoryRefresh.objects.get(scope="settlement")
    first_read = FirstRead()

    class HeldResolver(SettlementClient):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            first_read.wait_if_first()
            return super().list_settlement_plants(deadline=deadline)

    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", HeldResolver)

    reads, account, held_connection, held_jobs, _permit = delivered_again_while_first_reads(
        first_read,
        lambda: deliver_market_directory(item.pk),
        lambda: (
            first_read.count,
            *settlement_state(linked),
            MarketAccount.objects.values().get(pk=1),
        ),
    )

    assert reads == 1
    assert account[:2] == (DIRECTORY, item.pk)
    assert account[2] is not None
    assert (held_connection["settlement_checked_at"], held_jobs) == (None, [])
    assert first_read.count == 1
    reconcile_market_directory(now)
    linked.refresh_from_db()
    assert (linked.settlement_checked_at, linked.settlement_plant_id) == (now, 7001)
    periods = list(
        EpiasCollectionJob.objects.filter(source_kind="settlement_injection").values_list(
            "target_date", "period_end_day"
        )
    )
    assert len(periods) == len(set(periods)) == 12
    assert settlement_state(linked)[0] == ("", None, None, None)
    assert not [
        record
        for record in pyracast_logs.records
        if record.levelno >= logging.ERROR or "epias_settlement_" in record.getMessage()
    ]


def test_two_simultaneous_claims_of_a_reserved_settlement_batch_admit_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked, now = reserved_settlement_batch(monkeypatch)
    item = DirectoryRefresh.objects.get(scope="settlement")

    def claim() -> Any:
        return market_directory._claim(item.pk, Clock(now), require_reservation=True)

    winner, loser = behind_open_transaction(claim, claim, expect_waiter="returns")

    assert winner is not None
    assert loser is None
    assert winner.refresh_id == item.pk
    assert winner.scope == DirectoryScope.SETTLEMENT
    assert settlement_state(linked)[0][:3] == (DIRECTORY, item.pk, winner.token)


@pytest.mark.parametrize("changed", ["eic", "source_id", "source_kind"])
def test_changed_pinned_identity_cannot_publish(
    monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    linked = link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.filter(source_kind="settlement_injection").first()
    assert job is not None
    if changed == "source_kind":
        EpiasCollectionJob.objects.filter(
            connection=linked,
            source_kind="realtime_generation",
            target_date=job.target_date,
            scheduled_for=job.scheduled_for,
        ).delete()

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        if changed == "eic":
            EpiasConnection.objects.filter(pk=linked.pk).update(eic="40W000000000123R")
        elif changed == "source_id":
            EpiasConnection.objects.filter(pk=linked.pk).update(settlement_plant_id=2)
        else:
            EpiasCollectionJob.objects.filter(pk=job.pk).update(source_kind="realtime_generation")
        assert job.period_end_day is not None
        return month_data(plant, day, job.period_end_day)

    assert not run_admitted_epias_job(job.pk, fetch=fetch, now=NOW)
    job.refresh_from_db()
    assert job.status == "superseded"
    assert not EpiasSnapshot.objects.exists()


def test_settlement_publication_persists_while_calibration_preparation_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.filter(source_kind="settlement_injection").first()
    assert job is not None
    assert job.period_end_day is not None
    data = month_data(SETTLEMENT, job.target_date, job.period_end_day)

    def fail(plant_id: int, now: datetime | None = None) -> None:
        assert EpiasSnapshot.objects.filter(job=job).exists()
        raise RuntimeError("Preparation interrupted")

    monkeypatch.setattr("pyracast.plants.preparation.prepare_calibration", fail)
    assert run_admitted_epias_job(job.pk, fetch=lambda *_: data, now=NOW)
    assert EpiasSnapshot.objects.filter(job=job).count() == 31
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    plant = Plant.objects.get(pk=linked.plant_id)
    assert plant.calibration_preparation_due_at is not None


@pytest.mark.parametrize("revocation", ["configuration", "approval"])
def test_settlement_discovery_stops_before_http_when_configuration_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    revocation: str,
) -> None:
    system, plant, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(settlement_checked_at=None)
    if revocation == "configuration":
        Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    else:
        Region.objects.filter(pk=system.region.pk).update(status="suspended")

    def forbidden() -> EpiasClient:
        pytest.fail("Unavailable configurations must not access provider credentials.")

    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", forbidden)
    reconcile_market_directory(NEXT_NIGHT)
    assert not DirectoryRefresh.objects.exists()
    linked.refresh_from_db()
    assert linked.settlement_checked_at is None


def test_settlement_backfill_requires_a_configuration_and_a_verified_settlement_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, linked = connected(monkeypatch)
    jobs = list(EpiasCollectionJob.objects.order_by("pk").values_list("pk", flat=True))
    assert linked.settlement_plant_id is None
    assert enqueue_settlement_backfill(linked, NOW) == []
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    linked = EpiasConnection.objects.select_related("plant__current_configuration").get(
        pk=linked.pk
    )
    assert enqueue_initial_backfill(linked, NOW) == []
    assert enqueue_settlement_backfill(linked, NOW) == []
    assert list(EpiasCollectionJob.objects.order_by("pk").values_list("pk", flat=True)) == jobs


def test_a_resolved_settlement_id_survives_omission_and_requires_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = link_settlement(monkeypatch)
    now = NEXT_NIGHT + timedelta(hours=1)
    identifiers = enqueue_due_epias_jobs(now=now)
    from tests.support.job_states import complete_meter_requirements

    complete_meter_requirements(
        MeterRequirement.objects.filter(epiascollectionjob__pk__in=identifiers, status="pending"),
        now=now,
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    EpiasCollectionJob.objects.filter(pk__in=identifiers).update(status="succeeded")
    candidates = [{"directory": "settlement", "id": 7001, "name": "Solar"}]
    EpiasConnection.objects.filter(pk=linked.pk).update(
        settlement_plant_id=7001, settlement_candidates=candidates, settlement_checked_at=None
    )
    requests: list[str] = []

    class Directory(SettlementClient):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            requests.append("list")
            return (EpiasPlant(7001, None, "Solar", "Solar"), UNRELATED)

    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", Directory)
    monkeypatch.setattr(timezone, "now", lambda: now)
    reconcile_market_directory(now)
    for scope in DirectoryScope:
        publish(scope, cast(EpiasClient, Directory()), now)
    reconcile_market_directory(now)
    linked.refresh_from_db()
    assert (linked.settlement_plant_id, linked.settlement_candidates) == (7001, [])
    assert linked.settlement_checked_at == now
    assert PlantCodeProposal.objects.open().get(plant_id=linked.plant_id).manual_error
    assert requests == ["list"]


class PairDirectory(Meter):
    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        assert not connection.in_atomic_block
        match = self.resolve_settlement_plant(CODE)
        return (match, UNRELATED) if match else (UNRELATED,)


def _publish_and_reconcile(provider: Meter, now: datetime) -> None:
    client = cast(EpiasClient, provider)
    for scope in DirectoryScope:
        assert publish(scope, client, now).status == "succeeded"
    reconcile_market_directory(now)


def verify_pair(link: EpiasConnection, provider: Meter) -> None:
    assert link.connected_by is not None
    assert reconnect_epias(
        link.plant_id,
        access=Platform(link.connected_by),
        expected_version=plant_code_state(link.plant).version,
    )
    lookup = PlantCodeProposal.objects.open().select_related("verification").get(plant=link.plant)
    now = timezone.now()
    client = cast(EpiasClient, provider)
    assert publish(DirectoryScope.REALTIME, client, now).status == "succeeded"
    assert publish(DirectoryScope.SETTLEMENT, client, now).status == "succeeded"
    _apply_proposal(lookup)
    link.refresh_from_db()


def paused_pair(monkeypatch: pytest.MonkeyPatch) -> EpiasConnection:
    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    verify_pair(link, PairDirectory(11))
    return link


def test_settlement_omission_pauses_only_new_settlement_reads_until_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    jobs = EpiasCollectionJob.objects.filter(connection=link, source_kind="settlement_injection")
    job = jobs.get(target_date=date(2026, 9, 1))
    assert job.period_end_day
    data = month_data(
        EpiasPlant(21, CODE, "Solar plant", "Solar"), job.target_date, job.period_end_day
    )
    assert run_admitted_epias_job(job.pk, fetch=lambda *_: data, now=NOW)
    start, end = local_day_bounds(job.target_date, job.configuration.timezone)
    first = select_measurements(job.configuration, start, end, NOW)
    assert len(first[0]) == 24
    unchanged = link.updated_at
    verify_pair(link, PairDirectory(11))
    assert (link.revision, link.settlement_plant_id, link.updated_at) == (1, 21, unchanged)
    assert jobs.filter(status="superseded").count() == 11
    assert (
        EpiasCollectionJob.objects.filter(
            connection=link, source_kind="realtime_generation", status="pending"
        ).count()
        == 90
    )
    assert select_measurements(job.configuration, start, end, NOW) == first
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    reconcile_market_directory(night)
    assert set(
        DirectoryRefresh.objects.filter(status="pending").values_list("scope", flat=True)
    ) == {DirectoryScope.REALTIME, DirectoryScope.SETTLEMENT}
    _publish_and_reconcile(PairDirectory(11, 21), night)
    link.refresh_from_db()
    assert (link.revision, link.settlement_plant_id, link.updated_at) == (1, 21, unchanged)
    assert jobs.filter(status="pending").count() == 11
    reconcile_market_directory(night + timedelta(hours=2))
    assert not due_directory_refreshes(night + timedelta(hours=2)).exists()
    jobs.filter(status="pending").update(status="succeeded")
    verify_pair(link, PairDirectory(11, 22))
    proposal = PlantCodeProposal.objects.open().get(plant=link.plant)
    connect_proposal(
        Platform(system.admin),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        proposal.pk,
        plant_code_state(link.plant).version,
    )
    link.refresh_from_db()
    assert (link.revision, link.settlement_plant_id) == (2, 22)
    assert select_measurements(job.configuration, start, end, NOW) == first
    assert select_measurements(job.configuration, start, end, night) == ([], [])


def test_paused_dispatch_and_recovery_share_the_same_slot_without_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = paused_pair(monkeypatch)
    jobs = EpiasCollectionJob.objects.filter(connection=link, source_kind="settlement_injection")
    for _ in range(2):
        assert enqueue_settlement_backfill(link, NOW) == []
        enqueue_due_epias_jobs(now=NEXT_NIGHT)
    assert jobs.count() == 12
    assert not jobs.exclude(status="superseded").exists()
    verify_pair(link, PairDirectory(11, 21))
    assert enqueue_settlement_backfill(link, NOW) == []
    assert jobs.filter(status="pending").count() == 12
    assert jobs.filter(status="pending").values("target_date").distinct().count() == 12
    assert jobs.filter(status="superseded").count() == 2


def test_changed_settlement_directory_holds_only_the_affected_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.orchestration.delivery_health import delivery_health

    link = paused_pair(monkeypatch)
    before = workspace_code_state(link.plant)
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    link.refresh_from_db()
    assert (link.revision, link.provider_plant_id, link.settlement_plant_id) == (1, 11, 21)
    assert workspace_code_state(link.plant) == before
    assert delivery_health(night).counts["meter_identity_contradictions"] == 1
    later = night + timedelta(days=2)
    monkeypatch.setattr(timezone, "now", lambda: later)
    _publish_and_reconcile(PairDirectory(11, 22), later)
    assert delivery_health(later).counts["meter_identity_contradictions"] == 1
    monkeypatch.setattr(timezone, "now", lambda: night)
    with pytest.raises(DomainError):
        verify_pair(link, PairDirectory(12, 22))
    assert link.connected_by is not None
    assert disconnect(link.plant, link.connected_by)
    assert delivery_health(night + timedelta(days=2)).counts["meter_identity_contradictions"] == 1


def test_an_inflight_month_cannot_publish_after_its_identity_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    job = EpiasCollectionJob.objects.get(
        connection=link, source_kind="settlement_injection", target_date=date(2026, 9, 1)
    )

    def fetch(identity: EpiasPlant, day: date) -> EpiasDay:
        assert job.period_end_day
        committed_elsewhere(lambda: attach(monkeypatch, plant, system.admin, NOW, Meter(11)))
        return month_data(identity, day, job.period_end_day)

    assert not run_admitted_epias_job(job.pk, fetch=fetch, now=NOW)
    job.refresh_from_db()
    assert job.status == "superseded"
    assert not EpiasSnapshot.objects.filter(job=job).exists()


def test_a_shared_directory_batch_rechecks_retained_ids_and_skips_suspended_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.meter_periods import OTHER_CODE, second_plant

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    verify_pair(link, PairDirectory(11))
    second = second_plant(system, monkeypatch)
    another = attach(monkeypatch, second, system.admin, NOW, Meter(13, code=OTHER_CODE))
    third = second_plant(system, monkeypatch, name="Third")
    suspended = attach(monkeypatch, third, system.admin, NOW, Meter(14, code="40X0000000000002"))
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    EpiasCollectionJob.objects.filter(status="pending").update(status="succeeded")
    calls: list[datetime] = []

    class MixedDirectory(PairDirectory):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return tuple(
                EpiasPlant(i, c, "Solar plant", "Solar")
                for i, c in [(11, CODE), (13, OTHER_CODE), (14, suspended.eic)]
            )

        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            calls.append(timezone.now())
            committed_elsewhere(
                lambda: Region.objects.filter(pk=third.region_id).update(status="suspended")
            )
            return tuple(
                EpiasPlant(i, c, "Solar plant", "Solar")
                for i, c in [(22, CODE), (23, OTHER_CODE), (24, suspended.eic)]
            )

    _publish_and_reconcile(MixedDirectory(), night)
    assert calls == [night]
    for row in (link, another, suspended):
        row.refresh_from_db()
    assert (
        link.settlement_plant_id,
        another.settlement_plant_id,
        suspended.settlement_plant_id,
    ) == (21, 23, None)
    assert (
        link.settlement_checked_at,
        another.settlement_checked_at,
        suspended.settlement_checked_at,
    ) == (night, night, NOW)


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("released", [False, True])
def test_only_a_fresh_pair_can_close_the_recorded_hold(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    released: bool,
) -> None:
    from django.urls import reverse

    from pyracast.accounts.authorization import Member
    from pyracast.accounts.models import UserLanguagePreference
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.plant_codes import remove_code
    from pyracast.orchestration.delivery_health import delivery_health
    from tests.support.api import verified_admin

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    verify_pair(link, PairDirectory(11))
    client, operator = verified_admin()
    UserLanguagePreference.objects.create(user=operator, language=language)
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    before = plant_code_state(plant)
    assert ("retained ID 21" if language == "en" else "korunan 21") in client.get(
        url
    ).content.decode()
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    hold = EpiasMeterEvidence.objects.get(connection=link, outcome="contradicted")
    if released:
        remove_code(
            Member(system.member),
            system.tenant.pk,
            plant.region_id,
            plant.pk,
            CODE,
            workspace_code_state(plant).version,
        )
    public = workspace_code_state(plant)
    assert public.contradiction is None
    page = client.get(url).content.decode()
    listed = client.get(
        reverse("admin:workspace_plants"), {"issue": "meter_identity_contradictions"}
    )
    assert listed.status_code == 200
    assert f"{url}#production-data-title" in listed.content.decode()
    if released:
        assert (
            "Verify and close hold" if language == "en" else "Doğrula ve bekletmeyi kapat"
        ) in page
        assert ("The connection is inactive" if language == "en" else "etkin değil") in page
    else:
        assert (
            "Verify and switch to this pair" if language == "en" else "Doğrula ve bu çifte geç"
        ) in page
        assert (
            "real-time collection continues" if language == "en" else "toplama sürerken"
        ) in page
    assert 'value="epias_reconnect"' not in page
    data = {
        "action": "epias_resolve_contradiction",
        "epias-expected_version": before.version,
        "epias-contradiction_id": hold.pk,
        "epias-provider_plant_id": 11,
        "epias-settlement_plant_id": 22,
    }
    assert client.post(url, data).status_code == 400
    for expected in (11, 12):
        data["epias-expected_version"] = plant_code_state(plant).version
        data["epias-provider_plant_id"] = expected
        assert client.post(url, data).status_code == 302
        lookup = PlantCodeProposal.objects.open().get(plant=plant)
        assert lookup.verification.contradiction_id == hold.pk
        checking = client.get(url).content.decode()
        assert 'value="epias_resolve_contradiction"' not in checking
        assert ("Checking EIC" if language == "en" else "EIC kontrol ediliyor") in checking
        assert workspace_code_state(plant) == public
        _publish_and_reconcile(PairDirectory(12, 22), night)
        reconcile_market_directory(night)
        if expected == 11:
            assert workspace_code_state(plant) == public
            assert delivery_health(night).counts["meter_identity_contradictions"] == 1
            mismatch = client.get(url).content.decode()
            assert 'name="epias-provider_plant_id" value="12"' in mismatch
            assert (
                "Check both identifiers." if language == "en" else "Her iki kimliği denetleyin."
            ) in mismatch
    link.refresh_from_db()
    result = EpiasMeterEvidence.objects.get(resolves=hold)
    assert result.operator_id == operator.pk
    assert result.source == "contradiction_resolution"
    assert delivery_health(night).counts["meter_identity_contradictions"] == 0
    if released:
        assert not link.enabled
        assert (
            link.revision,
            link.provider_plant_id,
            link.settlement_plant_id,
            result.outcome,
        ) == (1, 11, 21, "absent")
        assert workspace_code_state(plant) == public
    else:
        assert link.enabled
        assert (
            link.revision,
            link.provider_plant_id,
            link.settlement_plant_id,
            result.outcome,
        ) == (2, 12, 22, "established")
        assert result.connection_revision.meter_period_start == 2
        assert result.connection_revision.code_run_start == 1


def test_verifying_the_retained_pair_resumes_the_same_meter_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.meter_periods import settlement_collection_eligible
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.operations import resolve_settlement_contradiction

    link = paused_pair(monkeypatch)
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    state = plant_code_state(link.plant)
    assert state.contradiction
    assert link.connected_by
    for first in (True, False):
        assert (
            resolve_settlement_contradiction(
                link.plant_id,
                access=Platform(link.connected_by),
                contradiction_id=state.contradiction.evidence_id,
                expected_version=plant_code_state(link.plant).version,
                provider_plant_id=11,
                settlement_plant_id=21,
            )
            is first
        )
    _publish_and_reconcile(PairDirectory(11, 21), night)
    link.refresh_from_db()
    assert link.revision == 1
    assert settlement_collection_eligible(link)
    assert (
        EpiasMeterEvidence.objects.get(resolves_id=state.contradiction.evidence_id).entry_kind
        == "update"
    )


def test_postgres_refuses_invalid_or_rewritten_settlement_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import IntegrityError, transaction

    from pyracast.metering.models import EpiasMeterEvidence

    link = paused_pair(monkeypatch)
    evidence = EpiasMeterEvidence.objects.filter(connection=link)
    row = evidence.get(entry_kind="opening")
    with pytest.raises(IntegrityError), transaction.atomic():
        evidence.update(settlement_plant_id=22)
    original = dict(evidence.values().get(entry_kind="update"))
    del original["id"]
    invalid: list[dict[str, Any]] = [
        {"entry_kind": "opening"},
        {"settlement_plant_id": None},
        {"outcome": "established", "settlement_plant_id": 22},
        {"outcome": "ambiguous", "settlement_candidates": [{"id": 22}]},
        {
            "outcome": "contradicted",
            "settlement_candidates": [{"directory": "settlement", "name": "bad", "id": True}],
        },
        {"effective_at": row.effective_at - timedelta(seconds=1)},
        {"known_at": row.known_at - timedelta(seconds=1)},
        {"source": "contradiction_resolution", "resolves_id": row.pk},
    ]
    for changes in invalid:
        with pytest.raises(IntegrityError), transaction.atomic():
            EpiasMeterEvidence.objects.create(**(original | changes))
    assert evidence.count() == 2


@pytest.mark.parametrize("replacement", ["held", "released", "other"])
def test_ordinary_checks_cannot_clear_a_hold_or_attach_a_new_pair_to_an_old_meter(
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.operations import connect_epias, resolve_settlement_contradiction
    from pyracast.metering.plant_codes import remove_code
    from tests.support.meter_periods import OTHER_CODE

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    verify_pair(link, PairDirectory(11))
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    state = plant_code_state(plant)
    assert state.contradiction
    access = Platform(system.admin)
    with pytest.raises(DomainError):
        connect_epias(plant.pk, access=access, expected_version=state.version, provider_plant_id=12)
    hold = state.contradiction.evidence_id
    if replacement == "held":
        assert disconnect(plant, system.admin)
        state = plant_code_state(plant)
        with pytest.raises(ForbiddenError):
            remove_code(access, system.tenant.pk, plant.region_id, plant.pk, CODE, state.version)
        assert resolve_settlement_contradiction(
            plant.pk,
            access=access,
            expected_version=state.version,
            contradiction_id=hold,
            provider_plant_id=11,
            settlement_plant_id=22,
        )
        _publish_and_reconcile(PairDirectory(11, 22), night)
    else:
        if replacement == "released":
            remove_code(
                Member(system.member),
                system.tenant.pk,
                plant.region_id,
                plant.pk,
                CODE,
                workspace_code_state(plant).version,
            )
        attach(
            monkeypatch,
            plant,
            system.admin,
            night,
            Meter(12, None, OTHER_CODE if replacement == "other" else CODE),
        )
    result = EpiasMeterEvidence.objects.get(resolves_id=hold)
    assert result.entry_kind == "opening"
    assert result.connection_revision.meter_period_start == 2
    assert result.operator == system.admin
    assert plant_code_state(plant).contradiction is None


def test_only_an_authorized_operator_can_finish_a_pending_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.contrib.auth.models import User

    from pyracast.metering.models import EicVerification
    from pyracast.metering.operations import resolve_settlement_contradiction, retry_eic_lookup
    from tests.support.support_visits import operator_in_visit

    link = paused_pair(monkeypatch)
    operator = link.connected_by
    assert operator
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    hold = plant_code_state(link.plant).contradiction
    assert hold
    tenant = link.plant.region.tenant
    _, visit = operator_in_visit(tenant)

    def resolve(actor: User, settlement: int) -> bool:
        return resolve_settlement_contradiction(
            link.plant_id,
            access=Platform(actor),
            contradiction_id=hold.evidence_id,
            expected_version=plant_code_state(link.plant).version,
            provider_plant_id=11,
            settlement_plant_id=settlement,
        )

    with pytest.raises(ForbiddenError):
        resolve(visit.user, 22)
    with pytest.raises(DomainError):
        resolve(operator, 0)
    assert not EicVerification.objects.exists()
    assert resolve(operator, 22)
    proposal = PlantCodeProposal.objects.open().get(plant=link.plant)
    version = plant_code_state(link.plant).version
    with pytest.raises(DomainError):
        retry_eic_lookup(
            link.plant_id,
            access=Platform(operator),
            proposal_id=proposal.pk,
            expected_version=version,
        )
    with pytest.raises(DomainError):
        connect_proposal(
            Platform(operator), tenant.pk, link.plant.region_id, link.plant.pk, proposal.pk, version
        )

    operator_id = operator.pk

    class Revoked(PairDirectory):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            result = super().list_settlement_plants(deadline=deadline)
            revoked = User.objects.filter(pk=operator_id).update(is_superuser=False)
            assert revoked == 1
            return result

    _publish_and_reconcile(Revoked(11, 22), night)
    assert not EicVerification.objects.filter(lookup=proposal).exists()
    assert plant_code_state(link.plant).contradiction == hold
    link.refresh_from_db()
    assert (link.revision, link.settlement_plant_id) == (1, 21)


def test_a_directory_reply_cannot_overwrite_newer_evidence_for_the_same_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.meter_periods import settlement_collection_eligible
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.status import epias_connection_status

    link = paused_pair(monkeypatch)
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    evidence = EpiasMeterEvidence.objects.filter(connection=link)
    revision = evidence.get(entry_kind="opening").connection_revision
    candidates = [{"directory": "settlement", "id": i, "name": "Solar"} for i in (21, 22)]

    def record_ambiguity() -> None:
        EpiasMeterEvidence.objects.create(
            connection=link,
            connection_revision=revision,
            entry_kind="update",
            source="scheduled_settlement",
            outcome="ambiguous",
            settlement_plant_id=21,
            settlement_candidates=candidates,
            observed_at=night,
            effective_at=night,
            known_at=night,
        )

    assert (
        publish(DirectoryScope.REALTIME, cast(EpiasClient, PairDirectory(11, 21)), night).status
        == "succeeded"
    )
    request_directory_refresh([DirectoryScope.SETTLEMENT], night)
    work = reserve(night, DIRECTORY)
    assert work is not None
    refresh_id = work[1]

    class Interrupted(PairDirectory):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            result = super().list_settlement_plants(deadline=deadline)
            committed_elsewhere(record_ambiguity)
            committed_elsewhere(
                lambda: (
                    DirectoryRefresh.objects.filter(pk=refresh_id).update(lease_expires_at=night),
                    MarketAccount.objects.update(lease_expires_at=night),
                )
            )
            return result

    assert not run_market_directory_refresh(
        refresh_id,
        client=cast(EpiasClient, Interrupted(11, 21)),
        now=night,
        require_reservation=True,
    )
    reconcile_market_directory(night)
    assert list(evidence.order_by("pk").values_list("outcome", flat=True)) == [
        "established",
        "absent",
        "ambiguous",
    ]
    link.refresh_from_db()
    assert not settlement_collection_eligible(link)
    assert epias_connection_status(link).pending_jobs == 90
    assert (
        not EpiasCollectionJob.objects.filter(connection=link, source_kind="settlement_injection")
        .exclude(status="superseded")
        .exists()
    )


def test_requeued_paused_settlement_cannot_promise_history_for_a_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.weather_history_eligibility import (
        MeterEvidenceWindow,
        batched_meter_evidence,
    )

    link = paused_pair(monkeypatch)
    plant = Plant.objects.select_related("epiasconnection").get(pk=link.plant_id)
    job = EpiasCollectionJob.objects.filter(
        connection=link, source_kind="settlement_injection", status="superseded"
    ).earliest("target_date")
    assert job.period_end_day is not None
    day = job.period_end_day
    configuration = job.configuration
    start, end = local_day_bounds(day, configuration.timezone)
    window = MeterEvidenceWindow(
        configuration.pk,
        configuration.measurement_basis,
        configuration.code_run,
        day,
        day,
        start,
        end,
    )
    job.status = "pending"
    job.save(update_fields=("status",))
    windows, plants = {plant.pk: window}, {plant.pk: plant}
    assert not batched_meter_evidence(windows, NOW, plants)[plant.pk].expected
    verify_pair(link, PairDirectory(11, 21))
    assert batched_meter_evidence(windows, NOW, plants)[plant.pk].expected == {day}


def test_a_recheck_without_a_realtime_match_keeps_the_current_settlement_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.errors import ErrorCode
    from pyracast.metering.meter_periods import settlement_collection_eligible
    from pyracast.metering.models import EpiasMeterEvidence
    from tests.support.meter_periods import OTHER_CODE

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    opening = EpiasMeterEvidence.objects.get(connection=link)
    verify_pair(link, PairDirectory(12, code=OTHER_CODE))

    request = PlantCodeProposal.objects.open().get(plant=plant)
    assert request.outcome == "not_found"
    assert request.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert (link.revision, link.provider_plant_id, link.settlement_plant_id) == (1, 11, 21)
    current = EpiasMeterEvidence.objects.get(connection=link)
    assert current == opening
    assert settlement_collection_eligible(link)


def test_a_recheck_of_the_same_pair_can_update_the_name_without_moving_the_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import EpiasMeterEvidence

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    provider = PairDirectory(11, 21)
    provider.identity = EpiasPlant(11, CODE, "Renamed", "Solar")
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    verify_pair(link, provider)
    assert (link.name, link.revision, link.updated_at) == ("Renamed", 1, NOW)
    assert EpiasMeterEvidence.objects.get(connection=link).entry_kind == "opening"


def test_a_hold_rejects_a_stale_resolution_and_preserves_another_code_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.errors import ErrorCode
    from pyracast.metering.models import MeterEvidenceSource
    from pyracast.metering.operations import (
        NoConnectionWrite,
        VerifiedMeter,
        evidence_head,
        plan_connection_write,
        resolve_settlement_contradiction,
    )
    from tests.support.meter_periods import OTHER_CODE

    link = paused_pair(monkeypatch)
    before = evidence_head(link)
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    held = evidence_head(link)
    assert held.hold_id is not None
    pair = VerifiedMeter(CODE, 11, 22, "Solar plant")
    assert plan_connection_write(
        link, pair, prior=held, source=MeterEvidenceSource.SCHEDULED_SETTLEMENT
    ) == NoConnectionWrite(1, 21)
    for prior, resolves in ((held, None), (before, held.hold_id)):
        with pytest.raises(DomainError) as error:
            plan_connection_write(
                link,
                pair,
                prior=prior,
                source=MeterEvidenceSource.CONTRADICTION_RESOLUTION,
                resolves=resolves,
            )
        assert error.value.code == ErrorCode.CONFIGURATION_UNAVAILABLE
    PlantCodeProposal.objects.open().filter(
        plant=link.plant, manual_only=True, proposed_by__isnull=True
    ).update(retired_at=night, resolution="superseded")
    proposal = PlantCodeProposal.objects.create(
        plant=link.plant, eic=OTHER_CODE, available_at=night
    )
    assert link.connected_by is not None
    with pytest.raises(DomainError) as conflict:
        resolve_settlement_contradiction(
            link.plant_id,
            access=Platform(link.connected_by),
            expected_version=plant_code_state(link.plant).version,
            contradiction_id=held.hold_id,
            provider_plant_id=11,
            settlement_plant_id=22,
        )
    assert conflict.value.code == ErrorCode.CONFLICT
    open_proposal = PlantCodeProposal.objects.open().get(plant=link.plant)
    assert open_proposal == proposal
    head = evidence_head(link)
    assert head == held


def test_closing_a_hold_cannot_retire_a_workspace_request_to_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.urls import reverse

    from pyracast.accounts.authorization import Member
    from pyracast.errors import ErrorCode
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.operations import resolve_settlement_contradiction
    from pyracast.metering.plant_codes import propose_code, remove_code
    from pyracast.orchestration.onboarding import reconcile_production
    from tests.support.api import verified_admin

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    verify_pair(link, PairDirectory(11))
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    member = Member(system.member)
    target = member, system.tenant.pk, plant.region_id, plant.pk
    removed = remove_code(*target, CODE, workspace_code_state(plant).version)
    propose_code(*target, CODE, removed.version)
    request = PlantCodeProposal.objects.open().get(plant=plant)
    _publish_and_reconcile(PairDirectory(11, 22), night)

    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    hold = plant_code_state(plant).contradiction
    assert hold is not None
    assert hold.connection_released
    for status, label in (("found", "EIC matched"), ("accepted", "EIC accepted")):
        public = workspace_code_state(plant)
        assert public.proposal.state == status
        with pytest.raises(DomainError) as conflict:
            resolve_settlement_contradiction(
                plant.pk,
                access=Platform(operator),
                expected_version=plant_code_state(plant).version,
                contradiction_id=hold.evidence_id,
                provider_plant_id=11,
                settlement_plant_id=22,
            )
        assert conflict.value.code == ErrorCode.CONFLICT
        assert workspace_code_state(plant) == public
        assert plant_code_state(plant).contradiction == hold
        page = client.get(url).content.decode()
        assert "Settlement ID contradiction" in page
        assert f"{label}: Solar plant" in page
        assert 'value="epias_resolve_contradiction"' not in page
        if status == "found":
            connect_proposal(*target, request.pk, public.version)
    assert reconcile_production() == [request.pk]
    link.refresh_from_db()
    assert (link.enabled, link.revision, link.settlement_plant_id) == (True, 2, 22)
    resolved = EpiasMeterEvidence.objects.get(resolves_id=hold.evidence_id)
    assert (resolved.source, resolved.operator) == ("activation", system.member)


def test_restoring_a_reserved_code_keeps_the_hold_until_both_ids_are_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.operations import resolve_settlement_contradiction
    from pyracast.metering.plant_codes import connect_accepted_proposal
    from pyracast.orchestration.onboarding import reconcile_production
    from pyracast.plants.models import PlantEvent
    from pyracast.trash import restore_region, trash_region

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    verify_pair(link, PairDirectory(11))
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    member = Member(system.member)
    trash_region(member, system.tenant.pk, plant.region_id)
    restore_region(member, system.tenant.pk, plant.region_id)
    restored = PlantCodeProposal.objects.open().get(plant=plant)
    _publish_and_reconcile(PairDirectory(11, 21), night)
    restored.refresh_from_db()
    assert restored.accepted_at is not None
    assert reconcile_production() == []
    assert not connect_accepted_proposal(restored.pk)
    state = plant_code_state(plant)
    assert state.contradiction is not None
    assert not state.contradiction.connection_released
    assert resolve_settlement_contradiction(
        plant.pk,
        access=Platform(system.admin),
        expected_version=state.version,
        contradiction_id=state.contradiction.evidence_id,
        provider_plant_id=11,
        settlement_plant_id=22,
    )
    restored.refresh_from_db()
    assert restored.resolution == "replaced"
    lookup = PlantCodeProposal.objects.open().get(plant=plant, manual_only=True)
    _publish_and_reconcile(PairDirectory(11, 22), night)
    link.refresh_from_db()
    assert (link.enabled, link.revision, link.settlement_plant_id) == (True, 2, 22)
    assert (
        EpiasMeterEvidence.objects.get(resolves_id=state.contradiction.evidence_id).operator
        == system.admin
    )
    assert PlantEvent.objects.filter(
        plant=plant, action="plant_code_changed", details__proposal_id=lookup.pk
    ).exists()
    assert plant_code_state(plant).contradiction is None


def test_confirming_an_earlier_lookup_after_ambiguity_resumes_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.meter_periods import meter_identity_at, settlement_collection_eligible
    from pyracast.metering.models import EpiasMeterEvidence

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11))
    night = NEXT_NIGHT + timedelta(days=1)
    observed = night - timedelta(minutes=1)
    proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic=CODE,
        proposed_by=system.admin,
        proposed_at=observed,
        origin="platform",
        manual_only=True,
        operator_verified=True,
        outcome="matched",
        provider_plant_id=11,
        settlement_plant_id=21,
        epias_name="Solar plant",
        offer_realtime_id=11,
        offer_settlement_id=21,
        offer_registered_name="Solar plant",
        available_at=observed,
        looked_up_at=observed,
    )

    class Ambiguous(PairDirectory):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            return tuple(EpiasPlant(i, CODE, "Solar plant", "Solar") for i in (21, 22))

    monkeypatch.setattr(timezone, "now", lambda: night)
    _publish_and_reconcile(Ambiguous(11), night)
    assert (
        EpiasMeterEvidence.objects.get(connection=link, outcome="ambiguous").effective_at == night
    )
    confirmed = night + timedelta(minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: confirmed)
    connect_proposal(
        Platform(system.admin),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        proposal.pk,
        plant_code_state(plant).version,
    )
    link.refresh_from_db()
    assert settlement_collection_eligible(link)
    fact = EpiasMeterEvidence.objects.get(connection=link, outcome="established")
    assert (fact.observed_at, fact.effective_at, fact.known_at) == (observed, confirmed, confirmed)
    earlier = meter_identity_at(plant.pk, effective_at=night, known_at=confirmed)
    latest = meter_identity_at(plant.pk, effective_at=confirmed, known_at=confirmed)
    assert earlier is not None
    assert earlier.settlement_id is None
    assert latest is not None
    assert latest.settlement_id == 21
    assert EpiasCollectionJob.objects.filter(
        connection=link, source_kind="settlement_injection", status="pending"
    ).exists()


def test_postgres_rejects_a_backdated_update_with_later_knowledge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import IntegrityError, transaction

    from pyracast.metering.models import EpiasMeterEvidence

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    attach(monkeypatch, plant, system.admin, NOW + timedelta(minutes=2), Meter(11))
    revision = EpiasMeterEvidence.objects.get(connection=link, outcome="absent").connection_revision
    with (
        pytest.raises(IntegrityError, match="Invalid settlement evidence update"),
        transaction.atomic(),
    ):
        EpiasMeterEvidence.objects.create(
            connection=link,
            connection_revision=revision,
            entry_kind="update",
            source="scheduled_settlement",
            outcome="established",
            settlement_plant_id=21,
            observed_at=NOW,
            effective_at=NOW + timedelta(minutes=1),
            known_at=NOW + timedelta(minutes=3),
        )


@pytest.mark.parametrize(("realtime", "settlement"), [(12, None), (11, 22), (11, 21)])
def test_restoration_checks_a_settlement_id_learnt_after_acceptance(
    monkeypatch: pytest.MonkeyPatch, realtime: int, settlement: int | None
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.orchestration.onboarding import reconcile_production
    from pyracast.trash import restore_region, trash_region

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11))
    verify_pair(link, PairDirectory(11, 21))
    assert link.settlement_plant_id == 21
    member = Member(system.member)
    trash_region(member, system.tenant.pk, plant.region_id)
    restore_region(member, system.tenant.pk, plant.region_id)
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.restored_from is not None
    assert proposal.restored_from.settlement_plant_id is None
    _publish_and_reconcile(PairDirectory(realtime, settlement), NOW)
    proposal.refresh_from_db()
    assert (proposal.provider_plant_id, proposal.settlement_plant_id) == (realtime, settlement)
    if (realtime, settlement) == (11, 21):
        assert proposal.accepted_by == proposal.restored_from.accepted_by
        assert reconcile_production() == [proposal.pk]
    else:
        assert proposal.accepted_at is None
        assert reconcile_production() == []
        link.refresh_from_db()
        assert not link.enabled
        connect_proposal(
            Platform(system.admin),
            system.tenant.pk,
            plant.region_id,
            plant.pk,
            proposal.pk,
            plant_code_state(plant).version,
        )
    link.refresh_from_db()
    assert (link.enabled, link.provider_plant_id, link.settlement_plant_id) == (
        True,
        realtime,
        settlement,
    )


@pytest.mark.parametrize("action", ["connect", "reconnect"])
def test_a_contradiction_during_an_ordinary_lookup_fences_its_result(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from pyracast.metering.models import EicVerification, EpiasMeterEvidence
    from pyracast.metering.operations import connect_epias

    link = paused_pair(monkeypatch)
    assert link.connected_by
    access = Platform(link.connected_by)
    version = plant_code_state(link.plant).version
    if action == "connect":
        assert connect_epias(
            link.plant_id,
            access=access,
            expected_version=version,
            provider_plant_id=11,
            settlement_plant_id=21,
        )
    else:
        assert reconnect_epias(link.plant_id, access=access, expected_version=version)
    lookup = PlantCodeProposal.objects.open().get(plant=link.plant)
    assert lookup.verification.action == action

    def hold() -> None:
        revision = EpiasMeterEvidence.objects.get(
            connection=link, entry_kind="opening"
        ).connection_revision
        EpiasMeterEvidence.objects.create(
            connection=link,
            connection_revision=revision,
            entry_kind="update",
            source="scheduled_settlement",
            outcome="contradicted",
            settlement_plant_id=21,
            settlement_candidates=[{"directory": "settlement", "id": 22, "name": "Solar"}],
            observed_at=NOW,
            effective_at=NOW,
            known_at=NOW,
        )

    class Interrupted(PairDirectory):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            result = super().list_settlement_plants(deadline=deadline)
            committed_elsewhere(hold)
            return result

    _publish_and_reconcile(Interrupted(11, 21), NOW)
    assert not EicVerification.objects.filter(lookup=lookup).exists()
    assert plant_code_state(link.plant).contradiction
    assert list(
        EpiasMeterEvidence.objects.filter(connection=link)
        .order_by("pk")
        .values_list("outcome", flat=True)
    ) == ["established", "absent", "contradicted"]
    assert not EpiasCollectionJob.objects.filter(
        connection=link, status="pending", source_kind="settlement_injection"
    ).exists()


def _assert_published_day(
    link: EpiasConnection,
    day: date,
    cutoff: datetime,
    expected: EpiasSnapshot | None,
    energy: float,
) -> None:
    from pyracast.plants.production import native_production_days

    configuration = link.plant.current_configuration
    assert configuration is not None
    start, end = local_day_bounds(day, configuration.timezone)
    rows, ids = select_measurements(configuration, start, end, cutoff)
    (native,) = native_production_days(link.plant, day, day, cutoff).days
    if expected is None:
        assert (rows, ids) == ([], [])
        assert not native.complete
        assert native.total_mwh is None
        return
    kind = expected.source_kind
    assert ids == [expected.pk]
    assert [(row.starts_at, row.ends_at, row.energy_mwh, row.source) for row in rows] == [
        (start + timedelta(hours=h), start + timedelta(hours=h + 1), energy, kind)
        for h in range(24)
    ]
    assert native.complete
    assert native.total_mwh == pytest.approx(24 * energy)
    assert [slot.effective and slot.effective["provisional"] for slot in native.slots] == [
        kind == "realtime_generation"
    ] * 24


@pytest.mark.parametrize("product", ["settlement", "with-realtime", "realtime", "mixed"])
def test_meter_publications_change_only_at_complete_replacements(
    monkeypatch: pytest.MonkeyPatch, product: str
) -> None:
    from tests.support.meter_periods import job_for
    from tests.support.metering import PROVIDER_PLANT, day_data

    link = link_settlement(monkeypatch)
    configuration = link.plant.current_configuration
    assert configuration is not None
    day = date(2026, 9, 1)
    realtime = day_data(PROVIDER_PLANT, day)
    month = month_data(SETTLEMENT, day, date(2026, 9, 30))
    template = realtime if product == "realtime" else month

    def collect(
        at: datetime, data: EpiasDay, error: str = "", *, destructive: bool = False
    ) -> EpiasSnapshot | None:
        job = job_for(
            link,
            configuration,
            data.source_kind,
            day,
            at,
            period_end_day=data.end_day,
            retry_until=at + timedelta(hours=3),
        )
        raw = {
            "items": [
                {
                    "date": r.timestamp.isoformat(),
                    "hour": r.timestamp.hour,
                    "total": str(r.total) if r.total is not None else None,
                }
                for r in data.readings
            ]
        }
        reply = replace(data, collected_at=at - timedelta(seconds=1), raw_payload=json.dumps(raw))
        assert run_admitted_epias_job(job.pk, fetch=lambda *_: reply, now=at) == (not error)
        job.refresh_from_db()
        if destructive:
            assert job.status == "superseded"
            assert not EpiasSnapshot.objects.filter(job=job, target_date=day).exists()
            assert job.requirement is not None
            assert job.requirement.receipt is not None
            assert job.requirement.receipt.outcome == "quarantined_destructive"
            return None
        assert (job.status, job.last_error) == (
            "awaiting_publication" if error else "succeeded",
            error,
        )
        return EpiasSnapshot.objects.get(job=job, target_date=day)

    fallback = None
    if product == "with-realtime":
        fallback = collect(
            NOW + timedelta(minutes=1),
            replace(
                realtime,
                readings=tuple(replace(r, total=Decimal("1.2")) for r in realtime.readings),
            ),
        )
        assert fallback is not None
    mixed = product == "mixed"
    initial = replace(month, readings=month.readings[:25]) if mixed else template
    first = collect(NOW + timedelta(hours=1), initial, "partial_data" if mixed else "")
    assert first is not None
    partial_at = NOW + timedelta(hours=2)
    assert (
        collect(
            partial_at,
            replace(
                template,
                readings=(
                    replace(template.readings[0], total=Decimal(0)),
                    replace(template.readings[1], total=None),
                ),
            ),
            "partial_data",
            destructive=True,
        )
        is None
    )
    empty_at = NOW + timedelta(hours=3)
    assert (
        collect(
            empty_at,
            replace(template, readings=()),
            "partial_data" if product == "realtime" else "unpublished_data",
            destructive=True,
        )
        is None
    )
    corrected = collect(
        NOW + timedelta(hours=4),
        replace(
            template, readings=tuple(replace(r, total=Decimal("2.25")) for r in template.readings)
        ),
    )
    assert corrected is not None
    assert list(
        EpiasSnapshot.objects.filter(
            connection=link, target_date=day, source_kind=template.source_kind
        )
        .order_by("pk")
        .values_list("pk", "complete")
    ) == [(first.pk, True), (corrected.pk, True)]
    if mixed:
        for offset, expected in [(1, [1.5]), (2, [])]:
            other = day + timedelta(days=offset)
            start, end = local_day_bounds(other, configuration.timezone)
            rows, _ = select_measurements(configuration, start, end, empty_at)
            assert [r.energy_mwh for r in rows] == expected
            rows, _ = select_measurements(configuration, start, end, corrected.available_at)
            assert [r.energy_mwh for r in rows] == [2.25] * 24
    previous = fallback
    for edition in (first, corrected):
        for instant in (edition.collected_at, edition.available_at):
            for cutoff in (instant - timedelta(microseconds=1), instant):
                selected = (
                    edition
                    if edition.complete
                    and cutoff >= max(edition.collected_at, edition.available_at)
                    else previous
                )
                energy = 2.25 if selected == corrected else 1.5 if selected == first else 1.2
                _assert_published_day(link, day, cutoff, selected, energy)
        if edition.complete:
            previous = edition
    for cutoff in (partial_at, empty_at):
        _assert_published_day(link, day, cutoff, first, 1.5)
