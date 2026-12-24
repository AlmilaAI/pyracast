from datetime import date, datetime, timedelta
from types import ModuleType

import httpx
import pytest
from django.contrib.auth.models import User
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient, EpiasError
from pyracast.metering import official_schedule_runtime, official_schedules
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSource,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import (
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_runtime import (
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.orchestration.kinds import OFFICIAL_SCHEDULE_DISCOVERY
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.models import Plant
from pyracast.trash import restore_region, trash_region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.meter_periods import seed_activation
from tests.support.metering import connect
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_dispatch import (
    dispatch_official_schedule_discovery,
    reserve_official_schedule_jobs,
)
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
YESTERDAY = NOW.astimezone(TIMEZONE).date() - DAY


@pytest.fixture
def plant_site(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0)
    return make_plant(monkeypatch)


def _http_error(status: int, retry_after: int | None) -> EpiasError:
    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        headers = {} if retry_after is None else {"Retry-After": str(retry_after)}
        return httpx.Response(status, headers=headers)

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        provider = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError) as caught:
            provider.first_kgup(31, 841, YESTERDAY)
    assert str(caught.value) == "epias_request_failed"
    return caught.value


def _collection(
    plant: Plant, *, retry_until: datetime | None = None, available_at: datetime = NOW
) -> OfficialScheduleJob:
    mapping = OfficialScheduleMapping.objects.get_or_create(plant=plant, starts_on=YESTERDAY - DAY)[
        0
    ]
    return OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=YESTERDAY, available_at=available_at, retry_until=retry_until
    )


def _discovery(plant: Plant, actor: User) -> ScheduleDiscoveryJob:
    meter = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=831,
        eic="40W000000000831Z",
        name="Plant",
        connected_by=actor,
    )
    revision = seed_activation(meter, NOW, code_run_start=meter.revision)
    return ScheduleDiscoveryJob.objects.create(connection_revision=revision, available_at=NOW)


