from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import close_old_connections, connection, connections

from pyracast.epias import (
    TIMEZONE,
    EpiasCall,
    EpiasCredentialsError,
    EpiasDay,
    EpiasError,
    EpiasPlant,
)
from pyracast.metering import scheduler as metering_scheduler
from pyracast.metering.acquisition import Claim as EpiasLease
from pyracast.metering.acquisition import expire_requirements
from pyracast.metering.directory_models import DirectoryRefresh
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.market_priority import ExtraLiveDue, due_requirements
from pyracast.metering.models import EpiasCollectionJob, EpiasSnapshot, MeterRequirement
from pyracast.metering.scheduler import SWEEP_TURNS, enqueue_due_epias_jobs
from pyracast.metering.subscriptions import reconcile_projections
from pyracast.plants.production import native_production_days
from tests.support.domain import NOW
from tests.support.job_states import background_meter_competing, complete_meter_requirements
from tests.support.meter_acquisition import Fetcher
from tests.support.meter_acquisition import claim_market_job as claim_epias_job
from tests.support.meter_acquisition import run_meter_job as run_epias_job
from tests.support.metering import (
    NEXT_NIGHT,
    FixtureClient,
    connect,
    connected,
    day_data,
    production_total,
    run_admitted_epias_job,
    unconnected,
)
from tests.support.metering_settlement import SettlementClient

pytestmark = pytest.mark.django_db(transaction=True)

SECOND = timedelta(seconds=1)


def istanbul(clock: str) -> datetime:
    return datetime.combine(
        NEXT_NIGHT.astimezone(TIMEZONE).date(), time.fromisoformat(clock), TIMEZONE
    )


CUT_OFF = istanbul("09:00")
LAST_START = istanbul("08:55")


class MarketOperator(FixtureClient):
    def __init__(self, *answers: Fetcher) -> None:
        super().__init__()
        self.answers = list(answers)
        self.requests = 0

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float | None = None) -> EpiasDay:
        assert not connection.in_atomic_block
        from pyracast.epias import SendEvent, _before

        _before(deadline, send=SendEvent(EpiasCall.REALTIME_GENERATION, 1))
        self.requests += 1
        answer = self.answers.pop(0) if self.answers else day_data
        return answer(plant, day)


def market_operator(monkeypatch: pytest.MonkeyPatch, *answers: Fetcher) -> MarketOperator:
    operator = MarketOperator(*answers)
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: operator)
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
    connected(monkeypatch)
    t0 = istanbul("00:01")
    market_day = NEXT_NIGHT.astimezone(TIMEZONE).date()
    older_days = [market_day - timedelta(days=offset) for offset in range(2, 8)]
    older_six = list(
        MeterRequirement.objects.filter(
            period__period_start__in=older_days,
            status="pending",
        )
    )
    bg_competing, bg_next = background_meter_competing(t0, after=older_six)
    complete_meter_requirements(
        older_six,
        now=t0,
        extra_live_due=lambda *_: False,
        competing=bg_competing,
        expect_next=bg_next,
    )
    identifiers = enqueue_due_epias_jobs(now=NEXT_NIGHT)
    job = EpiasCollectionJob.objects.get(
        pk__in=identifiers, target_date=market_day - timedelta(days=1)
    )
    assert job.retry_until == CUT_OFF
    EpiasCollectionJob.objects.exclude(pk=job.pk).update(status="succeeded")
    return job


def pending_epias_ids(at: datetime) -> list[int]:
    expire_requirements(at)
    return list(due_requirements(at).filter(background=False).values_list("pk", flat=True))


def current_check(job: EpiasCollectionJob) -> MeterRequirement:
    req = job.requirement
    assert req
    return MeterRequirement.objects.filter(period=req.period).latest("pk")


