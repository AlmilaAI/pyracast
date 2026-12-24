from datetime import timedelta

import pytest

from pyracast.forecasts.jobs.claim import claim
from pyracast.forecasts.models import CollectionJob, RequestAttempt
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.forecasts.validation import validate_binding
from pyracast.regions.models import Region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, FakeAdapter, make_system, with_provider_site
from tests.support.jobs import calculate, collect
from tests.support.providers import replace_key

pytestmark = pytest.mark.django_db(transaction=True)
MORNING = NOW.replace(hour=5, minute=40) + timedelta(days=1)


@pytest.mark.parametrize("existing_stale_job", [False, True])
def test_revalidation_after_cutoff_recovers_tomorrows_job_without_duplicate_requests(
    existing_stale_job: bool,
) -> None:
    system = with_provider_site(make_system(approved=True))
    initial = CollectionJob.objects.get()
    assert collect(initial.pk, FakeAdapter(), calculate, NOW)
    cutoff = MORNING
    recovery_time = cutoff + timedelta(hours=1)
    if existing_stale_job:
        enqueue_due(cutoff)
    existing = list(
        CollectionJob.objects.filter(scheduled_for=cutoff, endpoint="forecasts").values_list(
            "pk", flat=True
        )
    )
    replace_key(system.admin, system.account.pk, "test-only-revalidated-key")
    assert enqueue_due(cutoff) == []
    if existing:
        assert not collect(existing[0], FakeAdapter(), calculate, cutoff)
        assert CollectionJob.objects.get(pk=existing[0]).status == "stale"
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), recovery_time)
    approve_region(
        system.admin, system.region.pk, system.binding.pk, recovery_time, verified_market_code=False
    )
    reserved_before_dispatch = RequestAttempt.objects.count()

    recovered = enqueue_due(recovery_time)

    assert len(recovered) == 1
    if existing:
        assert recovered == existing[:1]
    job = CollectionJob.objects.get(pk=recovered[0])
    assert job.status == "pending"
    assert job.scheduled_for == cutoff
    assert job.target_date == cutoff.date() + timedelta(days=1)
    assert job.lease_token is None
    assert job.lease_expires_at is None
    assert RequestAttempt.objects.count() == reserved_before_dispatch
    assert enqueue_due(recovery_time + timedelta(minutes=15)) == recovered
    assert collect(job.pk, FakeAdapter(), calculate, recovery_time)
    assert not collect(job.pk, FakeAdapter(), calculate, recovery_time)
    assert RequestAttempt.objects.filter(job=job, purpose="forecast").count() == 1


def test_first_approval_after_cutoff_does_not_backfill_a_preapproval_slot() -> None:
    system = with_provider_site(make_system())
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approval_time = NOW + timedelta(hours=1)
    initial = approve_region(
        system.admin, system.region.pk, system.binding.pk, approval_time, verified_market_code=False
    ).job
    assert initial is not None

    assert enqueue_due(approval_time) == []
    assert list(CollectionJob.objects.values_list("pk", flat=True)) == [initial.pk]
    assert initial.scheduled_for == approval_time


def test_approval_acquisition_runs_outside_the_morning_without_enabling_other_slots() -> None:
    system = with_provider_site(make_system())
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    initial = approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    ).job
    assert initial is not None

    assert collect(initial.pk, FakeAdapter(), calculate, NOW)
    assert RequestAttempt.objects.filter(job=initial).count() == 1
    later = CollectionJob.objects.create(
        binding=system.binding,
        endpoint="forecasts",
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW + timedelta(minutes=1),
        target_date=initial.target_date,
    )
    assert claim(later.pk, NOW + timedelta(minutes=1)) is None
    later.refresh_from_db()
    assert later.status == "stale"


def test_scheduler_requires_durable_approval_history() -> None:
    system = with_provider_site(make_system())
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    Region.objects.filter(pk=system.region.pk).update(
        status="approved",
        approved_binding=system.binding,
        approved_revision=system.region.revision,
        approved_at=NOW,
    )

    assert enqueue_due(NOW) == []
    assert not CollectionJob.objects.exists()


def test_revalidation_does_not_reset_a_failed_jobs_retry_budget() -> None:
    system = with_provider_site(make_system(approved=True))
    cutoff = MORNING
    enqueue_due(cutoff)
    job = CollectionJob.objects.get(scheduled_for=cutoff, endpoint="forecasts")
    CollectionJob.objects.filter(pk=job.pk).update(
        status="failed", attempts=3, last_error="provider_failure"
    )
    replace_key(system.admin, system.account.pk, "test-only-revalidated-key")
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), cutoff + timedelta(hours=1))

    assert enqueue_due(cutoff + timedelta(hours=1)) == [job.pk]
    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("failed", 3, "provider_failure")
