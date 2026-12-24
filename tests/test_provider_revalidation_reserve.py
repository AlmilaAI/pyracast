import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import connections

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.connections.contracts import ProviderError
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.connections.recovery import clear_provider_cooldown
from pyracast.forecasts import validation
from pyracast.forecasts.budget import VALIDATION_IN_FLIGHT, remaining_forecast_requests
from pyracast.forecasts.jobs.claim import claim
from pyracast.forecasts.models import (
    CollectionJob,
    RequestAttempt,
    RequestPurpose,
)
from pyracast.forecasts.quota import ForecastBudgetReservedError, reserve_request
from pyracast.forecasts.revalidation import (
    AFTER_THE_SLOT,
    RevalidationOutcome,
    revalidate_account,
    stale_bindings,
)
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.forecasts.validation import validate_binding
from pyracast.platform_admin.provider_accounts import account_context
from pyracast.regions.operations import submit_region
from tests.support.approvals import approve_region
from tests.support.domain import (
    NOW,
    FakeAdapter,
    ProviderSystem,
    make_system,
    provider_key,
    seed_binding,
    with_provider_site,
)
from tests.support.jobs import calculate, collect
from tests.support.providers import replace_key
from tests.support.revalidation import (
    ROUND_OFFSETS,
    assert_current_plants_keep_their_forecasts,
    collecting_account,
    dispatch_round,
    morning,
    spend_until,
    used,
    utc,
)

pytestmark = pytest.mark.django_db(transaction=True)
NEXT_UTC_DAY = datetime.combine(NOW.date() + timedelta(days=1), datetime.min.time(), UTC)
DAY = NEXT_UTC_DAY.date()
LATER_DAY = DAY + timedelta(days=1)


def another_plant(system: ProviderSystem, name: str, *, approved: bool) -> SiteBinding:
    region = submit_region(
        Member(system.member),
        system.tenant.pk,
        name=name,
        latitude=41,
        longitude=30,
    )
    binding = seed_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id=name,
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    if approved:
        validate_binding(system.admin, binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
        approve_region(system.admin, region.pk, binding.pk, NOW, verified_market_code=False)
    return binding


def leave_requests(system: ProviderSystem, left: int) -> None:
    used = RequestAttempt.objects.filter(provider_account=system.account, utc_day=NOW.date())
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=used.count() + left)


def account(system: ProviderSystem) -> ProviderAccount:
    return ProviderAccount.objects.get(pk=system.account.pk)


def test_a_replaced_key_keeps_the_forecasts_its_plants_still_need_today() -> None:
    system = with_provider_site(make_system(approved=True))
    before = remaining_forecast_requests(account(system), NOW)
    replace_key(system.admin, system.account.pk, provider_key("NEW"))

    assert before == 1
    assert remaining_forecast_requests(account(system), NOW) == 2
    assert account_context(account(system), NOW)["budget"].reserved == 2


def test_revalidating_a_collecting_plant_never_takes_a_request_a_forecast_needs() -> None:
    system = with_provider_site(make_system(approved=True))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    leave_requests(system, 1)
    attempts = RequestAttempt.objects.count()

    with pytest.raises(ForecastBudgetReservedError):
        validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)

    assert RequestAttempt.objects.count() == attempts


def test_the_second_plant_keeps_its_forecast_after_the_first_was_revalidated() -> None:
    system = with_provider_site(make_system(approved=True))
    second = another_plant(system, "second-site", approved=True)
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    leave_requests(system, 1)
    attempts = RequestAttempt.objects.count()

    with pytest.raises(ForecastBudgetReservedError):
        validate_binding(system.admin, second.pk, FakeAdapter(), NOW)

    assert RequestAttempt.objects.count() == attempts
    second.refresh_from_db()
    assert second.validated_credential_revision == 1


