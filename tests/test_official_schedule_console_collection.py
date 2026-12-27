from collections.abc import Callable
from datetime import timedelta
from re import search
from uuid import uuid4

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from django.utils.dateformat import format as format_date

from pyracast.epias import EpiasError
from pyracast.metering.market_priority import PLAN
from pyracast.metering.models import (
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    MarketAccount,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_runtime import (
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
    retry_missed_official_schedules,
)
from pyracast.metering.official_schedules import configure_official_schedule
from pyracast.plants.approval import decide_review
from pyracast.plants.models import Plant
from tests.support.api import expired_admin, verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import NOW, System
from tests.support.job_states import (
    await_official_schedule_publication,
    supersede_official_schedule_job,
)
from tests.support.meter_periods import seed_activation
from tests.support.metering import connect
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_dispatch import reserve_official_schedule_jobs
from tests.support.official_schedule_jobs import (
    EVENING,
    MIDNIGHT,
    MOVED_UNIT,
    TODAY,
    UNIT,
    JobProvider,
    manual_mapping,
)
from tests.support.official_schedule_jobs import setup as setup
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("status", [EpiasJobStatus.PENDING, EpiasJobStatus.FAILED])
def test_the_console_counts_and_offers_retry_only_from_the_delivery_day(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    status: EpiasJobStatus,
) -> None:
    system, plant, _ = setup
    mapping = manual_mapping(system, plant)
    delivery_day = TODAY + DAY
    jobs = OfficialScheduleJob.objects.filter(mapping=mapping, target_date=delivery_day)
    if status == EpiasJobStatus.FAILED:
        jobs.create(
            mapping=mapping,
            target_date=delivery_day,
            available_at=EVENING,
            status=EpiasJobStatus.FAILED,
            last_error=EpiasJobError.PROVIDER_FAILURE,
            retry_until=MIDNIGHT + timedelta(days=1, hours=9),
            attempts=1,
        )
    else:
        assert status == EpiasJobStatus.PENDING
        jobs.create(
            mapping=mapping,
            target_date=delivery_day,
            available_at=EVENING,
            last_error=EpiasJobError.PROVIDER_FAILURE,
            retry_until=MIDNIGHT + timedelta(days=1, hours=9),
            attempts=1,
        )
    client, operator = verified_admin()
    plan_url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    overview_url = reverse("admin:index")
    first = format_date(mapping.starts_on, "j M Y")
    label = format_date(delivery_day, "j M Y")
    before = jobs.values().get()

    monkeypatch.setattr(timezone, "now", lambda: EVENING)
    evening_plan = client.get(plan_url).content.decode()
    evening_overview = client.get(overview_url).content.decode()
    assert f"Received 0 of 7 days since {first}." in evening_plan
    assert "Plans not received" not in evening_plan
    assert "Plant schedule (KGÜP)" not in evening_overview
    assert retry_missed_official_schedules(operator, plant.pk, now=EVENING) == 0
    assert jobs.values().get() == before

    monkeypatch.setattr(timezone, "now", lambda: MIDNIGHT)
    midnight_plan = client.get(plan_url).content.decode()
    midnight_overview = client.get(overview_url).content.decode()
    assert f"Received 0 of 8 days since {first}." in midnight_plan
    if status == EpiasJobStatus.FAILED:
        assert f"Could not collect the plan: {label}" in midnight_plan
        assert "Plant schedule (KGÜP)" in midnight_overview
        assert f'href="{plan_url}#missed-title">Try 1 day again' in midnight_overview
        assert "Try 1 day again" in midnight_plan
    else:
        assert "Plans not received" not in midnight_plan
        assert "Plant schedule (KGÜP)" not in midnight_overview


def test_a_held_delivery_day_needs_mapping_review_instead_of_retry(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = setup
    delivery_day = TODAY + DAY
    mapping = automatic_mapping(system, plant, delivery_day, NOW, unit=UNIT)
    revision = mapping.connection_revision
    assert revision is not None
    ScheduleDiscoveryJob.objects.create(
        connection_revision=revision,
        status=EpiasJobStatus.FAILED,
        last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
        available_at=NOW,
    )
    jobs = OfficialScheduleJob.objects.filter(mapping=mapping, target_date=delivery_day)
    jobs.create(
        mapping=mapping,
        target_date=delivery_day,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
        retry_until=MIDNIGHT + timedelta(days=1, hours=9),
    )
    before = jobs.values().get()
    monkeypatch.setattr(timezone, "now", lambda: MIDNIGHT)
    client, operator = verified_admin()
    plan_url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    page = client.get(plan_url).content.decode()
    assert "Review mapping" in page
    assert "Plans not received" not in page
    assert retry_missed_official_schedules(operator, plant.pk, now=MIDNIGHT) == 0
    assert jobs.values().get() == before


@pytest.mark.parametrize(
    ("received", "failed_today", "show_progress", "review"),
    [
        (6, False, True, False),
        (10, False, False, False),
        (6, True, True, False),
        (9, True, False, False),
        (6, False, False, True),
    ],
    ids=["waiting", "complete", "waiting-with-missed-today", "settled", "mapping-review"],
)
def test_past_plan_coverage_shows_progress_only_while_collection_can_continue(
    setup: tuple[System, Plant, JobProvider],
    received: int,
    failed_today: bool,
    show_progress: bool,
    review: bool,
) -> None:
    system, plant, _ = setup
    first = TODAY - 9 * DAY
    mapping = automatic_mapping(system, plant, first, NOW)
    for offset in range(received):
        stored_snapshot(mapping, first + offset * DAY, NOW)
    if received == 6:
        for offset in (6, 7):
            OfficialScheduleJob.objects.create(
                mapping=mapping, target_date=first + offset * DAY, available_at=NOW
            )
    if review:
        revision = mapping.connection_revision
        assert revision is not None
        ScheduleDiscoveryJob.objects.create(
            connection_revision=revision,
            status=EpiasJobStatus.FAILED,
            last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
            available_at=NOW,
        )
    if failed_today:
        OfficialScheduleJob.objects.create(
            mapping=mapping,
            target_date=TODAY,
            status=EpiasJobStatus.FAILED,
            available_at=NOW,
        )

    client, _ = verified_admin()
    response = client.get(reverse("admin:workspace_official_schedules", args=(system.region.pk,)))
    assert response.status_code == 200
    page = response.content.decode()
    past_plans = page.split("Past plans</h2>", 1)[1].split("</section>", 1)[0]
    first_label = format_date(first, "j M Y")
    if received == 10:
        assert f"All 10 days since {first_label} received." in past_plans
    else:
        assert f"Received {received} of 10 days since {first_label}." in past_plans
    progress = search(r"<progress\b[^>]*>", past_plans)
    if show_progress:
        assert progress is not None
        assert 'value="6"' in progress[0]
        assert 'max="10"' in progress[0]
        assert 'aria-label="Plans received"' in progress[0]
        description = search(r'aria-describedby="([^"]+)"', progress[0])
        assert description is not None
        assert past_plans.index(f'id="{description[1]}"') < progress.start()
    else:
        assert progress is None
    assert ("Collection continues in the background." in past_plans) == show_progress
    if failed_today:
        label = format_date(TODAY, "j M Y")
        assert "Plans not received" in page
        assert f"Could not collect the plan: {label}" in page
        assert label not in past_plans


def test_coverage_excludes_days_on_a_replaced_connection_revision(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    first = TODAY - 9 * DAY
    old = automatic_mapping(system, plant, first, NOW)
    revision = old.connection_revision
    assert revision is not None
    meter = revision.connection
    meter.revision += 1
    meter.provider_plant_id += 1
    meter.save(update_fields=("revision", "provider_plant_id"))
    seed_activation(meter, NOW, code_run_start=revision.code_run_start)
    current_first = first + 2 * DAY
    old.ends_before = current_first
    old.save(update_fields=("ends_before",))
    stored_snapshot(old, first, NOW)
    configure_official_schedule(
        plant.pk, actor=system.admin, starts_on=current_first, ends_before=None, units=(UNIT,)
    )

    client, _ = verified_admin()
    response = client.get(reverse("admin:workspace_official_schedules", args=(system.region.pk,)))
    assert response.status_code == 200
    first_label = format_date(current_first, "j M Y")
    assert f"Received 0 of 8 days since {first_label}." in response.content.decode()


def test_coverage_limits_collection_to_366_days_through_today(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    automatic_mapping(system, plant, TODAY - 400 * DAY, NOW)

    client, _ = verified_admin()
    response = client.get(reverse("admin:workspace_official_schedules", args=(system.region.pk,)))
    assert response.status_code == 200
    first_label = format_date(TODAY - 365 * DAY, "j M Y")
    assert f"Received 0 of 366 days since {first_label}." in response.content.decode()


def test_permanent_daily_failure_returns_three_times_then_stays_final(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    enqueue_official_schedule_jobs(NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
    provider.error = EpiasError("epias_request_failed", retryable=False, http_status=400)
    for count in (1, 2, 3):
        assert not run_official_schedule_job(job.pk, now=job.available_at)
        job.refresh_from_db()
        assert (job.status, job.attempts, job.automatic_returns) == (
            EpiasJobStatus.PENDING,
            2,
            count,
        )
    assert not run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    final = job.available_at
    for current in (final, final + DAY, final + 2 * DAY):
        enqueue_official_schedule_jobs(current)
        assert not run_official_schedule_job(job.pk, now=current)
        job.refresh_from_db()
        assert (job.status, job.attempts, job.automatic_returns) == (EpiasJobStatus.FAILED, 3, 3)
    assert provider.requests == [TODAY] * 4


def test_the_plan_page_counts_a_return_as_waiting_and_links_to_the_waiting_steps(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    final_day = TODAY - 2 * DAY
    mapping = automatic_mapping(system, plant, final_day, NOW, provider_plant_id=22, unit=UNIT)
    stored_snapshot(mapping, TODAY, NOW)
    returning = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=day, available_at=NOW, attempts=2
    )
    OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=final_day,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
    )
    provider.error = EpiasError("epias_request_failed", http_status=503)
    assert not run_official_schedule_job(returning.pk, now=NOW)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    page = client.get(url).content.decode()
    assert format_date(day, "j M Y") not in page
    assert f"Could not collect the plan: {format_date(final_day, 'j M Y')}" in page
    assert "Try 1 day again" in page
    assert "Received 1 of 3 days" in page
    assert "Collection continues in the background." in page
    assert "These days are not tried again automatically." in page
    assert 'id="basis-title"' in page
    assert 'id="missed-title"' in page


def test_retry_restores_missed_days_and_keeps_daily_priority_and_provider_pause(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    provider.known_units = (UNIT, MOVED_UNIT)
    mapping = manual_mapping(system, plant)
    yesterday = TODAY - DAY
    queue_official_schedule_backfill(system.admin, plant.pk, yesterday, yesterday, now=NOW)
    history = OfficialScheduleJob.objects.get(mapping=mapping, target_date=yesterday)
    OfficialScheduleJob.objects.filter(pk=history.pk).update(automatic_returns=3)
    provider.available_hours = 0
    for _ in range(3):
        assert not run_official_schedule_job(history.pk, now=history.available_at)
        history.refresh_from_db()
    assert (history.status, history.attempts) == (EpiasJobStatus.AWAITING_PUBLICATION, 3)

    current = history.available_at + timedelta(minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: current)
    enqueue_official_schedule_jobs(current)
    daily = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
    OfficialScheduleJob.objects.filter(pk=daily.pk).update(automatic_returns=3)
    deadline = daily.retry_until
    assert deadline is not None
    assert deadline > current
    provider.error = EpiasError("epias_request_failed", retryable=False, http_status=400)
    assert not run_official_schedule_job(daily.pk, now=current)
    daily.refresh_from_db()
    assert (daily.status, daily.attempts) == (EpiasJobStatus.FAILED, 1)
    pause_until = current + timedelta(minutes=2)
    daily.provider_pause_until = pause_until
    daily.dispatched_at = current
    daily.save(update_fields=("provider_pause_until", "dispatched_at"))

    archived_day = TODAY - 5 * DAY
    stored_snapshot(mapping, archived_day, NOW)
    archived = OfficialScheduleJob.objects.get(mapping=mapping, target_date=archived_day)
    archived.status = EpiasJobStatus.FAILED
    archived.save(update_fields=("status",))
    pending = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY - 3 * DAY)
    running = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY - 2 * DAY)
    running.status = EpiasJobStatus.RUNNING
    running.lease_token = uuid4()
    running.lease_expires_at = current + timedelta(minutes=1)
    running.save(update_fields=("status", "lease_token", "lease_expires_at"))
    other_mapping = manual_mapping(system, sibling_plant(system), MOVED_UNIT)
    other = OfficialScheduleJob.objects.create(
        mapping=other_mapping,
        target_date=yesterday,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
    )
    MarketAccount.objects.update(
        provider_pause_until=pause_until,
        kind="collect_first_kgup",
        work_id=running.pk,
        lease_token=running.lease_token,
        lease_expires_at=running.lease_expires_at,
    )
    untouched = OfficialScheduleJob.objects.filter(
        pk__in=(archived.pk, pending.pk, running.pk, other.pk)
    )
    original = list(untouched.order_by("pk").values())

    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    page = client.get(url).content.decode()
    assert "Plans not received" in page
    failure = f"Could not collect the plan: {format_date(TODAY, 'j M Y')}"
    unpublished = f"EPİAŞ did not publish a complete plan: {format_date(yesterday, 'j M Y')}"
    assert page.index(failure) < page.index(unpublished)
    assert "These days are not tried again automatically." in page
    assert "Try 2 days again" in page

    retried = client.post(url, {"action": "retry"}, follow=True)
    assert retried.redirect_chain == [(url, 302)]
    assert b"2 days will be tried again." in retried.content
    for job in (daily, history):
        job.refresh_from_db()
        assert (job.status, job.attempts, job.last_error) == (EpiasJobStatus.PENDING, 0, "")
        assert job.automatic_returns == 3
        assert job.dispatched_at is None
        assert job.available_at == current
    assert daily.retry_until == deadline
    assert daily.provider_pause_until == pause_until
    assert history.retry_until is None
    assert list(untouched.order_by("pk").values()) == original
    stale = client.post(url, {"action": "retry"}, follow=True)
    assert stale.redirect_chain == [(url, 302)]
    assert b"No day is waiting to be tried again." in stale.content

    provider.error = None
    provider.available_hours = 24
    assert reserve_official_schedule_jobs(current) == []
    assert reserve_official_schedule_jobs(current + timedelta(minutes=1)) == []
    assert reserve_official_schedule_jobs(pause_until) == [daily.pk]
    assert run_official_schedule_job(daily.pk, now=pause_until)
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=TODAY).exists()


@pytest.mark.parametrize(
    ("reason", "retryable"),
    [
        (OfficialScheduleDiscoveryError.MAPPING_CHANGED, False),
        (OfficialScheduleDiscoveryError.UNMATCHED, True),
    ],
)
def test_retry_follows_the_mapping_for_the_missed_day(
    setup: tuple[System, Plant, JobProvider],
    reason: OfficialScheduleDiscoveryError,
    retryable: bool,
) -> None:
    system, plant, _ = setup
    yesterday = TODAY - DAY
    revision: EpiasConnectionRevision | None
    if retryable:
        meter = connect(plant, system.admin)
        revision = EpiasConnectionRevision.objects.get(connection=meter, revision=meter.revision)
        mapping = configure_official_schedule(
            plant.pk, actor=system.admin, starts_on=yesterday, ends_before=TODAY, units=(UNIT,)
        )
    else:
        mapping = automatic_mapping(system, plant, yesterday, NOW)
        revision = mapping.connection_revision
    assert revision is not None
    ScheduleDiscoveryJob.objects.update_or_create(
        connection_revision=revision,
        defaults={"last_error": reason, "status": EpiasJobStatus.FAILED, "available_at": NOW},
    )
    job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=yesterday,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
        attempts=1,
        available_at=NOW,
        retry_until=NOW,
    )

    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    page = client.get(url).content
    assert (b"Review mapping" in page) == (not retryable)
    assert (b"Plans not received" in page) == retryable
    retried = client.post(url, {"action": "retry"}, follow=True)
    assert retried.redirect_chain == [(url, 302)]
    job.refresh_from_db()
    if retryable:
        assert b"1 day will be tried again." in retried.content
        assert (job.status, job.attempts, job.retry_until) == (EpiasJobStatus.PENDING, 0, None)
        manual_url = f"{url}?advanced=1&mapping=manual"
        assert f'href="{url}?advanced=1&amp;mapping=manual#catalog-title"'.encode() in page
        assert b"Enter a unit manually" in page
        assert b"Verify and save mapping" in client.get(manual_url).content
        saved = client.post(
            manual_url,
            {
                "action": "map",
                "starts_on": TODAY.isoformat(),
                "organization_id": UNIT.organization_id,
                "uevcb_id": UNIT.uevcb_id,
                "uevcb_eic": UNIT.uevcb_eic,
            },
        )
        assert saved.status_code == 302
        assert OfficialScheduleMapping.objects.filter(plant=plant, starts_on=TODAY).exists()
    else:
        assert b"No day is waiting to be tried again." in retried.content
        assert (job.status, job.attempts, job.retry_until) == (EpiasJobStatus.FAILED, 1, NOW)


def test_retry_requires_a_recent_operator_proof(setup: tuple[System, Plant, JobProvider]) -> None:
    system, plant, _ = setup
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - DAY,
        status=EpiasJobStatus.FAILED,
        attempts=1,
        available_at=NOW,
    )
    client, _ = expired_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    assert client.post(url, {"action": "retry"}).status_code == 403
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.FAILED, 1)


