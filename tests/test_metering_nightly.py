from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from threading import Event
from types import SimpleNamespace

import pytest
from django.db import close_old_connections, connection, connections

from pyracast.background.deadlines import DISPATCH_POLL_SECONDS
from pyracast.epias import TIMEZONE, EpiasCredentialsError, EpiasDay, EpiasError, EpiasPlant
from pyracast.metering.jobs import (
    EpiasLease,
    Fetcher,
    ProductionAdmission,
    claim_epias_job,
    pending_epias_ids,
    run_epias_job,
)
from pyracast.metering.models import EpiasCollectionJob, EpiasSnapshot
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from pyracast.metering.settlement_directory import refresh_settlement_directory
from pyracast.plants.models import CalibrationRun
from pyracast.plants.production import native_production_days, production_total
from tests.support.domain import NOW
from tests.support.meter_periods import Meter, attach
from tests.support.metering import (
    NEXT_NIGHT,
    PROVIDER_PLANT,
    FixtureClient,
    connect,
    connected,
    day_data,
    run_admitted_epias_job,
    unconnected,
)
from tests.support.metering_settlement import SettlementClient
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

SECOND = timedelta(seconds=1)


def istanbul(clock: str) -> datetime:
    return datetime.combine(
        NEXT_NIGHT.astimezone(TIMEZONE).date(), time.fromisoformat(clock), TIMEZONE
    )


CUT_OFF = istanbul("09:00")
LAST_START = istanbul("08:55")


class MarketOperator(FixtureClient):
    def __init__(self, *answers: Fetcher, otherwise: Fetcher = day_data) -> None:
        super().__init__()
        self.answers = list(answers)
        self.otherwise = otherwise
        self.requests = 0

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float | None = None) -> EpiasDay:
        assert not connection.in_atomic_block
        self.requests += 1
        answer = self.answers.pop(0) if self.answers else self.otherwise
        return answer(plant, day)


def market_operator(
    monkeypatch: pytest.MonkeyPatch, *answers: Fetcher, otherwise: Fetcher = day_data
) -> MarketOperator:
    operator = MarketOperator(*answers, otherwise=otherwise)
    monkeypatch.setattr("pyracast.metering.jobs.get_epias_client", lambda: operator)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    return operator


def partial_day(plant: EpiasPlant, day: date) -> EpiasDay:
    data = day_data(plant, day)
    return replace(data, readings=data.readings[:19])


def refusal(error: EpiasError) -> Fetcher:
    def refuse(plant: EpiasPlant, day: date) -> EpiasDay:
        raise error

    return refuse


def nightly_job(monkeypatch: pytest.MonkeyPatch) -> EpiasCollectionJob:
    connected(monkeypatch)
    identifiers = enqueue_due_epias_jobs(now=NEXT_NIGHT)
    return EpiasCollectionJob.objects.get(
        pk__in=identifiers, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )


def nightly_job_alone(monkeypatch: pytest.MonkeyPatch) -> EpiasCollectionJob:
    job = nightly_job(monkeypatch)
    assert job.retry_until == CUT_OFF
    EpiasCollectionJob.objects.exclude(pk=job.pk).update(status="succeeded")
    return job


def yesterdays_jobs_alone(monkeypatch: pytest.MonkeyPatch, plants: int) -> list[EpiasCollectionJob]:
    system, *_ = connected(monkeypatch)
    for number in range(1, plants):
        meter = Meter(realtime=PROVIDER_PLANT.id + number, code=f"40X{number:013}")
        _, plant = make_plant(monkeypatch, label=f"neighbour {number}")
        attach(monkeypatch, plant, system.admin, NOW, meter)
    identifiers = enqueue_due_epias_jobs(now=NEXT_NIGHT)
    jobs = list(
        EpiasCollectionJob.objects.filter(
            pk__in=identifiers, target_date=NEXT_NIGHT.date() - timedelta(days=1)
        ).order_by("pk")
    )
    assert [job.retry_until for job in jobs] == [CUT_OFF] * plants
    EpiasCollectionJob.objects.exclude(pk__in=[job.pk for job in jobs]).update(status="succeeded")
    return jobs


def completes_only(job: EpiasCollectionJob) -> Fetcher:
    def answer(plant: EpiasPlant, day: date) -> EpiasDay:
        return (
            day_data(plant, day)
            if plant.id == job.provider_plant["id"]
            else partial_day(plant, day)
        )

    return answer


