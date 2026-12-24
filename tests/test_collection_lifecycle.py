from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.connections.contracts import ProviderData
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.jobs.claim import claim
from pyracast.forecasts.jobs.ready import pending_job_ids
from pyracast.forecasts.models import CollectionJob, RequestAttempt, RequestPurpose
from pyracast.forecasts.quota import RequestDeferredError, reserve_request
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.trash import restore_region, trash_region
from tests.support.domain import NOW, ProviderSystem, make_system, with_provider_site
from tests.support.history_provider import HistoricalFixture, no_calculation
from tests.support.jobs import collect
from tests.support.providers import replace_key

pytestmark = pytest.mark.django_db(transaction=True)
# Europe/Istanbul is UTC+3: its nightly history window of local day D runs from 21:00 UTC on
# D - 1 to 06:00 UTC on D.
EVENING = NOW + timedelta(hours=1)
WINDOW_START = datetime(2026, 11, 9, 21, tzinfo=UTC)
WINDOW_END = datetime(2026, 11, 10, 6, tzinfo=UTC)
NIGHT = datetime(2026, 11, 10, tzinfo=UTC)
NEXT_SLOT = datetime(2026, 11, 10, 5, 40, tzinfo=UTC)
TICK = timedelta(microseconds=1)
# claim reads its clock again after taking the locks, so a claim one tick early can reach the time.
EARLY = timedelta(seconds=1)


def collected(system: ProviderSystem) -> ProviderSystem:
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    return system


def created_jobs(now: datetime) -> set[int]:
    before = set(CollectionJob.objects.values_list("pk", flat=True))
    enqueue_due(now)
    return set(CollectionJob.objects.values_list("pk", flat=True)) - before


def test_the_scheduler_starts_history_at_the_window_boundary() -> None:
    collected(with_provider_site(make_system(approved=True)))

    assert created_jobs(WINDOW_START - TICK) == set()
    assert len(created_jobs(WINDOW_START)) == 1


@pytest.mark.parametrize("setup", ["pending", "suspended", "unvalidated", "rotated"])
def test_the_scheduler_skips_ineligible_plants(setup: str) -> None:
    system = with_provider_site(make_system(approved=setup != "pending"))
    if setup == "suspended":
        system.region.status = "suspended"
        system.region.save(update_fields=("status",))
    elif setup == "unvalidated":
        SiteBinding.objects.filter(pk=system.binding.pk).update(
            validated_at=None, validated_credential_revision=None
        )
    elif setup == "rotated":
        replace_key(system.admin, system.account.pk, "test-only-rotated-state-key")

    assert created_jobs(WINDOW_START) == set()
    assert created_jobs(NEXT_SLOT) == set()


def test_a_quota_of_one_collects_history_only() -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    system.account.daily_quota = 1
    system.account.save(update_fields=("daily_quota",))

    history = created_jobs(WINDOW_START)
    assert CollectionJob.objects.get(pk__in=history).endpoint == "estimated_actuals"
    assert created_jobs(NEXT_SLOT) == set()


@pytest.mark.parametrize("cause", ["cooldown", "rejected_key"])
def test_provider_requests_wait_during_a_cooldown_or_credential_block(cause: str) -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    if cause == "cooldown":
        system.account.request_blocked_until = EVENING + timedelta(hours=2)
    else:
        system.account.authentication_failed_revision = system.account.credential_revision
    system.account.save()

    with pytest.raises(RequestDeferredError):
        reserve_request(system.binding, EVENING, purpose=RequestPurpose.FORECAST)


@pytest.mark.parametrize(
    "moment", [WINDOW_START, WINDOW_START + timedelta(hours=4), WINDOW_END - TICK]
)
def test_inside_an_open_night_window_a_missing_history_job_is_due_now(moment: datetime) -> None:
    collected(with_provider_site(make_system(approved=True)))

    created = created_jobs(moment)
    history = CollectionJob.objects.get(pk__in=created, scheduled_for=WINDOW_START)
    assert (history.endpoint, history.scheduled_for) == ("estimated_actuals", WINDOW_START)

    CollectionJob.objects.filter(pk=history.pk).update(status="succeeded")
    assert created_jobs(moment) == set()
    history.refresh_from_db()
    assert history.status == "succeeded"