def test_revalidation_keeps_the_forecast_reserve_and_continues_the_next_utc_day() -> None:
    system = with_provider_site(make_system(approved=True))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    leave_requests(system, 1)
    attempts = RequestAttempt.objects.count()
    claim = account(system).revalidation_due_at
    assert claim is not None

    outcome = revalidate_account(
        system.account.pk, NOW, claim=claim, adapter_for=lambda binding: FakeAdapter()
    )

    assert outcome == RevalidationOutcome.WAITING
    assert account(system).revalidation_due_at == NEXT_UTC_DAY
    assert RequestAttempt.objects.count() == attempts
    system.binding.refresh_from_db()
    assert system.binding.validated_credential_revision == 1


def test_revalidating_a_collecting_plant_spends_what_the_forecasts_leave() -> None:
    system = with_provider_site(make_system(approved=True))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    leave_requests(system, 2)

    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)

    system.binding.refresh_from_db()
    assert system.binding.validated_credential_revision == 2


def rejected() -> None:
    raise ProviderError("provider_request_failed", status_code=401, retryable=False)


def waiting_plant_with_slots_to_come() -> tuple[ProviderSystem, SiteBinding, datetime]:
    system, (current, _waiting) = collecting_account(2)
    validate_binding(system.admin, current.pk, FakeAdapter(), morning(DAY, -90))
    return system, current, morning(DAY, -40)


def waiting_plant_whose_slot_passed() -> tuple[ProviderSystem, SiteBinding, datetime]:
    system, (current, _waiting) = collecting_account(2)
    validate_binding(system.admin, current.pk, FakeAdapter(), morning(DAY, -90))
    return system, current, morning(DAY, 30)


def waiting_plant_with_a_job_ended_as_not_current() -> tuple[ProviderSystem, SiteBinding, datetime]:
    system, (current, waiting) = collecting_account(2, replaced=False)
    enqueue_due(morning(DAY))
    job = CollectionJob.objects.get(
        binding=waiting, endpoint="forecasts", scheduled_for=morning(DAY)
    )
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    validate_binding(system.admin, current.pk, FakeAdapter(), morning(DAY, 5))
    assert not collect(job.pk, FakeAdapter(), calculate, morning(DAY, 10))
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("stale", "binding_not_current")
    return system, current, morning(DAY, 30)


def waiting_plant_with_a_job_its_validation_arms_again() -> tuple[
    ProviderSystem, SiteBinding, datetime
]:
    system, (current, waiting) = collecting_account(2, replaced=False)
    enqueue_due(morning(DAY))
    job = CollectionJob.objects.get(
        binding=waiting, endpoint="forecasts", scheduled_for=morning(DAY)
    )
    assert not collect(job.pk, FakeAdapter(rejected), calculate, morning(DAY))
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "provider_authentication_failed")
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    validate_binding(system.admin, current.pk, FakeAdapter(), morning(DAY, 5))
    return system, current, morning(DAY, 30)


@pytest.mark.parametrize(
    "arrange",
    [
        waiting_plant_with_slots_to_come,
        waiting_plant_whose_slot_passed,
        waiting_plant_with_a_job_ended_as_not_current,
        waiting_plant_with_a_job_its_validation_arms_again,
    ],
)
def test_a_history_request_leaves_the_forecast_a_waiting_plant_needs_once_revalidated(
    arrange: Callable[[], tuple[ProviderSystem, SiteBinding, datetime]],
) -> None:
    system, current, moment = arrange()
    spend_until(system, moment, 8)
    history = history_job(current, moment)

    assert remaining_forecast_requests(account(system), moment) == 3
    with pytest.raises(ForecastBudgetReservedError):
        reserve_request(current, moment, purpose=RequestPurpose.ESTIMATED_ACTUALS, job=history)

    assert used(system, moment) == 8


def test_a_history_request_leaves_a_waiting_plant_the_request_of_its_revalidation() -> None:
    system, current, moment = waiting_plant_with_slots_to_come()
    spend_until(system, moment, 7)

    with pytest.raises(ForecastBudgetReservedError):
        reserve_request(
            current,
            moment,
            purpose=RequestPurpose.ESTIMATED_ACTUALS,
            job=history_job(current, moment),
        )
    assert used(system, moment) == 7

    claim = account(system).revalidation_due_at
    assert claim is not None
    outcome = revalidate_account(
        system.account.pk, moment, claim=claim, adapter_for=lambda binding: FakeAdapter()
    )

    assert outcome == RevalidationOutcome.DONE
    assert used(system, moment) == 8
    assert not stale_bindings(account(system)).exists()
    assert_current_plants_keep_their_forecasts(system, moment)