def snapshots_complete(job: EpiasCollectionJob) -> list[bool]:
    return list(
        EpiasSnapshot.objects.filter(job=job).order_by("attempt").values_list("complete", flat=True)
    )


@pytest.mark.parametrize("minutes", [0, 93, 359])
def test_initial_yesterday_collection_uses_the_remaining_night_window(
    monkeypatch: pytest.MonkeyPatch, minutes: int
) -> None:
    system, plant = unconnected(monkeypatch)
    now = NEXT_NIGHT + timedelta(minutes=minutes)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    linked = connect(plant, system.admin, SettlementClient())
    jobs = EpiasCollectionJob.objects.filter(connection=linked, connection_revision=linked.revision)
    latest = jobs.get(source_kind="realtime_generation", target_date=now.date() - timedelta(days=1))
    assert latest.scheduled_for == now
    assert latest.retry_until == NEXT_NIGHT + timedelta(hours=6)
    assert jobs.exclude(pk=latest.pk).count() == 101
    assert not jobs.exclude(pk=latest.pk).filter(retry_until__isnull=False).exists()
    identifiers = set(EpiasCollectionJob.objects.values_list("pk", flat=True))
    enqueue_due_epias_jobs(now=now + timedelta(seconds=1))
    assert set(EpiasCollectionJob.objects.values_list("pk", flat=True)) == identifiers


@pytest.mark.parametrize("minutes", [-181, 360, 400])
def test_initial_backfill_outside_the_night_keeps_its_independent_budget(
    monkeypatch: pytest.MonkeyPatch, minutes: int
) -> None:
    system, plant = unconnected(monkeypatch)
    now = NEXT_NIGHT + timedelta(minutes=minutes)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    linked = connect(plant, system.admin)
    jobs = EpiasCollectionJob.objects.filter(connection=linked, connection_revision=linked.revision)
    assert jobs.count() == 90
    assert not jobs.filter(retry_until__isnull=False).exists()
    latest = jobs.latest("target_date")
    if minutes == 360:
        assert not run_admitted_epias_job(latest.pk, fetch=day_data, now=now)
        latest.refresh_from_db()
        assert latest.status == "pending"
        assert latest.attempts == 0
        now += timedelta(minutes=40)
    assert run_admitted_epias_job(latest.pk, fetch=day_data, now=now)


def test_initial_yesterday_partial_data_can_recover_after_three_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    now = NEXT_NIGHT + timedelta(minutes=93)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    linked = connect(plant, system.admin)
    job = EpiasCollectionJob.objects.get(
        connection=linked,
        connection_revision=linked.revision,
        target_date=now.date() - timedelta(days=1),
    )

    def partial(plant: EpiasPlant, day: date) -> EpiasDay:
        data = day_data(plant, day)
        return replace(data, readings=data.readings[:19])

    for attempt in range(1, 5):
        assert not run_epias_job(job.pk, fetch=partial, now=now)
        job.refresh_from_db()
        assert job.status == "pending"
        assert job.attempts == attempt
        assert job.available_at == now + timedelta(minutes=30)
        now = job.available_at
    assert run_epias_job(job.pk, fetch=day_data, now=now)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert job.attempts == 5
    assert EpiasSnapshot.objects.filter(job=job, complete=False).count() == 4
    assert EpiasSnapshot.objects.filter(job=job, complete=True).count() == 1


def test_midnight_slot_and_nine_am_deadline_are_independent_of_forecasts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected(monkeypatch)
    assert not EpiasCollectionJob.objects.filter(retry_until__isnull=False).exists()
    midnight = NEXT_NIGHT - timedelta(hours=3)
    assert enqueue_due_epias_jobs(now=midnight - timedelta(minutes=1)) == []
    identifiers = enqueue_due_epias_jobs(now=midnight)
    assert len(identifiers) == 7
    assert enqueue_due_epias_jobs(now=midnight + timedelta(seconds=1)) == identifiers
    jobs = EpiasCollectionJob.objects.filter(pk__in=identifiers)
    assert set(jobs.values_list("scheduled_for", flat=True)) == {midnight}
    nightly = jobs.get(target_date=NEXT_NIGHT.date() - timedelta(days=1))
    assert nightly.target_date == NEXT_NIGHT.date() - timedelta(days=1)
    assert nightly.retry_until == NEXT_NIGHT + timedelta(hours=6)
    assert set(jobs.values_list("retry_until", flat=True)) == {NEXT_NIGHT + timedelta(hours=6)}
    assert enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(hours=6)) == []
    assert not run_epias_job(nightly.pk, fetch=day_data, now=NEXT_NIGHT + timedelta(hours=6))
    nightly.refresh_from_db()
    assert nightly.status == "failed"
    assert nightly.last_error == "retry_window_expired"
    assert nightly.attempts == 0
    jobs.delete()
    assert enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(hours=6)) == []
    assert EpiasCollectionJob.objects.count() == 90


