from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta

import httpx
import pytest
from django.urls import reverse
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.epias import (
    AUTH_URL,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasError,
    EpiasPmsPlant,
    EpiasScheduleUnit,
)
from pyracast.metering import official_schedules
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryScope
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_directory import (
    request_directory_refresh,
    run_market_directory_refresh,
)
from pyracast.metering.market_priority import DIRECTORY, DISCOVERY, PLAN
from pyracast.metering.models import (
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_acquisition import Acquisition
from pyracast.metering.official_publications import UNIT_LISTS, OfficialPublications
from pyracast.metering.official_schedule_discovery import (
    enqueue_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    retry_missed_official_schedules,
)
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants.models import Plant
from tests.support.api import verified_admin
from tests.support.domain import NOW, System
from tests.support.metering import FixtureClient, connect
from tests.support.official_schedule import automatic_mapping
from tests.support.official_schedule_jobs import (
    MIDNIGHT,
    MOVED_UNIT,
    TODAY,
    UNIT,
    JobProvider,
    manual_mapping,
    refused,
)
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


class OnceEmpty(JobProvider):
    """Reads a chosen catalogue over HTTP from a provider that answers an empty list."""

    def __init__(self, http: EpiasClient) -> None:
        super().__init__()
        self.http = http
        self.empty = ""

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        rows = super().pms_plants(target_date, deadline=deadline)
        return self.http.pms_plants(target_date) if self.empty == "plant_list" else rows

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        rows = super().schedule_units(organization_id, target_date, deadline=deadline)
        if self.empty == "units_by_org":
            return self.http.schedule_units(organization_id, target_date)
        return rows

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        rows = super().pms_schedule_units(pms_plant_id, target_date, deadline=deadline)
        if self.empty == "units_by_plant":
            return self.http.pms_schedule_units(pms_plant_id, target_date)
        return rows

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        rows = super().schedule_organizations(target_date, deadline=deadline)
        if self.empty == "organization_list":
            return self.http.schedule_organizations(target_date)
        return rows


@pytest.fixture
def provider(
    monkeypatch: pytest.MonkeyPatch, retry_jitter: Callable[[int], None]
) -> Iterator[OnceEmpty]:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    retry_jitter(30)

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text="TGT-1-test")
        return httpx.Response(200, json={"items": [], "page": None})

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        fake = OnceEmpty(EpiasClient(http, username="u-test", password="p-test"))  # noqa: S106
        monkeypatch.setattr(official_schedules, "get_epias_client", lambda: fake)
        yield fake


@pytest.fixture
def planted(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    return make_plant(monkeypatch)


@pytest.mark.parametrize("empty", ["plant_list", "units_by_plant", "organization_list"])
@pytest.mark.parametrize("way", ["returns", "operator"])
def test_one_empty_catalogue_answer_does_not_cost_the_days_plan(
    planted: tuple[System, Plant],
    provider: OnceEmpty,
    monkeypatch: pytest.MonkeyPatch,
    empty: str,
    way: str,
) -> None:
    system, plant = planted
    day = TODAY + DAY
    mapping = automatic_mapping(system, plant, day, NOW, unit=UNIT)
    enqueue_official_schedule_jobs(MIDNIGHT)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=day)
    now = MIDNIGHT + timedelta(minutes=5)

    def run() -> None:
        monkeypatch.setattr(timezone, "now", lambda: now)
        provider.retrieved_at = now
        run_official_schedule_job(job.pk, now=now)
        job.refresh_from_db()

    provider.empty = empty
    run()
    provider.empty = ""
    provider.calls.clear()
    trail = []
    for _ in range(5):
        if job.status != "pending":
            break
        now = job.available_at
        run()
        trail.append((job.status, job.last_error, now.astimezone(TIMEZONE).isoformat()))
    if way == "operator" and job.status == "failed":
        now += timedelta(hours=1)
        assert retry_missed_official_schedules(system.admin, plant.pk, now=now) == 1
        run()
        trail.append(("operator", job.status, job.last_error))
    stored = OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=day).exists()
    assert stored, f"no plan; calls after the empty answer {provider.calls}; {trail}"


