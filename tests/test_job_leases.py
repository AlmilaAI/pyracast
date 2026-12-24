import uuid
from contextlib import suppress
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.core import mail
from django.core.management import get_commands
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.models import OutboundMail
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LEASE
from pyracast.connections.contracts import ProviderData
from pyracast.epias import EpiasDay, EpiasPlant
from pyracast.forecasts.jobs.claim import Failure, claim, retry
from pyracast.forecasts.jobs.collect import persist_snapshot
from pyracast.forecasts.jobs.ready import pending_job_ids
from pyracast.forecasts.models import CollectionJob, CollectionJobError
from pyracast.metering import jobs as metering_jobs
from pyracast.metering import period_store
from pyracast.metering.jobs import claim_epias_job, expire_meter_jobs, pending_epias_ids
from pyracast.metering.market_priority import METER, due_requirements
from pyracast.metering.models import EpiasCollectionJob, EpiasSnapshot
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.notifications import outbox
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.trash import trash_region
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System, make_system, with_provider_site
from tests.support.invariants import lease_violations
from tests.support.meter_acquisition import install_store, ready_projection
from tests.support.meter_acquisition import run_meter_job as run_epias_job
from tests.support.metering import connected, day_data, foreground_jobs_ready_at
from tests.support.notification_transmission import OpeningBackend, replying
from tests.support.notifications import SLOT, candidates, member_set, ready
from tests.support.outbox import pending_mail_ids

pytestmark = pytest.mark.django_db(transaction=True)

SECOND = timedelta(seconds=1)
EXPIRED = NOW + LEASE + SECOND
# Claims add the monotonic time spent waiting for their locks to the time they were given.
WAITED = timedelta(seconds=30)
UNAVAILABLE = {
    "format": "plain",
    "kind": "unavailable",
    "subject": "Pyracast forecast unavailable",
    "body": "Tomorrow's saved forecast could not be prepared.",
    "prepared_at": NOW.isoformat(),
}


def lease_of(rows: QuerySet[Any]) -> tuple[str, int, uuid.UUID | None]:
    status, attempts, token = rows.values_list("status", "attempts", "lease_token").get()
    return status, attempts, token


def expires_one_lease_after(rows: QuerySet[Any], moment: datetime) -> bool:
    expires = rows.values_list("lease_expires_at", flat=True).get()
    return expires is not None and moment + LEASE <= expires < moment + LEASE + WAITED


def test_two_workers_cannot_both_hold_one_collection_job() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.filter(pk=CollectionJob.objects.get().pk)

    held, refused = behind_open_transaction(
        lambda: claim(job.get().pk, NOW), lambda: claim(job.get().pk, NOW)
    )

    assert held is not None
    assert refused is None
    assert lease_of(job) == ("running", 1, held.token)
    assert expires_one_lease_after(job, NOW)


def test_an_interrupted_collection_job_is_reclaimed_and_its_first_owner_is_ignored() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.filter(pk=CollectionJob.objects.get().pk)
    first = claim(job.get().pk, NOW)
    assert first is not None

    assert pending_job_ids(NOW + LEASE - SECOND) == []
    assert pending_job_ids(EXPIRED) == [first.job_id]
    second = claim(first.job_id, EXPIRED)

    assert second is not None
    assert second.token != first.token
    assert persist_snapshot(first, ProviderData({}, ()), EXPIRED) is None
    retry(first, EXPIRED, Failure(CollectionJobError.PROVIDER_FAILURE))
    assert lease_of(job) == ("running", 2, second.token)
    assert expires_one_lease_after(job, EXPIRED)
    assert lease_violations()["forecasts_collectionjob"] == 0


def epias_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, EpiasCollectionJob, EpiasCollectionJob]:
    system, _, linked = connected(monkeypatch)
    first, second = foreground_jobs_ready_at(linked, NOW)[:2]
    store = install_store(monkeypatch)
    for item in (first, second):
        assert item.requirement_id is not None
        siblings = list(
            due_requirements(NOW)
            .filter(background=False)
            .exclude(pk=item.requirement_id)
            .order_by("available_at", "pk")
        )
        ready_projection(
            store,
            item,
            answer(item),
            NOW,
            competing=[(METER, req.pk) for req in siblings],
            expect_next=(METER, siblings[0].pk),
        )
    return system, first, second


def answer(job: EpiasCollectionJob) -> EpiasDay:
    return day_data(EpiasPlant(**job.provider_plant), job.target_date)


def test_two_workers_cannot_both_hold_one_epias_job(monkeypatch: pytest.MonkeyPatch) -> None:
    _, stored, _ = epias_jobs(monkeypatch)
    job = EpiasCollectionJob.objects.filter(pk=stored.pk)

    held, refused = behind_open_transaction(
        lambda: claim_epias_job(stored.pk, NOW), lambda: claim_epias_job(stored.pk, NOW)
    )

    assert held is not None
    assert refused is None
    assert lease_of(job) == ("running", 1, held.token)
    assert expires_one_lease_after(job, NOW)