@pytest.mark.parametrize("completed", [False, True])
def test_the_night_preserves_completed_production_collections(
    monkeypatch: pytest.MonkeyPatch, completed: bool
) -> None:
    connected(monkeypatch)
    midnight = NEXT_NIGHT - timedelta(hours=3)
    original_ids = enqueue_due_epias_jobs(now=midnight) if completed else []
    if completed:
        previous = EpiasCollectionJob.objects.get(
            pk__in=original_ids, target_date=NEXT_NIGHT.date() - timedelta(days=1)
        )
        assert run_epias_job(previous.pk, fetch=day_data, now=midnight)
    now = midnight + timedelta(minutes=75)

    identifiers = enqueue_due_epias_jobs(now=now)

    assert len(identifiers) == 7
    if completed:
        assert identifiers == original_ids
    job = EpiasCollectionJob.objects.get(
        pk__in=identifiers, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )
    assert job.scheduled_for == midnight
    assert job.retry_until == NEXT_NIGHT + timedelta(hours=6)
    assert EpiasCollectionJob.objects.count() == 97
    assert run_epias_job(job.pk, fetch=day_data, now=now) is not completed
    assert EpiasSnapshot.objects.filter(job=job, complete=True).count() == 1


@pytest.mark.parametrize("complete", [False, True])
def test_midnight_rollout_reuses_existing_three_am_production_slots(
    monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    job = nightly_job(monkeypatch)
    jobs = EpiasCollectionJob.objects.filter(connection=job.connection, retry_until=job.retry_until)
    jobs.update(scheduled_for=NEXT_NIGHT)
    identifiers = set(jobs.values_list("pk", flat=True))
    if complete:
        assert run_epias_job(job.pk, fetch=day_data, now=NEXT_NIGHT)
    assert set(enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(minutes=1))) == identifiers
    assert EpiasCollectionJob.objects.count() == 97
    job.refresh_from_db()
    assert job.scheduled_for == NEXT_NIGHT
    assert job.status == ("succeeded" if complete else "pending")


def test_an_empty_nightly_reread_keeps_the_collected_day_on_the_screens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collected = nightly_job(monkeypatch)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    plant, day = collected.plant, collected.target_date
    assert run_epias_job(collected.pk, fetch=day_data, now=NEXT_NIGHT)
    assert production_total(plant, day, NEXT_NIGHT) == 36.0
    night2 = NEXT_NIGHT + timedelta(days=1)
    identifiers = enqueue_due_epias_jobs(now=night2)
    nights = EpiasCollectionJob.objects.filter(
        pk__in=identifiers, source_kind="realtime_generation"
    )
    yesterday = nights.get(target_date=day + timedelta(days=1))
    reread = nights.get(target_date=day)
    assert run_epias_job(yesterday.pk, fetch=day_data, now=night2)

    def empty(provider: EpiasPlant, market_day: date) -> EpiasDay:
        return replace(
            day_data(provider, market_day),
            readings=(),
            collected_at=night2,
            raw_payload='{"items": []}',
        )

    assert not run_epias_job(reread.pk, fetch=empty, now=night2)
    attempt = EpiasSnapshot.objects.get(job=reread)
    assert attempt.readings == []
    assert attempt.raw_payload == {"items": []}
    assert not attempt.complete
    assert attempt.collected_at == attempt.available_at == night2
    reread.refresh_from_db()
    assert (reread.status, reread.last_error) == ("pending", "partial_data")
    assert reread.available_at == night2 + timedelta(minutes=30)
    assert production_total(plant, day, attempt.available_at) == 36.0
    [shown] = native_production_days(plant, day, day, attempt.available_at).days
    assert shown.complete
    assert shown.provisional_production == "all"