def test_coverage_is_hidden_for_a_mapping_that_ended_before_the_collection_window(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY - 400 * DAY,
        ends_before=TODAY - 366 * DAY,
        units=(UNIT,),
    )
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    response = client.get(url)
    assert response.status_code == 200
    assert b"Collection is available for previously verified dates." in response.content
    assert b'id="plans-received"' not in response.content
    assert b"<progress" not in response.content


def test_coverage_starts_on_the_first_collectable_day_in_the_window(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY - 400 * DAY,
        ends_before=TODAY - 366 * DAY,
        units=(UNIT,),
    )
    first = TODAY - 9 * DAY
    automatic_mapping(system, plant, first, NOW)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    assert f"Received 0 of 10 days since {format_date(first, 'j M Y')}." in (
        client.get(url).content.decode()
    )


def test_coverage_and_missed_days_agree_when_a_job_fails_during_the_request(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    mapping = configure_official_schedule(
        plant.pk, actor=system.admin, starts_on=TODAY, ends_before=None, units=(UNIT,)
    )
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=TODAY, available_at=NOW)
    updated = False

    def fail_job_after_read(
        execute: Callable[[str, object, bool, dict[str, object]], object],
        sql: str,
        params: object,
        many: bool,
        context: dict[str, object],
    ) -> object:
        nonlocal updated
        result = execute(sql, params, many, context)
        if not updated and sql.startswith("SELECT") and f'FROM "{job._meta.db_table}"' in sql:
            updated = True
            OfficialScheduleJob.objects.filter(pk=job.pk).update(status=EpiasJobStatus.FAILED)
        return result

    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    with connection.execute_wrapper(fail_job_after_read):
        html = client.get(url).content.decode()
    assert updated
    assert "Plans not received" not in html
    assert "<progress" in html

    html = client.get(url).content.decode()
    assert "Try 1 day again" in html
    assert "<progress" not in html


