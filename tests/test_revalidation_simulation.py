from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import pytest

from pyracast.connections.contracts import ProviderData, ProviderError
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.budget import (
    forecast_starts,
    remaining_forecast_requests,
    slot_day,
    started_jobs,
)
from pyracast.forecasts.models import CollectionJob, RequestAttempt
from pyracast.forecasts.revalidation import revalidate_account, stale_bindings
from pyracast.forecasts.timing import forecast_timing
from pyracast.provider_retry import next_provider_day
from tests.support.domain import NOW, FakeAdapter, ProviderSystem, provider_key
from tests.support.history_provider import HistoricalFixture
from tests.support.providers import replace_key
from tests.support.revalidation import (
    ROUND_OFFSETS,
    account,
    assert_current_plants_keep_their_forecasts,
    assert_the_step_kept_the_reserve,
    collecting_account,
    current_plants,
    dispatch_round,
    last_request,
    morning,
    spend_until,
    used,
    utc,
)

pytestmark = pytest.mark.django_db(transaction=True)
D1, D2, D3 = (NOW.date() + timedelta(days=offset) for offset in range(1, 4))
END = utc(D3 + timedelta(days=1), 0)
RETRY_AFTER = timedelta(hours=2)


@dataclass(frozen=True)
class Ending:
    """How a plant's forecast job of a slot ends, and the requests it sent."""

    plant: int
    slot: datetime
    status: str
    last_error: str
    requests: int


@dataclass
class Case:
    """`lost` names the forecast job a provider failure on a fully booked day delays to the next
    provider day and the moment it is refused for the used-up quota; `endings` are the jobs that
    failure touches; `reopened` are the jobs refused for the revoked key that the revalidation
    reopens."""

    timezone: str
    plants: int
    quota: int
    replaced_at: datetime
    revoked_at: datetime | None = None
    failing_at: datetime | None = None
    lost: tuple[int, datetime, datetime] | None = None
    endings: tuple[Ending, ...] = ()
    reopened: tuple[Ending, ...] = ()
    failed: bool = field(default=False, init=False)
    refused: bool = field(default=False, init=False)


class Provider(HistoricalFixture):
    """Refuses the first key from `revoked_at` on, and answers the first forecast request at
    `failing_at` with a server error and a Retry-After of two hours."""

    def __init__(self, case: Case, moment: datetime) -> None:
        super().__init__(moment)
        self.case = case

    def _refuse_a_revoked_key(self, binding: SiteBinding) -> None:
        revision = ProviderAccount.objects.get(pk=binding.provider_account_id).credential_revision
        if self.case.revoked_at is not None and self.now >= self.case.revoked_at and revision == 1:
            self.case.refused = True
            raise ProviderError("provider_request_failed", status_code=401, retryable=False)

    def fetch(self, binding: SiteBinding, target_date: date) -> ProviderData:
        self._refuse_a_revoked_key(binding)
        if self.now == self.case.failing_at and not self.case.failed:
            self.case.failed = True
            raise ProviderError(
                "provider_request_failed",
                status_code=503,
                retry_after_seconds=int(RETRY_AFTER.total_seconds()),
            )
        return super().fetch(binding, target_date)

    def fetch_history(self, binding: SiteBinding, target_date: date, days: int) -> ProviderData:
        self._refuse_a_revoked_key(binding)
        return HistoricalFixture(self.now).fetch_history(binding, target_date, days)


CASES = [
    pytest.param(
        Case(
            "Europe/Istanbul",
            1,
            2,
            utc(D1, 0, 30),
            failing_at=morning(D2),
            lost=(0, morning(D2), morning(D2, 122)),
            endings=(Ending(0, morning(D2), "succeeded", "", 2),),
        ),
        id="morning-retry-carried-after-midnight",
    ),
    pytest.param(
        Case(
            "Europe/Istanbul",
            4,
            10,
            utc(D1, 0, 30),
            failing_at=morning(D2),
            endings=(Ending(0, morning(D2), "succeeded", "", 2),),
        ),
        id="morning-retry-fits-the-quota",
    ),
    pytest.param(
        Case(
            "America/New_York",
            1,
            4,
            utc(D1, 11),
            revoked_at=morning(D1),
            reopened=(Ending(0, morning(D1), "succeeded", "", 1),),
        ),
        id="replaced-after-the-morning-in-a-western-zone",
    ),
    pytest.param(
        Case("Europe/Istanbul", 1, 2, utc(D2, 12), revoked_at=morning(D1)),
        id="refused-a-day-before-the-replacement",
    ),
    pytest.param(
        Case("Asia/Tokyo", 3, 6, utc(D1, 20)),
        id="replaced-after-the-morning-in-an-eastern-zone",
    ),
]


