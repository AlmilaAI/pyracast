from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError

from pyracast import trash
from pyracast.accounts.authorization import Member
from pyracast.background import clock as monotonic_clock
from pyracast.connections.contracts import ProviderAdapter, ProviderError
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts import budget
from pyracast.forecasts.budget import remaining_forecast_requests
from pyracast.forecasts.jobs.claim import claim
from pyracast.forecasts.models import (
    CollectionJob,
    RequestAttempt,
    RequestPurpose,
)
from pyracast.forecasts.quota import ForecastBudgetReservedError, reserve_request
from pyracast.forecasts.revalidation import (
    AFTER_THE_SLOT,
    RETRY_DELAY,
    RevalidationOutcome,
    revalidate_account,
)
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.forecasts.validation import validate_binding
from pyracast.platform_admin.provider_accounts import account_context
from pyracast.trash import restore_region, trash_region
from tests.support.domain import (
    NOW,
    FakeAdapter,
    ProviderSystem,
    make_system,
    provider_key,
    with_provider_site,
)
from tests.support.jobs import calculate, collect
from tests.support.providers import replace_key
from tests.support.revalidation import (
    ROUND_OFFSETS,
    Run,
    account,
    assert_current_plants_keep_their_forecasts,
    collecting_account,
    dispatch_round,
    morning,
    run_revalidations,
    spend_until,
    used,
    utc,
)

pytestmark = pytest.mark.django_db(transaction=True)
D1, D2, D3, D4 = (NOW.date() + timedelta(days=offset) for offset in range(1, 5))
WAITING, DONE = RevalidationOutcome.WAITING, RevalidationOutcome.DONE


def revision(binding: SiteBinding) -> int:
    binding.refresh_from_db()
    return binding.validated_credential_revision or 0


def validation_requests(binding: SiteBinding, since: datetime) -> int:
    return RequestAttempt.objects.filter(
        binding=binding, purpose="validation", created_at__gte=since
    ).count()


def unsucceeded_forecasts(plants: list[SiteBinding], since: datetime) -> set[tuple[int, datetime]]:
    return {
        (plants.index(job.binding), job.scheduled_for)
        for job in CollectionJob.objects.filter(
            binding__in=plants, endpoint="forecasts", scheduled_for__gte=since
        )
        .exclude(status="succeeded")
        .select_related("binding")
    }


def test_a_waiting_plant_never_takes_the_request_a_current_plants_later_forecast_needs() -> None:
    system, (current, waiting) = collecting_account(2)
    validate_binding(system.admin, current.pk, FakeAdapter(), morning(D1, -60))
    spend_until(system, morning(D1, -30), 8)

    runs = run_revalidations(system, [morning(day) for day in [D1]], morning(D1, -30), utc(D2, 0))

    assert runs
    assert {run.outcome for run in runs} == {WAITING}
    assert revision(waiting) == 1
    assert validation_requests(waiting, utc(D1, 0)) == 0
    assert CollectionJob.objects.get(
        binding=current, endpoint="forecasts", scheduled_for=morning(D1)
    ).status == ("succeeded")


@pytest.mark.parametrize("zone", ["Europe/Istanbul", "America/New_York"])
def test_plants_booking_the_quota_are_revalidated_before_the_morning(zone: str) -> None:
    system, plants = collecting_account(5, timezone=zone)
    start = utc(D1, 0, 30)
    runs = run_revalidations(system, [morning(D1)], start, utc(D2, 0))
    assert runs == [Run(start, DONE, None, 5)]
    assert [revision(plant) for plant in plants] == [2] * 5
    assert unsucceeded_forecasts(plants, start) == set()
    assert (
        RequestAttempt.objects.filter(
            provider_account=system.account, utc_day=D1, purpose="forecast"
        ).count()
        == 5
    )


def test_a_single_waiting_plant_whose_forecast_is_due_waits_for_the_next_provider_day() -> None:
    system, (waiting,) = collecting_account(1)
    spend_until(system, morning(D1, -5), 9)

    with pytest.raises(ForecastBudgetReservedError):
        validate_binding(system.admin, waiting.pk, FakeAdapter(), morning(D1, -5))
    runs = run_revalidations(
        system, [morning(day) for day in [D1, D2]], morning(D1, -5), utc(D3, 0)
    )

    assert runs == [
        Run(morning(D1, -5), WAITING, morning(D1) + AFTER_THE_SLOT, 0),
        Run(morning(D1) + AFTER_THE_SLOT, WAITING, utc(D2, 0), 0),
        Run(utc(D2, 0), DONE, None, 1),
    ]
    assert used(system, morning(D1, -5)) == 9