def test_after_the_night_window_a_missing_history_job_is_not_due() -> None:
    collected(with_provider_site(make_system(approved=True)))

    jobs = CollectionJob.objects.filter(pk__in=created_jobs(WINDOW_END))
    assert set(jobs.values_list("scheduled_for", flat=True)) == {NEXT_SLOT}
    assert not CollectionJob.objects.filter(scheduled_for=WINDOW_START).exists()


def test_inside_an_open_night_window_a_revivable_history_job_is_due_now() -> None:
    collected(with_provider_site(make_system(approved=True)))
    moment = WINDOW_START + timedelta(hours=2)
    history = CollectionJob.objects.get(pk__in=created_jobs(WINDOW_START))
    CollectionJob.objects.filter(pk=history.pk).update(
        status="stale", last_error="schedule_changed"
    )

    enqueue_due(moment)
    history.refresh_from_db()
    assert history.status == "pending"


def test_claim_ends_a_queued_job_whose_window_closed() -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    retry_at = WINDOW_END - timedelta(hours=1)
    history = CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        target_date=datetime(2026, 11, 9).date(),
        scheduled_for=WINDOW_START,
        available_at=retry_at,
        retry_until=WINDOW_END,
        status="retry",
        attempts=1,
    )

    late = WINDOW_END + timedelta(hours=1)
    assert claim(history.pk, late) is None
    history.refresh_from_db()
    assert (history.status, history.last_error) == ("failed", "history_window_closed")


@pytest.mark.parametrize(
    "available_at",
    [WINDOW_END - timedelta(hours=1), WINDOW_END + timedelta(hours=1)],
    ids=["before-the-window-end", "after-the-window-end"],
)
def test_a_throttled_job_whose_cooldown_was_cleared_is_due_now(available_at: datetime) -> None:
    collected(with_provider_site(make_system(approved=True)))
    moment = WINDOW_START + timedelta(hours=2)
    history = CollectionJob.objects.get(pk__in=created_jobs(WINDOW_START))
    CollectionJob.objects.filter(pk=history.pk).update(
        status="retry", last_error="provider_throttled", available_at=available_at, attempts=1
    )

    assert claim(history.pk, moment) is not None


@pytest.mark.parametrize("error", ["quota_exhausted", "schedule_disabled"])
def test_a_forecast_ended_for_its_slot_is_not_collected_again_before_the_next_moment(
    error: str,
) -> None:
    system = with_provider_site(make_system(approved=True))
    enqueue_due(NEXT_SLOT)
    latest = CollectionJob.objects.get(
        binding=system.binding, endpoint="forecasts", scheduled_for=NEXT_SLOT
    )
    CollectionJob.objects.filter(pk=latest.pk).update(status="stale", last_error=error)

    assert created_jobs(NEXT_SLOT + timedelta(minutes=1)) == set()
    latest.refresh_from_db()
    assert (latest.status, latest.last_error) == ("stale", error)


def test_a_forecast_ended_for_a_passing_reason_is_collected_again_now() -> None:
    system = with_provider_site(make_system(approved=True))
    enqueue_due(NEXT_SLOT)
    latest = CollectionJob.objects.get(
        binding=system.binding, endpoint="forecasts", scheduled_for=NEXT_SLOT
    )
    CollectionJob.objects.filter(pk=latest.pk).update(
        status="stale", last_error="binding_not_current"
    )
    now = NEXT_SLOT + timedelta(minutes=1)

    enqueue_due(now)
    latest.refresh_from_db()
    assert (latest.status, latest.available_at) == ("pending", now)
    assert claim(latest.pk, now) is not None


def night_history(system: ProviderSystem) -> CollectionJob:
    return CollectionJob.objects.get(
        binding=system.binding,
        endpoint="estimated_actuals",
        scheduled_for=WINDOW_START,
        retry_until=WINDOW_END,
    )