def slots(case: Case) -> list[datetime]:
    return sorted(
        {morning(day) for day in (D1, D2, D3)}
        | ({case.failing_at + RETRY_AFTER} if case.failing_at is not None else set())
        | {next_provider_day(utc(day, 0)) for day in (D1, D2)}
    )


def assert_every_slot_after_a_carried_forecast_is_collected_at_its_time(
    plants: list[SiteBinding], case: Case, awaiting: set[tuple[int, datetime]]
) -> None:
    """A forecast job first sent on a later UTC day than its slot's leaves its plant every slot
    from that day on, each collected in its own rounds. Excused are the jobs the case's provider
    failure touches and slots whose rounds end while the plant awaits revalidation (`awaiting`
    holds the plant and round moments it was not current at)."""
    excused = {(plants[ending.plant].pk, ending.slot) for ending in case.endings}
    closing = max(ROUND_OFFSETS)
    for binding in plants:
        first: dict[int, tuple[datetime, datetime]] = {}
        for job_id, slot, made in (
            RequestAttempt.objects.filter(binding=binding, purpose="forecast", job__isnull=False)
            .order_by("created_at", "pk")
            .values_list("job_id", "job__scheduled_for", "created_at")
        ):
            first.setdefault(job_id, (slot, made))
        carried = [made for slot, made in first.values() if made.date() > slot.date()]
        if not carried:
            continue
        since = utc(min(carried).date(), 0)
        for slot in (morning(D1), morning(D2), morning(D3)):
            if (
                slot < since
                or slot + closing >= END
                or (binding.pk, slot) in excused
                or (binding.pk, slot + closing) in awaiting
            ):
                continue
            job = CollectionJob.objects.get(
                binding=binding, endpoint="forecasts", scheduled_for=slot
            )
            assert job.status == "succeeded", (binding.pk, slot, job.status, job.last_error)
            assert job.pk in first, (binding.pk, slot)
            assert slot <= first[job.pk][1] <= slot + closing, (binding.pk, slot, first[job.pk])


def assert_no_forecast_was_refused_for_a_used_up_quota(
    system: ProviderSystem,
    plants: list[SiteBinding],
    case: Case,
    moment: datetime,
    refused: dict[int, datetime],
) -> None:
    """A forecast refused for the used-up quota is allowed only where claim's day bound refuses
    it anyway (a job not started before, whose plant's starts of its slot's UTC day are used up),
    or as the one forecast the case's provider failure delays that provider day; none is refused
    for the reserve, which holds back other requests only."""
    assert not CollectionJob.objects.filter(
        binding__provider_account=system.account,
        endpoint="forecasts",
        last_error="history_budget_reserved",
    ).exists(), moment
    jobs = CollectionJob.objects.filter(
        binding__provider_account=system.account,
        endpoint="forecasts",
        status="retry",
        last_error="quota_exhausted",
    ).exclude(pk__in=refused)
    for job in jobs.select_related("binding__provider_account"):
        refused[job.pk] = moment
        if (
            case.lost is not None
            and case.failing_at is not None
            and (job.binding_id, job.scheduled_for) == (plants[case.lost[0]].pk, case.lost[1])
            and moment.date() == case.failing_at.date()
        ):
            continue
        timing = forecast_timing(
            job.binding,
            daily_quota=job.binding.provider_account.daily_quota,
        )
        assert timing is not None
        assert job.pk not in started_jobs(timing, [job.pk]), (job.scheduled_for, moment)
        assert forecast_starts(job.binding.pk, timing, slot_day(job.scheduled_for)) >= len(
            timing.moments
        ), (
            job.scheduled_for,
            moment,
        )


def assert_no_provider_day_exceeds_the_quota(system: ProviderSystem) -> None:
    days = Counter(
        RequestAttempt.objects.filter(provider_account=system.account).values_list(
            "utc_day", flat=True
        )
    )
    assert max(days.values(), default=0) <= account(system).daily_quota, days


def assert_the_jobs_ended(plants: list[SiteBinding], endings: tuple[Ending, ...]) -> None:
    for ending in endings:
        job = CollectionJob.objects.get(
            binding=plants[ending.plant], endpoint="forecasts", scheduled_for=ending.slot
        )
        assert (job.status, job.last_error, RequestAttempt.objects.filter(job=job).count()) == (
            ending.status,
            ending.last_error,
            ending.requests,
        ), ending


