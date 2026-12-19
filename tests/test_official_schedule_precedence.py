from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Event

import pytest
from django.db import IntegrityError, connections
from django.utils import timezone
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.epias import (
    TIMEZONE,
    EpiasClient,
    EpiasPmsPlant,
    EpiasScheduleUnit,
    OfficialKgupDay,
    OfficialKgupHour,
)
from pyracast.metering import official_schedules
from pyracast.metering.market_priority import PLAN
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedule_runtime import (
    claim_official_schedule,
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import (
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
    request_official_schedule_recheck,
)
from pyracast.metering.official_schedule_status import (
    schedule_progress,
    schedule_recheck,
)
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    configure_official_schedule,
    official_schedule_hours,
    revoke_official_schedule,
)
from pyracast.metering.official_subscriptions import reconcile_subscriptions
from pyracast.plants.models import Plant
from tests.support.concurrency import paused_in
from tests.support.domain import NOW, System
from tests.support.job_states import (
    succeed_official_schedule_job,
    supersede_official_schedule_job,
)
from tests.support.meter_periods import seed_activation
from tests.support.official_schedule import single_page_kgup_day, stored_snapshot
from tests.support.official_schedule_jobs import MIDNIGHT
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
TODAY = NOW.astimezone(TIMEZONE).date()
PLANT_EIC = "40W000000000788Y"
MANUAL = OfficialScheduleUnitInput(502, 841, "40W000000000841Z")
AUTO = OfficialScheduleUnitInput(808, 999, "40W000000000999X")


class ManualCatalog(EpiasClient):
    def __init__(self) -> None:
        pass

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        return (EpiasPmsPlant(921, PLANT_EIC),)

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert pms_plant_id == 921
        return (EpiasScheduleUnit(MANUAL.uevcb_id, MANUAL.uevcb_eic, "Selected unit"),)

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert organization_id == MANUAL.organization_id
        return (EpiasScheduleUnit(MANUAL.uevcb_id, MANUAL.uevcb_eic, "Selected unit"),)


class AutomaticCatalog(EpiasClient):
    def __init__(self, during_reply: Callable[[], None]) -> None:
        self.during_reply = during_reply
        self.unit = EpiasScheduleUnit(AUTO.uevcb_id, AUTO.uevcb_eic, None)

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        return (EpiasPmsPlant(921, PLANT_EIC),)

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert pms_plant_id == 921
        return (self.unit,)

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        return (AUTO.organization_id,)

    def bulk_schedule_units(
        self,
        organization_ids: tuple[int, ...],
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        assert organization_ids == (AUTO.organization_id,)
        return ((AUTO.organization_id, self.unit),)

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert organization_id == AUTO.organization_id
        return (self.unit,)

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self.during_reply()
        hours = tuple(
            OfficialKgupHour(midnight(target_date) + timedelta(hours=hour), Decimal(8))
            for hour in range(24)
        )
        return single_page_kgup_day(organization_id, uevcb_id, target_date, NOW, hours)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, EpiasConnectionRevision]:
    system, plant = make_plant(monkeypatch)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=788,
        eic=PLANT_EIC,
        name="Metered plant",
        connected_by=system.admin,
    )
    revision = seed_activation(connection, NOW - 30 * DAY)
    return system, plant, revision


def automatic(
    revision: EpiasConnectionRevision, first: date, stop: date | None = None
) -> OfficialScheduleMapping:
    mapping = OfficialScheduleMapping.objects.create(
        plant_id=revision.connection.plant_id,
        starts_on=first,
        ends_before=stop,
        source=OfficialScheduleSource.EPIAS_PMS,
        connection_revision=revision,
        verified_revision=revision,
        plant_eic=PLANT_EIC,
        pms_plant_id=921,
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping,
        organization_id=AUTO.organization_id,
        uevcb_id=AUTO.uevcb_id,
        uevcb_eic=AUTO.uevcb_eic,
    )
    return mapping


def manual(system: System, plant: Plant, first: date, stop: date | None) -> OfficialScheduleMapping:
    return configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=first,
        ends_before=stop,
        units=(MANUAL,),
        client=ManualCatalog(),
    )


def midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), TIMEZONE).astimezone(UTC)


def archive(
    mapping: OfficialScheduleMapping,
    day: date,
    planned_mwh: int,
    *,
    recheck_requested_at: datetime | None = None,
) -> OfficialScheduleSnapshot:
    snapshot = stored_snapshot(
        mapping, day, NOW, digest="0" * 64, recheck_requested_at=recheck_requested_at
    )
    OfficialScheduleHour.objects.create(
        snapshot=snapshot, interval_start=midnight(day), planned_mwh=Decimal(planned_mwh)
    )
    return snapshot