def test_rescheduling_preserves_a_partial_history_retry_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    system = collected(with_provider_site(make_system(approved=True)))
    enqueue_due(NIGHT)
    parent = night_history(system)

    class Empty(HistoricalFixture):
        def fetch_history(self, binding: SiteBinding, target_date: date, days: int) -> ProviderData:
            return ProviderData({}, (), collected_at=NIGHT, source_kind="estimated_actuals")

    assert collect(parent.pk, Empty(NIGHT), no_calculation, NIGHT)
    retry = CollectionJob.objects.get(binding=system.binding, status="pending")
    waits_until = retry.available_at
    assert waits_until == NIGHT + timedelta(minutes=30)
    enqueue_due(NIGHT + timedelta(minutes=15))
    retry.refresh_from_db()
    assert (retry.status, retry.available_at) == ("pending", waits_until)
    assert claim(retry.pk, waits_until - EARLY) is None
    assert claim(retry.pk, waits_until) is not None


@pytest.mark.parametrize(
    "moment",
    [NIGHT + timedelta(hours=1), WINDOW_END - timedelta(minutes=10)],
    ids=["inside-the-window", "at-the-window-end"],
)
def test_a_history_job_skipped_for_the_provider_day_is_not_collected_again_in_its_window(
    moment: datetime,
) -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    enqueue_due(WINDOW_START)
    history = night_history(system)
    system.account.refresh_from_db()
    for _ in range(system.account.daily_quota):
        RequestAttempt.objects.create(
            provider_account=system.account,
            utc_day=moment.date(),
            created_at=moment,
            purpose=RequestPurpose.FORECAST,
        )
    assert not collect(history.pk, HistoricalFixture(moment), no_calculation, moment)
    history.refresh_from_db()
    assert (history.status, history.last_error) == ("stale", "quota_exhausted")
    later = moment + timedelta(minutes=1)

    assert not CollectionJob.objects.filter(
        pk__in=created_jobs(later), scheduled_for=WINDOW_START
    ).exists()
    history.refresh_from_db()
    assert (history.status, history.last_error) == ("stale", "quota_exhausted")
    assert claim(history.pk, history.available_at) is None


def test_a_history_job_that_could_only_be_claimed_after_its_window_is_not_opened_again() -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    enqueue_due(WINDOW_START)
    history = night_history(system)
    late = WINDOW_END - timedelta(minutes=10)
    CollectionJob.objects.filter(pk=history.pk).update(
        status="stale", last_error="schedule_changed", available_at=late + timedelta(minutes=30)
    )

    assert not CollectionJob.objects.filter(
        pk__in=created_jobs(late), scheduled_for=WINDOW_START
    ).exists()
    history.refresh_from_db()
    assert (history.status, history.last_error) == ("stale", "schedule_changed")


def test_a_forecast_job_whose_lease_ended_is_collected_now() -> None:
    system = with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get(binding=system.binding)
    assert claim(job.pk, EVENING) is not None
    job.refresh_from_db()
    assert job.lease_expires_at is not None
    later = job.lease_expires_at + timedelta(minutes=10)

    assert job.pk in pending_job_ids(later)
    assert claim(job.pk, later) is not None


def test_an_interrupted_history_job_is_collected_at_its_retry_time() -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    enqueue_due(WINDOW_START)
    history = night_history(system)
    assert claim(history.pk, NIGHT) is not None
    history.refresh_from_db()
    assert history.lease_expires_at is not None
    retry_at = history.available_at
    assert history.lease_expires_at < retry_at

    assert history.pk not in pending_job_ids(retry_at - TICK)
    assert claim(history.pk, retry_at - EARLY) is None
    assert claim(history.pk, retry_at) is not None


def trashed_and_restored(
    system: ProviderSystem, trashed_at: datetime, restored_at: datetime
) -> None:
    for operation, moment in ((trash_region, trashed_at), (restore_region, restored_at)):
        with patch.object(timezone, "now", lambda moment=moment: moment):
            operation(Member(system.member), system.tenant.pk, system.region.pk)


def used_requests(system: ProviderSystem, moment: datetime, count: int) -> None:
    for _ in range(count):
        RequestAttempt.objects.create(
            provider_account=system.account,
            utc_day=moment.date(),
            created_at=moment,
            purpose=RequestPurpose.FORECAST,
        )