@pytest.mark.parametrize("empty", [True, False])
def test_nightly_missing_data_retries_every_half_hour_and_once_more_before_nine(
    monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    job = nightly_job(monkeypatch)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)

    def partial(plant: EpiasPlant, day: date) -> EpiasDay:
        data = day_data(plant, day)
        return replace(data, readings=() if empty else data.readings[:1])

    half_hours = [NEXT_NIGHT + timedelta(minutes=30 * step) for step in range(12)]
    starts = [*half_hours, LAST_START]
    next_starts = [*starts[1:], LAST_START + timedelta(minutes=30)]
    for attempt, (now, next_start) in enumerate(zip(starts, next_starts, strict=True), start=1):
        assert not run_epias_job(job.pk, fetch=partial, now=now)
        job.refresh_from_db()
        assert job.attempts == attempt
        assert job.available_at == next_start
        assert job.status == ("pending" if attempt < 13 else "failed")
        assert EpiasSnapshot.objects.filter(job=job).count() == attempt
        assert not run_epias_job(job.pk, fetch=partial, now=next_start - SECOND)
    now = next_starts[-1]
    assert job.pk not in pending_epias_ids(now)
    assert not run_epias_job(job.pk, fetch=partial, now=now)
    assert not EpiasSnapshot.objects.filter(job=job, complete=True).exists()


@pytest.mark.parametrize("retry_after", [None, 60, 2700, 86400])
def test_nightly_transport_failures_honor_half_hour_and_longer_retry_after(
    monkeypatch: pytest.MonkeyPatch, retry_after: int | None
) -> None:
    job = nightly_job(monkeypatch)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)

    def fail(plant: EpiasPlant, day: date) -> EpiasDay:
        raise EpiasError("private credential", retry_after_seconds=retry_after)

    assert not run_epias_job(job.pk, fetch=fail, now=NEXT_NIGHT)
    job.refresh_from_db()
    minimum = NEXT_NIGHT + timedelta(seconds=max(1800, retry_after or 0))
    assert minimum <= job.available_at < minimum + timedelta(seconds=31)
    assert job.status == ("failed" if retry_after == 86400 else "pending")
    assert job.last_error == "epias_provider_failure"
    assert not EpiasSnapshot.objects.filter(job=job).exists()


@pytest.mark.parametrize("transport", [False, True])
def test_older_daily_reconciliation_retains_three_attempt_cap(
    monkeypatch: pytest.MonkeyPatch, transport: bool
) -> None:
    job = nightly_job(monkeypatch)
    assert run_epias_job(job.pk, fetch=day_data, now=NEXT_NIGHT)
    job = EpiasCollectionJob.objects.get(
        connection=job.connection,
        scheduled_for=NEXT_NIGHT - timedelta(hours=3),
        target_date=job.target_date - timedelta(days=1),
    )
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        if transport:
            raise EpiasError("request_failed")
        return replace(day_data(plant, day), readings=())

    now = NEXT_NIGHT
    for attempt in range(1, 4):
        assert not run_epias_job(job.pk, fetch=fetch, now=now)
        job.refresh_from_db()
        assert job.attempts == attempt
        if transport:
            assert now + timedelta(minutes=30) <= job.available_at < now + timedelta(minutes=31)
        else:
            assert job.available_at == now + timedelta(minutes=30)
        assert job.status == ("pending" if attempt < 3 else "failed")
        now = job.available_at
    assert not run_epias_job(job.pk, fetch=fetch, now=now)


def test_nightly_expired_lease_waits_half_hour_and_dispatch_expires_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job(monkeypatch)
    assert claim_epias_job(job.pk, NEXT_NIGHT) is not None
    assert claim_epias_job(job.pk, NEXT_NIGHT + timedelta(minutes=6)) is None
    assert job.pk not in pending_epias_ids(NEXT_NIGHT + timedelta(minutes=6))
    assert claim_epias_job(job.pk, NEXT_NIGHT + timedelta(minutes=31)) is not None
    assert job.retry_until is not None
    assert job.pk not in pending_epias_ids(job.retry_until)
    job.refresh_from_db()
    assert job.status == "failed"
    assert job.last_error == "retry_window_expired"
    assert job.attempts == 2
    assert job.pk not in pending_epias_ids(job.retry_until + timedelta(hours=1))