def test_a_used_up_quota_waits_for_the_next_provider_day_even_before_a_slot() -> None:
    system, (waiting,) = collecting_account(1)
    spend_until(system, morning(D1, -5), 10)

    runs = run_revalidations(system, [], morning(D1, -5), morning(D1))

    assert runs == [Run(morning(D1, -5), WAITING, utc(D2, 0), 0)]
    assert revision(waiting) == 1


def test_the_previous_days_due_slot_counts_against_its_day_and_leaves_the_next_its_slot() -> None:
    system, (waiting,) = collecting_account(1)
    start = utc(D2, 0)

    # At D2 midnight the reserve covers validation and both days' 05:40 UTC slots.
    assert remaining_forecast_requests(account(system), start) == 3
    runs = run_revalidations(system, [morning(day) for day in [D2]], start, utc(D3, 0))

    assert runs == [Run(start, DONE, None, 1)]
    forecasts = RequestAttempt.objects.filter(
        binding=waiting, purpose="forecast", utc_day=D2
    ).order_by("pk")
    assert list(forecasts.values_list("job__scheduled_for", flat=True)) == [
        morning(D1),
        morning(D2),
    ]
    assert unsucceeded_forecasts([waiting], utc(D1, 0)) == set()


def test_a_plant_whose_need_completes_the_quota_waits_without_costing_a_current_forecast() -> None:
    system, plants = collecting_account(10)
    *current, waiting = plants
    SiteBinding.objects.filter(pk__in=[binding.pk for binding in current]).update(
        validated_credential_revision=2
    )

    runs = run_revalidations(system, [morning(day) for day in [D1, D2]], utc(D1, 0), utc(D3, 0))

    assert runs == [
        Run(utc(D1, 0), WAITING, morning(D1) + AFTER_THE_SLOT, 9),
        Run(morning(D1) + AFTER_THE_SLOT, WAITING, utc(D2, 0), 9),
        Run(utc(D2, 0), WAITING, morning(D2) + AFTER_THE_SLOT, 9),
        Run(morning(D2) + AFTER_THE_SLOT, WAITING, utc(D3, 0), 9),
    ]
    assert revision(waiting) == 1
    assert validation_requests(waiting, utc(D1, 0)) == 0
    assert unsucceeded_forecasts(current, utc(D1, 0)) == set()
    assert {used(system, utc(day, 23)) for day in (D1, D2)} == {9}
    assert account_context(account(system), datetime.now(UTC))["waiting_plants"] == 1


def test_a_refused_revalidation_retries_after_the_morning_slot() -> None:
    system, (current, _) = collecting_account(2)
    now = morning(D1, -15)
    validate_binding(system.admin, current.pk, FakeAdapter(), now)
    spend_until(system, now, 9)
    runs = run_revalidations(system, [], now, morning(D1))
    assert runs == [Run(now, WAITING, morning(D1) + AFTER_THE_SLOT, 1)]


def rejected() -> None:
    raise ProviderError("provider_request_failed", status_code=401, retryable=False)


def refused_for_the_key(binding: SiteBinding, slot: datetime) -> CollectionJob:
    enqueue_due(slot)
    job = CollectionJob.objects.get(binding=binding, endpoint="forecasts", scheduled_for=slot)
    assert not collect(job.pk, FakeAdapter(rejected), calculate, slot)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "provider_authentication_failed")
    return job


def assert_the_due_slot_was_collected_once_and_the_older_job_stays_ended(
    binding: SiteBinding, refused: CollectionJob, due: datetime
) -> None:
    refused.refresh_from_db()
    assert (refused.status, refused.last_error) == ("failed", "provider_authentication_failed")
    collected = CollectionJob.objects.get(binding=binding, endpoint="forecasts", scheduled_for=due)
    assert collected.status == "succeeded"
    assert RequestAttempt.objects.filter(job=collected).count() == 1
    assert not RequestAttempt.objects.filter(job=refused, created_at__gte=due).exists()