@pytest.mark.parametrize(
    ("status", "retry_after", "wait"),
    [(429, None, 900), (429, 5, 30), (503, 120, 120), (429, 172_800, 86_400)],
)
def test_provider_cooldown_honors_actual_retry_after_as_a_shared_limit(
    plant_site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    retry_after: int | None,
    wait: int,
) -> None:
    system, plant = plant_site
    first = _collection(plant)
    discovery_actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    error = _http_error(status, retry_after)

    def throttled(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", throttled)
    assert not run_official_schedule_job(first.pk, now=NOW)
    second = _discovery(sibling_plant(system), system.admin)
    first.refresh_from_db()
    shared = first.provider_pause_until
    assert shared is not None
    assert shared == NOW + timedelta(seconds=wait)
    assert (
        dispatch_official_schedule_discovery(
            discovery_actor, now=shared - timedelta(microseconds=1)
        )
        == 0
    )
    assert dispatch_official_schedule_discovery(discovery_actor, now=shared) == 1
    second.refresh_from_db()
    assert second.dispatched_at == shared


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("status", [429, 503])
def test_collection_cooldown_survives_mapping_or_archive_changes(
    plant_site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    archived: bool,
    status: int,
) -> None:
    system, plant = plant_site
    first = _collection(plant)
    sibling = sibling_plant(system)
    error = _http_error(status, 60)
    resume = NOW + timedelta(minutes=1)

    def throttled(*_args: object, **_kwargs: object) -> None:
        second = _discovery(sibling, system.admin)
        assert not run_official_schedule_discovery(second.pk, now=NOW)
        if archived:
            stored_snapshot(first.mapping, first.target_date, NOW, digest="0" * 64)
        else:
            assert official_schedules.revoke_official_schedule(first.mapping_id, actor=system.admin)
        raise error

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", throttled)
    monkeypatch.setattr(
        official_schedules, "discover_official_schedule_mapping", lambda *_a, **_kw: object()
    )
    assert run_official_schedule_job(first.pk, now=NOW) == archived
    second = ScheduleDiscoveryJob.objects.get(connection_revision__connection__plant=sibling)
    first.refresh_from_db()
    assert first.status == (EpiasJobStatus.SUCCEEDED if archived else EpiasJobStatus.SUPERSEDED)
    assert not run_official_schedule_discovery(second.pk, now=resume - timedelta(microseconds=1))
    assert run_official_schedule_discovery(second.pk, now=resume)
    assert first.provider_pause_until == resume


@pytest.mark.parametrize("status", [429, 503])
def test_discovery_cooldown_survives_connection_revision_change(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    system, plant = plant_site
    first = _discovery(plant, system.admin)
    second = _collection(sibling_plant(system))
    error = _http_error(status, 60)
    resume = NOW + timedelta(minutes=1)

    def throttled(*_args: object, **_kwargs: object) -> None:
        assert not run_official_schedule_job(second.pk, now=NOW)
        meter = first.connection_revision.connection
        meter.revision += 1
        meter.save(update_fields=("revision",))
        raise error

    monkeypatch.setattr(official_schedules, "discover_official_schedule_mapping", throttled)
    monkeypatch.setattr(
        official_schedule_runtime, "collect_official_schedule", lambda *_a, **_kw: object()
    )
    assert not run_official_schedule_discovery(first.pk, now=NOW)
    first.refresh_from_db()
    assert first.status == EpiasJobStatus.SUPERSEDED
    assert not run_official_schedule_job(second.pk, now=resume - timedelta(microseconds=1))
    assert run_official_schedule_job(second.pk, now=resume)
    assert first.provider_pause_until == resume


def test_an_unforeseen_error_in_the_link_search_is_tried_again_after_an_hour(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = plant_site
    job = _discovery(plant, system.admin)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise ValueError("a value nobody foresaw")

    monkeypatch.setattr(official_schedules, "discover_official_schedule_mapping", broken)
    assert not run_official_schedule_discovery(job.pk, now=NOW)

    job.refresh_from_db()
    assert (job.status, job.last_error, job.available_at) == (
        EpiasJobStatus.PENDING,
        OfficialScheduleDiscoveryError.PROVIDER_FAILURE,
        NOW + timedelta(hours=1),
    )


@pytest.mark.parametrize("override", [False, True], ids=["restore", "manual-override"])
def test_resuming_rate_limited_collection_keeps_the_jobs_delay_and_attempts(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch, override: bool
) -> None:
    system, plant = plant_site
    if override:
        revision = EpiasConnectionRevision.objects.get(connection=connect(plant, system.admin))
        mapping = OfficialScheduleMapping.objects.create(
            plant=plant,
            connection_revision=revision,
            verified_revision=revision,
            source=OfficialScheduleSource.EPIAS_PMS,
            plant_eic=revision.eic,
            pms_plant_id=22,
            starts_on=YESTERDAY,
        )
        job = OfficialScheduleJob.objects.create(
            mapping=mapping, target_date=YESTERDAY, available_at=NOW
        )
    else:
        job = _collection(plant)
        job.mapping.ends_before = YESTERDAY + DAY
        job.mapping.save(update_fields=("ends_before",))
    job.attempts = 2
    job.save(update_fields=("attempts",))
    error = _http_error(429, 5)

    def throttled(*_args: object, **_kwargs: object) -> None:
        if override:
            OfficialScheduleMapping.objects.create(
                plant=plant, starts_on=YESTERDAY, ends_before=YESTERDAY + DAY
            )
        else:
            trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        raise error

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", throttled)
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    resume = NOW + timedelta(seconds=30)
    if override:
        selected = OfficialScheduleMapping.objects.get(
            plant=plant, source=OfficialScheduleSource.MANUAL
        )
        with monkeypatch.context() as clock:
            clock.setattr(timezone, "now", lambda: resume)
            assert official_schedules.revoke_official_schedule(selected.pk, actor=system.admin)
    else:
        restore_region(Member(system.member), system.tenant.pk, system.region.pk)
        enqueue_official_schedule_jobs(resume)

    monkeypatch.setattr(
        official_schedule_runtime, "collect_official_schedule", lambda *_a, **_kw: object()
    )
    assert not run_official_schedule_job(job.pk, now=resume)
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.PENDING, 2)
    assert job.provider_pause_until == resume
    assert job.available_at == NOW + timedelta(minutes=30)
    assert run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 3)


def test_reapproving_a_suspended_region_preserves_discovery_delay_and_attempts(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = plant_site
    job = _discovery(plant, system.admin)
    job.attempts = 2
    job.save(update_fields=("attempts",))
    error = _http_error(429, 5)

    def throttled(*_args: object, **_kwargs: object) -> None:
        assert decide_review(
            system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Check the site."
        )
        raise error

    monkeypatch.setattr(official_schedules, "discover_official_schedule_mapping", throttled)
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    resume = NOW + timedelta(seconds=30)
    actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
    assert dispatch_official_schedule_discovery(actor, now=resume) == 0
    assert approve_region(system.admin, system.region.pk, resume, verified_market_code=False)
    assert dispatch_official_schedule_discovery(actor, now=resume) == 0
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.PENDING, 2)
    assert job.provider_pause_until == resume
    assert job.available_at == NOW + timedelta(hours=1)
    monkeypatch.setattr(
        official_schedules, "discover_official_schedule_mapping", lambda *_a, **_kw: object()
    )
    assert dispatch_official_schedule_discovery(actor, now=job.available_at) == 1
    assert run_official_schedule_discovery(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 3)


@pytest.mark.parametrize("kind", ["discovery", "history"])
@pytest.mark.parametrize("statuses", [(429, 429, 429), (429, 429, 503, 429, 503, 503)])
def test_rate_limits_do_not_spend_the_failure_budget(
    plant_site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    statuses: tuple[int, ...],
) -> None:
    system, plant = plant_site
    target: ModuleType
    if kind == "discovery":
        job: OfficialScheduleJob | ScheduleDiscoveryJob = _discovery(plant, system.admin)
        run = run_official_schedule_discovery
        target = official_schedules
        method = "discover_official_schedule_mapping"
    else:
        job = _collection(plant)
        run = run_official_schedule_job
        target = official_schedule_runtime
        method = "collect_official_schedule"
    errors = iter(_http_error(status, 10) for status in (*statuses, 503))
    calls = 0

    def provider_failure(*_args: object, **_kwargs: object) -> None:
        nonlocal calls
        calls += 1
        raise next(errors)

    monkeypatch.setattr(target, method, provider_failure)
    failures = 0
    for status in statuses:
        started = job.available_at
        assert not run(job.pk, now=started)
        failures += status != 429
        job.refresh_from_db()
        if failures == 3:
            if isinstance(job, OfficialScheduleJob):
                assert (job.status, job.attempts, job.automatic_returns) == (
                    EpiasJobStatus.PENDING,
                    2,
                    1,
                )
            else:
                assert (job.status, job.attempts) == (EpiasJobStatus.FAILED, 3)
        else:
            assert job.attempts == failures
            assert job.status == EpiasJobStatus.PENDING
            pause = job.provider_pause_until
            assert pause == started + timedelta(seconds=30 if status == 429 else 10)
            assert not run(job.pk, now=pause)
            assert job.available_at == started + (
                timedelta(hours=1) if kind == "discovery" else timedelta(minutes=30)
            )
    assert calls == len(statuses)
    if failures == 3:
        assert not run(job.pk, now=job.available_at + DAY)
        if isinstance(job, OfficialScheduleJob):
            job.refresh_from_db()
            assert (job.status, job.attempts, job.automatic_returns) == (
                EpiasJobStatus.PENDING,
                2,
                2,
            )
            assert calls == len(statuses) + 1
        else:
            assert calls == len(statuses)
        return

    def recovered(*_args: object, **_kwargs: object) -> object:
        return object()

    monkeypatch.setattr(target, method, recovered)
    if kind == "discovery":
        actor = OFFICIAL_SCHEDULE_DISCOVERY.make_actor(StubBroker())
        assert (
            dispatch_official_schedule_discovery(actor, now=job.available_at - timedelta(seconds=1))
            == 0
        )
        assert dispatch_official_schedule_discovery(actor, now=job.available_at) == 1
    else:
        assert reserve_official_schedule_jobs(job.available_at - timedelta(seconds=1)) == []
        assert reserve_official_schedule_jobs(job.available_at) == [job.pk]
    assert run(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 1)


def test_expiring_daily_job_gets_one_last_dispatch(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = plant_site
    close = NOW + timedelta(minutes=3)
    expiring = _collection(plant, retry_until=close)
    tomorrow = OfficialScheduleJob.objects.create(
        mapping=expiring.mapping,
        target_date=YESTERDAY + DAY,
        available_at=NOW,
        retry_until=close + DAY,
    )
    calls: list[date] = []

    def unpublished(_mapping: int, target: date, **_kwargs: object) -> None:
        calls.append(target)

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", unpublished)
    assert reserve_official_schedule_jobs(NOW) == [expiring.pk]
    assert not run_official_schedule_job(expiring.pk, now=NOW)
    expiring.refresh_from_db()
    final = close - timedelta(minutes=1)
    assert expiring.available_at == final
    assert expiring.dispatched_at is None
    assert reserve_official_schedule_jobs(final) == [expiring.pk]
    assert not run_official_schedule_job(expiring.pk, now=final)
    expiring.refresh_from_db()
    assert expiring.status == EpiasJobStatus.PENDING
    assert expiring.available_at == final + timedelta(minutes=30)
    assert calls == [YESTERDAY, YESTERDAY]
    assert reserve_official_schedule_jobs(final) == [tomorrow.pk]


def test_daily_job_keeps_its_window_when_the_next_retry_fits(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = plant_site
    deadline = NOW + timedelta(hours=2)
    job = _collection(plant, retry_until=deadline)
    monkeypatch.setattr(
        official_schedule_runtime, "collect_official_schedule", lambda *_a, **_kw: None
    )

    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    assert job.retry_until == deadline
    assert job.available_at == NOW + timedelta(minutes=30)


@pytest.mark.parametrize(("retry_after", "pause_seconds"), [(5, 30), (165, 165), (7200, 7200)])
def test_daily_rate_limit_preserves_cooldown_and_one_historical_job(
    plant_site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
    retry_after: int,
    pause_seconds: int,
) -> None:
    _, plant = plant_site
    deadline = NOW + timedelta(minutes=3)
    job = _collection(plant, retry_until=deadline)
    error = _http_error(429, retry_after)

    def throttled(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", throttled)
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    assert job.retry_until == deadline
    assert job.attempts == 0
    pause = job.provider_pause_until
    assert pause is not None
    assert pause == NOW + timedelta(seconds=pause_seconds)
    assert reserve_official_schedule_jobs(pause - timedelta(microseconds=1)) == []
    assert job.available_at == max(NOW + timedelta(minutes=30), pause)
    assert reserve_official_schedule_jobs(deadline) == []
    assert reserve_official_schedule_jobs(job.available_at - timedelta(microseconds=1)) == []
    assert reserve_official_schedule_jobs(job.available_at) == [job.pk]

    def recovered(*_args: object, **_kwargs: object) -> object:
        return object()

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", recovered)
    assert run_official_schedule_job(job.pk, now=job.available_at)
    job = OfficialScheduleJob.objects.get(pk=job.pk)
    assert (job.status, job.attempts, job.retry_until) == (EpiasJobStatus.SUCCEEDED, 1, None)
    assert (
        OfficialScheduleJob.objects.filter(mapping=job.mapping, target_date=YESTERDAY).count() == 1
    )


def test_unpublished_daily_job_becomes_historical_after_another_plants_cooldown(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = plant_site
    started = NOW
    deadline = started + timedelta(hours=1)
    blocked = _collection(plant, retry_until=deadline, available_at=started)
    cooling = _collection(sibling_plant(system), available_at=started)
    pause_started = started + timedelta(minutes=25)
    resume = pause_started + timedelta(hours=1)
    calls: list[int] = []
    replies = iter((None, object()))
    error = _http_error(429, 3600)

    def collect(mapping_id: int, _day: date, **_kwargs: object) -> object | None:
        calls.append(mapping_id)
        if mapping_id == cooling.mapping_id:
            raise error
        return next(replies)

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", collect)
    assert reserve_official_schedule_jobs(started) == [blocked.pk]
    assert not run_official_schedule_job(blocked.pk, now=started)
    blocked.refresh_from_db()
    assert blocked.last_error == EpiasJobError.UNPUBLISHED_DATA
    assert blocked.attempts == 1
    assert reserve_official_schedule_jobs(pause_started) == [cooling.pk]
    assert not run_official_schedule_job(cooling.pk, now=pause_started)
    assert not run_official_schedule_job(blocked.pk, now=blocked.available_at)
    assert reserve_official_schedule_jobs(resume - timedelta(microseconds=1)) == []
    assert calls == [blocked.mapping_id, cooling.mapping_id]
    assert reserve_official_schedule_jobs(resume) == [blocked.pk]
    assert run_official_schedule_job(blocked.pk, now=resume)
    blocked.refresh_from_db()
    assert (blocked.status, blocked.attempts, blocked.retry_until) == (
        EpiasJobStatus.SUCCEEDED,
        1,
        None,
    )


def test_expired_daily_jobs_from_two_plants_are_reserved_once_each_after_shared_limit(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = plant_site
    deadline = NOW + timedelta(hours=1)
    started = deadline - timedelta(seconds=15)
    daily_due = started + timedelta(seconds=1)
    first = _collection(plant, retry_until=deadline, available_at=daily_due)
    second = _collection(sibling_plant(system), retry_until=deadline, available_at=daily_due)
    cooling = OfficialScheduleJob.objects.create(
        mapping=first.mapping, target_date=YESTERDAY - DAY, available_at=started
    )
    error = _http_error(429, 60)
    calls: list[tuple[int, date]] = []

    def collect(mapping_id: int, day: date, **_kwargs: object) -> object:
        calls.append((mapping_id, day))
        if day == cooling.target_date:
            raise error
        return object()

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", collect)
    assert not run_official_schedule_job(cooling.pk, now=started)
    resume = started + timedelta(minutes=1)
    assert reserve_official_schedule_jobs(resume - timedelta(microseconds=1)) == []
    # Both deadlines expired, and the cooling job took the first plant's history turn.
    for job in (second, first):
        assert reserve_official_schedule_jobs(resume) == [job.pk]
        assert run_official_schedule_job(job.pk, now=resume)
        job.refresh_from_db()
        assert (job.status, job.attempts, job.retry_until) == (EpiasJobStatus.SUCCEEDED, 1, None)
    assert calls == [
        (cooling.mapping_id, cooling.target_date),
        (second.mapping_id, second.target_date),
        (first.mapping_id, first.target_date),
    ]
    assert reserve_official_schedule_jobs(resume) == []
    assert OfficialScheduleJob.objects.count() == 3


def test_permanent_daily_identity_failure_stays_terminal_after_window_closes(
    plant_site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = plant_site
    deadline = NOW + timedelta(hours=1)
    mapping = automatic_mapping(system, plant, YESTERDAY, NOW)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=YESTERDAY, available_at=NOW, retry_until=deadline
    )
    error = EpiasError("epias_schedule_identity_mismatch", retryable=False)

    def reject(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(official_schedule_runtime, "collect_official_schedule", reject)
    assert reserve_official_schedule_jobs(NOW) == [job.pk]
    assert not run_official_schedule_job(job.pk, now=NOW)
    assert reserve_official_schedule_jobs(deadline + DAY) == []
    assert not run_official_schedule_job(job.pk, now=deadline + DAY)
    job.refresh_from_db()
    assert (job.status, job.attempts, job.retry_until) == (EpiasJobStatus.FAILED, 1, deadline)
    assert job.automatic_returns == 0
    assert ScheduleDiscoveryJob.objects.filter(
        connection_revision_id=mapping.connection_revision_id,
        status=EpiasJobStatus.FAILED,
        last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
    ).exists()