@pytest.mark.parametrize(
    ("lost_at", "reclaimed_at"),
    [("08:27", "08:57"), ("08:31", "08:55"), ("08:40", "08:55"), ("08:54", "08:59")],
)
def test_a_claim_lost_before_the_last_start_is_taken_again_and_collects_the_day_before_nine(
    monkeypatch: pytest.MonkeyPatch, lost_at: str, reclaimed_at: str
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch)
    lost, reclaimed = istanbul(lost_at), istanbul(reclaimed_at)

    assert claim_epias_job(job.pk, lost) is not None
    for cycle in sorted({min(lost + timedelta(minutes=6), reclaimed - SECOND), reclaimed - SECOND}):
        assert pending_epias_ids(cycle) == []
        job.refresh_from_db()
        assert job.status == "running"
    assert pending_epias_ids(reclaimed) == [job.pk]
    assert run_epias_job(job.pk, now=reclaimed)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 2)
    assert snapshots_complete(job) == [True]
    for cycle in (CUT_OFF, istanbul("10:00")):
        assert pending_epias_ids(cycle) == []
        assert not run_epias_job(job.pk, now=cycle)
    assert operator.requests == 1


def test_a_claim_lost_at_the_last_start_ends_with_the_night(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch)

    assert claim_epias_job(job.pk, LAST_START) is not None
    assert pending_epias_ids(CUT_OFF - SECOND) == []
    assert pending_epias_ids(CUT_OFF) == []

    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "retry_window_expired")
    assert operator.requests == 0


def test_a_partial_day_before_the_last_start_is_read_again_at_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch, partial_day)

    assert not run_epias_job(job.pk, now=istanbul("08:35"))
    job.refresh_from_db()
    assert (job.status, job.available_at) == ("pending", LAST_START)
    assert run_epias_job(job.pk, now=LAST_START)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 2)
    assert snapshots_complete(job) == [False, True]
    assert operator.requests == 2


def test_a_partial_day_whose_next_read_falls_before_nine_keeps_that_later_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch, partial_day)

    assert not run_epias_job(job.pk, now=istanbul("08:28"))
    job.refresh_from_db()
    assert (job.status, job.available_at) == ("pending", istanbul("08:58"))
    assert pending_epias_ids(LAST_START) == []
    assert run_epias_job(job.pk, now=istanbul("08:58"))

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 2)
    assert snapshots_complete(job) == [False, True]
    assert operator.requests == 2


@pytest.mark.parametrize(
    ("failed_at", "error", "next_start"),
    [
        pytest.param("08:40", EpiasError("request_failed"), "08:55", id="transport"),
        pytest.param(
            "08:38",
            EpiasError("request_failed", retry_after_seconds=1200, http_status=503),
            "08:58",
            id="retry-after-past-the-last-start",
        ),
    ],
)
def test_a_failed_request_before_the_last_start_is_retried_before_nine_after_any_pause(
    monkeypatch: pytest.MonkeyPatch, failed_at: str, error: EpiasError, next_start: str
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch, refusal(error))

    assert not run_epias_job(job.pk, now=istanbul(failed_at))

    job.refresh_from_db()
    assert (job.status, job.last_error) == ("pending", "epias_provider_failure")
    assert job.available_at == istanbul(next_start)
    assert operator.requests == 1


@pytest.mark.parametrize(
    ("failed_at", "error", "kept_error"),
    [
        pytest.param(
            "08:40",
            EpiasError("request_failed", retry_after_seconds=1800, http_status=503),
            "epias_provider_failure",
            id="retry-after-past-nine",
        ),
        pytest.param(
            "08:46",
            EpiasCredentialsError("epias_credentials_rejected"),
            "epias_credentials_rejected",
            id="credential-back-off-past-nine",
        ),
    ],
)
def test_a_provider_pause_that_ends_after_nine_ends_the_night_at_once(
    monkeypatch: pytest.MonkeyPatch, failed_at: str, error: EpiasError, kept_error: str
) -> None:
    job = nightly_job_alone(monkeypatch)
    market_operator(monkeypatch, refusal(error))

    assert not run_epias_job(job.pk, now=istanbul(failed_at))

    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", kept_error)


