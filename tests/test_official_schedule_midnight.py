from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.epias import TIMEZONE, EpiasCall, EpiasError
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_runtime import (
    claim_official_schedule,
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
)
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_dispatch import reserve_official_schedule_jobs
from tests.support.official_schedule_jobs import (
    EVENING,
    MIDNIGHT,
    MOVED_UNIT,
    TODAY,
    UNIT,
    JobProvider,
    manual_mapping,
    refused,
)
from tests.support.official_schedule_jobs import setup as setup
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
DELIVERY_DAY = TODAY + DAY
FIRST_REQUEST = MIDNIGHT + timedelta(minutes=5)
DAILY_DEADLINE = MIDNIGHT + timedelta(days=1, hours=9)
JITTER = timedelta(seconds=30)


@pytest.fixture(autouse=True)
def _deterministic_clock(
    monkeypatch: pytest.MonkeyPatch, retry_jitter: Callable[[int], None]
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    retry_jitter(30)


def _run_for_day(
    monkeypatch: pytest.MonkeyPatch, provider: JobProvider, job: OfficialScheduleJob, now: datetime
) -> bool:
    monkeypatch.setattr(timezone, "now", lambda: now)
    provider.retrieved_at = now
    provider.calls.clear()
    succeeded = run_official_schedule_job(job.pk, now=now)
    assert provider.calls
    assert {day for _, day in provider.calls} == {job.target_date}
    assert job.target_date <= now.astimezone(TIMEZONE).date()
    job.refresh_from_db()
    return succeeded


def _assert_return(job: OfficialScheduleJob, count: int, now: datetime, hours: int) -> None:
    assert (job.status, job.automatic_returns) == (EpiasJobStatus.PENDING, count)
    assert job.available_at == now + timedelta(hours=hours) + JITTER


@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic"])
def test_the_midnight_cycle_makes_the_daily_job_available_at_0005(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch, automatic: bool
) -> None:
    system, plant, provider = setup
    first = TODAY if automatic else TODAY - 6 * DAY
    mapping = (
        automatic_mapping(system, plant, first, NOW, unit=UNIT)
        if automatic
        else manual_mapping(system, plant)
    )
    for offset in range((TODAY - first).days):
        stored_snapshot(mapping, first + offset * DAY, NOW)
    jobs = OfficialScheduleJob.objects.filter(mapping=mapping)

    for now in (NOW, EVENING):
        enqueue_official_schedule_jobs(now)
        assert list(jobs.values_list("target_date", flat=True)) == [TODAY]
    enqueue_official_schedule_jobs(MIDNIGHT.astimezone(UTC) + timedelta(seconds=22))
    job = jobs.get(target_date=DELIVERY_DAY)
    assert (job.available_at, job.retry_until, job.automatic_returns) == (
        FIRST_REQUEST,
        DAILY_DEADLINE,
        0,
    )
    previous = jobs.get(target_date=TODAY)
    assert previous.status == EpiasJobStatus.PENDING
    before_start = FIRST_REQUEST.astimezone(UTC) - timedelta(seconds=1)
    provider.calls.clear()
    assert reserve_official_schedule_jobs(before_start) == [previous.pk]
    assert claim_official_schedule(job.pk, before_start) is None
    assert not run_official_schedule_job(job.pk, now=before_start)
    assert provider.calls == []
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.PENDING, 0)

    assert _run_for_day(monkeypatch, provider, previous, before_start)
    assert reserve_official_schedule_jobs(FIRST_REQUEST.astimezone(UTC)) == [job.pk]
    assert _run_for_day(monkeypatch, provider, job, FIRST_REQUEST.astimezone(UTC))
    assert [call for call, _ in provider.calls] == (
        ["plant_list", "units_by_plant", "organization_list", "unit_check", "plan"]
        if automatic
        else ["units_by_org", "plan"]
    )
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 1)
    assert OfficialScheduleSnapshot.objects.filter(
        mapping=mapping, target_date=DELIVERY_DAY
    ).exists()