def snapshots_complete(job: EpiasCollectionJob) -> list[bool]:
    return list(
        EpiasSnapshot.objects.filter(
            job__subscription=job.subscription, target_date=job.target_date
        )
        .order_by("pk")
        .values_list("complete", flat=True)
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
    rolling = set(enqueue_due_epias_jobs(now=now + timedelta(seconds=1)))
    assert rolling & identifiers == {latest.pk}
    assert len(rolling) == 9
    cancelled = jobs.filter(requirement__status="superseded")
    assert cancelled.count() == 8
    assert set(cancelled.values_list("source_kind", "target_date")) == set(
        jobs.filter(pk__in=rolling - identifiers).values_list("source_kind", "target_date")
    )
    identifiers |= rolling
    assert set(enqueue_due_epias_jobs(now=now + timedelta(seconds=2))) == rolling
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
        req = current_check(job)
        assert req.status == "pending"
        assert req.publication_checks == attempt
        assert req.available_at == now + timedelta(minutes=30)
        now = req.available_at
        enqueue_due_epias_jobs(now=now)
        job = EpiasCollectionJob.objects.get(requirement=req)
    assert run_epias_job(job.pk, fetch=day_data, now=now)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert (
        MeterRequirement.objects.filter(period=current_check(job).period, attempts=1).count() == 5
    )
    assert snapshots_complete(job) == [False, False, False, False, True]


def test_the_checks_of_a_night_reach_their_plants_before_the_sweep_turn_of_their_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, link = connected(monkeypatch)
    feed_id = link.metersubscription_set.get(active=True).collection_id
    other_turn = (feed_id + 1) % SWEEP_TURNS
    reconciled = Mock(wraps=reconcile_projections)
    monkeypatch.setattr(metering_scheduler, "reconcile_projections", reconciled)
    midnight = NEXT_NIGHT - timedelta(hours=3)

    assert enqueue_due_epias_jobs(now=midnight - timedelta(minutes=1), turn=other_turn) == []
    reconciled.assert_not_called()
    identifiers = enqueue_due_epias_jobs(now=midnight, turn=other_turn)
    assert len(identifiers) == 7
    assert enqueue_due_epias_jobs(now=midnight + SECOND, turn=other_turn) == identifiers
    reconciled.assert_called_once_with(feed_id, midnight)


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
    expire_requirements(NEXT_NIGHT + timedelta(hours=6))
    expired = current_check(nightly)
    assert expired.status == "failed"
    assert expired.last_error == "retry_window_expired"
    assert expired.attempts == 0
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
    assert not EpiasSnapshot.objects.filter(job=reread).exists()
    assert reread.requirement_id is not None
    original = MeterRequirement.objects.get(pk=reread.requirement_id)
    assert original.status == "completed_empty"
    assert original.period.coverage_state == "unresolved_conflict"
    assert original.attempt_ended_at == night2
    assert current_check(reread).status == "pending"
    assert current_check(reread).available_at == night2 + timedelta(minutes=30)
    assert production_total(plant, day, night2) == 36.0
    [shown] = native_production_days(plant, day, day, night2).days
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
        assert job.attempts == 1
        assert job.status == "awaiting_publication"
        req = current_check(job)
        assert req.publication_checks == min(attempt, 12)
        assert len(snapshots_complete(job)) == attempt
        if attempt < 13:
            assert req.available_at == next_start
            assert req.status == "pending"
            enqueue_due_epias_jobs(now=next_start)
            job = EpiasCollectionJob.objects.get(requirement=req)
        else:
            assert req.status == ("completed_empty" if empty else "completed_partial")
        assert not run_epias_job(job.pk, fetch=partial, now=next_start - SECOND)
    now = next_starts[-1]
    assert job.requirement_id not in pending_epias_ids(now)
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
    assert current_check(job).available_at == minimum
    assert current_check(job).status == ("failed" if retry_after == 86400 else "pending")
    assert current_check(job).last_error == "network"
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
        req = current_check(job)
        if transport:
            assert req.attempts == attempt
            assert req.available_at == now + timedelta(minutes=30)
            assert req.status == ("pending" if attempt < 3 else "failed")
        elif attempt < 3:
            assert req.publication_checks == attempt
            assert req.available_at == now + timedelta(minutes=30)
            assert req.status == "pending"
            enqueue_due_epias_jobs(now=req.available_at)
            job = EpiasCollectionJob.objects.get(requirement=req)
        now = req.available_at
    assert not run_epias_job(job.pk, fetch=fetch, now=now)
    last = current_check(job)
    assert last.status == ("failed" if transport else "completed_empty")
    checks = MeterRequirement.objects.filter(period=last.period, retry_until=CUT_OFF)
    assert checks.count() == (1 if transport else 3)
    assert sum(check.attempts for check in checks) == 3
    assert not checks.filter(status="pending").exists()


def test_nightly_expired_lease_waits_half_hour_and_dispatch_expires_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job(monkeypatch)
    assert claim_epias_job(job.pk, NEXT_NIGHT) is not None
    assert claim_epias_job(job.pk, NEXT_NIGHT + timedelta(minutes=6)) is None
    assert job.requirement_id not in pending_epias_ids(NEXT_NIGHT + timedelta(minutes=6))
    assert claim_epias_job(job.pk, NEXT_NIGHT + timedelta(minutes=31)) is not None
    assert job.retry_until is not None
    assert job.requirement_id not in pending_epias_ids(job.retry_until)
    job.refresh_from_db()
    assert current_check(job).status == "failed"
    assert current_check(job).last_error == "retry_window_expired"
    assert current_check(job).attempts == 0
    assert current_check(job).generation == 2
    assert job.requirement_id not in pending_epias_ids(job.retry_until + timedelta(hours=1))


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
        assert current_check(job).status == (
            "running" if cycle < lost + timedelta(minutes=5) else "pending"
        )
    assert pending_epias_ids(reclaimed) == [job.requirement_id]
    assert run_epias_job(job.pk, now=reclaimed)

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    assert current_check(job).generation == 2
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
    assert (current_check(job).status, current_check(job).last_error) == (
        "failed",
        "retry_window_expired",
    )
    assert operator.requests == 0


def test_a_partial_day_before_the_last_start_is_read_again_at_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch, partial_day)

    assert not run_epias_job(job.pk, now=istanbul("08:35"))
    job.refresh_from_db()
    assert (current_check(job).status, current_check(job).available_at) == ("pending", LAST_START)
    enqueue_due_epias_jobs(now=LAST_START)
    job = EpiasCollectionJob.objects.get(requirement=current_check(job))
    assert run_epias_job(job.pk, now=LAST_START)

    job.refresh_from_db()
    assert (job.status, current_check(job).generation) == ("succeeded", 2)
    assert snapshots_complete(job) == [False, True]
    assert operator.requests == 2


