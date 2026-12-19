import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Barrier, Event
from typing import Any, cast

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection, connections
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant
from pyracast.background.clock import Clock
from pyracast.epias import TIMEZONE, EpiasDay, EpiasError, EpiasPlant, EpiasReading
from pyracast.forecasts.models import CollectionJob, RequestAttempt
from pyracast.metering.code_state import plant_code_state
from pyracast.metering.jobs import LEASE_DURATION, pending_epias_ids
from pyracast.metering.market_admission import finish_permit
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    EpiasSnapshot,
    MeterRequirement,
    MeterSubscription,
    PlantCodeProposal,
    ScheduleKnowledge,
)
from pyracast.metering.operations import (
    connect_epias,
)
from pyracast.metering.scheduler import enqueue_connection, enqueue_due_epias_jobs
from pyracast.metering.status import get_epias_status
from pyracast.method_forecasts.background_admission import admit_production
from pyracast.method_forecasts.background_candidates import due_background_epias_jobs
from pyracast.plants.approval import decide_review
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import Plant, PlantEvent, PlantEventAction
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import declared_parameters
from pyracast.regions.models import Region
from pyracast.trash import purge_expired, trash_region
from tests.support.approvals import approve_region
from tests.support.domain import NOW
from tests.support.errors import raises_code
from tests.support.meter_acquisition import claim_market_job as claim_epias_job
from tests.support.meter_acquisition import run_meter_job as run_epias_job
from tests.support.metering import (
    NEXT_NIGHT,
    PROVIDER_PLANT,
    FixtureClient,
    allow_background_production,
    connect,
    connected,
    day_data,
    disconnect,
    run_admitted_epias_job,
    verify_queued_meter,
)
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def test_connection_scope_identity_and_missing_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    client = FixtureClient()
    stranger = User.objects.create(username="stranger")
    with pytest.raises(PermissionDenied):
        connect(plant, stranger, client)
    foreign = Tenant.objects.create(name="Other workspace")
    Membership.objects.create(tenant=foreign, user=stranger)
    with pytest.raises(PermissionDenied):
        get_epias_status(plant.pk, access=Platform(stranger))
    with pytest.raises(PermissionDenied):
        disconnect(plant, stranger)
    assert client.calls == 0
    assert get_epias_status(plant.pk, access=Platform(system.admin)).connected is False
    assert not disconnect(plant, system.admin)
    with pytest.raises(Plant.DoesNotExist):
        connect_epias(
            -1,
            access=Platform(system.admin),
            expected_version="stale",
            provider_plant_id=7,
        )
    version = plant_code_state(plant).version
    for kwargs, error in (
        ({"provider_plant_id": 0}, "invalid_epias_plant"),
        ({"provider_plant_id": 2**63}, "invalid_epias_plant"),
        ({"settlement_plant_id": 0}, "invalid_epias_plant"),
        ({"provider_plant_id": True}, "invalid_epias_plant"),
    ):
        values: dict[str, object] = {"provider_plant_id": 7}
        values.update(kwargs)
        with raises_code(error):
            connect_epias(
                plant.pk,
                access=Platform(system.admin),
                expected_version=version,
                provider_plant_id=cast(int, values["provider_plant_id"]),
                settlement_plant_id=cast(int | None, values.get("settlement_plant_id")),
            )
    verify_queued_meter(plant, system.admin, client, provider_plant_id=100)
    lookup = PlantCodeProposal.objects.open().filter(plant=plant).first()
    assert lookup is not None
    assert lookup.manual_error == "epias_plant_identity_mismatch"
    assert not EpiasConnection.objects.filter(plant=plant).exists()
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    with raises_code("configuration_unavailable"):
        connect(plant, system.admin)
    Region.objects.filter(pk=system.region.pk).update(deleted_at=NOW)
    with pytest.raises(Plant.DoesNotExist):
        get_epias_status(plant.pk, access=Platform(system.admin))


