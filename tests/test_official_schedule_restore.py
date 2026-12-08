from datetime import date, timedelta

import pytest

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE
from pyracast.metering.models import (
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_runtime import (
    claim_official_schedule,
    reserve_official_schedule_jobs,
)
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.trash import restore_region, trash_region
from tests.support.domain import NOW
from tests.support.metering import connect
from tests.support.official_schedule_jobs import MIDNIGHT
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
TODAY = NOW.astimezone(TIMEZONE).date()


@pytest.mark.parametrize("target", [TODAY, TODAY - DAY], ids=("daily", "history"))
def test_restored_plant_resumes_the_same_automatic_collection_job(
    monkeypatch: pytest.MonkeyPatch, target: date
) -> None:
    system, plant = make_plant(monkeypatch)
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant, starts_on=TODAY - DAY, ends_before=target + DAY
    )
    enqueue_official_schedule_jobs(NOW)

    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=target)
    deadline = job.retry_until
    assert deadline == (MIDNIGHT.replace(hour=9) if target == TODAY else None)
    pause_ended = NOW - timedelta(seconds=1)
    OfficialScheduleJob.objects.filter(pk=job.pk).update(
        attempts=2, provider_pause_until=pause_ended, dispatched_at=NOW
    )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert claim_official_schedule(job.pk, NOW) is None
    enqueue_official_schedule_jobs(NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED

    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    restored_at = NOW + timedelta(minutes=1)
    enqueue_official_schedule_jobs(restored_at)
    enqueue_official_schedule_jobs(restored_at)
    job.refresh_from_db()

    assert job.status == EpiasJobStatus.PENDING
    assert job.retry_until == deadline
    assert job.available_at == NOW
    assert job.attempts == 2
    assert job.provider_pause_until == pause_ended
    assert job.dispatched_at is None
    if target == TODAY:
        assert reserve_official_schedule_jobs(restored_at) == [job.pk]
    lease = claim_official_schedule(job.pk, restored_at)
    assert lease is not None
    assert lease.job.attempts == 3
    assert OfficialScheduleJob.objects.get(mapping=mapping, target_date=target).pk == job.pk


def test_automatic_seeding_respects_precedence_and_does_not_reopen_terminal_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    revision = EpiasConnectionRevision.objects.get(connection=connect(plant, system.admin))
    automatic = OfficialScheduleMapping.objects.create(
        plant=plant,
        connection_revision=revision,
        verified_revision=revision,
        source=OfficialScheduleSource.EPIAS_PMS,
        plant_eic=revision.eic,
        pms_plant_id=22,
        starts_on=TODAY - 4 * DAY,
    )
    manual = OfficialScheduleMapping.objects.create(
        plant=plant, starts_on=TODAY - 3 * DAY, ends_before=TODAY + 2 * DAY
    )
    discovery, _created = ScheduleDiscoveryJob.objects.update_or_create(
        connection_revision=revision,
        defaults={
            "available_at": NOW,
            "status": EpiasJobStatus.FAILED,
            "last_error": OfficialScheduleDiscoveryError.MAPPING_CHANGED,
        },
    )
    OfficialScheduleSnapshot.objects.create(
        mapping=manual, target_date=TODAY, retrieved_at=NOW - DAY, content_sha256="0" * 64
    )
    changed = OfficialScheduleJob.objects.create(
        mapping=automatic,
        target_date=TODAY - 4 * DAY,
        available_at=NOW,
        status=EpiasJobStatus.SUPERSEDED,
    )
    shadowed = OfficialScheduleJob.objects.create(
        mapping=automatic,
        target_date=TODAY - DAY,
        available_at=NOW,
        status=EpiasJobStatus.SUPERSEDED,
    )
    recheck = OfficialScheduleJob.objects.create(
        mapping=manual,
        target_date=TODAY,
        available_at=NOW,
        recheck_requested_at=NOW,
        status=EpiasJobStatus.SUPERSEDED,
    )
    failed = OfficialScheduleJob.objects.create(
        mapping=manual,
        target_date=TODAY + DAY,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
    )
    enqueue_official_schedule_jobs(NOW)
    for job in (changed, shadowed, recheck, failed):
        expected = job.status
        job.refresh_from_db()
        assert job.status == expected
    assert (
        OfficialScheduleJob.objects.get(mapping=manual, target_date=TODAY - DAY).status
        == EpiasJobStatus.PENDING
    )
    enqueue_official_schedule_jobs(MIDNIGHT)
    failed.refresh_from_db()
    assert failed.status == EpiasJobStatus.FAILED

    discovery.delete()
    enqueue_official_schedule_jobs(NOW)
    changed.refresh_from_db()
    shadowed.refresh_from_db()
    assert changed.status == EpiasJobStatus.PENDING
    assert shadowed.status == EpiasJobStatus.SUPERSEDED