def test_a_partial_day_whose_next_read_falls_before_nine_keeps_that_later_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch, partial_day)

    assert not run_epias_job(job.pk, now=istanbul("08:28"))
    job.refresh_from_db()
    assert (current_check(job).status, current_check(job).available_at) == (
        "pending",
        istanbul("08:58"),
    )
    enqueue_due_epias_jobs(now=LAST_START)
    job = EpiasCollectionJob.objects.get(requirement=current_check(job))
    assert pending_epias_ids(LAST_START) == []
    assert run_epias_job(job.pk, now=istanbul("08:58"))

    job.refresh_from_db()
    assert (job.status, current_check(job).generation) == ("succeeded", 2)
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
    assert (current_check(job).status, current_check(job).last_error) == (
        "pending",
        "http_5xx" if error.http_status else "network",
    )
    assert current_check(job).available_at == istanbul(next_start)
    assert operator.requests == 1


@pytest.mark.parametrize(
    ("failed_at", "error", "kept_error"),
    [
        pytest.param(
            "08:40",
            EpiasError("request_failed", retry_after_seconds=1800, http_status=503),
            "http_5xx",
            id="retry-after-past-nine",
        ),
        pytest.param(
            "08:46",
            EpiasCredentialsError("epias_credentials_rejected"),
            "credentials_rejected",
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
    assert (current_check(job).status, current_check(job).last_error) == ("failed", kept_error)


@pytest.mark.parametrize(("limited_at", "next_start"), [("08:40", "08:41"), ("08:57", "08:58")])
def test_a_rate_limit_near_nine_keeps_its_short_pause_and_returns_the_attempt(
    monkeypatch: pytest.MonkeyPatch, limited_at: str, next_start: str
) -> None:
    job = nightly_job_alone(monkeypatch)
    limited = EpiasError("request_failed", retry_after_seconds=60, http_status=429)
    market_operator(monkeypatch, refusal(limited))

    assert not run_epias_job(job.pk, now=istanbul(limited_at))

    job.refresh_from_db()
    assert (current_check(job).status, current_check(job).attempts) == ("pending", 0)
    assert current_check(job).available_at == istanbul(next_start)


def test_a_partial_day_after_the_last_start_ends_the_night_without_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job_alone(monkeypatch)
    operator = market_operator(monkeypatch, partial_day)

    assert not run_epias_job(job.pk, now=istanbul("08:56"))
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("awaiting_publication", "partial_data")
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

    for at in (istanbul("08:00"), istanbul("08:35")):
        assert not run_epias_job(job.pk, now=at)
        if answer is partial_day:
            enqueue_due_epias_jobs(now=at)
            job = EpiasCollectionJob.objects.get(requirement=current_check(job))
    req = current_check(job)
    assert req.status == "pending"
    assert req.available_at == LAST_START
    assert (req.publication_checks if answer is partial_day else req.attempts) == 2
    assert not run_epias_job(job.pk, now=LAST_START)
    req = current_check(job)
    assert req.status == ("completed_partial" if answer is partial_day else "failed")
    assert req.generation == 3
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

    from pyracast.background.clock import Clock
    from pyracast.metering.acquisition import claim_requirement

    def claim_then_delay(
        job_id: int,
        clock: Clock,
        *,
        extra_live_due: ExtraLiveDue | None = None,
    ) -> EpiasLease | None:
        nonlocal elapsed
        lease = claim_requirement(job_id, clock, extra_live_due=extra_live_due)
        elapsed = 2.0
        return lease

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        nonlocal requested
        requested = True
        return day_data(plant, day)

    monkeypatch.setattr("pyracast.metering.acquisition.claim_requirement", claim_then_delay)

    assert not run_epias_job(job.pk, fetch=fetch, now=job.retry_until - timedelta(seconds=1))
    assert not requested
    job.refresh_from_db()
    req = current_check(job)
    assert req.status == "failed"
    assert req.last_error == "retry_window_expired"
    assert req.generation == 1
    assert req.attempts == 0
    assert req.lease_token is None
    assert req.lease_expires_at is None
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
    assert job.status == ("succeeded" if complete else "awaiting_publication")
    snapshot = EpiasSnapshot.objects.get(job=job)
    assert snapshot.available_at == job.retry_until + timedelta(seconds=1)
    assert snapshot.complete is complete


@pytest.mark.parametrize("offset", [-181, 360, 500])
def test_settlement_identity_lookup_avoids_requests_outside_night_window(
    monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    connected(monkeypatch)

    def unexpected_client() -> None:
        pytest.fail("Settlement identity lookup must wait for the nightly window.")

    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", unexpected_client)
    reconcile_market_directory(NEXT_NIGHT + timedelta(minutes=offset))
    assert not DirectoryRefresh.objects.exists()


@pytest.mark.parametrize(
    ("nightly", "status", "outcome"),
    [(False, None, "network"), (True, None, "network"), (False, 403, "http_4xx")],
)
def test_a_final_epias_failure_never_retries(
    monkeypatch: pytest.MonkeyPatch, nightly: bool, status: int | None, outcome: str
) -> None:
    connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    req = job.requirement
    assert req
    if nightly:
        req.retry_until = NOW + timedelta(hours=6)
        req.background = False
        req.save()

    calls = []

    def fail(plant: EpiasPlant, day: date) -> EpiasDay:
        calls.append(day)
        raise EpiasError("private", retryable=False, http_status=status)

    assert not run_admitted_epias_job(job.pk, fetch=fail, now=NOW)
    assert not run_admitted_epias_job(job.pk, fetch=fail, now=NOW + timedelta(hours=1))
    assert calls == [job.target_date]
    job.refresh_from_db()
    req.refresh_from_db()
    assert (req.status, req.attempts, req.last_error) == ("failed", 1, outcome)
    assert (job.status, job.attempts) == ("superseded", 0)


@pytest.mark.parametrize(
    ("held", "asked_again"), [(21, "02:00"), (23, "02:00"), (20, "00:30")], ids=str
)
def test_a_day_that_lacks_only_dark_hours_is_asked_again_when_the_last_hour_is_out(
    monkeypatch: pytest.MonkeyPatch, held: int, asked_again: str
) -> None:
    connected(monkeypatch)
    midnight = istanbul("00:00")
    yesterday = midnight.date() - timedelta(days=1)
    identifiers = enqueue_due_epias_jobs(now=midnight)
    job = EpiasCollectionJob.objects.get(pk__in=identifiers, target_date=yesterday)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)

    def evening_missing(plant: EpiasPlant, day: date) -> EpiasDay:
        data = day_data(plant, day)
        return replace(data, readings=data.readings[:held])

    assert not run_epias_job(job.pk, fetch=evening_missing, now=midnight)
    assert current_check(job).available_at == istanbul(asked_again)