def test_a_plant_refused_for_the_old_key_before_a_passed_slot_is_revalidated_on_quota_two() -> None:
    system, (plant,) = collecting_account(1, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)
    refused = refused_for_the_key(plant, morning(D1))
    spend_until(system, morning(D2, -5), 1)
    replace_key(system.admin, system.account.pk, provider_key("NEW"))

    runs = run_revalidations(
        system, [morning(day) for day in [D2, D3]], morning(D2, -5), utc(D4, 0)
    )

    # At 05:35 UTC on D2, spent + validation + forecast reserve is 1 + 1 + 2 > 2.
    # After D2's 05:40 slot it is 1 + 1 + 1 > 2. At midnight on D3 it is 0 + 1 + 2 > 2.
    # After D3's 05:40 slot it is 0 + 1 + 1 = 2.
    assert [(run.outcome, run.current) for run in runs] == [
        (WAITING, 0),
        (WAITING, 0),
        (WAITING, 0),
        (DONE, 1),
    ]
    assert runs[-1].at == morning(D3) + AFTER_THE_SLOT
    assert_the_due_slot_was_collected_once_and_the_older_job_stays_ended(
        plant, refused, morning(D3)
    )


def test_nine_plants_on_quota_ten_revalidate_a_plant_refused_for_the_old_key() -> None:
    system, plants = collecting_account(9, replaced=False)
    *current, plant = plants
    refused = refused_for_the_key(plant, morning(D1))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    SiteBinding.objects.filter(pk__in=[binding.pk for binding in current]).update(
        validated_credential_revision=2
    )
    CollectionJob.objects.filter(binding__in=current, endpoint="forecasts").update(
        status="succeeded"
    )
    now = morning(D2, 15)
    runs = run_revalidations(system, [morning(D2)], now, utc(D3, 0))
    assert runs == [Run(now, DONE, None, 9)]
    assert_the_due_slot_was_collected_once_and_the_older_job_stays_ended(
        plant, refused, morning(D2)
    )


def assert_the_refused_job_stays_ended_at_validation_and_claim(
    system: ProviderSystem, plant: SiteBinding, refused: CollectionJob, moment: datetime, need: int
) -> None:
    assert remaining_forecast_requests(account(system), moment, validating=plant) == need
    validate_binding(system.admin, plant.pk, FakeAdapter(), moment)
    assert_current_plants_keep_their_forecasts(system, moment)
    attempts = RequestAttempt.objects.count()
    refused.refresh_from_db()
    assert (refused.status, refused.last_error) == ("failed", "provider_authentication_failed")

    assert claim(refused.pk, moment) is None

    refused.refresh_from_db()
    assert (refused.status, refused.last_error) == ("failed", "provider_authentication_failed")
    assert RequestAttempt.objects.count() == attempts


def collect_the_slot(slot: datetime) -> None:
    for offset in ROUND_OFFSETS:
        dispatch_round(slot + offset)


def trash_clock_at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(trash, "timezone", SimpleNamespace(now=lambda: moment))


@pytest.mark.parametrize("quota", [2, 10])
def test_a_job_refused_for_the_key_before_the_trash_stays_ended_after_a_new_morning(
    monkeypatch: pytest.MonkeyPatch, quota: int
) -> None:
    system, (plant,) = collecting_account(1, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=quota)
    refused = refused_for_the_key(plant, morning(D1))
    trash_clock_at(monkeypatch, morning(D1, 60))
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    now = morning(D2, 15)
    trash_clock_at(monkeypatch, now)
    restore_region(Member(system.member), system.tenant.pk, plant.region_id)

    assert_the_refused_job_stays_ended_at_validation_and_claim(system, plant, refused, now, need=1)
    collect_the_slot(now)
    assert_the_due_slot_was_collected_once_and_the_older_job_stays_ended(
        plant, refused, morning(D2)
    )


def test_a_job_refused_for_the_key_at_a_former_moment_stays_ended() -> None:
    system, (plant,) = collecting_account(1, replaced=False)
    refused = refused_for_the_key(plant, morning(D1))
    CollectionJob.objects.filter(pk=refused.pk).update(scheduled_for=morning(D1, 10))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    assert_the_refused_job_stays_ended_at_validation_and_claim(
        system, plant, refused, morning(D1, 30), need=0
    )


def refused_together_for_the_key(
    system: ProviderSystem, slot: datetime
) -> tuple[SiteBinding, CollectionJob, SiteBinding, CollectionJob]:
    """The plant revalidated first is refused 401 at the slot; the other's job then ends
    unsent, as the account waits for a new key."""
    first, second = budget.approved_bindings(account(system)).order_by("validated_at", "pk")
    refused = refused_for_the_key(first, slot)
    blocked = CollectionJob.objects.get(binding=second, endpoint="forecasts", scheduled_for=slot)
    assert not collect(blocked.pk, FakeAdapter(), calculate, slot)
    blocked.refresh_from_db()
    assert (blocked.status, blocked.last_error, blocked.attempts) == (
        "failed",
        "provider_authentication_failed",
        0,
    )
    return first, refused, second, blocked


