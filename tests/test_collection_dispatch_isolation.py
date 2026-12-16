from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from django.contrib.auth.models import User
from django.db import close_old_connections, connection, connections, transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.background.failures import PhaseOutcome
from pyracast.connections.contracts import ProviderError
from pyracast.forecasts import runtime, scheduler
from pyracast.forecasts.models import CollectionJob, RequestAttempt
from pyracast.forecasts.scheduler import CollectionSchedulingError, enqueue_due
from pyracast.forecasts.validation import validate_binding
from pyracast.method_forecasts.scheduler import awaiting_method_issue
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.providers import normalize_payload
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, FakeAdapter, make_system, seed_binding
from tests.support.jobs import calculate, collect


def test_existing_pending_collections_are_dispatched_after_scheduler_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        runtime, "enqueue_due", MagicMock(side_effect=RuntimeError("private response"))
    )
    monkeypatch.setattr(runtime, "pending_job_ids", MagicMock(return_value=[11, 19]))
    monkeypatch.setattr(runtime, "defer_held_back_jobs", MagicMock())
    reconnect = MagicMock()
    monkeypatch.setattr(runtime, "close_old_connections", reconnect)
    actor = MagicMock()
    assert runtime.dispatch_collections(
        actor, NOW, held_back=awaiting_method_issue
    ) == PhaseOutcome(published=2, error="RuntimeError")
    assert actor.send.call_args_list == [call(11), call(19)]
    reconnect.assert_called_once()
    assert "private response" not in caplog.text


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["suspended", "purged"])
def test_dispatch_rechecks_regions_that_change_after_selection(
    change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = make_system(approved=True)
    original = scheduler._enqueue_region
    calls: list[tuple[int, datetime]] = []
    monkeypatch.setattr(timezone, "now", lambda: NOW)

    def enqueue(region_id: int, now: datetime) -> list[int]:
        calls.append((region_id, now))
        if change == "suspended":
            decide_review(system.admin, region_id, ReviewDecision.SUSPEND, reason="Suspended")
        else:
            trash_region(Member(system.member), system.tenant.pk, region_id)
            assert purge_expired(now) == {"regions": 1, "plants": 0}
        return original(region_id, now)

    monkeypatch.setattr(scheduler, "_enqueue_region", enqueue)
    now = NOW + RETENTION

    assert enqueue_due(now) == []
    assert calls == [(system.region.pk, now)]
    assert not CollectionJob.objects.filter(scheduled_for=now).exists()


@pytest.mark.django_db(transaction=True)
def test_contended_region_does_not_suppress_another_tenants_due_collection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    system = make_system(approved=True)
    member = User.objects.create(username="another-collection-member")
    tenant = Tenant.objects.create(name="Another tenant")
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    region = submit_region(
        Member(member),
        tenant.pk,
        name="Independent region",
        latitude=41,
        longitude=30,
    )
    binding = seed_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id="independent-resource",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), NOW)
    approve_region(system.admin, region.pk, binding.pk, NOW, verified_market_code=False)
    morning = NOW.replace(hour=5, minute=40) + timedelta(days=1)
    acquired, release = Event(), Event()

    def hold_region() -> None:
        close_old_connections()
        try:
            with transaction.atomic():
                Region.objects.select_for_update().get(pk=system.region.pk)
                acquired.set()
                assert release.wait(timeout=10)
        finally:
            connections.close_all()

    with connection.cursor() as cursor:
        cursor.execute("SHOW lock_timeout")
        original_timeout = cursor.fetchone()
        assert original_timeout is not None
        cursor.execute("SET lock_timeout = '100ms'")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(hold_region)
            assert acquired.wait(timeout=10)
            try:
                with pytest.raises(CollectionSchedulingError):
                    enqueue_due(morning)
            finally:
                release.set()
            holder.result(timeout=10)
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('lock_timeout', %s, false)", [original_timeout[0]])
    assert CollectionJob.objects.filter(binding=binding, scheduled_for=morning).exists()
    assert not CollectionJob.objects.filter(binding=system.binding, scheduled_for=morning).exists()
    assert "error_type=OperationalError" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_five_minute_provider_outage_recovers_with_the_third_quota_accounted_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_system(approved=True)
    job = CollectionJob.objects.get()
    moment = NOW
    monkeypatch.setattr("pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr("pyracast.provider_retry.secrets.randbelow", lambda _: 0)

    def provider() -> None:
        if moment < NOW + timedelta(minutes=5):
            raise ProviderError("private server response", status_code=503)

    assert not collect(job.pk, FakeAdapter(provider), calculate, moment)
    job.refresh_from_db()
    moment = job.available_at
    assert NOW + timedelta(minutes=4) <= moment < NOW + timedelta(minutes=4, seconds=1)
    assert not collect(job.pk, FakeAdapter(provider), calculate, moment)
    job.refresh_from_db()
    moment = job.available_at
    assert NOW + timedelta(minutes=12) <= moment < NOW + timedelta(minutes=12, seconds=1)
    assert collect(job.pk, FakeAdapter(provider), calculate, moment)
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 3)
    assert RequestAttempt.objects.filter(job=job).count() == 3
    assert RequestAttempt.objects.filter(job=job, outcome="failed").count() == 2


@pytest.mark.django_db(transaction=True)
def test_deterministically_invalid_provider_payload_does_not_spend_retry_quota() -> None:
    make_system(approved=True)
    job = CollectionJob.objects.get()

    def malformed() -> None:
        normalize_payload({"forecasts": [{"period": "PT15M"}]})

    assert not collect(job.pk, FakeAdapter(malformed), calculate, NOW)
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("failed", 1)
    assert not collect(job.pk, FakeAdapter(), calculate, NOW + timedelta(minutes=10))
    assert RequestAttempt.objects.filter(job=job).count() == 1