@pytest.mark.parametrize("change", ["approval", "region", "configuration", "admin"])
def test_connection_rechecks_changes_after_validation(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)

    def revoke() -> None:
        if change == "approval":
            Region.objects.filter(pk=system.region.pk).update(status="suspended")
        elif change == "region":
            trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        elif change == "admin":
            User.objects.filter(pk=system.admin.pk).update(is_superuser=False)
        else:
            Plant.objects.filter(pk=plant.pk).update(current_configuration=None)

    client = FixtureClient(revoke)
    verify_queued_meter(plant, system.admin, client)
    assert client.calls == 1
    lookup = PlantCodeProposal.objects.filter(plant=plant).order_by("-pk").first()
    assert lookup is not None
    assert not hasattr(lookup, "verification")
    assert not EpiasConnection.objects.exists()


def test_daily_reconciliation_preserves_acquisitions_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    assert EpiasCollectionJob.objects.count() == 90
    assert {j.target_date for j in EpiasCollectionJob.objects.all()} == {
        NOW.date() - timedelta(days=i) for i in range(1, 91)
    }
    initial = EpiasCollectionJob.objects.order_by("-target_date").first()
    assert initial is not None
    requests = RequestAttempt.objects.count()
    assert run_admitted_epias_job(initial.pk, fetch=day_data, now=NOW)
    assert not run_admitted_epias_job(initial.pk, fetch=day_data, now=NOW)
    next_day = NEXT_NIGHT
    identifiers = enqueue_due_epias_jobs(now=next_day)
    assert len(identifiers) == 7
    assert enqueue_due_epias_jobs(now=next_day) == identifiers
    revised = EpiasCollectionJob.objects.get(pk=identifiers[1])
    assert revised.target_date == initial.target_date
    assert not run_epias_job(revised.pk, fetch=day_data, now=next_day)
    assert run_epias_job(identifiers[0], fetch=day_data, now=next_day)
    assert run_epias_job(revised.pk, fetch=day_data, now=next_day)
    acquisitions = EpiasSnapshot.objects.filter(target_date=initial.target_date).order_by(
        "available_at"
    )
    assert acquisitions.count() == 1
    assert (
        MeterRequirement.objects.filter(
            period__period_start=initial.target_date, status="completed"
        ).count()
        == 2
    )
    assert not EpiasSnapshot.objects.filter(job=revised).exists()
    market_midnight = datetime.combine(initial.target_date, datetime.min.time(), tzinfo=TIMEZONE)
    assert acquisitions[0].readings[0] == {
        "provider_timestamp": market_midnight.isoformat(),
        "hour": "00:00",
        "period_start": market_midnight.isoformat(),
        "period_end": market_midnight.replace(hour=1).isoformat(),
        "total_mwh": "1.5",
        "sun_mwh": None,
    }
    status = get_epias_status(plant.pk, access=Platform(system.admin))
    assert status.archived_days == 2
    assert status.last_success_at is not None
    assert RequestAttempt.objects.count() == requests
    disconnect(plant, system.admin)
    assert get_epias_status(plant.pk, access=Platform(system.admin)).connected is False
    event = PlantEvent.objects.get(plant=plant, action="epias_disconnected")
    assert event.actor_id == system.admin.pk
    assert event.details == {
        "provider_plant_id": 7,
        "eic": linked.eic,
        "revision": 1,
        "origin": "platform",
        "cause": "operator",
    }
    assert enqueue_due_epias_jobs(now=next_day) == []
    assert EpiasSnapshot.objects.filter(pk=acquisitions[0].pk).exists()
    monkeypatch.setattr(timezone, "now", lambda: next_day + timedelta(hours=1))
    reconnected = connect(plant, system.admin)
    assert reconnected.revision == linked.revision + 1
    assert PlantEvent.objects.filter(plant=plant, action="epias_connected").count() == 2
    assert EpiasCollectionJob.objects.filter(status="superseded").exists()
    pending = EpiasCollectionJob.objects.filter(status="pending")
    assert pending.count() == 89
    assert pending.filter(target_date=NOW.date() - timedelta(days=90)).exists()
    assert pending.filter(target_date__gt=NOW.date() - timedelta(days=90)).count() == 88