def history_job(binding: SiteBinding, moment: datetime) -> CollectionJob:
    return CollectionJob.objects.create(
        binding=binding,
        endpoint="estimated_actuals",
        scheduled_for=moment,
        target_date=moment.date(),
        available_at=moment,
        retry_until=moment + timedelta(hours=1),
    )


def test_the_due_slot_of_a_current_plant_is_kept_before_its_job_is_created() -> None:
    system, (current, waiting) = collecting_account(2)
    CollectionJob.objects.create(
        binding=waiting,
        endpoint="forecasts",
        status="succeeded",
        scheduled_for=morning(DAY),
        available_at=morning(DAY),
        target_date=LATER_DAY,
    )
    validate_binding(system.admin, current.pk, FakeAdapter(), morning(DAY, -90))
    moment = morning(DAY, 5)
    spend_until(system, moment, 9)

    assert not CollectionJob.objects.filter(binding=current, scheduled_for=morning(DAY)).exists()
    assert remaining_forecast_requests(account(system), moment) == 2
    with pytest.raises(ForecastBudgetReservedError):
        reserve_request(
            current,
            moment,
            purpose=RequestPurpose.ESTIMATED_ACTUALS,
            job=history_job(current, moment),
        )
    with pytest.raises(ForecastBudgetReservedError):
        validate_binding(system.admin, waiting.pk, FakeAdapter(), moment)

    assert used(system, moment) == 9


def test_the_first_validation_of_a_waiting_plant_is_not_held_back_by_the_reserve() -> None:
    system = with_provider_site(make_system(approved=True))
    waiting = another_plant(system, "waiting-site", approved=False)
    leave_requests(system, 1)
    assert remaining_forecast_requests(account(system), NOW) == 1

    validate_binding(system.admin, waiting.pk, FakeAdapter(), NOW)

    waiting.refresh_from_db()
    assert waiting.validated_credential_revision == 1


def revision(binding: SiteBinding) -> int:
    binding.refresh_from_db()
    return binding.validated_credential_revision or 0


@contextmanager
def validation_in_flight(
    system: ProviderSystem, binding: SiteBinding, moment: datetime
) -> Iterator[None]:
    """Keeps another client's validation of the binding waiting for the provider's answer."""
    asked, answered = Event(), Event()

    def await_answer() -> None:
        asked.set()
        assert answered.wait(timeout=30)

    def validate() -> None:
        try:
            validate_binding(system.admin, binding.pk, FakeAdapter(await_answer), moment)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        validation = pool.submit(validate)
        try:
            assert asked.wait(timeout=30)
            yield
        finally:
            answered.set()
        validation.result(timeout=30)


@pytest.mark.parametrize(("plants_count", "current", "spent"), [(3, 1, 6), (2, 0, 7)])
def test_a_waiting_plant_whose_validation_is_in_flight_keeps_its_forecasts_from_another(
    plants_count: int, current: int, spent: int
) -> None:
    system, plants = collecting_account(plants_count)
    if current:
        validate_binding(system.admin, plants[0].pk, FakeAdapter(), utc(NOW.date(), 23))
    first, second = plants[current:]
    moment = morning(DAY, -40)
    spend_until(system, moment, spent)

    with validation_in_flight(system, first, moment), pytest.raises(ForecastBudgetReservedError):
        validate_binding(system.admin, second.pk, FakeAdapter(), moment)

    assert used(system, moment) == spent + 1
    assert [revision(first), revision(second)] == [2, 1]
    assert_current_plants_keep_their_forecasts(system, moment)