def test_midnight_creates_each_plants_job_and_reserves_one_per_cycle(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    first = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=MOVED_UNIT)
    second = automatic_mapping(
        system,
        sibling_plant(system),
        DELIVERY_DAY,
        NOW,
        provider_plant_id=789,
        plant_eic="40W000000000789C",
        unit=UNIT,
    )
    enqueue_official_schedule_jobs(MIDNIGHT.astimezone(UTC))
    jobs = dict(
        OfficialScheduleJob.objects.filter(target_date=DELIVERY_DAY).values_list("mapping_id", "pk")
    )
    assert set(jobs) == {first.pk, second.pk}
    first_reservation = reserve_official_schedule_jobs(FIRST_REQUEST)
    assert len(first_reservation) == 1
    assert reserve_official_schedule_jobs(FIRST_REQUEST) == []
    reserved_job = OfficialScheduleJob.objects.get(pk=first_reservation[0])
    provider.known_units = (UNIT, MOVED_UNIT)
    provider.changed_days.add(DELIVERY_DAY)
    assert _run_for_day(monkeypatch, provider, reserved_job, FIRST_REQUEST)
    assert reserved_job.status == EpiasJobStatus.SUCCEEDED
    second_reservation = reserve_official_schedule_jobs(FIRST_REQUEST)
    assert len(second_reservation) == 1
    assert first_reservation[0] != second_reservation[0]
    assert {first_reservation[0], second_reservation[0]} == {jobs[first.pk], jobs[second.pk]}
    remaining = OfficialScheduleJob.objects.get(pk=second_reservation[0])
    assert _run_for_day(monkeypatch, provider, remaining, FIRST_REQUEST)
    assert remaining.status == EpiasJobStatus.SUCCEEDED
    assert provider.calls == [("units_by_plant", DELIVERY_DAY), ("plan", DELIVERY_DAY)]


