from collections.abc import Sequence
from datetime import date, timedelta

import httpx
import pytest
from django.urls import reverse
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.epias import AUTH_URL, EpiasClient, EpiasScheduleUnit, OfficialKgupDay
from pyracast.metering import official_acquisition, official_schedules
from pyracast.metering.market_calls import UNIT_NOT_LISTED
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_publication_models import CONTRACT, OfficialRequest
from pyracast.metering.official_publication_runtime import run_official_publication
from pyracast.metering.official_publications import OfficialPublications
from pyracast.metering.official_schedule_discovery import (
    enqueue_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_policy import RETURN_PAUSES
from pyracast.metering.official_schedule_runtime import (
    deliver_official_schedule,
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
    retry_missed_official_schedules,
)
from pyracast.metering.official_schedule_status import (
    schedule_collection_facts,
    schedule_progress,
    schedule_steps,
)
from pyracast.plants.models import Plant
from tests.support.api import verified_admin
from tests.support.domain import NOW, System
from tests.support.job_states import await_official_schedule_publication
from tests.support.metering import connect
from tests.support.official_schedule import automatic_mapping
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, UNIT, JobProvider, refused
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
ENTRY = TODAY - 14 * DAY


class MarketHistory(JobProvider):
    def __init__(self) -> None:
        super().__init__()
        self.entry = ENTRY
        self.omissions: set[date] = set()
        self.empty_plans: set[date] = set()

    def bulk_schedule_units(
        self, organization_ids: Sequence[int], target_date: date, *, deadline: float | None = None
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        listed = target_date >= self.entry and target_date not in self.omissions
        self.known_units = (
            (UNIT,) if listed and target_date not in self.changed_days else (MOVED_UNIT,)
        )
        return super().bulk_schedule_units(organization_ids, target_date, deadline=deadline)

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self.available_hours = 0 if target_date in self.empty_plans else 24
        return super().first_kgup(organization_id, uevcb_id, target_date, deadline=deadline)


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, MarketHistory]:
    system, plant = make_plant(monkeypatch)
    provider = MarketHistory()
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    return system, plant, provider


def test_one_retry_clears_all_156_legacy_days(
    market: tuple[System, Plant, MarketHistory],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant, provider = market
    first = ENTRY - 156 * DAY
    days = [ENTRY - index * DAY for index in range(1, 157)]
    provider.entry = first
    provider.empty_plans.update(days)
    mapping = automatic_mapping(system, plant, first, NOW, unit=UNIT)
    for day in days:
        job = mapping.collection_jobs.create(target_date=day, available_at=NOW)
        await_official_schedule_publication(
            job, now=NOW + DAY, competing=(), expect_next=None, provider=provider
        )
    provider.retrieved_at = NOW + DAY
    job = mapping.collection_jobs.create(target_date=ENTRY, available_at=NOW)
    assert run_official_schedule_job(job.pk, now=NOW + DAY)

    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    overview = reverse("admin:index")
    assert b"Try 156 days again" in client.get(overview).content
    assert b"Try 156 days again" in client.get(url).content

    provider.entry = ENTRY
    retry_at = NOW + 2 * DAY
    monkeypatch.setattr(timezone, "now", lambda: retry_at)
    result = client.post(url, {"action": "retry"}, follow=True)
    assert b"156 days will be tried again." in result.content
    pending = mapping.collection_jobs.filter(status=EpiasJobStatus.PENDING).order_by("pk")
    assert pending.count() == 156
    caplog.clear()
    for job_id in pending.values_list("pk", flat=True):
        assert not run_official_schedule_job(job_id, now=retry_at)

    assert (
        mapping.collection_jobs.filter(
            status=EpiasJobStatus.AWAITING_PUBLICATION,
            last_error=UNIT_NOT_LISTED,
            automatic_returns=0,
        ).count()
        == 156
    )
    assert "official_schedule_fetch_failed" not in caplog.text
    assert f"{url}#missed-title".encode() not in client.get(overview).content
    assert b'id="missed-title"' not in client.get(url).content
    progress = schedule_progress(plant, first, ENTRY)
    assert (progress.requested, progress.archived, progress.missing) == (1, 1, 0)
    coverage = schedule_collection_facts(plant, TODAY).coverage
    assert coverage is not None
    assert coverage.first == ENTRY


def test_newest_first_continues_past_an_omission_and_the_hole_can_be_rechecked(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, provider = market
    older = ENTRY - 2 * DAY
    omitted = ENTRY - DAY
    provider.entry = older
    provider.omissions.add(omitted)
    mapping = automatic_mapping(system, plant, older, NOW, unit=UNIT)
    newest, gap, earliest = [
        mapping.collection_jobs.create(target_date=day, available_at=NOW)
        for day in (ENTRY, omitted, older)
    ]
    deliver_official_schedule(newest.pk, now=NOW)

    gap.refresh_from_db()
    earliest.refresh_from_db()
    assert gap.last_error == UNIT_NOT_LISTED
    assert gap.automatic_returns == 0
    assert earliest.status == EpiasJobStatus.SUCCEEDED
    assert provider.requests == [ENTRY, older]
    assert schedule_steps([plant.pk], NOW)[plant.pk].missed == 1

    provider.omissions.clear()
    assert retry_missed_official_schedules(system.admin, plant.pk, now=NOW + DAY) == 1
    assert run_official_schedule_job(gap.pk, now=NOW + DAY)
    assert schedule_steps([plant.pk], NOW + DAY)[plant.pk].missed == 0


def test_explicit_backfill_can_recheck_a_day_before_the_first_plan(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, provider = market
    day = ENTRY - DAY
    mapping = automatic_mapping(system, plant, day, NOW, unit=UNIT)
    job = mapping.collection_jobs.create(target_date=day, available_at=NOW)
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.last_error, job.automatic_returns) == (UNIT_NOT_LISTED, 0)
    assert retry_missed_official_schedules(system.admin, plant.pk, now=NOW) == 0

    provider.entry = day
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW + DAY) == 1
    assert run_official_schedule_job(job.pk, now=NOW + DAY)


@pytest.mark.parametrize("listed_yesterday", [True, False], ids=["corrected-list", "real-absence"])
def test_a_plant_entering_tomorrow_can_start_collection(
    market: tuple[System, Plant, MarketHistory],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    listed_yesterday: bool,
) -> None:
    system, plant, provider = market
    provider.entry = TODAY + DAY
    connect(plant, system.admin)
    enqueue_discovery(NOW)
    discovery = ScheduleDiscoveryJob.objects.get(connection_revision__connection__plant=plant)
    assert not run_official_schedule_discovery(discovery.pk, now=NOW)
    discovery.refresh_from_db()
    assert discovery.last_error == OfficialScheduleDiscoveryError.UNMATCHED
    enqueue_official_schedule_jobs(NOW)
    assert not OfficialScheduleJob.objects.filter(mapping__plant=plant).exists()

    next_day = NOW + DAY
    monkeypatch.setattr(timezone, "now", lambda: next_day)
    enqueue_discovery(next_day)
    assert run_official_schedule_discovery(discovery.pk, now=next_day)
    enqueue_official_schedule_jobs(next_day)
    job = OfficialScheduleJob.objects.get(mapping__plant=plant, target_date=provider.entry)
    assert run_official_schedule_job(job.pk, now=next_day)
    yesterday = OfficialScheduleJob.objects.get(mapping=job.mapping, target_date=TODAY)
    if listed_yesterday:
        provider.entry = TODAY
    provider.calls.clear()
    caplog.clear()
    assert not run_official_schedule_job(yesterday.pk, now=next_day)
    yesterday.refresh_from_db()
    assert (yesterday.status, yesterday.last_error) == (
        EpiasJobStatus.AWAITING_PUBLICATION,
        EpiasJobError.UNPUBLISHED_DATA,
    )
    assert provider.calls == []
    assert schedule_progress(plant, TODAY, TODAY).requested == 1
    assert schedule_steps([plant.pk], next_day)[plant.pk].missed == 1

    retry_at = next_day + timedelta(minutes=1)
    assert retry_missed_official_schedules(system.admin, plant.pk, now=retry_at) == 1
    assert run_official_schedule_job(yesterday.pk, now=retry_at) == listed_yesterday
    yesterday.refresh_from_db()
    if listed_yesterday:
        assert yesterday.status == EpiasJobStatus.SUCCEEDED
        assert provider.requests == [TODAY + DAY, TODAY]
    else:
        assert (yesterday.status, yesterday.last_error) == (
            EpiasJobStatus.AWAITING_PUBLICATION,
            UNIT_NOT_LISTED,
        )
        assert provider.requests == [TODAY + DAY]
    assert schedule_steps([plant.pk], retry_at)[plant.pk].missed == 0
    assert "official_schedule_fetch_failed" not in caplog.text


def test_a_changed_unit_stays_on_the_provider_failure_path(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, provider = market
    day = ENTRY - DAY
    mapping = automatic_mapping(system, plant, day, NOW, unit=UNIT)
    provider.changed_days.add(day)
    job = mapping.collection_jobs.create(target_date=day, available_at=NOW)

    for _ in range(len(RETURN_PAUSES) + 1):
        assert not run_official_schedule_job(job.pk, now=job.available_at)
        job.refresh_from_db()
    assert (job.status, job.last_error) == (EpiasJobStatus.FAILED, EpiasJobError.PROVIDER_FAILURE)
    assert provider.requests == []


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        pytest.param({"total": 1, "hasNext": True}, EpiasJobError.RESPONSE_CHANGED, id="has-next"),
        pytest.param({"total": 1, "totalPages": 2}, EpiasJobError.RESPONSE_CHANGED, id="two-pages"),
        pytest.param({"total": 2}, EpiasJobError.RESPONSE_CHANGED, id="short-total"),
        pytest.param({"total": 1, "next": "page2"}, EpiasJobError.RESPONSE_CHANGED, id="next-link"),
        pytest.param(
            {"total": 1, "totalElements": 2}, EpiasJobError.RESPONSE_CHANGED, id="short-elements"
        ),
        pytest.param(
            {"total": 1, "number": 2, "size": 1}, EpiasJobError.RESPONSE_CHANGED, id="second-page"
        ),
        pytest.param(
            {"total": 1, "pageNumber": 1}, EpiasJobError.RESPONSE_CHANGED, id="second-page-index"
        ),
        pytest.param(
            {"total": 1, "totalPages": 0}, EpiasJobError.RESPONSE_CHANGED, id="zero-pages"
        ),
        pytest.param({"total": 1, "size": 0}, EpiasJobError.RESPONSE_CHANGED, id="short-size"),
        pytest.param({"totalElements": 1}, EpiasJobError.RESPONSE_CHANGED, id="missing-total"),
        pytest.param(
            {
                "total": 1,
                "totalElements": 1,
                "number": 1,
                "pageNumber": 0,
                "size": 1,
                "hasNext": False,
                "totalPages": 1,
            },
            UNIT_NOT_LISTED,
            id="complete-omission",
        ),
        pytest.param(None, UNIT_NOT_LISTED, id="unpaged-omission"),
    ],
)
def test_bulk_catalogue_requires_a_complete_answer_for_absence(
    market: tuple[System, Plant, MarketHistory],
    monkeypatch: pytest.MonkeyPatch,
    page: dict[str, object] | None,
    reason: str,
) -> None:
    system, plant, provider = market
    day = ENTRY - DAY
    mapping = automatic_mapping(system, plant, day, NOW, unit=UNIT)
    job = mapping.collection_jobs.create(target_date=day, available_at=NOW)

    def reply(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text="TGT-1-fixture")
        assert request.url.path.endswith("/uevcb-list-bulk")
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": MOVED_UNIT.uevcb_id,
                        "orgId": UNIT.organization_id,
                        "eic": MOVED_UNIT.uevcb_eic,
                    }
                ],
                **({"page": page} if page is not None else {}),
            },
        )

    now = NOW
    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        api = EpiasClient(http, username="fixture-user", password="fixture-pass")  # noqa: S106
        monkeypatch.setattr(provider, "bulk_schedule_units", api.bulk_schedule_units)
        for _ in range(len(RETURN_PAUSES) + 1):
            assert not run_official_schedule_job(job.pk, now=now)
            job.refresh_from_db()
            assert job.last_error == reason
            if job.status != EpiasJobStatus.PENDING:
                break
            now = job.available_at
    requested = 0 if reason == UNIT_NOT_LISTED else 1
    assert schedule_progress(plant, day, day).requested == requested
    assert schedule_steps([plant.pk], now)[plant.pk].missed == requested
    assert retry_missed_official_schedules(system.admin, plant.pk, now=now) == requested
    assert provider.requests == []


