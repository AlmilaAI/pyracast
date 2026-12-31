from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import connections
from django.urls import reverse
from django.utils import timezone
from django.utils.dateformat import format as format_date

from pyracast.accounts.models import OutboundMail
from pyracast.background.clock import Clock
from pyracast.epias import (
    CREDENTIALS_MISSING,
    CREDENTIALS_REJECTED,
    TIMEZONE,
    EpiasCredentialsError,
    EpiasError,
)
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import PLAN, PUBLICATION
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_publication_runtime import run_official_publication
from pyracast.metering.official_schedule_runtime import (
    _finish,
    claim_official_schedule,
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    request_official_schedule_recheck,
)
from pyracast.metering.official_schedules import (
    configure_official_schedule,
    revoke_official_schedule,
)
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import Plant
from pyracast.plants.past_start import record_first_day
from tests.support.api import verified_admin
from tests.support.domain import NOW, System
from tests.support.job_states import await_official_schedule_publication
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_dispatch import reserve_official_schedule_jobs
from tests.support.official_schedule_jobs import TODAY, UNIT, JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
JITTER = timedelta(seconds=30)
# Past plans wait until the morning forecasts are out.
AFTER_THE_MORNING = time(9, 11)
REFUSAL = EpiasError("epias_request_failed", retryable=False, http_status=400)
UNAVAILABLE = EpiasError("epias_request_failed", http_status=503)


@pytest.fixture(autouse=True)
def _deterministic_clock(
    monkeypatch: pytest.MonkeyPatch, retry_jitter: Callable[[int], None]
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    retry_jitter(30)


def _job(mapping: OfficialScheduleMapping, day: date, *, attempts: int = 0) -> OfficialScheduleJob:
    return OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=day, available_at=NOW, attempts=attempts
    )


def _run(job: OfficialScheduleJob, now: datetime | None = None) -> bool:
    result = run_official_schedule_job(job.pk, now=now or job.available_at)
    job.refresh_from_db()
    return result


def _returns_at(job: OfficialScheduleJob, count: int, earliest: datetime) -> None:
    assert job.status == EpiasJobStatus.PENDING
    assert job.automatic_returns == count
    assert job.attempts == 2
    assert job.available_at == earliest + JITTER
    assert job.dispatched_at is None
    assert job.lease_token is None
    assert job.lease_expires_at is None


