from collections.abc import Sequence
from datetime import date, datetime

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.epias import EpiasPmsPlant, EpiasScheduleUnit, OfficialKgupDay
from pyracast.metering import official_schedules
from pyracast.metering.models import (
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import (
    enqueue_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
    retry_missed_official_schedules,
)
from pyracast.metering.official_schedule_status import schedule_progress, schedule_steps
from pyracast.plants.models import Plant
from tests.support.api import verified_admin
from tests.support.domain import NOW, System
from tests.support.job_states import await_official_schedule_publication
from tests.support.metering import connect
from tests.support.official_schedule import automatic_mapping
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, UNIT, JobProvider
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
ENTRY = TODAY - 14 * DAY
FIRST = ENTRY - 9 * DAY


class MarketHistory(JobProvider):
    def __init__(self) -> None:
        super().__init__()
        self.entry = ENTRY
        self.empty_plans: set[date] = set()
        self.unlisted_days: set[date] = set()

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        rows = super().pms_plants(target_date, deadline=deadline)
        if target_date < self.entry - 2 * DAY and target_date not in self.changed_days:
            return tuple(row for row in rows if row.eic != "40W000000000788C")
        return rows

    def bulk_schedule_units(
        self, organization_ids: Sequence[int], target_date: date, *, deadline: float | None = None
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        unlisted = target_date < self.entry or target_date in self.unlisted_days
        self.known_units = (
            (MOVED_UNIT,) if unlisted or target_date in self.changed_days else (UNIT,)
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
        assert target_date >= self.entry
        self.available_hours = 0 if target_date in self.empty_plans else 24
        return super().first_kgup(organization_id, uevcb_id, target_date, deadline=deadline)


@pytest.fixture
def market(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, MarketHistory]:
    system, plant = make_plant(monkeypatch)
    provider = MarketHistory()
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    return system, plant, provider


def _run(job: OfficialScheduleJob, *, now: datetime = NOW) -> EpiasJobStatus:
    run_official_schedule_job(job.pk, now=now)
    job.refresh_from_db()
    return EpiasJobStatus(job.status)


@pytest.mark.parametrize("backwards", [False, True], ids=["old-jobs", "newest-first"])
def test_pre_entry_days_leave_both_console_pages_and_stop_collection(
    market: tuple[System, Plant, MarketHistory],
    backwards: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant, provider = market
    mapping = automatic_mapping(system, plant, FIRST, NOW, unit=UNIT)
    days = (ENTRY - 4 * DAY, ENTRY - DAY, ENTRY)
    jobs = {
        day: OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW)
        for day in days
    }
    for day in reversed(days) if backwards else days:
        _run(jobs[day])
    assert jobs[ENTRY].status == EpiasJobStatus.SUCCEEDED
    assert provider.requests == [ENTRY]
    if backwards:
        assert all(day != days[0] for _, day in provider.calls)
    assert "official_schedule_fetch_failed" not in caplog.text

    client, operator = verified_admin()
    plan_url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    overview = client.get(reverse("admin:index")).content
    page = client.get(plan_url).content
    assert f"{plan_url}#missed-title".encode() not in overview
    assert b'id="missed-title"' not in page
    assert b"EP\xc4\xb0A\xc5\x9e did not publish a complete plan" not in page
    progress = schedule_progress(plant, FIRST, ENTRY)
    assert (progress.requested, progress.archived, progress.missing) == (1, 1, 0)
    early_range = client.get(
        plan_url, {"first": FIRST.isoformat(), "last": (ENTRY - DAY).isoformat()}
    )
    assert b"No plan days in this range." in early_range.content
    assert b"Unpublished or incomplete" not in early_range.content
    assert retry_missed_official_schedules(operator, plant.pk, now=NOW) == 0
    assert queue_official_schedule_backfill(operator, plant.pk, FIRST, ENTRY, now=NOW) == 0

    enqueue_official_schedule_jobs(NOW)
    assert not mapping.collection_jobs.filter(
        target_date__lt=ENTRY, status=EpiasJobStatus.PENDING
    ).exists()


@pytest.mark.parametrize(
    "offset", [-2, -1, 1], ids=["before-catalogue-omission", "before-first-plan", "between-plans"]
)
def test_listed_units_with_a_real_missing_plan_still_ask_for_retry(
    market: tuple[System, Plant, MarketHistory],
    offset: int,
) -> None:
    system, plant, provider = market
    actual_gap = ENTRY + offset * DAY
    provider.entry = min(actual_gap, ENTRY)
    provider.empty_plans = {actual_gap}
    mapping = automatic_mapping(system, plant, FIRST, NOW, unit=UNIT)
    for day in (ENTRY, ENTRY + 2 * DAY):
        job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW)
        assert _run(job) == EpiasJobStatus.SUCCEEDED
    gap = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=actual_gap, available_at=NOW
    )
    await_official_schedule_publication(
        gap, now=NOW + DAY, competing=(), expect_next=None, provider=provider
    )
    if offset == -2:
        provider.unlisted_days.add(ENTRY - DAY)
        _run(
            OfficialScheduleJob.objects.create(
                mapping=mapping, target_date=ENTRY - DAY, available_at=NOW
            )
        )

    client, operator = verified_admin()
    plan_url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    count = 2 if offset == -2 else 1
    label = "1 day" if count == 1 else "2 days"
    assert (
        f'href="{plan_url}#missed-title">Try {label} again'.encode()
        in client.get(reverse("admin:index")).content
    )
    assert b"EP\xc4\xb0A\xc5\x9e did not publish a complete plan" in client.get(plan_url).content
    assert retry_missed_official_schedules(operator, plant.pk, now=NOW) == count


def test_a_plant_entering_tomorrow_can_start_collection(
    market: tuple[System, Plant, MarketHistory],
    monkeypatch: pytest.MonkeyPatch,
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
    assert _run(job, now=next_day) == EpiasJobStatus.SUCCEEDED


def test_an_older_unit_identity_keeps_its_reviewable_day(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, provider = market
    changed_day = ENTRY - 3 * DAY
    provider.changed_days = {changed_day}
    mapping = automatic_mapping(system, plant, FIRST, NOW, unit=UNIT)
    changed = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=changed_day, available_at=NOW
    )
    for _ in range(4):
        _run(changed, now=changed.available_at)
    assert changed.status == EpiasJobStatus.FAILED
    for day in (ENTRY, ENTRY - DAY):
        _run(OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW))
    client, operator = verified_admin()
    plan_url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    assert b"Could not collect the plan" in client.get(plan_url).content
    assert retry_missed_official_schedules(operator, plant.pk, now=NOW) == 1


def test_skipping_the_pre_entry_queue_uses_a_constant_number_of_queries(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, _ = market
    mapping = automatic_mapping(system, plant, ENTRY - 320 * DAY, NOW, unit=UNIT)
    for day in (ENTRY, ENTRY - DAY):
        _run(OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW))
    enqueue_official_schedule_jobs(NOW)

    counts = []
    for first, last in ((2, 32), (32, 302)):
        OfficialScheduleJob.objects.bulk_create(
            OfficialScheduleJob(mapping=mapping, target_date=ENTRY - n * DAY, available_at=NOW)
            for n in range(first, last)
        )
        with CaptureQueriesContext(connection) as queries:
            enqueue_official_schedule_jobs(NOW)
            steps = schedule_steps([plant.pk], NOW)
        counts.append(len(queries))
        assert steps[plant.pk].missed == 0
        assert not mapping.collection_jobs.filter(
            status=EpiasJobStatus.PENDING, target_date__lt=ENTRY
        ).exists()
    assert counts[0] == counts[1]