class LateAnswer:
    """Holds one validation's provider answer and commits it as if the in-flight window and ten
    seconds more had passed since its request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked, self.answered = Event(), Event()
        self.offset = 0.0
        monkeypatch.setattr(
            validation, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + self.offset)
        )

    def adapter(self) -> FakeAdapter:
        def await_answer() -> None:
            self.asked.set()
            assert self.answered.wait(timeout=30)

        return FakeAdapter(await_answer)

    @contextmanager
    def held(self, action: Callable[[], object]) -> Iterator[Future[object]]:
        def run() -> object:
            try:
                return action()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            answer = pool.submit(run)
            try:
                assert self.asked.wait(timeout=30)
                yield answer
            finally:
                self.offset = (VALIDATION_IN_FLIGHT + timedelta(seconds=10)).total_seconds()
                self.answered.set()
            answer.result(timeout=30)


def first_attempt(binding: SiteBinding) -> RequestAttempt:
    return RequestAttempt.objects.get(binding=binding, purpose="validation", utc_day=DAY)


def test_a_late_validation_answer_keeps_its_plant_waiting_once_another_took_the_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, (current, first, second) = collecting_account(3)
    validate_binding(system.admin, current.pk, FakeAdapter(), utc(NOW.date(), 23))
    moment = morning(DAY, -40)
    spend_until(system, moment, 6)
    lease = account(system).revalidation_due_at
    assert lease is not None
    late = LateAnswer(monkeypatch)

    def run() -> RevalidationOutcome:
        return revalidate_account(
            system.account.pk,
            moment,
            claim=lease,
            adapter_for=lambda binding: late.adapter() if binding.pk == first.pk else FakeAdapter(),
        )

    with late.held(run) as answer:
        validate_binding(
            system.admin,
            second.pk,
            FakeAdapter(),
            moment + VALIDATION_IN_FLIGHT + timedelta(seconds=5),
        )

    assert answer.result() == RevalidationOutcome.WAITING
    assert account(system).revalidation_due_at == morning(DAY) + AFTER_THE_SLOT
    assert [revision(first), revision(second)] == [1, 2]
    assert used(system, moment) == 8
    assert first_attempt(first).outcome == "succeeded"
    assert_current_plants_keep_their_forecasts(system, moment)


def test_a_late_validation_answer_is_promoted_while_the_reserve_still_has_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, (current, first, _second) = collecting_account(3)
    validate_binding(system.admin, current.pk, FakeAdapter(), utc(NOW.date(), 23))
    moment = morning(DAY, -40)
    late = LateAnswer(monkeypatch)

    with late.held(lambda: validate_binding(system.admin, first.pk, late.adapter(), moment)):
        pass

    assert revision(first) == 2
    assert used(system, moment) == 1
    assert_current_plants_keep_their_forecasts(system, moment)


def throttled_for_two_days() -> None:
    raise ProviderError("provider_request_failed", status_code=429, retry_after_seconds=172800)


def test_a_throttled_forecast_whose_cooldown_was_cleared_keeps_its_room_from_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    system, (current,) = collecting_account(1, replaced=False)
    enqueue_due(morning(DAY))
    throttled = CollectionJob.objects.get(
        binding=current, endpoint="forecasts", scheduled_for=morning(DAY)
    )
    assert not collect(throttled.pk, FakeAdapter(throttled_for_two_days), calculate, morning(DAY))
    throttled.refresh_from_db()
    assert (throttled.status, throttled.last_error) == ("retry", "provider_throttled")
    assert throttled.available_at == morning(LATER_DAY + timedelta(days=1))
    moment = morning(LATER_DAY, -40)
    spend_until(system, moment, 8)
    clear_provider_cooldown(
        system.admin,
        system.account.pk,
        account(system).credential_revision,
        expected_blocked_until=account(system).request_blocked_until,
    )

    assert remaining_forecast_requests(account(system), moment) == 2
    with pytest.raises(ForecastBudgetReservedError):
        reserve_request(
            current,
            moment,
            purpose=RequestPurpose.ESTIMATED_ACTUALS,
            job=history_job(current, moment),
        )
    dispatch_round(moment)
    for offset in ROUND_OFFSETS:
        dispatch_round(morning(LATER_DAY) + offset)

    throttled.refresh_from_db()
    assert throttled.status == "succeeded"
    assert (
        CollectionJob.objects.get(
            binding=current, endpoint="forecasts", scheduled_for=morning(LATER_DAY)
        ).status
        == "succeeded"
    )
    assert used(system, moment) == 10


def test_a_throttled_forecast_whose_cooldown_was_cleared_the_same_day_keeps_its_room() -> None:
    system, (current,) = collecting_account(1, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)
    slot = morning(DAY)
    enqueue_due(slot)
    throttled = CollectionJob.objects.get(binding=current, endpoint="forecasts", scheduled_for=slot)
    assert not collect(throttled.pk, FakeAdapter(throttled_for_two_days), calculate, slot)
    throttled.refresh_from_db()
    assert (throttled.status, throttled.last_error) == ("retry", "provider_throttled")
    moment = morning(DAY, 1)
    clear_provider_cooldown(
        system.admin,
        system.account.pk,
        account(system).credential_revision,
        expected_blocked_until=account(system).request_blocked_until,
    )
    assert remaining_forecast_requests(account(system), moment) == 1
    with pytest.raises(ForecastBudgetReservedError):
        reserve_request(
            current,
            moment,
            purpose=RequestPurpose.ESTIMATED_ACTUALS,
            job=history_job(current, moment),
        )
    dispatch_round(moment)
    throttled.refresh_from_db()
    assert throttled.status == "succeeded"
    assert used(system, moment) == 2


def test_a_history_request_leaves_the_room_of_a_job_a_validation_armed_again_today() -> None:
    system, (current,) = collecting_account(1, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=3)
    enqueue_due(morning(DAY))
    refused = CollectionJob.objects.get(
        binding=current, endpoint="forecasts", scheduled_for=morning(DAY)
    )
    assert not collect(refused.pk, FakeAdapter(rejected), calculate, morning(DAY))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    moment = morning(DAY, 30)
    validate_binding(system.admin, current.pk, FakeAdapter(), moment)
    refused.refresh_from_db()
    assert refused.status == "pending"

    # The reopened job was refused once today and is sent again: 2 + 1 + 1 > 3.
    assert remaining_forecast_requests(account(system), moment) == 1
    with pytest.raises(ForecastBudgetReservedError):
        reserve_request(
            current,
            moment,
            purpose=RequestPurpose.ESTIMATED_ACTUALS,
            job=history_job(current, moment),
        )
    for offset in ROUND_OFFSETS:
        dispatch_round(moment + offset)

    refused.refresh_from_db()
    assert refused.status == "succeeded"
    assert used(system, moment) == 3
    assert remaining_forecast_requests(account(system), moment) == 0


def job_from_a_former_clock(current: SiteBinding, *, lease_ended: bool) -> CollectionJob:
    slot = morning(DAY, 10)
    return CollectionJob.objects.create(
        binding=current,
        endpoint="forecasts",
        scheduled_for=slot,
        target_date=DAY + timedelta(days=1),
        attempts=1,
        status="running" if lease_ended else "retry",
        lease_token=uuid4() if lease_ended else None,
        lease_expires_at=utc(LATER_DAY, 1, 4) if lease_ended else None,
        available_at=utc(LATER_DAY, 1),
        last_error="provider_server_error",
    )


@pytest.mark.parametrize("lease_ended", [False, True])
def test_a_job_off_the_schedule_in_force_holds_back_no_history_request(lease_ended: bool) -> None:
    system, (current,) = collecting_account(1, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)
    CollectionJob.objects.create(
        binding=current,
        endpoint="forecasts",
        status="succeeded",
        scheduled_for=morning(DAY),
        available_at=morning(DAY),
        target_date=LATER_DAY,
    )
    off_schedule = job_from_a_former_clock(current, lease_ended=lease_ended)
    moment = utc(LATER_DAY, 1, 5)

    assert remaining_forecast_requests(account(system), moment) == 1
    reserve_request(
        current, moment, purpose=RequestPurpose.ESTIMATED_ACTUALS, job=history_job(current, moment)
    )
    attempts = RequestAttempt.objects.count()
    assert claim(off_schedule.pk, utc(LATER_DAY, 2)) is None
    off_schedule.refresh_from_db()
    assert (off_schedule.status, off_schedule.last_error) == ("stale", "schedule_changed")
    assert RequestAttempt.objects.count() == attempts
    for offset in ROUND_OFFSETS:
        dispatch_round(morning(LATER_DAY, 31) + offset)

    assert (
        CollectionJob.objects.get(
            binding=current, endpoint="forecasts", scheduled_for=morning(LATER_DAY)
        ).status
        == "succeeded"
    )
    assert used(system, moment) == 2


def server_error() -> None:
    raise ProviderError("provider_request_failed", status_code=503)


def test_a_job_whose_worker_died_on_its_last_attempt_holds_back_no_history_request() -> None:
    system, (current,) = collecting_account(1, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=3)
    enqueue_due(morning(DAY))
    job = CollectionJob.objects.get(
        binding=current, endpoint="forecasts", scheduled_for=morning(DAY)
    )
    for _ in range(2):
        job.refresh_from_db()
        assert not collect(job.pk, FakeAdapter(server_error), calculate, job.available_at)
    job.refresh_from_db()
    assert claim(job.pk, job.available_at) is not None
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("running", 3)
    assert job.lease_expires_at is not None
    moment = job.lease_expires_at + timedelta(minutes=1)
    assert moment.date() == DAY

    # Claim ends the job attempts_exhausted without a request: 2 + 1 + 0 = 3.
    assert remaining_forecast_requests(account(system), moment) == 0
    reserve_request(
        current, moment, purpose=RequestPurpose.ESTIMATED_ACTUALS, job=history_job(current, moment)
    )
    attempts = RequestAttempt.objects.count()
    assert claim(job.pk, moment) is None
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "attempts_exhausted")
    assert RequestAttempt.objects.count() == attempts
    assert used(system, moment) == 3


def retrying_older_job(waiting: SiteBinding) -> CollectionJob:
    """A server error at 05:40 UTC carries the retry to 23:00 UTC the next day."""
    job = CollectionJob.objects.create(
        binding=waiting,
        endpoint="forecasts",
        scheduled_for=morning(DAY),
        target_date=DAY + timedelta(days=1),
        status="retry",
        attempts=1,
        last_error="provider_server_error",
        available_at=utc(LATER_DAY, 23),
    )
    RequestAttempt.objects.create(
        provider_account=waiting.provider_account,
        binding=waiting,
        job=job,
        utc_day=DAY,
        created_at=morning(DAY),
        purpose="forecast",
        outcome="failed",
        http_status=503,
    )
    return job


def test_an_older_retrying_job_holds_back_neither_a_history_request_nor_the_revalidation() -> None:
    system, (current, waiting) = collecting_account(2, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=4)
    retrying_older_job(waiting)
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    validate_binding(system.admin, current.pk, FakeAdapter(), utc(DAY, 22))
    dispatch_round(morning(LATER_DAY, 31))
    moment = utc(LATER_DAY, 14)
    assert used(system, moment) == 1

    reserve_request(
        current, moment, purpose=RequestPurpose.ESTIMATED_ACTUALS, job=history_job(current, moment)
    )
    # And then 2 + 1 + 0 + 1 = 4.
    validate_binding(system.admin, waiting.pk, FakeAdapter(), moment)

    assert used(system, moment) == 3
    assert revision(waiting) == 2
    assert_current_plants_keep_their_forecasts(system, moment)


def test_claim_ends_a_waiting_plants_job_older_than_the_due_slot_without_a_request() -> None:
    system, (_current, waiting) = collecting_account(2, replaced=False)
    older = retrying_older_job(waiting)
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    attempts = RequestAttempt.objects.count()

    assert claim(older.pk, utc(LATER_DAY, 23)) is None

    older.refresh_from_db()
    assert (older.status, older.last_error) == ("stale", "forecast_superseded")
    assert RequestAttempt.objects.count() == attempts