@pytest.mark.parametrize(
    ("ending", "reason"),
    [
        ("refusal", EpiasJobError.PROVIDER_FAILURE),
        ("unavailable", EpiasJobError.PROVIDER_FAILURE),
        ("lost_leases", EpiasJobError.ATTEMPTS_EXHAUSTED),
        ("unpublished", EpiasJobError.UNPUBLISHED_DATA),
        ("partial", EpiasJobError.PARTIAL_DATA),
        ("old_unpublished", EpiasJobError.UNPUBLISHED_DATA),
    ],
)
def test_plan_collection_handles_each_ending(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    reason: EpiasJobError,
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    day = TODAY - (5 if ending == "old_unpublished" else 1) * DAY
    deadline = None
    if ending == "refusal":
        day = TODAY
        deadline = datetime.combine(day + DAY, time(9), TIMEZONE)
        provider.error = REFUSAL
        elapsed = 0.0

        def respond_after_two_seconds() -> None:
            nonlocal elapsed
            elapsed = 2.0

        monkeypatch.setattr(Clock, "elapsed", lambda _clock: elapsed)
        provider.before_reply = respond_after_two_seconds
        job = _job(mapping, day)
        job.retry_until = deadline
        job.save(update_fields=("retry_until",))
    else:
        job = _job(mapping, day, attempts=3 if ending == "lost_leases" else 0)
    if ending == "lost_leases":
        job.status = EpiasJobStatus.RUNNING
        job.lease_token = uuid4()
        job.lease_expires_at = NOW
        job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    if ending == "unavailable":
        provider.error = UNAVAILABLE
    provider.available_hours = 12 if ending == "partial" else 0
    attempts = 1 if ending in ("refusal", "lost_leases") else 3
    for _ in range(attempts - 1):
        assert not _run(job)
        assert job.status == EpiasJobStatus.PENDING
    last_attempt = job.available_at
    assert not _run(job)
    assert job.last_error == reason
    assert job.retry_until == deadline
    assert provider.requests == [day] * (0 if ending == "lost_leases" else attempts)
    if ending == "old_unpublished":
        assert job.status == EpiasJobStatus.AWAITING_PUBLICATION
        assert job.automatic_returns == 0
    elif ending == "refusal":
        _returns_at(job, 1, last_attempt + timedelta(seconds=2) + HOUR)
        assert job.available_at == datetime(2026, 11, 9, 14, 0, 32, tzinfo=UTC)
    else:
        _returns_at(job, 1, last_attempt + HOUR)


def test_publication_returns_stop_when_the_next_pause_would_cross_the_deadline(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    day = TODAY - 2 * DAY
    job = _job(manual_mapping(system, plant), day, attempts=2)
    provider.available_hours = 0

    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    first_return = job.available_at
    assert not _run(job)
    _returns_at(job, 2, first_return + 6 * HOUR)
    assert not _run(job)
    assert (job.status, job.automatic_returns, job.last_error) == (
        EpiasJobStatus.AWAITING_PUBLICATION,
        2,
        EpiasJobError.UNPUBLISHED_DATA,
    )
    assert provider.requests == [day] * 3


def test_a_refusal_ends_immediately_when_the_return_would_cross_the_history_horizon(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    day = TODAY - 365 * DAY
    mapping = configure_official_schedule(
        plant.pk, actor=system.admin, starts_on=day, ends_before=day + DAY, units=(UNIT,)
    )
    job = _job(mapping, day)
    now = datetime.combine(TODAY, time(23, 30), TIMEZONE)
    provider.error = REFUSAL

    assert not _run(job, now)
    assert (job.status, job.automatic_returns, job.last_error) == (
        EpiasJobStatus.FAILED,
        0,
        EpiasJobError.PROVIDER_FAILURE,
    )
    assert reserve_official_schedule_jobs(now + 2 * HOUR) == []
    assert not _run(job, now + 2 * HOUR)
    assert provider.requests == [day]


@pytest.mark.parametrize("window_closed", [False, True])
def test_a_returned_daily_job_spends_one_attempt_even_if_its_window_closes(
    setup: tuple[System, Plant, JobProvider], window_closed: bool
) -> None:
    system, plant, provider = setup
    day = TODAY
    job = _job(manual_mapping(system, plant), day)
    deadline = datetime.combine(day + DAY, time(9), TIMEZONE)
    OfficialScheduleJob.objects.filter(pk=job.pk).update(retry_until=deadline)
    provider.error = REFUSAL
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)

    provider.error = UNAVAILABLE
    after_the_window = datetime.combine(day + DAY, AFTER_THE_MORNING, TIMEZONE)
    current = after_the_window if window_closed else job.available_at
    assert not _run(job, current)
    _returns_at(job, 2, current + 6 * HOUR)
    assert job.retry_until == (None if window_closed else deadline)
    assert provider.requests == [day, day]


def test_a_new_mapping_hold_supersedes_a_return_before_any_request(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    mapping = automatic_mapping(system, plant, day, NOW, provider_plant_id=22, unit=UNIT)
    job = _job(mapping, day)
    provider.error = REFUSAL
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    revision = mapping.connection_revision
    assert revision is not None
    ScheduleDiscoveryJob.objects.create(
        connection_revision=revision,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
    )

    assert not _run(job)
    assert (job.status, job.automatic_returns) == (EpiasJobStatus.SUPERSEDED, 1)
    assert provider.requests == [day]
    assert provider.discovery_days == [day]


def test_revoking_an_override_resumes_the_same_publication_return(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    day = TODAY - 2 * DAY
    mapping = automatic_mapping(system, plant, day, NOW, provider_plant_id=22, unit=UNIT)
    job = _job(mapping, day, attempts=2)
    provider.available_hours = 0
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    due = job.available_at
    override = manual_mapping(system, plant)

    assert not _run(job, due)
    assert (job.status, job.last_error) == (
        EpiasJobStatus.SUPERSEDED,
        EpiasJobError.UNPUBLISHED_DATA,
    )
    monkeypatch.setattr(timezone, "now", lambda: due)
    assert revoke_official_schedule(override.pk, actor=system.admin)
    job.refresh_from_db()
    assert (job.status, job.available_at, job.attempts, job.automatic_returns, job.last_error) == (
        EpiasJobStatus.PENDING,
        due,
        2,
        1,
        EpiasJobError.UNPUBLISHED_DATA,
    )

    assert not _run(job, datetime.combine(day + 3 * DAY, time(9), TIMEZONE))
    assert job.status == EpiasJobStatus.PENDING
    cutoff = datetime.combine(day + 3 * DAY, AFTER_THE_MORNING, TIMEZONE)
    assert not _run(job, cutoff)
    assert (job.status, job.automatic_returns, job.last_error) == (
        EpiasJobStatus.AWAITING_PUBLICATION,
        1,
        EpiasJobError.UNPUBLISHED_DATA,
    )
    assert provider.requests == [day]


def test_revoking_an_override_keeps_a_held_return_superseded(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    day = TODAY - 2 * DAY
    mapping = automatic_mapping(system, plant, day, NOW, provider_plant_id=22, unit=UNIT)
    job = _job(mapping, day, attempts=2)
    provider.available_hours = 0
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    due = job.available_at
    override = manual_mapping(system, plant)
    assert not _run(job, due)
    assert job.status == EpiasJobStatus.SUPERSEDED
    revision_id = mapping.connection_revision_id
    assert revision_id is not None
    ScheduleDiscoveryJob.objects.create(
        connection_revision_id=revision_id,
        available_at=due,
        status=EpiasJobStatus.FAILED,
        last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
    )

    monkeypatch.setattr(timezone, "now", lambda: due)
    assert revoke_official_schedule(override.pk, actor=system.admin)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    assert reserve_official_schedule_jobs(due) == []
    assert provider.requests == [day]


@pytest.mark.parametrize("expired", ["publication", "history", "rate_limited", "credentials"])
def test_a_due_return_observes_its_cutoff_at_claim(
    setup: tuple[System, Plant, JobProvider], expired: str
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    day = TODAY - 2 * DAY
    job = _job(mapping, day, attempts=2)
    if expired != "history":
        provider.available_hours = 0
        cutoff = datetime.combine(day + 3 * DAY, AFTER_THE_MORNING, TIMEZONE)
        status, reason = EpiasJobStatus.AWAITING_PUBLICATION, EpiasJobError.UNPUBLISHED_DATA
    else:
        provider.error = REFUSAL
        cutoff = datetime.combine(day + 366 * DAY, time.min, TIMEZONE)
        assert record_first_day(system.admin, cutoff.date(), expected=0)
        status, reason = EpiasJobStatus.FAILED, EpiasJobError.PROVIDER_FAILURE
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    assert job.available_at < cutoff
    assert provider.requests == [day]

    if expired in ("rate_limited", "credentials"):
        provider.error = (
            EpiasCredentialsError(CREDENTIALS_MISSING)
            if expired == "credentials"
            else EpiasError("epias_request_failed", http_status=429)
        )
        assert not _run(job)
        assert (job.status, job.attempts, job.automatic_returns, job.last_error) == (
            EpiasJobStatus.PENDING,
            2,
            1,
            reason,
        )
        assert provider.requests == [day, day]
    before = provider.requests.copy()
    assert not _run(job, cutoff)
    assert (job.status, job.automatic_returns, job.last_error) == (status, 1, reason)
    assert provider.requests == before


@pytest.mark.parametrize("change", ["revoked", "credentials", "recheck", "stored"])
def test_collection_respects_revocation_credentials_rechecks_and_archives(
    setup: tuple[System, Plant, JobProvider], change: str
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    mapping = manual_mapping(system, plant)
    job = _job(mapping, day)
    provider.error = REFUSAL
    if change == "revoked":
        mapping.revoked_at = NOW
        mapping.save(update_fields=("revoked_at",))
    elif change == "credentials":
        provider.error = EpiasCredentialsError(CREDENTIALS_MISSING)
    elif change == "recheck":
        snapshot = stored_snapshot(mapping, day, NOW - HOUR)
        OfficialScheduleHour.objects.create(
            snapshot=snapshot,
            interval_start=datetime.combine(day, time.min, TIMEZONE),
            planned_mwh=Decimal("10"),
        )
        job.recheck_requested_at = NOW
        job.save(update_fields=("recheck_requested_at",))
    else:

        def archive_during_request() -> None:
            stored_snapshot(mapping, day, NOW)

        provider.before_reply = archive_during_request

    assert _run(job) is (change == "stored")
    assert job.automatic_returns == 0
    if change == "revoked":
        assert job.status == EpiasJobStatus.SUPERSEDED
        assert provider.requests == []
    else:
        assert provider.requests == [day]
    if change == "credentials":
        assert job.status == EpiasJobStatus.PENDING
        assert job.last_error == EpiasJobError.CREDENTIALS_MISSING
        assert job.attempts == 0
        assert job.available_at == NOW + timedelta(minutes=15)
        assert job.provider_pause_until == job.available_at
    if change == "recheck":
        assert job.status == EpiasJobStatus.FAILED
        archive = OfficialScheduleSnapshot.objects.get(mapping=mapping, target_date=day)
        assert (archive.pk, archive.content_sha256, archive.retrieved_at) == (
            snapshot.pk,
            "0" * 64,
            NOW - HOUR,
        )
        assert list(
            OfficialScheduleHour.objects.filter(snapshot=archive).values_list(
                "interval_start", "planned_mwh"
            )
        ) == [(datetime.combine(day, time.min, TIMEZONE), Decimal("10"))]
    if change == "stored":
        assert job.status == EpiasJobStatus.SUCCEEDED


def _spend_returns(job: OfficialScheduleJob) -> None:
    for count, pause in enumerate((HOUR, 6 * HOUR, DAY), start=1):
        current = job.available_at
        assert not _run(job)
        _returns_at(job, count, current + pause)
    assert not _run(job)
    assert (job.status, job.automatic_returns, job.attempts) == (EpiasJobStatus.FAILED, 3, 3)


@pytest.mark.parametrize("returned", [False, True], ids=["first_try", "first_return"])
@pytest.mark.parametrize(
    "identity_matches", [True, False], ids=["identity_matches", "identity_changed"]
)
def test_rechecking_a_saved_day_verifies_its_identity_under_a_mapping_hold(
    setup: tuple[System, Plant, JobProvider],
    returned: bool,
    identity_matches: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda self: 0.0)
    system, plant, provider = setup
    day = TODAY - DAY
    mapping = automatic_mapping(system, plant, day, NOW, provider_plant_id=22, unit=UNIT)
    job = _job(mapping, day)
    if returned:
        provider.error = REFUSAL
        assert not _run(job)
        _returns_at(job, 1, NOW + HOUR)
        provider.error = None
        provider.retrieved_at = job.available_at
    assert _run(job)
    assert job.automatic_returns == int(returned)
    now = job.available_at + HOUR
    revision_id = mapping.connection_revision_id
    assert revision_id is not None
    ScheduleDiscoveryJob.objects.create(
        connection_revision_id=revision_id,
        available_at=now,
        status=EpiasJobStatus.FAILED,
        last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
    )
    provider.retrieved_at = now
    provider.result = Decimal("1")
    if not identity_matches:
        provider.changed_days.add(day)

    assert request_official_schedule_recheck(system.admin, plant.pk, day, now=now)
    assert _run(job, now) is identity_matches
    assert (job.status, job.attempts, job.automatic_returns, job.last_error) == (
        EpiasJobStatus.SUCCEEDED if identity_matches else EpiasJobStatus.FAILED,
        1,
        int(returned),
        "" if identity_matches else EpiasJobError.PROVIDER_FAILURE,
    )
    assert provider.discovery_days == [day, day]
    snapshots = OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=day)
    assert snapshots.filter(retrieved_at=now).exists() is identity_matches


@pytest.mark.parametrize(
    "unpublished", [False, True], ids=["all_leases_lost", "after_publication_gap"]
)
def test_rechecking_a_returned_plan_fails_when_its_attempt_budget_is_exhausted(
    setup: tuple[System, Plant, JobProvider], unpublished: bool
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    job = _job(manual_mapping(system, plant), day)
    provider.error = REFUSAL
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    provider.error = None
    provider.retrieved_at = job.available_at
    assert _run(job)
    now = job.available_at + HOUR

    assert request_official_schedule_recheck(system.admin, plant.pk, day, now=now)
    if unpublished:
        provider.available_hours = 0
        assert not _run(job, now)
        assert (job.status, job.attempts, job.last_error) == (
            EpiasJobStatus.PENDING,
            1,
            EpiasJobError.UNPUBLISHED_DATA,
        )
        now = job.available_at
    for _ in range(3 - int(unpublished)):
        lease = claim_official_schedule(job.pk, now)
        assert lease is not None
        assert lease.job.lease_expires_at is not None
        now = lease.job.lease_expires_at

    assert not _run(job, now)
    assert (job.status, job.attempts, job.automatic_returns, job.last_error) == (
        EpiasJobStatus.FAILED,
        3,
        1,
        EpiasJobError.ATTEMPTS_EXHAUSTED,
    )
    assert provider.requests == [day] * (2 + int(unpublished))


def test_a_return_after_a_refusal_records_rejected_credentials(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    job = _job(manual_mapping(system, plant), TODAY - DAY)
    provider.error = REFUSAL
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    provider.error = EpiasCredentialsError(CREDENTIALS_REJECTED)

    assert not _run(job)
    assert (job.status, job.attempts, job.last_error) == (
        EpiasJobStatus.PENDING,
        2,
        EpiasJobError.CREDENTIALS_REJECTED,
    )


def test_repeated_refusals_stop_after_four_requests_and_do_not_send_a_notice(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    mapping = configure_official_schedule(
        plant.pk, actor=system.admin, starts_on=day, ends_before=TODAY, units=(UNIT,)
    )
    job = _job(mapping, day)
    provider.error = REFUSAL
    _spend_returns(job)
    assert provider.requests == [day] * 4
    jobs = OfficialScheduleJob.objects.filter(pk=job.pk)
    original = jobs.values().get()
    for offset in (1, 2, 7):
        current = job.available_at + offset * DAY
        enqueue_official_schedule_jobs(current)
        for identifier in reserve_official_schedule_jobs(current):
            assert identifier != job.pk
            assert not run_official_schedule_job(identifier, now=current)
    assert provider.requests == [day] * 4
    assert jobs.values().get() == original
    assert not OutboundMail.objects.exists()
    assert not NotificationDelivery.objects.exists()


def test_a_pause_received_with_the_last_attempt_delays_the_return(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    job = _job(manual_mapping(system, plant), day, attempts=2)
    provider.error = EpiasError("epias_request_failed", http_status=503, retry_after_seconds=10800)
    assert not _run(job)
    assert job.status == EpiasJobStatus.PENDING
    assert job.automatic_returns == 1
    pause = job.provider_pause_until
    assert pause is not None
    assert pause == NOW + 3 * HOUR
    assert job.available_at == pause
    assert reserve_official_schedule_jobs(pause - timedelta(seconds=1)) == []
    assert not _run(job, pause - timedelta(seconds=1))
    assert provider.requests == [day]
    assert reserve_official_schedule_jobs(max(pause, job.available_at)) == [job.pk]


def test_another_plan_jobs_pause_blocks_the_return(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    day = TODAY - DAY
    job = _job(mapping, day)
    other = _job(mapping, TODAY - 2 * DAY)
    provider.error = REFUSAL
    assert not _run(job)
    assert job.status == EpiasJobStatus.PENDING
    sibling_provider = JobProvider()
    sibling_provider.error = EpiasError(
        "epias_request_failed", http_status=503, retry_after_seconds=10800
    )
    monkeypatch.setattr(
        "pyracast.metering.official_schedules.get_epias_client", lambda: sibling_provider
    )
    assert not _run(other, NOW + timedelta(seconds=1))
    pause = other.provider_pause_until
    assert pause is not None
    assert job.available_at < pause

    assert reserve_official_schedule_jobs(pause - timedelta(seconds=1)) == []
    assert not _run(job, pause - timedelta(seconds=1))
    assert provider.requests == [day]
    assert sibling_provider.requests == [other.target_date]
    assert reserve_official_schedule_jobs(max(pause, job.available_at)) == [job.pk]


def test_due_returns_share_the_single_reservation_and_keep_daily_priority(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    history = _job(mapping, TODAY - DAY)
    provider.error = REFUSAL
    assert not _run(history)
    _returns_at(history, 1, NOW + HOUR)
    daily = _job(mapping, TODAY)
    OfficialScheduleJob.objects.filter(pk=daily.pk).update(
        retry_until=datetime.combine(TODAY + DAY, time(9), TIMEZONE)
    )
    assert not _run(daily, NOW + HOUR)
    _returns_at(daily, 1, NOW + 2 * HOUR)
    catchup = _job(mapping, TODAY - 2 * DAY)
    current = daily.available_at
    assert history.available_at < current
    assert reserve_official_schedule_jobs(current) == [daily.pk]
    lease = claim_official_schedule(daily.pk, current)
    assert lease is not None
    assert reserve_official_schedule_jobs(current) == []
    assert not _finish(lease, current, REFUSAL, collected=False).succeeded
    assert reserve_official_schedule_jobs(current) == [catchup.pk]
    assert reserve_official_schedule_jobs(current) == []
    provider.error = None
    assert _run(catchup, current)
    assert reserve_official_schedule_jobs(current) == [history.pk]


def test_two_workers_collect_one_due_return_once(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    job = _job(manual_mapping(system, plant), day)
    provider.error = REFUSAL
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    provider.error = None
    due = job.available_at
    start = Barrier(2)

    def run() -> bool:
        try:
            start.wait(timeout=5)
            return run_official_schedule_job(job.pk, now=due)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(run) for _ in range(2)]
        assert sorted(result.result() for result in results) == [False, True]
    job.refresh_from_db()
    assert (job.status, job.attempts, job.automatic_returns) == (EpiasJobStatus.SUCCEEDED, 3, 1)
    assert provider.requests == [day, day]
    assert (
        OfficialScheduleSnapshot.objects.filter(mapping=job.mapping, target_date=day).count() == 1
    )


def test_a_worker_restart_spends_the_return_and_ignores_the_stale_finish(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    job = _job(manual_mapping(system, plant), day, attempts=2)
    provider.available_hours = 0
    assert not _run(job)
    _returns_at(job, 1, NOW + HOUR)
    lease = claim_official_schedule(job.pk, job.available_at)
    assert lease is not None
    expired = lease.job.lease_expires_at
    assert expired is not None
    assert lease.job.attempts == 3

    assert reserve_official_schedule_jobs(expired) == [job.pk]
    assert not _run(job, expired)
    _returns_at(job, 2, expired + 6 * HOUR)
    assert job.last_error == EpiasJobError.UNPUBLISHED_DATA
    assert provider.requests == [day]
    jobs = OfficialScheduleJob.objects.filter(pk=job.pk)
    saved = jobs.values().get()
    assert not _finish(lease, expired, REFUSAL, collected=False).succeeded
    assert jobs.values().get() == saved


@pytest.mark.parametrize("concurrent", [False, True])
def test_try_again_only_requeues_the_final_day(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch, concurrent: bool
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    day = TODAY - DAY
    final_day = TODAY - 2 * DAY
    returning = _job(mapping, day)
    final = _job(mapping, final_day)
    OfficialScheduleJob.objects.filter(pk=final.pk).update(
        status=EpiasJobStatus.FAILED, last_error=EpiasJobError.PROVIDER_FAILURE
    )
    provider.error = REFUSAL
    assert not _run(returning)
    _returns_at(returning, 1, NOW + HOUR)
    live = OfficialScheduleJob.objects.filter(pk=returning.pk)
    before = live.values().get()
    due = returning.available_at
    monkeypatch.setattr(timezone, "now", lambda: due)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    page = client.get(url).content.decode()
    assert f"Could not collect the plan: {format_date(final_day, 'j M Y')}" in page
    assert format_date(day, "j M Y") not in page
    assert "Try 1 day again" in page
    assert "Collection continues in the background." in page
    provider.error = None
    start = Barrier(2)

    def retry() -> bytes:
        try:
            start.wait(timeout=5)
            return client.post(url, {"action": "retry"}, follow=True).content
        finally:
            connections.close_all()

    if concurrent:
        with ThreadPoolExecutor(max_workers=2) as workers:
            response = workers.submit(retry)
            start.wait(timeout=5)
            assert _run(returning)
            content = response.result()
        assert returning.attempts == 3
        assert provider.requests == [day, day]
    else:
        content = client.post(url, {"action": "retry"}, follow=True).content
        assert live.values().get() == before
        assert provider.requests == [day]
    assert b"1 day will be tried again." in content
    final.refresh_from_db()
    assert (final.status, final.attempts, final.automatic_returns) == (EpiasJobStatus.PENDING, 0, 0)
    assert final.available_at == due


@pytest.mark.parametrize("unpublished", [False, True])
def test_try_again_keeps_the_spent_returns_and_allows_three_ordinary_attempts(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch, unpublished: bool
) -> None:
    system, plant, provider = setup
    day = TODAY - (3 if unpublished else 1) * DAY
    job = _job(manual_mapping(system, plant), day)
    provider.error = REFUSAL
    _spend_returns(job)
    current = job.available_at
    monkeypatch.setattr(timezone, "now", lambda: current)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    assert (
        b"1 day will be tried again." in client.post(url, {"action": "retry"}, follow=True).content
    )
    job.refresh_from_db()
    assert (job.attempts, job.automatic_returns) == (0, 3)
    provider.error = None if unpublished else UNAVAILABLE
    provider.available_hours = 0 if unpublished else 24
    terminal = EpiasJobStatus.AWAITING_PUBLICATION if unpublished else EpiasJobStatus.FAILED
    for attempt in (1, 2, 3):
        assert not _run(job)
        assert job.attempts == attempt
        assert job.status == (terminal if attempt == 3 else EpiasJobStatus.PENDING)
    assert job.automatic_returns == 3
    assert not _run(job, current + 2 * DAY)
    assert provider.requests == [day] * 7


@pytest.mark.parametrize("reason", [EpiasJobError.CREDENTIALS_MISSING, EpiasJobError.PARTIAL_DATA])
def test_try_again_records_the_new_pending_reason(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch, reason: EpiasJobError
) -> None:
    system, plant, provider = setup
    job = OfficialScheduleJob.objects.create(
        mapping=manual_mapping(system, plant),
        target_date=TODAY - DAY,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
        attempts=3,
        automatic_returns=3,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    assert (
        b"1 day will be tried again." in client.post(url, {"action": "retry"}, follow=True).content
    )
    job.refresh_from_db()
    if reason == EpiasJobError.CREDENTIALS_MISSING:
        provider.error = EpiasCredentialsError(CREDENTIALS_MISSING)
    else:
        provider.available_hours = 12

    assert not _run(job)
    assert (job.status, job.automatic_returns, job.last_error) == (
        EpiasJobStatus.PENDING,
        3,
        reason,
    )


def test_restored_rows_drain_due_returns_without_reopening_final_days(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = configure_official_schedule(
        plant.pk, actor=system.admin, starts_on=TODAY - 5 * DAY, ends_before=TODAY, units=(UNIT,)
    )
    returning = {}
    for count in (1, 2, 3):
        day = TODAY - count * DAY
        job = _job(mapping, day, attempts=2)
        OfficialScheduleJob.objects.filter(pk=job.pk).update(
            automatic_returns=count, last_error=EpiasJobError.PROVIDER_FAILURE
        )
        returning[job.pk] = (day, 4 - count)
    final = _job(mapping, TODAY - 4 * DAY, attempts=3)
    unpublished = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY - 5 * DAY, available_at=NOW - 2 * HOUR
    )
    OfficialScheduleJob.objects.filter(pk=final.pk).update(
        status=EpiasJobStatus.FAILED,
        automatic_returns=3,
        last_error=EpiasJobError.PROVIDER_FAILURE,
    )
    returning_ids = sorted(returning)
    unpublished = await_official_schedule_publication(
        unpublished,
        now=NOW,
        partial=False,
        competing=[(PLAN, pk) for pk in returning_ids],
        expect_next=(PLAN, returning_ids[0]),
    )
    final_rows = OfficialScheduleJob.objects.filter(pk__in=(final.pk, unpublished.pk)).order_by(
        "pk"
    )
    original = list(final_rows.values())
    provider.error = REFUSAL
    current = NOW + 10 * DAY
    deliveries: set[tuple[str, int, datetime]] = set()
    while current < NOW + 40 * DAY:
        enqueue_official_schedule_jobs(current)
        reserved = reserve(current)
        if reserved:
            kind, work_id = reserved
            assert (kind, work_id, current) not in deliveries
            deliveries.add((kind, work_id, current))
            if kind == PUBLICATION:
                assert not run_official_publication(work_id, now=current, client=provider)
            else:
                assert kind == PLAN
                assert not run_official_schedule_job(work_id, now=current)
        else:
            future = (
                OfficialScheduleJob.objects.filter(
                    status=EpiasJobStatus.PENDING, available_at__gt=current
                )
                .order_by("available_at")
                .first()
            )
            if future is None:
                break
            current = future.available_at
        if not OfficialScheduleJob.objects.filter(
            pk__in=returning, status=EpiasJobStatus.PENDING
        ).exists():
            break

    assert list(final_rows.values()) == original
    assert final.target_date not in provider.requests
    assert unpublished.target_date not in provider.requests
    for identifier, (day, requests) in returning.items():
        job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=day)
        assert (job.pk, job.status, job.automatic_returns) == (identifier, EpiasJobStatus.FAILED, 3)
        assert provider.requests.count(day) == requests