def test_an_interrupted_epias_job_is_reclaimed_and_its_first_owner_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, stored, _ = epias_jobs(monkeypatch)
    job = EpiasCollectionJob.objects.filter(pk=stored.pk)
    first = claim_epias_job(stored.pk, NOW)
    assert first is not None

    assert stored.pk not in pending_epias_ids(NOW + LEASE - SECOND)
    assert stored.pk in pending_epias_ids(EXPIRED)
    second = claim_epias_job(stored.pk, EXPIRED)

    assert second is not None
    assert second.token != first.token
    assert not metering_jobs._publish(first, Clock(EXPIRED))
    assert lease_of(job) == ("running", 2, second.token)
    assert expires_one_lease_after(job, EXPIRED)
    assert not EpiasSnapshot.objects.exists()


def test_a_reading_that_cannot_be_written_ends_and_comes_in_once_repaired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, stored, other = epias_jobs(monkeypatch)
    assert metering_jobs.run_epias_job(other.pk, now=NOW)
    job = EpiasCollectionJob.objects.filter(pk=stored.pk)
    written: list[datetime] = []
    write_days = metering_jobs._write_days

    def broken(_job: EpiasCollectionJob, _receipt: object, now: datetime, **_: object) -> None:
        written.append(now)
        raise ValueError("a value nobody foresaw")

    def run_until_ended(at: datetime) -> datetime:
        written.clear()
        for _ in range(30):
            with suppress(ValueError):
                assert not metering_jobs.run_epias_job(stored.pk, now=at)
            if job.get().status != "running":
                break
            at += LEASE + SECOND
        return at

    monkeypatch.setattr(metering_jobs, "_write_days", broken)
    ended_at = run_until_ended(NOW)

    assert len(written) == 5
    assert (job.get().status, job.get().last_error) == ("failed", "attempts_exhausted")
    assert delivery_health(ended_at).alarms["failed_metering"] == 1
    assert not live_work_open(ended_at, market=False)
    assert lease_violations()["metering_epiascollectionjob"] == 0

    expire_meter_jobs(ended_at)
    assert job.get().status == "failed"

    next_day = NOW + timedelta(hours=9)
    expire_meter_jobs(next_day)
    assert stored.pk in pending_epias_ids(next_day)
    ended_at = run_until_ended(next_day)
    assert len(written) == 5
    expire_meter_jobs(ended_at)
    assert job.get().status == "failed"

    monkeypatch.setattr(metering_jobs, "_write_days", write_days)
    repaired = next_day + timedelta(days=1)
    expire_meter_jobs(repaired)
    assert metering_jobs.run_epias_job(stored.pk, now=repaired)
    assert (job.get().status, job.get().last_error) == ("succeeded", "")
    assert EpiasSnapshot.objects.get(job=stored).complete


def test_an_implausible_reading_stays_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    _, stored, _ = epias_jobs(monkeypatch)
    job = EpiasCollectionJob.objects.filter(pk=stored.pk)
    job.update(status="failed", last_error="epias_response_changed", attempt_ended_at=NOW)

    expire_meter_jobs(NOW + timedelta(days=1))

    assert job.get().status == "failed"


def test_waiting_for_a_reading_spends_none_of_the_tries_of_a_lost_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, stored, _ = epias_jobs(monkeypatch)
    job = EpiasCollectionJob.objects.filter(pk=stored.pk)
    at = NOW
    with monkeypatch.context() as patch:
        patch.setattr(period_store, "store", None)
        for _ in range(10):
            assert not metering_jobs.run_epias_job(stored.pk, now=at)
            assert job.get().status == "pending"
            at = job.get().available_at

    assert claim_epias_job(stored.pk, at) is not None

    assert metering_jobs.run_epias_job(stored.pk, now=at + LEASE + SECOND)
    assert job.get().status == "succeeded"


def test_trash_supersedes_the_waiting_and_running_epias_jobs_of_its_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, waiting, running = epias_jobs(monkeypatch)
    lease = claim_epias_job(running.pk, NOW)
    assert lease is not None
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    requested: list[date] = []

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        requested.append(day)
        return day_data(plant, day)

    assert not run_epias_job(waiting.pk, fetch=fetch, now=NOW)
    assert not metering_jobs._publish(lease, Clock(NOW))

    assert requested == []
    assert lease_of(EpiasCollectionJob.objects.filter(pk=waiting.pk)) == ("superseded", 0, None)
    assert lease_of(EpiasCollectionJob.objects.filter(pk=running.pk)) == ("superseded", 1, None)
    assert not EpiasSnapshot.objects.exists()
    assert lease_violations()["metering_epiascollectionjob"] == 0


def test_two_workers_cannot_both_send_one_reminder() -> None:
    delivery = ready()

    held, refused = behind_open_transaction(
        lambda: process_notification(delivery.pk, SLOT),
        lambda: process_notification(delivery.pk, SLOT),
    )

    assert (held, refused) == (True, False)
    assert [list(message.bcc) for message in mail.outbox] == [["default@example.com"]]
    assert lease_of(NotificationDelivery.objects.filter(pk=delivery.pk)) == ("sent", 1, None)