def assert_the_expected_quota_delay(
    system: ProviderSystem, plants: list[SiteBinding], case: Case, refused: dict[int, datetime]
) -> None:
    if case.failing_at is None:
        return
    if case.lost is None:
        assert not refused
        return
    assert used(system, case.failing_at) == case.quota
    index, slot, refused_at = case.lost
    lost = CollectionJob.objects.get(
        binding=plants[index], endpoint="forecasts", scheduled_for=slot
    )
    assert refused.get(lost.pk) == refused_at


@pytest.mark.parametrize("case", CASES)
def test_the_scheduler_claim_and_revalidation_keep_the_reserve_over_three_provider_days(
    case: Case,
) -> None:
    system, plants = collecting_account(case.plants, replaced=False, timezone=case.timezone)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=case.quota)
    rounds = sorted({slot + offset for slot in slots(case) for offset in ROUND_OFFSETS})
    run_at: datetime | None = None
    claim: datetime | None = None
    replaced = False
    revalidated_at: datetime | None = None
    refused: dict[int, datetime] = {}
    awaiting: set[tuple[int, datetime]] = set()
    while True:
        due = [
            *rounds[:1],
            *([run_at] if run_at is not None else []),
            *([] if replaced else [case.replaced_at]),
        ]
        moment = min(due, default=END)
        if moment >= END:
            break
        since = last_request()
        if not replaced and moment == case.replaced_at:
            replace_key(system.admin, system.account.pk, provider_key("NEW"))
            replaced = True
            claim = account(system).revalidation_due_at
            run_at = moment
        elif rounds and rounds[0] == moment:
            current = {binding.pk for binding in current_plants(system)}
            awaiting |= {(binding.pk, moment) for binding in plants if binding.pk not in current}
            dispatch_round(rounds.pop(0), Provider(case, moment))
        else:
            assert claim is not None
            revalidate_account(
                system.account.pk, moment, claim=claim, adapter_for=lambda binding: FakeAdapter()
            )
            dispatch_round(moment, Provider(case, moment))
            rounds = sorted({*rounds, *(moment + offset for offset in ROUND_OFFSETS[1:])})
            claim = run_at = account(system).revalidation_due_at
            if revalidated_at is None and not stale_bindings(account(system)).exists():
                revalidated_at = moment
        assert_the_step_kept_the_reserve(system, moment, since)
        assert_no_forecast_was_refused_for_a_used_up_quota(system, plants, case, moment, refused)
        assert_no_provider_day_exceeds_the_quota(system)

    assert_every_slot_after_a_carried_forecast_is_collected_at_its_time(plants, case, awaiting)
    assert replaced
    if 2 * len(plants) <= case.quota:
        assert revalidated_at is not None
        assert revalidated_at < utc(case.replaced_at.date() + timedelta(days=2), 0)
    assert case.failing_at is None or case.failed
    assert case.revoked_at is None or case.refused
    assert_the_expected_quota_delay(system, plants, case, refused)
    assert_the_jobs_ended(plants, (*case.endings, *case.reopened))


def collected_with_a_server_error() -> ProviderSystem:
    system, _ = collecting_account(1, replaced=False)
    slot = morning(D1)
    failing = Case("Europe/Istanbul", 1, 10, END, failing_at=slot)
    dispatch_round(slot, Provider(failing, slot))
    return system


def test_the_reserve_check_fails_a_history_request_that_took_a_retrys_room() -> None:
    system = collected_with_a_server_error()
    moment = morning(D1, 40)
    assert (used(system, moment), remaining_forecast_requests(account(system), moment)) == (3, 1)
    since = last_request()

    spend_until(system, moment, 10)

    with pytest.raises(AssertionError):
        assert_the_step_kept_the_reserve(system, moment, since)
    with pytest.raises(AssertionError):
        assert_current_plants_keep_their_forecasts(system, moment)


def test_the_reserve_check_holds_no_room_for_a_failed_forecast_a_later_slot_superseded() -> None:
    system = collected_with_a_server_error()
    moment = morning(D2)
    spend_until(system, moment, 10)
    since = last_request()

    failed = CollectionJob.objects.get(
        binding=system.binding, endpoint="forecasts", scheduled_for=morning(D1)
    )
    assert (failed.status, failed.last_error) == ("retry", "provider_server_error")
    assert remaining_forecast_requests(account(system), moment) == 1
    with pytest.raises(AssertionError):
        assert_the_step_kept_the_reserve(system, moment, since)