def test_collection_refreshes_a_catalogue_saved_before_pagination_validation(
    market: tuple[System, Plant, MarketHistory],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, provider = market
    day = ENTRY - DAY
    mapping = automatic_mapping(system, plant, day, NOW, unit=UNIT)
    old = OfficialPublications(provider, official_acquisition.Acquisition(Clock(NOW)))
    with monkeypatch.context() as patch:
        patch.setattr(official_acquisition, "CATALOGUE_CONTRACT", CONTRACT)
        assert old.bulk_schedule_units((UNIT.organization_id,), day)[0][1].id == MOVED_UNIT.uevcb_id

    provider.entry = day
    job = mapping.collection_jobs.create(target_date=day, available_at=NOW)
    assert run_official_schedule_job(job.pk, now=NOW)
    assert mapping.receipts.filter(target_date=day, completeness="complete").exists()


@pytest.mark.parametrize("failed_call", ["plant_list", "organization_list"])
def test_one_backfill_refreshes_every_outstanding_catalogue_after_a_failure(
    market: tuple[System, Plant, MarketHistory],
    failed_call: str,
) -> None:
    system, plant, provider = market
    day = ENTRY - DAY
    mapping = automatic_mapping(system, plant, day, NOW, unit=UNIT)
    job = mapping.collection_jobs.create(target_date=day, available_at=NOW)
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.last_error == UNIT_NOT_LISTED

    repair_at = NOW + DAY
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=repair_at) == 1
    provider.entry = day
    provider.calls.clear()
    provider.refusals[failed_call] = refused(failed_call, 503)
    assert not run_official_schedule_job(job.pk, now=repair_at)
    job.refresh_from_db()
    request = OfficialRequest.objects.get(
        product=failed_call, target_date=day, status=EpiasJobStatus.PENDING
    )
    assert job.status == EpiasJobStatus.PENDING

    del provider.refusals[failed_call]
    retry_at = max(job.available_at, request.available_at)
    assert run_official_publication(request.pk, now=retry_at, client=provider)
    assert run_official_schedule_job(job.pk, now=retry_at)
    assert mapping.receipts.filter(target_date=day, completeness="complete").exists()
    assert provider.requests == [day]
    assert provider.calls.count((failed_call, day)) == 2
    assert provider.calls.count(("unit_check", day)) == 1
    if failed_call == "organization_list":
        assert provider.calls.count(("plant_list", day)) == 1
        assert provider.calls.count(("units_by_plant", day)) == 1