@pytest.mark.parametrize(
    ("marked", "outcome"),
    [
        (False, ("retry", "interrupted_connection", False)),
        (True, ("uncertain", "interrupted_send", True)),
    ],
)
def test_an_interrupted_reminder_is_recovered_by_its_transmit_marker(
    monkeypatch: pytest.MonkeyPatch, marked: bool, outcome: tuple[str, str, bool]
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    delivery = ready()
    token = uuid.uuid4()
    rows = NotificationDelivery.objects.filter(pk=delivery.pk)
    rows.update(
        prepared_message=UNAVAILABLE,
        status="sending",
        attempts=1,
        lease_token=token,
        lease_expires_at=SLOT + LEASE,
        transmit_started_at=SLOT if marked else None,
    )
    later = SLOT + LEASE + timedelta(seconds=1)

    assert pending_notification_ids(SLOT + LEASE - SECOND) == []
    assert pending_notification_ids(later) == [delivery.pk]
    assert not process_notification(delivery.pk, later)

    recovered = rows.get()
    assert (recovered.status, recovered.last_error, recovered.lease_token == token) == outcome
    assert recovered.attempts == 1
    if not marked:
        assert recovered.lease_expires_at is None
        assert recovered.available_at == later
    assert not mail.outbox
    assert lease_violations()["notifications_notificationdelivery"] == 0


def test_a_reminder_narrowed_to_no_recipient_before_its_marker_releases_its_lease() -> None:
    delivery = ready()
    rows = NotificationDelivery.objects.filter(pk=delivery.pk)
    schedule = delivery.schedule
    administrator = schedule.configured_by
    assert administrator is not None

    def replace_recipients() -> None:
        configure_reminders(
            Member(administrator),
            schedule.region.tenant_id,
            schedule.region_id,
            expected_member_set=member_set(schedule.region.tenant_id),
            enabled=True,
            recipients=["replacement@example.com"],
            language="en",
            now=NOW,
        )

    with replying(lambda message: None) as sent:
        OpeningBackend.action = replace_recipients
        try:
            assert not process_notification(delivery.pk, SLOT)
        finally:
            OpeningBackend.action = None

    assert sent == []
    stored = rows.get()
    assert (stored.status, stored.last_error) == ("skipped", "no_recipients")
    assert lease_of(rows) == ("skipped", 1, None)
    assert stored.lease_expires_at is None
    assert stored.transmit_started_at is None
    assert candidates(stored) == []
    assert pending_notification_ids(SLOT + LEASE + SECOND) == []
    assert lease_violations()["notifications_notificationdelivery"] == 0


def outbound_mail() -> OutboundMail:
    system = make_system()
    invite_workspace_member(Member(system.member), system.tenant.pk, "guest@example.com")
    return OutboundMail.objects.get()


def test_two_workers_cannot_both_hold_one_outbound_mail() -> None:
    mail = outbound_mail()
    now = timezone.now()

    held, refused = behind_open_transaction(
        lambda: outbox._claim(mail.pk, now), lambda: outbox._claim(mail.pk, now)
    )

    assert held is not None
    assert refused is None
    stored = OutboundMail.objects.filter(pk=mail.pk)
    assert lease_of(stored) == ("sending", 1, held[1])
    assert stored.get().lease_expires_at == now + LEASE


def test_an_interrupted_outbound_mail_is_released_before_it_is_claimed_again() -> None:
    mail = outbound_mail()
    now = timezone.now()
    first = outbox._claim(mail.pk, now)
    assert first is not None
    later = now + LEASE + timedelta(seconds=1)
    stored = OutboundMail.objects.filter(pk=mail.pk)

    assert pending_mail_ids(now + LEASE - SECOND) == []
    assert pending_mail_ids(later) == [mail.pk]
    assert outbox._claim(mail.pk, later) is None
    assert lease_of(stored) == ("retry", 1, None)
    assert stored.get().last_error == "interrupted_connection"
    assert lease_violations()["notifications_outboundmail"] == 0
    second = outbox._claim(mail.pk, later)

    assert second is not None
    assert second[1] != first[1]
    assert lease_of(stored) == ("sending", 2, second[1])
    assert stored.get().lease_expires_at == later + LEASE


def test_an_outbound_mail_interrupted_after_its_marker_is_uncertain_and_keeps_its_lease() -> None:
    mail = outbound_mail()
    now = timezone.now()
    first = outbox._claim(mail.pk, now)
    assert first is not None
    stored = OutboundMail.objects.filter(pk=mail.pk)
    stored.update(transmit_started_at=now)
    later = now + LEASE + timedelta(seconds=1)

    assert pending_mail_ids(later) == [mail.pk]
    assert outbox._claim(mail.pk, later) is None
    assert lease_of(stored) == ("uncertain", 1, first[1])
    assert stored.get().last_error == "interrupted_send"
    assert lease_violations()["notifications_outboundmail"] == 0
    assert pending_mail_ids(later) == []
    assert outbox._claim(mail.pk, later) is None
    assert lease_of(stored) == ("uncertain", 1, first[1])


def test_the_background_commands_keep_their_names() -> None:
    assert {"worker", "dispatch", "check_delivery_health"} <= set(get_commands())