@pytest.mark.parametrize(("limited_at", "next_start"), [("08:40", "08:41"), ("08:57", "08:58")])
def test_a_rate_limit_near_nine_keeps_its_short_pause_and_returns_the_attempt(
    monkeypatch: pytest.MonkeyPatch, limited_at: str, next_start: str
) -> None:
    job = nightly_job_alone(monkeypatch)
    limited = EpiasError("request_failed", retry_after_seconds=60, http_status=429)
    market_operator(monkeypatch, refusal(limited))

    assert not run_epias_job(job.pk, now=istanbul(limited_at))

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("pending", 0)
    assert job.available_at == istanbul(next_start)


@pytest.mark.parametrize("brought_forward", [9, 10])
def test_attempts_brought_forward_to_the_last_start_leave_an_on_time_read_its_cycle(
    monkeypatch: pytest.MonkeyPatch, brought_forward: int
) -> None:
    on_time, *late = yesterdays_jobs_alone(monkeypatch, brought_forward + 1)
    operator = market_operator(monkeypatch, partial_day, otherwise=completes_only(on_time))
    assert not run_epias_job(on_time.pk, now=istanbul("08:28"))
    for job in late:
        assert not run_epias_job(job.pk, now=istanbul("08:35"))

    cycle = LAST_START
    while cycle < CUT_OFF:
        for identifier in pending_epias_ids(cycle):
            run_epias_job(identifier, now=cycle)
        cycle += timedelta(seconds=DISPATCH_POLL_SECONDS)
    assert pending_epias_ids(CUT_OFF) == []

    on_time.refresh_from_db()
    assert on_time.status == "succeeded"
    assert snapshots_complete(on_time) == [False, True]
    read_again = EpiasCollectionJob.objects.filter(pk__in=[job.pk for job in late], attempts=2)
    assert read_again.count() == 9
    assert operator.requests == 2 + brought_forward + 9


def test_a_rate_limited_attempt_brought_forward_stays_behind_an_on_time_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on_time, late = yesterdays_jobs_alone(monkeypatch, 2)
    limited = EpiasError("request_failed", retry_after_seconds=60, http_status=429)
    market_operator(monkeypatch, partial_day, partial_day, refusal(limited))
    assert not run_epias_job(on_time.pk, now=istanbul("08:26:30"))
    assert not run_epias_job(late.pk, now=istanbul("08:35"))

    assert pending_epias_ids(LAST_START) == [late.pk]
    assert not run_epias_job(late.pk, now=LAST_START)
    late.refresh_from_db()
    assert (late.status, late.attempts, late.available_at) == ("pending", 1, istanbul("08:56"))

    assert not run_epias_job(late.pk, now=istanbul("08:56:30"))
    assert pending_epias_ids(istanbul("08:56:30")) == [on_time.pk]


def test_a_partial_day_after_the_last_start_ends_the_night_without_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch, partial_day)

    assert not run_epias_job(job.pk, now=istanbul("08:56"))
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "partial_data")
    assert pending_epias_ids(istanbul("08:57")) == []
    assert not run_epias_job(job.pk, now=istanbul("08:57"))
    assert operator.requests == 1


@pytest.mark.parametrize(
    "answer", [refusal(EpiasError("request_failed")), partial_day], ids=["transport", "partial"]
)
def test_a_capped_older_day_gets_its_last_attempt_at_the_last_start(
    monkeypatch: pytest.MonkeyPatch, answer: Fetcher
) -> None:
    yesterday = nightly_job(monkeypatch)
    operator = market_operator(monkeypatch, day_data, answer, answer, answer)
    assert run_epias_job(yesterday.pk, now=NEXT_NIGHT)
    job = EpiasCollectionJob.objects.get(
        connection=yesterday.connection,
        scheduled_for=NEXT_NIGHT - timedelta(hours=3),
        target_date=yesterday.target_date - timedelta(days=1),
    )
    assert job.retry_until == CUT_OFF

    assert not run_epias_job(job.pk, now=istanbul("08:00"))
    assert not run_epias_job(job.pk, now=istanbul("08:35"))
    job.refresh_from_db()
    assert (job.status, job.attempts, job.available_at) == ("pending", 2, LAST_START)
    assert not run_epias_job(job.pk, now=LAST_START)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("failed", 3)
    assert not run_epias_job(job.pk, now=LAST_START + timedelta(minutes=30))
    assert operator.requests == 4