def test_missed_dates_show_five_per_reason_and_retry_all_days(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    mapping = automatic_mapping(system, plant, TODAY - 20 * DAY, NOW)
    failed = tuple(TODAY - offset * DAY for offset in range(7))
    unpublished = tuple(TODAY - (offset + 7) * DAY for offset in range(6))
    OfficialScheduleJob.objects.bulk_create(
        OfficialScheduleJob(
            mapping=mapping,
            target_date=day,
            available_at=NOW,
            status=EpiasJobStatus.FAILED,
        )
        for day in failed
    )
    unpub_jobs = OfficialScheduleJob.objects.bulk_create(
        OfficialScheduleJob(
            mapping=mapping,
            target_date=day,
            available_at=NOW - timedelta(hours=2),
        )
        for day in unpublished
    )
    for idx, unpub_job in enumerate(unpub_jobs):
        pending_rest = unpub_jobs[idx + 1 :]
        await_official_schedule_publication(
            unpub_job,
            now=NOW,
            partial=False,
            competing=[(PLAN, row.pk) for row in pending_rest],
            expect_next=(PLAN, pending_rest[0].pk) if pending_rest else None,
        )
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    html = client.get(url).content.decode()
    for days, remaining in ((failed, 2), (unpublished, 1)):
        listed = ", ".join(format_date(day, "j M Y") for day in days[:5])
        assert f"{listed} and {remaining} more" in html
    assert "Try 13 days again" in html
    response = client.post(url, {"action": "retry"}, follow=True)
    assert b"13 days will be tried again." in response.content
    assert (
        OfficialScheduleJob.objects.filter(mapping=mapping, status=EpiasJobStatus.PENDING).count()
        == 13
    )


@pytest.mark.parametrize(
    ("status", "reason", "waiting"),
    [
        (EpiasJobStatus.FAILED, OfficialScheduleDiscoveryError.MAPPING_CHANGED, False),
        (EpiasJobStatus.SUPERSEDED, OfficialScheduleDiscoveryError.MAPPING_CHANGED, False),
        (EpiasJobStatus.SUPERSEDED, OfficialScheduleDiscoveryError.UNMATCHED, True),
    ],
)
def test_an_older_day_with_a_manual_mapping_today_shows_progress_only_if_it_can_resume(
    setup: tuple[System, Plant, JobProvider],
    status: EpiasJobStatus,
    reason: OfficialScheduleDiscoveryError,
    waiting: bool,
) -> None:
    system, plant, _ = setup
    automatic = automatic_mapping(system, plant, TODAY - DAY, NOW)
    manual = configure_official_schedule(
        plant.pk, actor=system.admin, starts_on=TODAY, ends_before=None, units=(UNIT,)
    )
    stored_snapshot(manual, TODAY, NOW)
    revision = automatic.connection_revision
    assert revision is not None
    ScheduleDiscoveryJob.objects.update_or_create(
        connection_revision=revision,
        defaults={
            "status": EpiasJobStatus.FAILED,
            "last_error": reason,
            "available_at": NOW,
        },
    )
    if status == EpiasJobStatus.FAILED:
        OfficialScheduleJob.objects.create(
            mapping=automatic,
            target_date=TODAY - DAY,
            status=EpiasJobStatus.FAILED,
            available_at=NOW,
            retry_until=NOW + DAY,
        )
    else:
        assert status == EpiasJobStatus.SUPERSEDED
        sup_job = OfficialScheduleJob.objects.create(
            mapping=automatic,
            target_date=TODAY - DAY,
            available_at=NOW,
            retry_until=NOW + DAY,
        )
        if reason == OfficialScheduleDiscoveryError.UNMATCHED:
            assert decide_review(system.admin, plant.region_id, "suspend", reason="Supersede")
            supersede_official_schedule_job(sup_job, now=NOW, competing=(), expect_next=None)
            approve_region(system.admin, plant.region_id, NOW, verified_market_code=False)
        else:
            supersede_official_schedule_job(sup_job, now=NOW, competing=(), expect_next=None)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    html = client.get(url).content.decode()
    assert f"Received 1 of 2 days since {format_date(TODAY - DAY, 'j M Y')}." in html
    assert ("<progress" in html) == waiting
    assert ("Collection continues in the background." in html) == waiting
    assert "Plans not received" not in html
    assert ("<h3>Market unit</h3>" in html) == (not waiting)
    assert ("The market unit needs review." in html) == (not waiting)
    assert ("Review mapping" in html) == (not waiting)
    assert (f'href="{url}?advanced=1#catalog-title"' in html) == (not waiting)
    assert ("Advanced options" in html) == waiting


@pytest.mark.parametrize(
    ("offset", "resolution"),
    [(-1, "manual"), (-1, "stored"), (1, "stored")],
    ids=["manual-override", "stored-past-day", "stored-on-delivery-day"],
)
def test_mapping_review_disappears_when_a_held_day_is_resolved(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    offset: int,
    resolution: str,
) -> None:
    system, plant, _ = setup
    held_day = TODAY + offset * DAY
    automatic = automatic_mapping(system, plant, held_day, NOW)
    configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=TODAY + DAY if offset > 0 else None,
        units=(UNIT,),
    )
    revision_id = automatic.connection_revision_id
    assert revision_id is not None
    ScheduleDiscoveryJob.objects.create(
        connection_revision_id=revision_id,
        status=EpiasJobStatus.FAILED,
        last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
        available_at=NOW,
    )
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    if offset > 0:
        assert "Review mapping" not in client.get(url).content.decode()
        monkeypatch.setattr(timezone, "now", lambda: MIDNIGHT)
    html = client.get(url).content.decode()
    assert "Review mapping" in html
    assert "<progress" not in html

    if resolution == "manual":
        configure_official_schedule(
            plant.pk, actor=system.admin, starts_on=held_day, ends_before=TODAY, units=(UNIT,)
        )
    else:
        stored_snapshot(automatic, held_day, timezone.now())
        if offset > 0:
            assert "Review mapping" in client.get(url).content.decode()
            monkeypatch.setattr(timezone, "now", lambda: MIDNIGHT + DAY)
            configure_official_schedule(
                plant.pk,
                actor=system.admin,
                starts_on=held_day + DAY,
                ends_before=None,
                units=(UNIT,),
            )
    html = client.get(url).content.decode()
    assert "Review mapping" not in html
    assert "Advanced options" in html
    assert "<progress" in html