def assert_opened_again_at_its_wait(
    system: ProviderSystem, history: CollectionJob, restored_at: datetime
) -> None:
    waits_until = history.available_at
    assert waits_until > restored_at
    enqueue_due(restored_at)
    history.refresh_from_db()
    assert (history.status, history.last_error, history.available_at) == (
        "pending",
        "",
        waits_until,
    )
    assert claim(history.pk, waits_until - EARLY) is None
    assert claim(history.pk, waits_until) is not None


def test_a_provider_day_retry_across_utc_midnight_is_opened_again_after_a_restore() -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    enqueue_due(WINDOW_START)
    history = night_history(system)
    moment = WINDOW_START + timedelta(minutes=30)
    system.account.refresh_from_db()
    used_requests(system, moment, system.account.daily_quota)
    assert not collect(history.pk, HistoricalFixture(moment), no_calculation, moment)
    history.refresh_from_db()
    assert (history.status, history.last_error) == ("retry", "quota_exhausted")
    assert history.available_at == NIGHT + timedelta(minutes=2)

    trashed_and_restored(system, moment + timedelta(minutes=30), moment + timedelta(hours=1))

    assert_opened_again_at_its_wait(system, history, moment + timedelta(hours=1))


def test_a_budget_reserve_retry_is_opened_again_after_a_restore() -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    enqueue_due(WINDOW_START)
    history = night_history(system)
    moment = NIGHT + timedelta(minutes=30)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)
    used_requests(system, moment, 1)
    assert not collect(history.pk, HistoricalFixture(moment), no_calculation, moment)
    history.refresh_from_db()
    assert (history.status, history.last_error) == ("retry", "history_budget_reserved")

    trashed_and_restored(system, moment + timedelta(minutes=5), moment + timedelta(minutes=10))

    assert_opened_again_at_its_wait(system, history, moment + timedelta(minutes=10))


def test_a_history_job_skipped_for_the_provider_day_stays_skipped_after_a_restore() -> None:
    system = collected(with_provider_site(make_system(approved=True)))
    enqueue_due(WINDOW_START)
    history = night_history(system)
    moment = NIGHT + timedelta(hours=1)
    system.account.refresh_from_db()
    used_requests(system, moment, system.account.daily_quota)
    assert not collect(history.pk, HistoricalFixture(moment), no_calculation, moment)
    history.refresh_from_db()
    assert (history.status, history.last_error) == ("stale", "quota_exhausted")
    restored_at = moment + timedelta(minutes=20)

    trashed_and_restored(system, moment + timedelta(minutes=10), restored_at)

    assert created_jobs(restored_at) == set()
    history.refresh_from_db()
    assert (history.status, history.last_error) == ("stale", "quota_exhausted")


def lease_ended(job: CollectionJob) -> datetime:
    job.refresh_from_db()
    assert job.status == "running"
    assert job.lease_expires_at is not None
    return job.lease_expires_at + timedelta(minutes=10)


def ended_unclaimed(job: CollectionJob, moment: datetime) -> tuple[str, str]:
    assert claim(job.pk, moment) is None
    job.refresh_from_db()
    return job.status, job.last_error


def test_an_interrupted_forecast_whose_attempts_are_used_up_is_failed() -> None:
    system = with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get(binding=system.binding)
    moment = EVENING
    for _ in range(PROVIDER_JOB.max_attempts):
        assert claim(job.pk, moment) is not None
        moment = lease_ended(job)
    assert job.attempts == PROVIDER_JOB.max_attempts

    assert ended_unclaimed(job, moment) == ("failed", "attempts_exhausted")


def test_an_interrupted_forecast_a_newer_slot_superseded_is_marked_stale() -> None:
    system = with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get(binding=system.binding)
    assert claim(job.pk, EVENING) is not None
    enqueue_due(NEXT_SLOT)
    CollectionJob.objects.exclude(pk=job.pk).update(status="succeeded")
    later = NEXT_SLOT + timedelta(minutes=10)

    assert ended_unclaimed(job, later) == ("stale", "forecast_superseded")