@pytest.mark.parametrize(("quota", "earlier"), [(4, 0), (10, 6)])
def test_a_job_armed_again_earlier_in_the_run_keeps_its_room_from_the_next_plant(
    quota: int, earlier: int
) -> None:
    system, _plants = collecting_account(2, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=quota)
    spend_until(system, morning(D1, -5), earlier)
    first, refused, second, blocked = refused_together_for_the_key(system, morning(D1))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    lease = account(system).revalidation_due_at
    assert lease is not None
    moment = morning(D1, 30)

    outcome = revalidate_account(
        system.account.pk, moment, claim=lease, adapter_for=lambda binding: FakeAdapter()
    )

    # The first plant fits earlier + 1 used + 1 + 1. Its job, reopened but refused once today, is
    # still sent: earlier + 2 used + 1 + 1 + 1 > quota for the second plant.
    assert outcome == WAITING
    assert [revision(first), revision(second)] == [2, 1]
    refused.refresh_from_db()
    assert refused.status == "pending"
    assert remaining_forecast_requests(account(system), moment, validating=second) == 2
    collect_the_slot(moment)
    refused.refresh_from_db()
    blocked.refresh_from_db()
    assert refused.status == "succeeded"
    assert (blocked.status, blocked.last_error) == ("failed", "provider_authentication_failed")
    assert used(system, moment) == earlier + 3
    assert remaining_forecast_requests(account(system), moment, validating=second) == 1
    assert not CollectionJob.objects.filter(
        binding__in=[first, second], last_error="quota_exhausted"
    ).exists()


def lower_the_quota_to_one(system: ProviderSystem) -> Callable[[], None]:
    def lower() -> None:
        ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=1)

    return lower


def test_a_validation_arms_again_only_at_a_clock_the_locked_account_quota_keeps() -> None:
    system, (plant,) = collecting_account(1, replaced=False)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=3)
    refused = refused_for_the_key(plant, morning(D1))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    moment = utc(D2, 0, 30)

    validate_binding(system.admin, plant.pk, FakeAdapter(lower_the_quota_to_one(system)), moment)

    assert revision(plant) == 2
    refused.refresh_from_db()
    assert (refused.status, refused.last_error) == ("failed", "provider_authentication_failed")
    attempts = RequestAttempt.objects.count()
    assert claim(refused.pk, moment) is None
    refused.refresh_from_db()
    assert (refused.status, refused.last_error) == ("failed", "provider_authentication_failed")
    assert RequestAttempt.objects.count() == attempts


def left_ended_by_a_quota_lowered_during_the_validation(
    system: ProviderSystem, plant: SiteBinding
) -> CollectionJob:
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=3)
    refused = refused_for_the_key(plant, morning(D1))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    validate_binding(
        system.admin, plant.pk, FakeAdapter(lower_the_quota_to_one(system)), utc(D2, 0, 30)
    )
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=3)
    refused.refresh_from_db()
    assert (refused.status, refused.last_error) == ("failed", "provider_authentication_failed")
    assert (revision(plant), used(system, utc(D2, 0, 30))) == (2, 1)
    return refused


def test_a_job_no_validation_arms_again_holds_back_no_history_request() -> None:
    system, (plant,) = collecting_account(1, replaced=False)
    refused = left_ended_by_a_quota_lowered_during_the_validation(system, plant)
    moment = utc(D2, 0, 45)

    assert remaining_forecast_requests(account(system), moment) == 1
    reserve_request(
        plant, moment, purpose=RequestPurpose.ESTIMATED_ACTUALS, keep_forecast_reserve=True
    )
    assert used(system, moment) == 2
    assert claim(refused.pk, moment) is None
    refused.refresh_from_db()
    assert (refused.status, refused.last_error) == ("failed", "provider_authentication_failed")


def test_validating_a_current_plant_again_leaves_its_job_refused_for_the_key_ended() -> None:
    system, (plant,) = collecting_account(1, replaced=False)
    refused = left_ended_by_a_quota_lowered_during_the_validation(system, plant)
    moment = utc(D2, 0, 45)

    validate_binding(system.admin, plant.pk, FakeAdapter(), moment)

    refused.refresh_from_db()
    assert (refused.status, refused.last_error) == ("failed", "provider_authentication_failed")
    assert used(system, moment) == 2
    assert_current_plants_keep_their_forecasts(system, moment)