def test_range_errors_do_not_link_to_hidden_fields_when_collection_is_unavailable(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, _, _ = setup
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    response = client.get(url, {"first": TODAY.isoformat()})
    assert response.status_code == 200
    assert b"Through: This field is required." in response.content
    assert b'href="#id_last"' not in response.content
    assert b"Fetch missing days" not in response.content
    assert b'href="' + url.encode() + b'#history-title"' in response.content
    assert b'id="history-title" tabindex="-1">Action needed' in client.get(url).content


def test_withheld_days_settle_without_alarms_show_received_and_allow_recheck(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    from django.test import Client

    from pyracast.metering.official_schedule_status import (
        latest_schedule_archive,
        schedule_collection_facts,
        schedule_progress,
        schedule_steps,
        unconfirmed_plan_days,
    )

    system, plant, provider = setup
    provider.known_units = (UNIT, MOVED_UNIT)
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=provider.known_units,
        client=provider,
    )
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=TODAY, available_at=NOW)
    assert run_official_schedule_job(job.pk, now=NOW)
    coverage = schedule_collection_facts(plant, TODAY).coverage
    assert coverage is not None
    assert coverage.received == coverage.expected == 1
    assert coverage.withheld == 1
    assert coverage.waiting == 0
    progress = schedule_progress(plant, TODAY, TODAY)
    assert (progress.archived, progress.withheld, progress.missing) == (0, 1, 0)
    assert latest_schedule_archive(plant) is None
    assert not unconfirmed_plan_days(plant)
    steps = schedule_steps([plant.pk], NOW)[plant.pk]
    assert not (steps.basis)
    assert not (steps.review)
    assert not (steps.missed)
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    member = Client()
    member.force_login(system.member)
    assert member.get(url).status_code == 302
    client, _ = verified_admin()
    assert "Plant schedule (KGÜP)" not in client.get(reverse("admin:index")).content.decode()
    day = TODAY.isoformat()
    for language, notice, label in (
        ("en", "1 saved day has no usable total", "Saved days without a usable total"),
        (
            "tr",
            "1 kay\u0131tl\u0131 günün kullan\u0131labilir toplam\u0131 yok",
            "Kullan\u0131labilir toplam\u0131 olmayan kay\u0131tl\u0131 günler",
        ),
    ):
        headers = {"Accept-Language": language}
        primary = client.get(url, headers=headers).content.decode()
        assert notice in primary
        assert 'id="plans-received"' in primary
        advanced = client.get(
            url, {"advanced": "1", "first": day, "last": day}, headers=headers
        ).content.decode()
        assert label in advanced
        assert 'id="recheck-title"' in advanced
    assert client.post(url, {"action": "recheck", "day": day}).status_code == 302
    job.refresh_from_db()
    assert job.recheck_requested_at == NOW
