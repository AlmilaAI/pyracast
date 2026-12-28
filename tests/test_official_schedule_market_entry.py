from collections.abc import Sequence
from dataclasses import replace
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
    ScheduleReceipt,
)
from pyracast.metering.official_acquisition import Acquisition, Scope
from pyracast.metering.official_publications import OfficialPublications
from pyracast.metering.official_schedule_discovery import (
    enqueue_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_history import PlanHistory
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
    retry_missed_official_schedules,
)
from pyracast.metering.official_schedule_status import (
    schedule_progress,
    schedule_steps,
    unconfirmed_plan_days,
)
from pyracast.outreach.plans import reads_plan
from pyracast.plants.api import _read_plan_publication
from pyracast.plants.models import Plant
from tests.support.api import verified_admin
from tests.support.domain import NOW, System
from tests.support.job_states import await_official_schedule_publication
from tests.support.metering import connect
from tests.support.official_schedule import automatic_mapping, record_link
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
        self.withheld_days: set[date] = set()
        self.lots_of_units = False
        self.multiple_units = False

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        rows = super().pms_schedule_units(pms_plant_id, target_date, deadline=deadline)
        return (
            (*rows, EpiasScheduleUnit(842, "40W000000000842X", None))
            if self.multiple_units
            else rows
        )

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
        rows = super().bulk_schedule_units(organization_ids, target_date, deadline=deadline)
        if not unlisted and self.multiple_units:
            rows = (*rows, (UNIT.organization_id, EpiasScheduleUnit(842, "40W000000000842X", None)))
        if not self.lots_of_units:
            return rows
        return (
            *rows,
            *(
                (UNIT.organization_id, EpiasScheduleUnit(10_000 + i, f"40W{i:013d}", None))
                for i in range(1250)
            ),
        )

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
        result = super().first_kgup(organization_id, uevcb_id, target_date, deadline=deadline)
        if target_date in self.withheld_days:
            return replace(result, page_count=2, page_digests=result.page_digests * 2)
        return result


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
def test_verified_pre_entry_days_leave_both_console_pages(
    market: tuple[System, Plant, MarketHistory],
    backwards: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant, provider = market
    mapping = automatic_mapping(system, plant, ENTRY - 2 * DAY, NOW, unit=UNIT)
    days = (ENTRY - 2 * DAY, ENTRY - DAY, ENTRY)
    jobs = {
        day: OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW)
        for day in days
    }
    for day in reversed(days) if backwards else days:
        _run(jobs[day])
    assert jobs[ENTRY].status == EpiasJobStatus.SUCCEEDED
    assert provider.requests == [ENTRY]
    assert "official_schedule_fetch_failed" not in caplog.text

    client, operator = verified_admin()
    plan_url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    overview = client.get(reverse("admin:index")).content
    page = client.get(plan_url).content
    assert f"{plan_url}#missed-title".encode() not in overview
    assert b'id="missed-title"' not in page
    assert b"EP\xc4\xb0A\xc5\x9e did not publish a complete plan" not in page
    progress = schedule_progress(plant, days[0], ENTRY)
    assert (progress.requested, progress.archived, progress.missing) == (1, 1, 0)
    early_range = client.get(
        plan_url, {"first": days[0].isoformat(), "last": (ENTRY - DAY).isoformat()}
    )
    assert b"No plan days in this range." in early_range.content
    assert b"Unpublished or incomplete" not in early_range.content
    assert retry_missed_official_schedules(operator, plant.pk, now=NOW) == 0
    assert official_schedules.official_schedule_spans(plant) == ((ENTRY, None),)
    assert not reads_plan(plant, days[0])
    assert unconfirmed_plan_days(plant)[0].starts_on == ENTRY
    assert not _read_plan_publication(plant, days[0], ENTRY - DAY, NOW + DAY).unpublished_days
    history = PlanHistory.read({mapping.pk}, days[0], ENTRY - DAY)
    assert tuple(history.spans(mapping.pk, days[0], ENTRY)) == ()


@pytest.mark.parametrize("correction", ["duplicate-plant", "different-plant-eic", "changed-unit"])
def test_conflicting_catalogue_correction_reopens_an_excluded_day(
    market: tuple[System, Plant, MarketHistory],
    monkeypatch: pytest.MonkeyPatch,
    correction: str,
) -> None:
    system, plant, provider = market
    mapping = automatic_mapping(system, plant, FIRST, NOW, provider_plant_id=22, unit=UNIT)
    day = ENTRY - DAY
    for target in (ENTRY, day):
        _run(mapping.collection_jobs.create(target_date=target, available_at=NOW))

    assert schedule_steps([plant.pk], NOW)[plant.pk].missed == 0

    refreshed = OfficialPublications(provider, Acquisition(Clock(NOW + DAY), refresh=True))
    if correction == "changed-unit":
        provider.changed_days.add(day)
        assert refreshed.pms_schedule_units(22, day)[0].eic == MOVED_UNIT.uevcb_eic
    else:
        plants = provider.pms_plants(day)
        if correction == "duplicate-plant":
            plants = (*plants, EpiasPmsPlant(24, "40W000000000788C"))
        else:
            plants = tuple(row for row in plants if row.eic != mapping.plant_eic)
        monkeypatch.setattr(provider, "pms_plants", lambda *_args, **_kwargs: plants)
        refreshed.catalogue(Scope("plant_list", day, {}), None)

    assert schedule_steps([plant.pk], NOW + DAY)[plant.pk].missed == 1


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
    for day in (ENTRY, ENTRY - DAY):
        _run(OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW))
    changed = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=changed_day, available_at=NOW
    )
    for _ in range(4):
        _run(changed, now=changed.available_at)
    assert changed.status == EpiasJobStatus.FAILED
    client, operator = verified_admin()
    plan_url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    assert b"Could not collect the plan" in client.get(plan_url).content
    assert retry_missed_official_schedules(operator, plant.pk, now=NOW) == 1