@pytest.mark.parametrize("fault", ["outage", "empty"])
def test_a_passing_fault_does_not_end_the_link_search_for_a_new_plant(
    planted: tuple[System, Plant],
    provider: OnceEmpty,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    system, plant = planted
    connect(plant, system.admin)
    enqueue_discovery(NOW)
    job = ScheduleDiscoveryJob.objects.get()
    if fault == "outage":
        provider.refusals["plant_list"] = refused("plant_list", 503)
    else:
        provider.empty = "plant_list"
    now = NOW
    trail = []
    while job.status == "pending" and now <= NOW + timedelta(hours=2, minutes=5):
        monkeypatch.setattr(timezone, "now", lambda at=now: at)
        run_official_schedule_discovery(job.pk, now=now)
        job.refresh_from_db()
        trail.append((job.status, job.last_error, str(now - NOW)))
        now = job.available_at
        provider.empty = ""
    provider.refusals.clear()
    provider.empty = ""
    provider.calls.clear()
    for later in (DAY, 2 * DAY, 30 * DAY):
        now = NOW + later
        monkeypatch.setattr(timezone, "now", lambda at=now: at)
        enqueue_discovery(now)
        run_official_schedule_discovery(job.pk, now=now)
    assert OfficialScheduleMapping.objects.filter(plant=plant).exists(), (
        f"no link after 30 days; calls {provider.calls}; {trail}"
    )


@pytest.mark.parametrize("empty", ["units_by_org", "units_by_plant"])
def test_one_empty_unit_list_does_not_cost_a_manual_links_plan(
    planted: tuple[System, Plant],
    provider: OnceEmpty,
    monkeypatch: pytest.MonkeyPatch,
    empty: str,
) -> None:
    system, plant = planted
    connect(plant, system.admin)
    mapping = manual_mapping(system, plant)
    enqueue_official_schedule_jobs(MIDNIGHT)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY + DAY)
    now = MIDNIGHT + timedelta(minutes=5)
    provider.calls.clear()
    statuses = []
    for provider.empty in (empty, ""):
        monkeypatch.setattr(timezone, "now", lambda at=now: at)
        provider.retrieved_at = now
        run_official_schedule_job(job.pk, now=now)
        job.refresh_from_db()
        statuses.append(job.status)
        now = job.available_at
    assert (empty, TODAY + DAY) in provider.calls
    # A manual link needs its organization's list; its plant may list no units.
    first = "pending" if empty == "units_by_org" else "succeeded"
    assert statuses == [first, "succeeded"]


@pytest.mark.parametrize("purpose", ["console", "catalogue"])
def test_an_empty_unit_list_of_one_reader_never_answers_another(
    planted: tuple[System, Plant], provider: OnceEmpty, purpose: str
) -> None:
    def read(now: datetime, may_be_empty: frozenset[EpiasCall] = frozenset()) -> int:
        reader = OfficialPublications(
            provider, Acquisition(Clock(now)), purpose, may_be_empty=may_be_empty
        )
        return len(reader.pms_schedule_units(22, TODAY + DAY))

    provider.empty = "units_by_plant"
    assert read(MIDNIGHT, UNIT_LISTS) == 0
    with pytest.raises(EpiasError, match="epias_request_failed") as refusal:
        read(MIDNIGHT)
    assert refusal.value.retryable
    assert read(MIDNIGHT, UNIT_LISTS) == 0
    provider.empty = ""
    assert read(MIDNIGHT + timedelta(hours=2)) == 1