def test_bounded_manual_mapping_masks_only_its_dates_and_keeps_old_archive(
    site: tuple[System, Plant, EpiasConnectionRevision],
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    system, plant, revision = site
    before, during, after = TODAY - 3 * DAY, TODAY - 2 * DAY, TODAY - DAY
    original = automatic(revision, before)
    prior = [archive(original, day, 8) for day in (before, during, after)]
    selected = manual(system, plant, during, after)
    original.refresh_from_db()
    assert original.ends_before is None
    assert original.revoked_at is None
    with django_assert_num_queries(1):
        visible = official_schedule_hours(plant, midnight(before), midnight(after + DAY))
    assert [row.snapshot_id for row in visible] == [prior[0].pk, prior[2].pk]
    progress = schedule_progress(plant, before, after)
    assert (progress.requested, progress.archived, progress.unconfigured) == (3, 2, 0)

    chosen = archive(selected, during, 19)
    visible = official_schedule_hours(plant, midnight(before), midnight(after + DAY))
    assert [row.snapshot_id for row in visible] == [prior[0].pk, chosen.pk, prior[2].pk]
    assert [row.planned_mwh for row in visible] == [Decimal(8), Decimal(19), Decimal(8)]
    assert OfficialScheduleSnapshot.objects.filter(mapping=original).count() == 3


def test_manual_period_may_cross_multiple_automatic_periods_without_revoking_them(
    site: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, plant, revision = site
    begin = TODAY - 4 * DAY
    earlier = automatic(revision, begin, begin + 2 * DAY)
    later = automatic(revision, begin + 2 * DAY)
    selected = manual(system, plant, begin, begin + 3 * DAY)
    for mapping in (earlier, later):
        mapping.refresh_from_db()
        assert mapping.revoked_at is None
    assert earlier.ends_before == begin + 2 * DAY
    assert later.ends_before is None
    assert selected.starts_on == begin
    with pytest.raises(IntegrityError, match="officialschedulemapping_plant_period_excl"):
        automatic(revision, begin + DAY)
    with pytest.raises(IntegrityError, match="officialschedulemapping_plant_period_excl"):
        OfficialScheduleMapping.objects.create(plant=plant, starts_on=begin + DAY)
    assert revoke_official_schedule(selected.pk, actor=system.admin)
    assert (
        OfficialScheduleMapping.objects.filter(
            plant=plant, revoked_at__isnull=True, source=OfficialScheduleSource.EPIAS_PMS
        ).count()
        == 2
    )


def test_daily_history_and_explicit_recheck_use_the_same_mapping_for_each_date(
    site: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, plant, revision = site
    before, during, after = TODAY - 2 * DAY, TODAY - DAY, TODAY + DAY
    original = automatic(revision, before)
    recheck_at = NOW - timedelta(hours=2)
    old = archive(original, during, 8, recheck_requested_at=recheck_at)
    assert request_official_schedule_recheck(system.admin, plant.pk, during, now=recheck_at)
    hidden = OfficialScheduleJob.objects.get(mapping=original, target_date=during)
    hidden = succeed_official_schedule_job(hidden, now=recheck_at, competing=(), expect_next=None)

    selected = manual(system, plant, during, after)
    assert queue_official_schedule_backfill(system.admin, plant.pk, before, TODAY, now=NOW) == 3
    assert set(
        OfficialScheduleJob.objects.filter(status=EpiasJobStatus.PENDING).values_list(
            "mapping_id", "target_date"
        )
    ) == {
        (original.pk, before),
        (selected.pk, during),
        (selected.pk, TODAY),
    }
    archive(selected, TODAY, 20)
    archive(selected, during, 20)
    assert schedule_progress(plant, during, during).archived == 1
    assert schedule_recheck(plant, during) is None
    selected_today = OfficialScheduleJob.objects.get(mapping=selected, target_date=TODAY)
    selected_during = OfficialScheduleJob.objects.get(mapping=selected, target_date=during)
    original_before = OfficialScheduleJob.objects.get(mapping=original, target_date=before)
    succeed_official_schedule_job(
        selected_today,
        now=NOW,
        competing=[(PLAN, original_before.pk), (PLAN, selected_during.pk)],
        expect_next=(PLAN, min(original_before.pk, selected_during.pk)),
    )
    succeed_official_schedule_job(
        selected_during,
        now=NOW,
        competing=[(PLAN, original_before.pk)],
        expect_next=(PLAN, original_before.pk),
    )
    enqueue_official_schedule_jobs(MIDNIGHT)
    daily = OfficialScheduleJob.objects.get(target_date=after)
    assert daily.mapping_id == original.pk
    assert (daily.available_at, daily.retry_until) == (
        MIDNIGHT + timedelta(minutes=5),
        MIDNIGHT + DAY + timedelta(hours=9),
    )
    assert request_official_schedule_recheck(system.admin, plant.pk, during, now=NOW)
    visible = schedule_recheck(plant, during)
    assert visible is not None
    assert visible.mapping_id == selected.pk
    assert visible.pk != hidden.pk
    assert OfficialScheduleSnapshot.objects.filter(pk=old.pk).exists()


def test_override_supersedes_existing_automatic_job_and_revocation_resumes_it(
    site: tuple[System, Plant, EpiasConnectionRevision], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, revision = site
    today = TODAY
    original = automatic(revision, today)
    job = OfficialScheduleJob.objects.create(
        mapping=original,
        target_date=today,
        available_at=NOW,
        retry_until=NOW + DAY,
    )
    selected, lease = paused_in(
        monkeypatch,
        official_schedules,
        "_reject_shared_units",
        lambda: manual(system, plant, today, today + DAY),
        lambda: claim_official_schedule(job.pk, now=NOW),
    )
    assert lease is not None
    job.refresh_from_db()
    expiry = job.lease_expires_at
    assert expiry is not None
    assert claim_official_schedule(job.pk, now=expiry) is None
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    monkeypatch.setattr(timezone, "now", lambda: expiry)
    assert revoke_official_schedule(selected.pk, actor=system.admin)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    assert job.retry_until == NOW + DAY
    assert claim_official_schedule(job.pk, now=expiry) is not None
    assert revoke_official_schedule(original.pk, actor=system.admin)


def test_an_inflight_automatic_reply_cannot_publish_after_manual_override(
    site: tuple[System, Plant, EpiasConnectionRevision], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, revision = site
    target = TODAY - DAY
    original = automatic(revision, target)
    job = OfficialScheduleJob.objects.create(mapping=original, target_date=target, available_at=NOW)

    reconcile_subscriptions(NOW)
    verified, requested = Event(), Event()
    check_units = official_schedules._reject_shared_units

    def wait_for_plan(
        site_plant: Plant,
        units: tuple[OfficialScheduleUnitInput, ...],
        first: date,
        stop: date | None,
    ) -> None:
        check_units(site_plant, units, first, stop)
        verified.set()
        assert requested.wait(timeout=10)

    def override() -> OfficialScheduleMapping:
        try:
            return manual(system, plant, target - DAY, target + DAY)
        finally:
            connections.close_all()

    monkeypatch.setattr(official_schedules, "_reject_shared_units", wait_for_plan)
    with ThreadPoolExecutor(max_workers=1) as pool:
        write = pool.submit(override)

        def complete_request() -> None:
            requested.set()
            assert write.result(timeout=10).plant_id == plant.pk

        monkeypatch.setattr(
            official_schedules, "get_epias_client", lambda: AutomaticCatalog(complete_request)
        )
        assert verified.wait(timeout=10)
        assert not run_official_schedule_job(job.pk, now=NOW)
        assert requested.is_set()
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    assert job.lease_token is None
    assert not OfficialScheduleSnapshot.objects.filter(mapping=original).exists()


def test_bounded_replacement_releases_dates_masked_by_open_manual_mapping(
    site: tuple[System, Plant, EpiasConnectionRevision],
) -> None:
    system, plant, revision = site
    before, during, after = TODAY - 3 * DAY, TODAY - 2 * DAY, TODAY - DAY
    manual(system, plant, before - DAY, None)
    original = automatic(revision, before)
    jobs = [
        OfficialScheduleJob.objects.create(
            mapping=original,
            target_date=day,
            available_at=NOW - DAY,
            retry_until=NOW - DAY,
        )
        for day in (before, during, after)
    ]
    for idx, job in enumerate(jobs):
        remaining = jobs[idx + 1 :]
        jobs[idx] = supersede_official_schedule_job(
            job,
            now=NOW,
            competing=[(PLAN, row.pk) for row in remaining],
            expect_next=(PLAN, remaining[0].pk) if remaining else None,
        )
    manual(system, plant, during, after)
    assert list(
        OfficialScheduleJob.objects.order_by("target_date").values_list("status", flat=True)
    ) == [EpiasJobStatus.SUPERSEDED, EpiasJobStatus.SUPERSEDED, EpiasJobStatus.PENDING]
    assert schedule_progress(plant, before, after).queued == 1
    jobs[-1].refresh_from_db()
    assert jobs[-1].retry_until is None
    assert claim_official_schedule(jobs[-1].pk, now=NOW) is not None
    assert queue_official_schedule_backfill(system.admin, plant.pk, before, during, now=NOW) == 2