def test_scheduler_respects_slots_and_rejects_naive_time(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant, linked = connected(monkeypatch)
    with pytest.raises(ValidationError, match="aware timestamp"):
        enqueue_due_epias_jobs(now=NOW.replace(tzinfo=None))
    with pytest.raises(ValidationError, match="aware timestamp"):
        claim_epias_job(1, NOW.replace(tzinfo=None))
    assert enqueue_due_epias_jobs(now=NOW - timedelta(hours=2)) == []
    EpiasConnection.objects.filter(pk=linked.pk).update(updated_at=NOW + timedelta(days=2))
    assert enqueue_due_epias_jobs(now=NOW + timedelta(days=1)) == []
    EpiasConnection.objects.filter(pk=linked.pk).update(updated_at=NOW)
    Region.objects.filter(pk=plant.region_id).update(deleted_at=NOW)
    assert enqueue_due_epias_jobs(now=NOW + timedelta(days=1)) == []


def test_an_initial_batch_is_not_queued_before_its_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(updated_at=NOW + timedelta(days=2))
    linked.refresh_from_db()
    stored = set(EpiasCollectionJob.objects.values_list("pk", flat=True))

    assert enqueue_connection(linked, NOW + timedelta(days=1), initial=True) == []
    assert set(EpiasCollectionJob.objects.values_list("pk", flat=True)) == stored


def test_two_schedulers_create_only_seven_daily_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    connected(monkeypatch)
    barrier = Barrier(2)

    def enqueue() -> list[int]:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return enqueue_due_epias_jobs(now=NEXT_NIGHT)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: enqueue(), range(2)))
    assert results[0] == results[1]
    assert EpiasCollectionJob.objects.count() == 97


def test_daily_slot_uses_market_night_independently_of_forecast_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _ = connected(monkeypatch)
    Region.objects.filter(pk=system.region.pk).update(timezone="America/New_York")
    after_slot = NEXT_NIGHT - timedelta(hours=3)
    before_slot = after_slot - timedelta(minutes=1)
    assert enqueue_due_epias_jobs(now=before_slot) == []
    first = enqueue_due_epias_jobs(now=after_slot)
    assert len(first) == 7
    assert enqueue_due_epias_jobs(now=after_slot + timedelta(minutes=1)) == first
    jobs = EpiasCollectionJob.objects.filter(pk__in=first)
    assert set(jobs.values_list("scheduled_for", flat=True)) == {after_slot}
    assert set(jobs.values_list("target_date", flat=True)) == {
        NEXT_NIGHT.date() - timedelta(days=offset) for offset in range(1, 8)
    }
    assert EpiasCollectionJob.objects.count() == 97