def test_a_day_stored_before_the_last_start_is_never_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    elapsed = 0.0

    def stored_a_minute_later(plant: EpiasPlant, day: date) -> EpiasDay:
        nonlocal elapsed
        elapsed = 60.0
        return day_data(plant, day)

    operator = market_operator(monkeypatch, stored_a_minute_later)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: elapsed)

    assert run_epias_job(job.pk, now=istanbul("08:50"))
    for cycle in ("08:55", "08:59", "09:00"):
        assert pending_epias_ids(istanbul(cycle)) == []
    assert not run_epias_job(job.pk, now=LAST_START)

    job.refresh_from_db()
    assert job.status == "succeeded"
    assert EpiasSnapshot.objects.filter(job=job).count() == 1
    assert operator.requests == 1


def test_an_attempt_holding_the_job_at_the_last_start_is_the_only_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    asked = Event()
    answered = Event()
    elapsed = 0.0

    def held_request(plant: EpiasPlant, day: date) -> EpiasDay:
        nonlocal elapsed
        asked.set()
        assert answered.wait(timeout=10)
        elapsed = 240.0
        return day_data(plant, day)

    operator = market_operator(monkeypatch, held_request)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: elapsed)

    def first_worker() -> bool:
        close_old_connections()
        try:
            return run_epias_job(job.pk, now=istanbul("08:52"))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(first_worker)
        try:
            assert asked.wait(timeout=10)
            assert not run_epias_job(job.pk, now=LAST_START)
            assert pending_epias_ids(LAST_START) == []
        finally:
            answered.set()
        assert first.result(timeout=10)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    assert job.attempt_ended_at is not None
    assert LAST_START < job.attempt_ended_at < istanbul("08:57")
    assert snapshots_complete(job) == [True]
    assert operator.requests == 1


def test_nightly_complete_data_stops_retries_without_matched_reference_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job(monkeypatch)

    assert run_epias_job(job.pk, fetch=day_data, now=NEXT_NIGHT)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert not run_epias_job(job.pk, fetch=day_data, now=NEXT_NIGHT + timedelta(minutes=30))
    assert EpiasSnapshot.objects.filter(job=job, complete=True).count() == 1
    assert not CalibrationRun.objects.exists()


def test_deadline_reached_after_claim_prevents_provider_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job(monkeypatch)
    assert job.retry_until is not None
    elapsed = 0.0
    requested = False
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: elapsed)
    )

    def claim_then_delay(
        job_id: int, now: datetime, *, admit_background: ProductionAdmission | None = None
    ) -> EpiasLease | None:
        nonlocal elapsed
        lease = claim_epias_job(job_id, now, admit_background=admit_background)
        elapsed = 2.0
        return lease

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        nonlocal requested
        requested = True
        return day_data(plant, day)

    monkeypatch.setattr("pyracast.metering.jobs.claim_epias_job", claim_then_delay)

    assert not run_epias_job(job.pk, fetch=fetch, now=job.retry_until - timedelta(seconds=1))
    assert not requested
    job.refresh_from_db()
    assert job.status == "failed"
    assert job.last_error == "retry_window_expired"
    assert job.attempts == 1
    assert job.lease_token is None
    assert job.lease_expires_at is None
    assert not EpiasSnapshot.objects.filter(job=job).exists()


@pytest.mark.parametrize("complete", [False, True])
def test_response_started_before_deadline_can_archive_after_nine(
    monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    job = nightly_job(monkeypatch)
    assert job.retry_until is not None
    elapsed = 0.0
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: elapsed)

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        nonlocal elapsed
        elapsed = 2.0
        data = day_data(plant, day)
        return data if complete else replace(data, readings=())

    assert (
        run_epias_job(job.pk, fetch=fetch, now=job.retry_until - timedelta(seconds=1)) is complete
    )
    job.refresh_from_db()
    assert job.status == ("succeeded" if complete else "failed")
    snapshot = EpiasSnapshot.objects.get(job=job)
    assert snapshot.available_at == job.retry_until + timedelta(seconds=1)
    assert snapshot.complete is complete


@pytest.mark.parametrize("offset", [-181, 360, 500])
def test_settlement_identity_lookup_avoids_requests_outside_night_window(
    monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    _, _, linked = connected(monkeypatch)

    def unexpected_client() -> None:
        pytest.fail("Settlement identity lookup must wait for the nightly window.")

    monkeypatch.setattr(
        "pyracast.metering.settlement_directory.get_epias_client", unexpected_client
    )
    assert not refresh_settlement_directory(linked.pk, now=NEXT_NIGHT + timedelta(minutes=offset))