def test_a_failed_link_search_returns_after_a_day(
    planted: tuple[System, Plant], provider: OnceEmpty, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = planted
    connect(plant, system.admin)
    enqueue_discovery(NOW)
    job = ScheduleDiscoveryJob.objects.get()

    def search(now: datetime) -> tuple[str, str]:
        monkeypatch.setattr(timezone, "now", lambda: now)
        enqueue_discovery(now)
        run_official_schedule_discovery(job.pk, now=now)
        job.refresh_from_db()
        return job.status, job.last_error

    provider.refusals["plant_list"] = refused("plant_list", 404)
    assert search(NOW) == ("failed", "provider_failure")
    provider.refusals.clear()
    provider.calls.clear()
    assert search(NOW + DAY - timedelta(minutes=1)) == ("failed", "provider_failure")
    assert provider.calls == []
    assert search(NOW + DAY) == ("succeeded", "")


def test_unmatched_plants_share_a_daily_search_after_plans_and_directory_refresh(
    planted: tuple[System, Plant],
    provider: OnceEmpty,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant = planted
    other_system, other_plant = make_plant(monkeypatch, label="second")
    connect(plant, system.admin)
    connect(other_plant, other_system.admin)
    provider.known_units = (MOVED_UNIT,)
    mapping = manual_mapping(system, sibling_plant(system), MOVED_UNIT)
    enqueue_discovery(NOW)
    jobs = list(ScheduleDiscoveryJob.objects.order_by("pk"))
    assert len(jobs) == 2
    with caplog.at_level("ERROR", logger="pyracast.metering.official_schedule_discovery"):
        for job in jobs:
            assert not run_official_schedule_discovery(job.pk, now=NOW)
            job.refresh_from_db()
            assert job.last_error == "unmatched"
    discovery_logged_error = "official_schedule_discovery_failed" in caplog.text

    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    page = client.get(url)
    advanced = client.get(f"{url}?advanced=1")
    steps = waiting_steps(NOW)

    next_day = NOW + DAY
    provider.known_units = (UNIT, MOVED_UNIT)
    provider.calls.clear()
    early = next_day - timedelta(minutes=1)
    enqueue_discovery(early)
    assert reserve(early, DISCOVERY) is None
    assert not run_official_schedule_discovery(jobs[0].pk, now=early)
    assert provider.calls == []

    monkeypatch.setattr(timezone, "now", lambda: next_day)
    daily = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY + DAY, available_at=next_day, retry_until=next_day + DAY
    )
    request_directory_refresh((DirectoryScope.REALTIME,), next_day)
    directory = DirectoryRefresh.objects.get(scope=DirectoryScope.REALTIME)
    monkeypatch.setattr(provider, "list_plants", FixtureClient().list_plants)
    provider.retrieved_at = next_day
    enqueue_discovery(next_day)
    assert reserve(next_day) == (PLAN, daily.pk)
    assert not run_official_schedule_discovery(jobs[0].pk, now=next_day)
    assert provider.calls == []
    assert run_official_schedule_job(daily.pk, now=next_day)
    provider.calls.clear()
    assert reserve(next_day) == (DIRECTORY, directory.pk)
    assert not run_official_schedule_discovery(jobs[0].pk, now=next_day)
    assert provider.calls == []
    assert run_market_directory_refresh(directory.pk, now=next_day, client=provider)
    provider.calls.clear()
    for job in jobs:
        assert reserve(next_day) == (DISCOVERY, job.pk)
        assert run_official_schedule_discovery(job.pk, now=next_day)
    assert OfficialScheduleMapping.objects.filter(plant__in=(plant, other_plant)).count() == 2
    assert provider.calls.count(("unit_check", TODAY + DAY)) == 1
    assert provider.calls.count(("organization_list", TODAY + DAY)) == 1

    assert not discovery_logged_error
    message = b"No matching market unit yet. We check again daily."
    assert page.status_code == advanced.status_code == 200
    assert message in page.content
    assert b"Review mapping" not in page.content
    assert message in advanced.content
    assert b"Failed" not in advanced.content
    assert WaitingStep.PLAN_LINK_REVIEW not in steps.get(plant.region_id, ())