def recording(asked: list[int]) -> Callable[[SiteBinding], ProviderAdapter]:
    def adapter_for(binding: SiteBinding) -> ProviderAdapter:
        asked.append(binding.pk)
        return FakeAdapter()

    return adapter_for


def test_a_plant_refused_for_the_reserve_leaves_the_later_waiting_plants_their_turn() -> None:
    system, plants = collecting_account(9)
    *current, refused, first, second = plants
    SiteBinding.objects.filter(pk__in=[binding.pk for binding in current]).update(
        validated_credential_revision=2
    )
    for binding in (*current, first, second):
        CollectionJob.objects.create(
            binding=binding,
            endpoint="forecasts",
            status="succeeded",
            scheduled_for=morning(D1),
            available_at=morning(D1),
            target_date=D2,
        )
    claim = account(system).revalidation_due_at
    assert claim is not None
    asked: list[int] = []
    now = utc(D2, 0)
    spend_until(system, now, 2)
    outcome = revalidate_account(system.account.pk, now, claim=claim, adapter_for=recording(asked))

    assert outcome == WAITING
    due = account(system).revalidation_due_at
    assert due is not None
    assert morning(D2) < due <= morning(D2) + RETRY_DELAY
    assert asked == [refused.pk, first.pk, second.pk]
    assert [revision(refused), revision(first), revision(second)] == [1, 2, 1]
    assert used(system, now) == 3
    assert_current_plants_keep_their_forecasts(system, now)


def test_a_run_whose_every_plant_is_refused_for_the_reserve_waits_for_the_next_slot() -> None:
    system, plants = collecting_account(11)
    *current, first, second = plants
    SiteBinding.objects.filter(pk__in=[binding.pk for binding in current]).update(
        validated_credential_revision=2
    )
    claim = account(system).revalidation_due_at
    assert claim is not None
    asked: list[int] = []

    # 9 needed by the current plants: each waiting plant at 0 + 1 + 9 + 1 = 11 > 10.
    outcome = revalidate_account(
        system.account.pk, utc(D1, 0), claim=claim, adapter_for=recording(asked)
    )

    assert outcome == WAITING
    due = account(system).revalidation_due_at
    assert due is not None
    assert morning(D1) < due <= morning(D1) + RETRY_DELAY
    assert asked == [first.pk, second.pk]
    assert [revision(first), revision(second)] == [1, 1]
    assert used(system, utc(D1, 0)) == 0


def test_a_run_with_only_the_approval_forecast_reserved_waits_for_the_next_utc_day() -> None:
    system = with_provider_site(make_system(approved=True))
    replace_key(system.admin, system.account.pk, provider_key("NEW"))
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=1)
    lease = account(system).revalidation_due_at
    assert lease is not None
    now = utc(D1, 0, 15)

    outcome = revalidate_account(
        system.account.pk, now, claim=lease, adapter_for=lambda binding: FakeAdapter()
    )

    assert outcome == WAITING
    assert account(system).revalidation_due_at == utc(D2, 0)
    assert revision(system.binding) == 1
    assert used(system, now) == 0


class SlowlyFailingPreparation(FakeAdapter):
    """Takes six seconds to prepare and fails before any request."""

    def __init__(self, ticks: list[float]) -> None:
        super().__init__()
        self.ticks = ticks

    def prepare(self, binding: SiteBinding) -> None:
        self.ticks[0] += 6
        raise ValidationError("Configuration changed during validation.")


def test_a_run_refused_for_the_reserve_is_due_after_the_slot_following_its_first_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plants = collecting_account(11)
    *current, refused, slow = plants
    SiteBinding.objects.filter(pk__in=[binding.pk for binding in current]).update(
        validated_credential_revision=2
    )
    lease = account(system).revalidation_due_at
    assert lease is not None
    ticks = [0.0]
    monkeypatch.setattr(monotonic_clock, "time", SimpleNamespace(monotonic=lambda: ticks[0]))

    # The first refusal is at 05:39:55 UTC (0 + 1 + 9 + 1 = 11 > 10).
    # The second preparation ends at 05:40:01 UTC without a request.
    outcome = revalidate_account(
        system.account.pk,
        morning(D1) - timedelta(seconds=5),
        claim=lease,
        adapter_for=lambda binding: (
            SlowlyFailingPreparation(ticks) if binding.pk == slow.pk else FakeAdapter()
        ),
    )

    assert outcome == WAITING
    assert account(system).revalidation_due_at == morning(D1) + AFTER_THE_SLOT
    assert [revision(refused), revision(slow)] == [1, 1]
    assert used(system, morning(D1)) == 0