def test_newest_first_keeps_unread_history_and_can_recheck_a_catalogue_omission(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, provider = market
    provider.entry = FIRST
    omitted = ENTRY - DAY
    provider.unlisted_days = {omitted}
    mapping = automatic_mapping(system, plant, FIRST, NOW, unit=UNIT)
    for day in (ENTRY, omitted):
        _run(OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW))

    assert schedule_steps([plant.pk], NOW)[plant.pk].missed == 0

    provider.unlisted_days.clear()
    later = NOW + DAY
    assert (
        queue_official_schedule_backfill(system.admin, plant.pk, omitted, omitted, now=later) == 1
    )
    assert (
        _run(mapping.collection_jobs.get(target_date=omitted), now=later)
        == EpiasJobStatus.SUCCEEDED
    )
    older = mapping.collection_jobs.create(target_date=FIRST, available_at=later)
    assert _run(older, now=later) == EpiasJobStatus.SUCCEEDED
    enqueue_official_schedule_jobs(later)
    assert mapping.collection_jobs.get(target_date=FIRST + DAY).status == EpiasJobStatus.PENDING


@pytest.mark.parametrize("multiple_units", [False, True], ids=["multipage", "multiple-units"])
def test_withheld_complete_plan_anchors_history(
    market: tuple[System, Plant, MarketHistory],
    multiple_units: bool,
) -> None:
    system, plant, provider = market
    mapping = automatic_mapping(system, plant, FIRST, NOW, unit=UNIT)
    if multiple_units:
        provider.multiple_units = True
        mapping.units.create(
            organization_id=UNIT.organization_id, uevcb_id=842, uevcb_eic="40W000000000842X"
        )
        record_link(mapping)
    else:
        provider.withheld_days = {ENTRY}
    for day in (ENTRY, ENTRY - DAY):
        _run(OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW))
    assert ScheduleReceipt.objects.filter(
        mapping=mapping, target_date=ENTRY, completeness="complete", outcome="withheld"
    ).exists()
    if not multiple_units:
        later = mapping.collection_jobs.create(target_date=ENTRY + DAY, available_at=NOW)
        assert _run(later) == EpiasJobStatus.SUCCEEDED
    assert schedule_steps([plant.pk], NOW)[plant.pk].missed == 0


def test_a_manual_link_can_supply_the_first_verified_plan_for_the_same_unit(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, provider = market
    automatic = automatic_mapping(system, plant, FIRST, NOW, unit=UNIT)
    manual = official_schedules.configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=ENTRY,
        ends_before=ENTRY + DAY,
        units=(UNIT,),
        client=provider,
    )
    for mapping, day in ((manual, ENTRY), (automatic, ENTRY + DAY), (automatic, ENTRY - DAY)):
        _run(mapping.collection_jobs.create(target_date=day, available_at=NOW))
    assert ScheduleReceipt.objects.filter(mapping=manual, target_date=ENTRY).exists()
    assert schedule_steps([plant.pk], NOW)[plant.pk].missed == 0


def test_listed_day_before_publication_remains_the_only_missed_day(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, provider = market
    provider.empty_plans = {ENTRY}
    mapping = automatic_mapping(system, plant, FIRST, NOW, unit=UNIT)
    for day in (ENTRY + DAY, ENTRY - DAY, ENTRY - 4 * DAY):
        _run(OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW))
    job = mapping.collection_jobs.create(target_date=ENTRY, available_at=NOW)
    await_official_schedule_publication(
        job, now=NOW + DAY, competing=(), expect_next=None, provider=provider
    )
    assert schedule_steps([plant.pk], NOW)[plant.pk].missed == 1
    assert _read_plan_publication(plant, ENTRY - 4 * DAY, ENTRY, NOW + DAY).unpublished_days == {
        ENTRY
    }


def test_catalogue_payload_stays_off_dispatch_and_repeat_console_reads(
    market: tuple[System, Plant, MarketHistory],
) -> None:
    system, plant, provider = market
    provider.lots_of_units = True
    mapping = automatic_mapping(system, plant, ENTRY - 320 * DAY, NOW, unit=UNIT)
    for day in (ENTRY, ENTRY - DAY):
        with CaptureQueriesContext(connection) as queries:
            _run(
                OfficialScheduleJob.objects.create(
                    mapping=mapping, target_date=day, available_at=NOW
                )
            )
        assert not any(
            "DISTINCT ON" in q["sql"] and "metering_officialedition" in q["sql"] for q in queries
        )

    counts = []
    for first, last in ((2, 32), (32, 302)):
        OfficialScheduleJob.objects.bulk_create(
            OfficialScheduleJob(mapping=mapping, target_date=ENTRY - n * DAY, available_at=NOW)
            for n in range(first, last)
        )
        assert schedule_steps([plant.pk], NOW)[plant.pk].missed == 0
        with CaptureQueriesContext(connection) as queries:
            steps = schedule_steps([plant.pk], NOW)
        counts.append(len(queries))
        assert steps[plant.pk].missed == 0
        assert not any('"metering_officialedition"."payload"' in q["sql"] for q in queries)
    assert counts[0] == counts[1]
    with CaptureQueriesContext(connection) as queries:
        enqueue_official_schedule_jobs(NOW)
    assert not any('"metering_officialedition"."payload"' in q["sql"] for q in queries)