@pytest.mark.parametrize(
    ("shape", "refuses"),
    [
        ("ladder", False),
        ("ladder", True),
        ("returning", False),
        ("returning", True),
        ("expired-lease", False),
        ("late-return", True),
    ],
)
def test_an_existing_future_job_waits_and_then_keeps_its_attempt_budget(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    refuses: bool,
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    late = MIDNIGHT + timedelta(hours=23, minutes=6)
    available, attempts, returns, status, reason = {
        "ladder": (NOW + timedelta(minutes=30), 1, 0, "pending", "unpublished_data"),
        "returning": (late - DAY, 2, 2, "pending", "epias_provider_failure"),
        "expired-lease": (NOW, 1, 0, "running", ""),
        "late-return": (late, 2, 3, "pending", "epias_provider_failure"),
    }[shape]
    jobs = OfficialScheduleJob.objects.filter(mapping=mapping, target_date=DELIVERY_DAY)
    if status == "running":
        job = jobs.create(
            mapping=mapping,
            target_date=DELIVERY_DAY,
            available_at=available,
            retry_until=DAILY_DEADLINE,
            status="running",
            attempts=attempts,
            automatic_returns=returns,
            last_error=reason,
            dispatched_at=NOW,
            lease_token=uuid4(),
            lease_expires_at=NOW + timedelta(minutes=1),
        )
    else:
        assert status == "pending"
        job = jobs.create(
            mapping=mapping,
            target_date=DELIVERY_DAY,
            available_at=available,
            retry_until=DAILY_DEADLINE,
            attempts=attempts,
            automatic_returns=returns,
            last_error=reason,
            dispatched_at=NOW,
        )
    before = jobs.values().get()
    monkeypatch.setattr(timezone, "now", lambda: EVENING)
    reserved = reserve_official_schedule_jobs(EVENING)
    ran = run_official_schedule_job(job.pk, now=EVENING)
    assert (reserved, ran, jobs.values().get(), provider.calls) == ([], False, before, [])

    enqueue_official_schedule_jobs(MIDNIGHT)
    assert jobs.values().get() == before
    before_start = FIRST_REQUEST - timedelta(seconds=1)
    assert reserve_official_schedule_jobs(before_start) == []
    assert claim_official_schedule(job.pk, before_start) is None
    assert jobs.values().get() == before

    due = FIRST_REQUEST if shape != "late-return" else late
    if due == late:
        assert reserve_official_schedule_jobs(MIDNIGHT) == []
    assert reserve_official_schedule_jobs(due) == [job.pk]
    if refuses:
        provider.refusals["plan"] = refused("plan", 400)
    assert _run_for_day(monkeypatch, provider, job, due) is (not refuses)
    assert job.retry_until == DAILY_DEADLINE
    if not refuses:
        assert (job.status, job.attempts, job.automatic_returns) == (
            EpiasJobStatus.SUCCEEDED,
            attempts + 1,
            returns,
        )
        assert OfficialScheduleSnapshot.objects.filter(
            mapping=mapping, target_date=DELIVERY_DAY
        ).exists()
        return

    assert (job.last_call, job.last_call_status) == ("plan", "400")
    if shape == "ladder":
        _assert_publication_retry(job, due, attempts + 1, EpiasJobError.PROVIDER_FAILURE)
        return
    if shape == "returning":
        _assert_return(job, 3, due, 24)
        assert reserve_official_schedule_jobs(job.available_at) == [job.pk]
        assert not _run_for_day(monkeypatch, provider, job, job.available_at)
    assert (job.status, job.automatic_returns, job.retry_until) == (
        EpiasJobStatus.FAILED,
        3,
        DAILY_DEADLINE,
    )
    assert jobs.get().pk == job.pk


def test_a_refused_daily_lookup_returns_with_the_existing_pauses(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(MIDNIGHT)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    provider.refusals["plant_list"] = refused("plant_list", 400)
    now = FIRST_REQUEST
    for count, delay in ((1, 1), (2, 6)):
        assert not _run_for_day(monkeypatch, provider, job, now)
        _assert_return(job, count, now, delay)
        assert (job.last_call, job.last_call_status) == ("plant_list", "400")
        now = job.available_at
    provider.refusals.clear()
    assert _run_for_day(monkeypatch, provider, job, now)
    assert (job.status, job.last_call, job.last_call_status) == (EpiasJobStatus.SUCCEEDED, "", "")
    assert OfficialScheduleSnapshot.objects.filter(
        mapping=mapping, target_date=DELIVERY_DAY
    ).exists()


def _assert_publication_retry(
    job: OfficialScheduleJob, now: datetime, attempts: int, reason: EpiasJobError
) -> None:
    assert (job.status, job.last_error, job.automatic_returns, job.attempts, job.retry_until) == (
        EpiasJobStatus.PENDING,
        reason,
        0,
        attempts,
        DAILY_DEADLINE,
    )
    earliest = now + timedelta(minutes=30)
    assert job.available_at == earliest + JITTER


@pytest.mark.parametrize("plan_refused", [False, True], ids=["unpublished", "refused"])
def test_daily_publication_wait_retries_twice_then_stores_the_plan(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch, plan_refused: bool
) -> None:
    system, plant, provider = setup
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(MIDNIGHT)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    if plan_refused:
        provider.error = refused("plan", 400)
    else:
        provider.available_hours = 0
    now = FIRST_REQUEST
    reason = EpiasJobError.PROVIDER_FAILURE if plan_refused else EpiasJobError.UNPUBLISHED_DATA
    call_details = ("plan", "400") if plan_refused else ("", "")
    for attempts in (1, 2):
        assert reserve_official_schedule_jobs(now) == [job.pk]
        assert not _run_for_day(monkeypatch, provider, job, now)
        _assert_publication_retry(job, now, attempts, reason)
        assert (job.last_call, job.last_call_status) == call_details
        assert not OfficialScheduleSnapshot.objects.filter(
            mapping=mapping, target_date=DELIVERY_DAY
        ).exists()
        now = job.available_at
    provider.error = None
    provider.available_hours = 24
    assert _run_for_day(monkeypatch, provider, job, now)
    assert (job.status, job.attempts, job.automatic_returns) == (EpiasJobStatus.SUCCEEDED, 3, 0)
    assert (job.last_call, job.last_call_status, job.last_error) == ("", "", "")
    assert (
        OfficialScheduleSnapshot.objects.get(mapping=mapping, target_date=DELIVERY_DAY).retrieved_at
        == now
    )


@pytest.mark.parametrize("plan_refused", [False, True], ids=["unpublished", "refused"])
def test_daily_publication_wait_gets_a_final_try_then_follows_history_rules(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch, plan_refused: bool
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(FIRST_REQUEST)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    if plan_refused:
        provider.error = refused("plan", 400)
    else:
        provider.available_hours = 0

    near_close = DAILY_DEADLINE - timedelta(minutes=5)
    final_try = DAILY_DEADLINE - timedelta(minutes=1)
    assert reserve_official_schedule_jobs(near_close) == [job.pk]
    assert not _run_for_day(monkeypatch, provider, job, near_close)
    assert (job.status, job.available_at, job.attempts, job.automatic_returns) == (
        EpiasJobStatus.PENDING,
        final_try,
        1,
        0,
    )
    assert reserve_official_schedule_jobs(final_try - timedelta(seconds=1)) == []
    assert reserve_official_schedule_jobs(final_try) == [job.pk]
    assert not _run_for_day(monkeypatch, provider, job, final_try)
    _assert_publication_retry(
        job,
        final_try,
        2,
        EpiasJobError.PROVIDER_FAILURE if plan_refused else EpiasJobError.UNPUBLISHED_DATA,
    )

    historical_try = job.available_at
    assert reserve_official_schedule_jobs(DAILY_DEADLINE) == []
    assert reserve_official_schedule_jobs(historical_try) == [job.pk]
    assert not _run_for_day(monkeypatch, provider, job, historical_try)
    assert job.retry_until is None
    if plan_refused:
        _assert_return(job, 1, historical_try, 1)
        assert (job.attempts, job.last_call, job.last_call_status, job.last_error) == (
            2,
            "plan",
            "400",
            EpiasJobError.PROVIDER_FAILURE,
        )
    else:
        assert (job.status, job.attempts, job.automatic_returns, job.last_error) == (
            EpiasJobStatus.PENDING,
            1,
            0,
            EpiasJobError.UNPUBLISHED_DATA,
        )
    assert provider.requests == [DELIVERY_DAY] * 3


def test_daily_identity_mismatch_still_holds_the_mapping(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(FIRST_REQUEST)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    provider.changed_days.add(DELIVERY_DAY)

    assert not _run_for_day(monkeypatch, provider, job, FIRST_REQUEST)
    assert (job.status, job.attempts, job.automatic_returns, job.last_error) == (
        EpiasJobStatus.FAILED,
        1,
        0,
        EpiasJobError.PROVIDER_FAILURE,
    )
    hold = ScheduleDiscoveryJob.objects.get(connection_revision_id=mapping.connection_revision_id)
    assert (hold.status, hold.last_error) == (
        EpiasJobStatus.FAILED,
        OfficialScheduleDiscoveryError.MAPPING_CHANGED,
    )
    assert provider.requests == []


def test_a_plan_refusal_received_at_the_deadline_uses_the_return_ladder(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(FIRST_REQUEST)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    started = DAILY_DEADLINE - timedelta(minutes=1)
    elapsed = 0.0

    def respond_at_deadline() -> None:
        nonlocal elapsed
        elapsed = 60.0

    monkeypatch.setattr(Clock, "elapsed", lambda _clock: elapsed)
    provider.before_reply = respond_at_deadline
    provider.error = refused("plan", 400)
    assert not _run_for_day(monkeypatch, provider, job, started)
    _assert_return(job, 1, DAILY_DEADLINE, 1)
    assert (job.last_call, job.last_call_status, job.last_error) == (
        "plan",
        "400",
        EpiasJobError.PROVIDER_FAILURE,
    )


def test_a_shared_rate_limit_delays_the_next_daily_plan_attempt(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, TODAY, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(NOW)
    enqueue_official_schedule_jobs(FIRST_REQUEST)
    daily = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    history = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
    history_deadline = history.retry_until
    assert history_deadline is not None
    provider.error = refused("plan", 400)
    assert not _run_for_day(monkeypatch, provider, daily, FIRST_REQUEST)
    _assert_publication_retry(daily, FIRST_REQUEST, 1, EpiasJobError.PROVIDER_FAILURE)

    cooling_at = FIRST_REQUEST + timedelta(minutes=15)
    provider.error = EpiasError(
        "epias_request_failed", call=EpiasCall.PLAN, http_status=429, retry_after_seconds=3600
    )
    assert reserve_official_schedule_jobs(cooling_at) == [history.pk]
    assert not _run_for_day(monkeypatch, provider, history, cooling_at)
    assert (
        history.status,
        history.attempts,
        history.automatic_returns,
        history.last_call_status,
    ) == (EpiasJobStatus.PENDING, 0, 0, "429")
    assert history.retry_until == history_deadline
    resume = history.provider_pause_until
    assert resume is not None
    assert resume == cooling_at + timedelta(hours=1)
    provider.calls.clear()
    provider.error = None
    assert reserve_official_schedule_jobs(daily.available_at) == []
    assert not run_official_schedule_job(daily.pk, now=daily.available_at)
    assert provider.calls == []
    daily.refresh_from_db()
    assert (daily.attempts, daily.automatic_returns, daily.last_call_status) == (1, 0, "400")
    assert reserve_official_schedule_jobs(resume) == [daily.pk]
    assert _run_for_day(monkeypatch, provider, daily, resume)


def test_backfill_at_midnight_gives_the_delivery_day_its_publication_ladder(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, TODAY, NOW, unit=UNIT)
    now = MIDNIGHT.astimezone(UTC)
    queue_official_schedule_backfill(system.admin, plant.pk, TODAY, DELIVERY_DAY, now=now)
    enqueue_official_schedule_jobs(now)

    jobs = OfficialScheduleJob.objects.filter(mapping=mapping)
    job = jobs.get(target_date=DELIVERY_DAY)
    older = jobs.get(target_date=TODAY)
    assert (job.available_at, job.retry_until) == (FIRST_REQUEST, DAILY_DEADLINE)
    assert (older.available_at, older.retry_until) == (now, None)

    provider.available_hours = 0
    now = FIRST_REQUEST
    for attempts in (1, 2, 3):
        assert not _run_for_day(monkeypatch, provider, job, now)
        assert (job.status, job.last_error, job.automatic_returns, job.attempts) == (
            EpiasJobStatus.PENDING,
            EpiasJobError.UNPUBLISHED_DATA,
            0,
            attempts,
        )
        assert job.available_at == now + timedelta(minutes=30) + JITTER
        now = job.available_at


@pytest.mark.parametrize("backfill", [False, True], ids=["cycle", "backfill"])
def test_a_daily_job_created_after_0005_is_available_immediately(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch, backfill: bool
) -> None:
    system, plant, provider = setup
    mapping = automatic_mapping(system, plant, DELIVERY_DAY, NOW, unit=UNIT)
    later = FIRST_REQUEST.astimezone(UTC) + timedelta(hours=2)
    if backfill:
        assert (
            queue_official_schedule_backfill(
                system.admin, plant.pk, DELIVERY_DAY, DELIVERY_DAY, now=later
            )
            == 1
        )
    else:
        enqueue_official_schedule_jobs(later)

    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DELIVERY_DAY)
    assert (job.available_at, job.retry_until) == (later, DAILY_DEADLINE)
    assert reserve_official_schedule_jobs(later) == [job.pk]
    assert _run_for_day(monkeypatch, provider, job, later)