@pytest.mark.parametrize("nightly", [False, True])
def test_duplicate_workers_only_one_external_acquisition(
    monkeypatch: pytest.MonkeyPatch, nightly: bool
) -> None:
    system, _, _ = connected(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    identifiers = enqueue_due_epias_jobs(now=NEXT_NIGHT) if nightly else []
    job_id = (
        EpiasCollectionJob.objects.filter(pk__in=identifiers).first()
        if nightly
        else EpiasCollectionJob.objects.first()
    )
    assert job_id is not None
    started = Event()
    release = Event()

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        assert not connection.in_atomic_block
        started.set()
        assert release.wait(timeout=10)
        return day_data(plant, day)

    def work() -> bool:
        close_old_connections()
        try:
            return run_epias_job(
                job_id.pk,
                fetch=fetch,
                now=NEXT_NIGHT if nightly else NOW,
                admit_background=None if nightly else admit_production,
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(work)
        assert started.wait(timeout=10)
        second = pool.submit(work)
        assert second.result(timeout=10) is False
        release.set()
        assert first.result(timeout=10)
    assert EpiasSnapshot.objects.count() == 1
    job_id.refresh_from_db()
    assert job_id.attempts == 1


@pytest.mark.parametrize("change", ["approval", "region", "configuration", "disconnect", "delete"])
def test_publication_rechecks_revocation_and_deletion(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    system, plant, linked = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None

    def fetch(provider: EpiasPlant, day: date) -> EpiasDay:
        if change == "approval":
            Region.objects.filter(pk=system.region.pk).update(status="suspended")
        elif change == "region":
            Region.objects.filter(pk=system.region.pk).update(deleted_at=NOW)
        elif change == "configuration":
            Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
        elif change == "disconnect":
            disconnect(plant, system.admin)
        else:
            Region.objects.filter(pk=system.region.pk).update(deleted_at=NOW - timedelta(days=31))
            purge_expired(NOW)
        return day_data(provider, day)

    assert not run_admitted_epias_job(job.pk, fetch=fetch, now=NOW)
    assert job.requirement_id is not None
    assert MeterRequirement.objects.get(pk=job.requirement_id).status == "completed"
    assert EpiasSnapshot.objects.count() == 0
    if change == "delete":
        assert not EpiasConnection.objects.filter(pk=linked.pk).exists()
    if change != "delete":
        job.refresh_from_db()
        assert job.status == "superseded"


def test_expired_leases_exhaust_budget_and_ignore_old_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    assert pending_epias_ids(NOW, limit=0) == []
    assert claim_epias_job(0, NOW) is None
    from pyracast.background.clock import Clock
    from pyracast.epias import EpiasCall
    from pyracast.metering.acquisition import _arm, expire_requirements

    for index in range(3):
        now = NOW + timedelta(minutes=31 * index)
        lease = claim_epias_job(job.pk, now, admit_background=allow_background_production)
        assert lease is not None
        _arm(lease, Clock(now), EpiasCall.REALTIME_GENERATION)
        expire_requirements(now + LEASE_DURATION + timedelta(seconds=1))
    assert (
        claim_epias_job(
            job.pk, NOW + timedelta(hours=2), admit_background=allow_background_production
        )
        is None
    )
    assert job.requirement_id is not None
    req = MeterRequirement.objects.get(pk=job.requirement_id)
    assert req.status == "failed"
    assert req.attempts == 3
    other = EpiasCollectionJob.objects.exclude(pk=job.pk).earliest("pk")
    assert other.requirement_id is not None
    assert due_background_epias_jobs(NOW).filter(pk=other.requirement_id).exists()
    MeterRequirement.objects.filter(pk=other.requirement_id).update(
        available_at=NOW + timedelta(hours=1)
    )
    assert claim_epias_job(other.pk, NOW, admit_background=allow_background_production) is None
    assert other.requirement_id is not None
    assert not due_background_epias_jobs(NOW).filter(pk=other.requirement_id).exists()


def test_provider_failures_are_redacted_bounded_and_honor_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    system, _, linked = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None

    def fail(plant: EpiasPlant, day: date) -> EpiasDay:
        raise EpiasError("sensitive credential", retry_after_seconds=300)

    now = NOW
    for attempt in range(1, 4):
        assert not run_admitted_epias_job(job.pk, fetch=fail, now=now)
        job.refresh_from_db()
        assert job.requirement_id is not None
        req = MeterRequirement.objects.get(pk=job.requirement_id)
        assert req.attempts == attempt
        assert req.last_error == "network"
        assert req.available_at == now + timedelta(seconds=300)
        now = req.available_at
    assert req.status == "failed"
    assert not run_admitted_epias_job(job.pk, fetch=fail, now=now)
    assert not EpiasSnapshot.objects.exists()
    assert get_epias_status(linked.plant_id, access=Platform(system.admin)).last_success_at is None


def test_identity_mismatch_and_unexpected_errors_cannot_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected(monkeypatch)
    jobs = list(EpiasCollectionJob.objects.all())

    def wrong(plant: EpiasPlant, day: date) -> EpiasDay:
        return day_data(plant, day - timedelta(days=1))

    def failure(plant: EpiasPlant, day: date) -> EpiasDay:
        raise RuntimeError("password must never be stored")

    assert not run_admitted_epias_job(jobs[0].pk, fetch=wrong, now=NOW)
    assert not run_admitted_epias_job(jobs[1].pk, fetch=failure, now=NOW)
    assert set(
        MeterRequirement.objects.filter(attempts=1).values_list("last_error", flat=True)
    ) == {"identity_mismatch", "network"}
    assert not EpiasSnapshot.objects.exists()


def test_revoked_pending_work_is_superseded_before_request(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.metering.jobs import run_epias_job as project

    system, _, _ = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    Region.objects.filter(pk=system.region.pk).update(status="suspended")
    assert not project(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == "superseded"
    assert job.attempts == 0


@pytest.mark.parametrize("empty", [True, False])
def test_partial_acquisitions_are_immutable_and_retry_at_most_three_times(
    monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None

    def partial(plant: EpiasPlant, day: date) -> EpiasDay:
        data = day_data(plant, day)
        rows = (
            ()
            if empty
            else (
                *data.readings[:-1],
                EpiasReading(data.readings[-1].timestamp, "23:00", None, Decimal("0")),
            )
        )
        items = [
            {
                "date": row.timestamp.isoformat(),
                "hour": row.hour,
                "total": float(row.total) if row.total is not None else None,
                "sun": float(row.sun) if row.sun is not None else None,
            }
            for row in rows
        ]
        return EpiasDay(plant, day, rows, NOW, json.dumps({"items": items}))

    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    now = NOW
    for attempt in range(1, 5):
        assert not run_admitted_epias_job(job.pk, fetch=partial, now=now)
        job.refresh_from_db()
        assert (
            EpiasSnapshot.objects.filter(
                job__subscription=job.subscription, target_date=job.target_date
            ).count()
            == attempt
        )
        assert job.last_error == ("unpublished_data" if empty else "partial_data")
        assert job.status == "awaiting_publication"
        assert job.requirement
        checks = MeterRequirement.objects.filter(period=job.requirement.period, status="pending")
        if attempt < 4:
            req = checks.get()
            assert req.available_at == now + timedelta(minutes=30 * 2 ** (attempt - 1))
            assert not run_admitted_epias_job(job.pk, fetch=partial, now=now)
            now = req.available_at
            enqueue_due_epias_jobs(now=now)
            job = EpiasCollectionJob.objects.get(requirement=req)
        else:
            assert not checks.exists()
    assert not EpiasSnapshot.objects.filter(job=job, complete=True).exists()
    assert not run_admitted_epias_job(job.pk, fetch=partial, now=now)


def test_partial_acquisition_can_be_completed_without_rewriting_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, _ = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None

    def partial(provider: EpiasPlant, day: date) -> EpiasDay:
        data = day_data(provider, day)
        return EpiasDay(provider, day, data.readings[:1], NOW, '{"items": []}')

    assert not run_admitted_epias_job(job.pk, fetch=partial, now=NOW)
    first = EpiasSnapshot.objects.get(job=job)
    job.refresh_from_db()
    assert job.requirement
    req = MeterRequirement.objects.get(period=job.requirement.period, status="pending")
    enqueue_due_epias_jobs(now=req.available_at)
    job = EpiasCollectionJob.objects.get(requirement=req)
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=req.available_at)
    first.refresh_from_db()
    assert first.readings == [EpiasSnapshot.objects.get(job=job, attempt=1).readings[0]]
    assert not first.complete
    assert EpiasSnapshot.objects.get(job=job, attempt=1).complete
    assert EpiasSnapshot.objects.filter(connection__plant=plant).count() == 2


def test_reconnection_same_clock_starts_new_jobs_and_hides_previous_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=NOW)
    disconnect(plant, system.admin)
    reconnected = connect(plant, system.admin)
    assert reconnected.revision == linked.revision + 1
    assert EpiasCollectionJob.objects.filter(status="pending").count() == 89
    assert get_epias_status(plant.pk, access=Platform(system.admin)).archived_days == 1
    EpiasConnection.objects.filter(pk=linked.pk).update(
        provider_plant_id=100, eic="40W000000000123R"
    )
    assert get_epias_status(plant.pk, access=Platform(system.admin)).archived_days == 0
    assert EpiasSnapshot.objects.count() == 1


@pytest.mark.parametrize("outcome", ["success", "failure", "delete_failure", "revoked_failure"])
def test_stale_or_revoked_attempts_cannot_finish(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    system, _, linked = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        if outcome == "delete_failure":
            Region.objects.filter(pk=system.region.pk).update(deleted_at=NOW - timedelta(days=31))
            purge_expired(NOW)
        elif outcome == "revoked_failure":
            Region.objects.filter(pk=system.region.pk).update(status="suspended")
        else:
            assert job.requirement_id is not None
            MeterRequirement.objects.filter(pk=job.requirement_id).update(lease_expires_at=NOW)
        if outcome != "success":
            raise EpiasError("private-error")
        return day_data(plant, day)

    assert not run_admitted_epias_job(job.pk, fetch=fetch, now=NOW)
    assert not EpiasSnapshot.objects.exists()
    if outcome == "delete_failure":
        assert not EpiasConnection.objects.filter(pk=linked.pk).exists()
    if outcome == "revoked_failure":
        job.refresh_from_db()
        assert job.status == "superseded"


def test_missing_connection_status_is_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    status = get_epias_status(plant.pk, access=Platform(system.admin))
    assert asdict(status) == {
        "state": "never_connected",
        "connected": False,
        "disconnected_at": None,
        "health": None,
        "complete_through": None,
        "failed_days": 0,
        "provider_plant_id": None,
        "settlement_plant_id": None,
        "first_settlement_date": None,
        "last_settlement_date": None,
        "eic": "",
        "name": "",
        "last_success_at": None,
        "last_error": "",
        "pending_jobs": 0,
        "archived_days": 0,
    }


def test_job_wait_clock_prevents_expired_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    elapsed = 0.0

    def monotonic() -> float:
        return elapsed

    monkeypatch.setattr("pyracast.background.clock.time.monotonic", monotonic)

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        nonlocal elapsed
        elapsed = 301
        return day_data(plant, day)

    assert not run_admitted_epias_job(job.pk, fetch=fetch, now=NOW)
    assert not EpiasSnapshot.objects.exists()
    assert job.requirement_id is not None
    req = MeterRequirement.objects.get(pk=job.requirement_id)
    assert req.status == "running"
    assert req.lease_expires_at == NOW + LEASE_DURATION


@pytest.mark.parametrize("operation", ["claim", "schedule"])
@pytest.mark.parametrize("target", ["region", "connection"])
def test_collection_tolerates_purge_after_reading_work_identifiers(
    monkeypatch: pytest.MonkeyPatch, operation: str, target: str
) -> None:
    system, _, linked = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    if operation == "schedule":
        # An idle sweep never takes the private locks at which the purge intervenes.
        job.delete()
    table = {
        "region": "regions_region",
        "connection": "metering_epiasconnection",
    }[target]
    armed = True

    def execute_with_purge(
        execute: Callable[..., Any],
        sql: str,
        params: object,
        many: bool,
        context: dict[str, object],
    ) -> Any:
        nonlocal armed
        if armed and sql.startswith("SELECT") and "FOR UPDATE" in sql and f'"{table}"' in sql:
            armed = False
            if target == "region":
                Region.objects.filter(pk=system.region.pk).update(
                    deleted_at=NOW - timedelta(days=31)
                )
                assert purge_expired(NOW)["regions"] == 1
            else:
                EpiasCollectionJob.objects.filter(connection=linked).delete()
                MeterSubscription.objects.filter(connection=linked).delete()
                EpiasMeterEvidence.objects.filter(connection=linked).delete()
                ScheduleKnowledge.objects.filter(plant=linked.plant).delete()
                EpiasConnectionRevision.objects.filter(connection=linked).delete()
                linked.delete()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(execute_with_purge):
        if operation == "claim":
            from pyracast.metering.jobs import claim_epias_job as claim_projection

            assert claim_projection(job.pk, NOW) is None
        else:
            assert enqueue_due_epias_jobs(now=NOW + timedelta(days=1)) == []
    assert not armed
    assert not EpiasCollectionJob.objects.exists()


def test_unexpected_metering_failure_logs_type_and_origin_not_message(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None

    def failure(plant: EpiasPlant, day: date) -> EpiasDay:
        raise RuntimeError("password must never be logged")

    assert not run_admitted_epias_job(job.pk, fetch=failure, now=NOW)
    [message] = [
        record.getMessage()
        for record in pyracast_logs.records
        if record.getMessage().startswith("metering_job_failed")
    ]
    assert message.startswith(
        f"metering_job_failed job={job.requirement_id} attempt=1 error_type=RuntimeError "
        "origin=pyracast.metering.acquisition:"
    )
    assert "password" not in pyracast_logs.text


def test_a_late_meter_failure_cannot_requeue_a_replaced_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, meter = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=meter).earliest("pk")

    def delayed_failure(provider: EpiasPlant, day: date) -> EpiasDay:
        from pyracast.metering.acquisition import expire_requirements

        expire_requirements(NOW + timedelta(minutes=33))
        assert (
            claim_epias_job(
                job.pk,
                NOW + timedelta(minutes=33),
                admit_background=allow_background_production,
            )
            is not None
        )
        raise EpiasError("epias_request_failed", http_status=503)

    assert not run_admitted_epias_job(job.pk, fetch=delayed_failure, now=NOW)
    job.refresh_from_db()
    assert job.requirement
    assert (job.requirement.status, job.requirement.attempts, job.requirement.last_error) == (
        "running",
        2,
        "",
    )
    assert not EpiasSnapshot.objects.filter(job=job).exists()


def test_a_connection_event_without_an_origin_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    details = {"provider_plant_id": PROVIDER_PLANT.id, "eic": PROVIDER_PLANT.eic, "revision": 1}
    with pytest.raises(ValueError, match="origin"):
        record_plant_event(
            PlantEventAction.EPIAS_CONNECTED, plant_id=plant.pk, actor=system.admin, details=details
        )
    assert not PlantEvent.objects.filter(plant=plant, action="epias_connected").exists()


def test_a_live_job_lease_refuses_redelivery_even_if_the_market_permit_is_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, meter = connected(monkeypatch)
    jobs = EpiasCollectionJob.objects.filter(connection=meter)
    job = jobs.earliest("pk")
    jobs.exclude(pk=job.pk).update(status="succeeded")
    lease = claim_epias_job(job.pk, NOW, admit_background=allow_background_production)
    assert lease is not None
    assert finish_permit(lease.token, NOW)
    assert not run_admitted_epias_job(job.pk, now=NOW, fetch=day_data)
    job.refresh_from_db()
    assert job.requirement
    assert (job.requirement.status, job.requirement.attempts, job.requirement.lease_token) == (
        "running",
        1,
        lease.token,
    )
    assert not EpiasSnapshot.objects.exists()


def test_public_nightly_schedule_uses_istanbul_clock_regardless_of_region_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _ = connected(monkeypatch)
    Region.objects.filter(pk=system.region.pk).update(timezone="America/New_York")
    midnight = NEXT_NIGHT - timedelta(hours=3)
    assert enqueue_due_epias_jobs(now=midnight - timedelta(seconds=1)) == []
    assert len(enqueue_due_epias_jobs(now=midnight)) == 7
    assert enqueue_due_epias_jobs(now=midnight + timedelta(hours=9)) == []


def test_reapproving_suspended_region_with_unchanged_configuration_reopens_metering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, link = connected(monkeypatch)
    plant.refresh_from_db()
    previous = plant.current_configuration_id
    assert decide_review(system.admin, system.region.pk, "suspend", reason="Verify the meter")
    link.supersede_open_jobs()
    assert get_epias_status(plant.pk, access=Platform(system.admin)).pending_jobs == 0
    from pyracast.metering.code_state import reviewed_market_code

    approve_region(
        system.admin,
        system.region.pk,
        system.binding.pk,
        NOW,
        verified_market_code=reviewed_market_code(plant),
    )
    plant.refresh_from_db()
    assert plant.current_configuration_id == previous
    assert get_epias_status(plant.pk, access=Platform(system.admin)).pending_jobs > 0


def test_config_edit_and_reconnect_on_warm_feed_with_partial_periods_transmit_zero_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, link = connected(monkeypatch)
    day = NOW.date() - timedelta(days=10)
    calls: list[date] = []

    def partial(meter: EpiasPlant, target: date) -> EpiasDay:
        calls.append(target)
        answer = day_data(meter, target)
        return replace(answer, readings=answer.readings[:12])

    jobs = EpiasCollectionJob.objects.filter(connection=link, target_date=day)
    assert not run_admitted_epias_job(jobs.get().pk, fetch=partial, now=NOW)
    assert calls == [day]
    assert EpiasSnapshot.objects.filter(connection=link, target_date=day, complete=False).exists()
    calls.clear()
    plant.refresh_from_db()
    parameters = declared_parameters(plant)
    assert parameters is not None
    at = NOW + timedelta(minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: at)
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        replace(parameters, production_start=parameters.production_start - timedelta(days=1)),
    )
    assert revised.current_configuration_id != plant.current_configuration_id
    for job in jobs.filter(configuration_id=revised.current_configuration_id, status="pending"):
        run_admitted_epias_job(job.pk, fetch=partial, now=at)
    assert disconnect(revised, system.admin)
    reconnected = connect(revised, system.admin)
    assert reconnected.revision > link.revision
    for job in jobs.filter(connection_revision=reconnected.revision, status="pending"):
        run_admitted_epias_job(job.pk, fetch=partial, now=at)
    assert calls == []
