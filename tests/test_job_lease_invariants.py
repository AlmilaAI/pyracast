import uuid
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest
from django.core.mail import EmailMessage
from django.db import IntegrityError, models, transaction

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.models import Membership, OutboundMail
from pyracast.background import deadlines
from pyracast.epias import EpiasDay, EpiasError, EpiasPlant
from pyracast.metering.acquisition import expire_requirements
from pyracast.metering.jobs import pending_epias_ids
from pyracast.metering.models import DirectoryRefresh, EpiasCollectionJob, MeterRequirement
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.trash import trash_region
from tests.support.domain import NOW, make_system
from tests.support.invariants import lease_violations
from tests.support.meter_acquisition import claim_market_job as claim_epias_job
from tests.support.meter_acquisition import run_meter_job as run_epias_job
from tests.support.metering import connected, day_data, disconnect, foreground_jobs_ready_at
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, ready

pytestmark = pytest.mark.django_db(transaction=True)

CLEAN = dict.fromkeys(
    (
        "forecasts_collectionjob",
        "metering_epiascollectionjob",
        "metering_directoryrefresh",
        "plants_calibrationrun",
        "plants_productionimportjob",
        "notifications_notificationdelivery",
        "notifications_outboundmail",
    ),
    0,
)
EXPIRED = NOW + deadlines.LEASE + timedelta(seconds=1)
UNAVAILABLE = {
    "format": "plain",
    "kind": "unavailable",
    "subject": "Pyracast forecast unavailable",
    "body": "Tomorrow's saved forecast could not be prepared.",
    "prepared_at": NOW.isoformat(),
}


def _directory_refresh(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return DirectoryRefresh.objects.create(scope="realtime", requested_at=NOW, available_at=NOW)


def _epias_job(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    return job


def _public_check(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    connected(monkeypatch)
    return MeterRequirement.objects.earliest("pk")


def _delivery(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return _prepared(ready())


def _outbound_mail(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system = make_system()
    invite_workspace_member(Member(system.member), system.tenant.pk, "guest@example.com")
    return OutboundMail.objects.get()


def _prepared(delivery: NotificationDelivery) -> NotificationDelivery:
    NotificationDelivery.objects.filter(pk=delivery.pk).update(prepared_message=UNAVAILABLE)
    return delivery


ROWS: list[tuple[Callable[[pytest.MonkeyPatch], models.Model], str, str]] = [
    (_directory_refresh, "running", "directoryrefresh_lease_chk"),
    (_epias_job, "running", "epiascollectionjob_lease_chk"),
    (_public_check, "running", "meterrequirement_lease_chk"),
    (_delivery, "sending", "notificationdelivery_lease_chk"),
    (_outbound_mail, "sending", "outboundmail_lease_chk"),
]
LEASE: dict[str, Any] = {"lease_token": uuid.uuid4(), "lease_expires_at": NOW}


@pytest.mark.parametrize(("row", "leased", "constraint"), ROWS)
@pytest.mark.parametrize(
    "write",
    [
        "leased_without_lease",
        "leased_without_expiry",
        "leased_without_token",
        "idle_with_lease",
        "idle_with_token",
    ],
)
def test_lease_columns_agree_with_the_status_on_every_raw_write(
    row: Callable[[pytest.MonkeyPatch], models.Model],
    leased: str,
    constraint: str,
    write: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = row(monkeypatch)
    writes: dict[str, dict[str, Any]] = {
        "leased_without_lease": {"status": leased},
        "leased_without_expiry": {"status": leased, "lease_token": uuid.uuid4()},
        "leased_without_token": {"status": leased, "lease_expires_at": NOW},
        "idle_with_lease": LEASE,
        "idle_with_token": {"lease_token": uuid.uuid4()},
    }
    values = writes[write]
    rows = type(stored)._default_manager.filter(pk=stored.pk)

    with pytest.raises(IntegrityError, match=constraint), transaction.atomic():
        rows.update(**values)

    rows.update(status=leased, **LEASE)
    assert lease_violations() == CLEAN


def test_an_uncertain_delivery_keeps_or_drops_its_whole_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = NotificationDelivery.objects.filter(pk=_prepared(ready()).pk)
    rows.update(status="uncertain", **LEASE)
    rows.update(lease_token=None, lease_expires_at=None)
    with (
        pytest.raises(IntegrityError, match="notificationdelivery_lease_chk"),
        transaction.atomic(),
    ):
        rows.update(lease_token=uuid.uuid4())
    assert lease_violations() == CLEAN


def test_metering_lease_writers_keep_the_lease_with_the_running_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    first, second, third, fourth = foreground_jobs_ready_at(linked, NOW)[:4]

    def fail(provider: EpiasPlant, day: date) -> EpiasDay:
        raise EpiasError("provider down")

    assert run_epias_job(first.pk, fetch=day_data, now=NOW)
    assert not run_epias_job(second.pk, fetch=fail, now=NOW)
    assert lease_violations() == CLEAN
    assert claim_epias_job(third.pk, NOW) is not None
    assert third.requirement_id is not None
    MeterRequirement.objects.filter(pk=third.requirement_id).update(retry_until=EXPIRED)
    expire_requirements(EXPIRED)
    assert third.pk not in pending_epias_ids(EXPIRED)
    third.refresh_from_db()
    assert third.requirement
    assert third.requirement.status == "failed"
    assert lease_violations() == CLEAN

    assert claim_epias_job(fourth.pk, EXPIRED) is not None
    disconnect(plant, system.admin)
    fourth.refresh_from_db()
    assert fourth.status == "superseded"
    assert lease_violations() == CLEAN


def _sent(message: EmailMessage) -> None:
    return None


def _interrupted(message: EmailMessage) -> None:
    raise ConnectionError("interrupted")


@pytest.mark.parametrize(("reply", "outcome"), [(_sent, "sent"), (_interrupted, "uncertain")])
def test_notification_lease_writers_keep_the_lease_with_the_sending_status(
    reply: Callable[[EmailMessage], None], outcome: str
) -> None:
    delivery = ready()
    with replying(reply):
        process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == outcome
    assert lease_violations() == CLEAN


def test_trash_releases_the_lease_of_a_sending_delivery() -> None:
    delivery = _prepared(ready())
    NotificationDelivery.objects.filter(pk=delivery.pk).update(status="sending", **LEASE)
    region = delivery.schedule.region
    admin = Membership.objects.get(tenant_id=region.tenant_id).user
    trash_region(Member(admin), region.tenant_id, region.pk)
    delivery.refresh_from_db()
    assert delivery.status == "cancelled"
    assert lease_violations() == CLEAN
