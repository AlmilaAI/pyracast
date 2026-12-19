from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts import support
from pyracast.accounts.authorization import Platform, platform_accounts
from pyracast.accounts.models import Membership, SupportClosing, Tenant
from pyracast.epias import EpiasClient
from pyracast.metering.code_state import plant_code_state
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.metering.status import get_epias_status
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.regions.models import Region
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.epias_api import archive_source, connected_source
from tests.support.job_states import fail_meter_requirement
from tests.support.meter_acquisition import bind_projection
from tests.support.plant_api import setup_plant
from tests.support.plant_operations import make_plant
from tests.support.support_visits import operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)
DAILY_UPDATE_TIME = datetime(2026, 12, 10, 13, tzinfo=UTC)


def test_production_source_reports_connection_without_exposing_the_saved_archive() -> None:
    connection = connected_source()
    plant = connection.plant
    member = connection.connected_by
    assert member is not None
    client = Client()
    client.force_login(member)
    url = (
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/production-source/"
    )
    assert client.get(url).json() == {"connected": True, "update_failed": False}

    console, operator = verified_admin()
    snapshot = archive_source(connection, "realtime_generation", {0: "0", 1: None})
    assert not ProductionObservation.objects.exists()
    assert get_epias_status(plant.pk, access=Platform(operator)).archived_days == 1
    assert client.get(url).json() == {"connected": True, "update_failed": False}

    response = console.post(
        reverse("admin:workspace_plant", args=(plant.region_id,)),
        {
            "action": "epias_disconnect",
            "epias-expected_version": plant_code_state(plant).version,
        },
    )
    assert response.status_code == 302, response.content
    assert client.get(url).json() == {"connected": False, "update_failed": False}
    assert get_epias_status(plant.pk, access=Platform(operator)).archived_days == 1
    assert EpiasSnapshot.objects.filter(pk=snapshot.pk).exists()


def test_production_source_is_scoped_before_provider_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, base, plant_data = setup_plant()
    source = f"{base}{plant_data['id']}/production-source/"

    def forbidden_provider(*args: object, **kwargs: object) -> None:
        pytest.fail("Unauthorized requests must not use provider credentials.")

    monkeypatch.setattr(EpiasClient, "list_plants", forbidden_provider)
    monkeypatch.setattr(EpiasClient, "list_settlement_plants", forbidden_provider)
    outsider = User.objects.create_user("epias-outsider")
    foreign = Client()
    foreign.force_login(outsider)
    assert foreign.get(source).status_code == 403
    anonymous = Client().get(source)
    assert anonymous.status_code == 401
    assert anonymous.headers["WWW-Authenticate"] == "Session"
    assert anonymous.json() == {
        "code": "not_authenticated",
        "message": "Sign in to continue.",
    }
    plant = Plant.objects.get(pk=plant_data["id"])
    Region.objects.filter(pk=plant.region_id).update(deleted_at=timezone.now())
    assert client.get(source).status_code == 404


def test_connection_status_reports_archived_settlement_dates() -> None:
    connection = connected_source()
    archive_source(connection, "realtime_generation", {8: "20"})
    archive_source(connection, "settlement_injection", {8: "19"})
    status = get_epias_status(
        connection.plant_id,
        access=Platform(platform_accounts().get()),
    )
    assert status.first_settlement_date == date(2020, 1, 1)
    assert status.last_settlement_date == date(2020, 1, 1)


@dataclass(frozen=True)
class DailyJob:
    status: EpiasJobStatus
    age: int = 1
    scheduled_offset: timedelta = timedelta()
    current_identity: bool = True
    source: EpiasSourceKind = EpiasSourceKind.REALTIME_GENERATION
    last_error: EpiasJobError | str = ""

    def create(self, connection: EpiasConnection) -> None:
        scheduled = DAILY_UPDATE_TIME + self.scheduled_offset
        configuration_id = connection.plant.current_configuration_id
        assert configuration_id is not None
        projection = EpiasCollectionJob.objects.create(
            plant_id=connection.plant_id,
            connection=connection,
            configuration_id=configuration_id,
            connection_revision=connection.revision if self.current_identity else 1,
            provider_plant={
                "id": connection.provider_plant_id if self.current_identity else 100,
                "eic": connection.eic if self.current_identity else "40X0000000000002",
            },
            target_date=DAILY_UPDATE_TIME.date() - timedelta(days=self.age),
            scheduled_for=scheduled,
            available_at=scheduled,
            source_kind=self.source,
            status=self.status,
            last_error=self.last_error,
        )
        if connection.enabled and self.current_identity:
            provider_failure = self.last_error == EpiasJobError.PROVIDER_FAILURE
            want_completed = (self.status != EpiasJobStatus.PENDING) and not provider_failure
            reason = "initial" if self.scheduled_offset else "nightly"
            check_key = "initial" if self.scheduled_offset else None
            req = bind_projection(
                projection,
                answered=want_completed,
                reason=reason,
                check_key=check_key,
            )
            if provider_failure:
                if self.status == EpiasJobStatus.SUPERSEDED:
                    req.status = "superseded"
                    req.save(update_fields=("status",))
                else:
                    fail_meter_requirement(
                        req,
                        now=scheduled,
                        mode="sent_failure",
                        extra_live_due=lambda *_: False,
                        competing=(),
                        expect_next=None,
                    )
                projection.status = EpiasJobStatus.SUPERSEDED
                projection.save()


@pytest.mark.parametrize(
    ("has_connection", "connected", "update_failed", "jobs"),
    [
        pytest.param(False, False, False, (), id="never-connected"),
        pytest.param(True, False, False, (DailyJob(EpiasJobStatus.FAILED),), id="disconnected"),
        pytest.param(True, True, False, (), id="no-jobs"),
        pytest.param(True, True, False, (DailyJob(EpiasJobStatus.PENDING),), id="pending"),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(
                    EpiasJobStatus.AWAITING_PUBLICATION,
                    40,
                    source=EpiasSourceKind.SETTLEMENT_INJECTION,
                ),
            ),
            id="waiting-for-settlement",
        ),
        pytest.param(
            True,
            True,
            True,
            (DailyJob(EpiasJobStatus.FAILED, last_error=EpiasJobError.PROVIDER_FAILURE),),
            id="initial-daily-failure",
        ),
        pytest.param(
            True,
            True,
            True,
            (DailyJob(EpiasJobStatus.FAILED), DailyJob(EpiasJobStatus.PENDING, 3)),
            id="daily-failure-with-pending-archive",
        ),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(EpiasJobStatus.FAILED, 5, timedelta(hours=1)),
                DailyJob(EpiasJobStatus.SUCCEEDED),
            ),
            id="older-repair-failure-with-daily-success",
        ),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(EpiasJobStatus.FAILED, 2, -timedelta(days=1)),
                DailyJob(EpiasJobStatus.SUCCEEDED),
            ),
            id="recovered",
        ),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(EpiasJobStatus.FAILED, 2, -timedelta(days=1)),
                DailyJob(EpiasJobStatus.PENDING),
            ),
            id="newer-pending",
        ),
        pytest.param(
            True,
            True,
            False,
            (
                DailyJob(EpiasJobStatus.SUCCEEDED, scheduled_offset=-timedelta(hours=2)),
                DailyJob(EpiasJobStatus.SUPERSEDED, last_error=EpiasJobError.PROVIDER_FAILURE),
            ),
            id="superseded-daily-failure",
        ),
        pytest.param(
            True,
            True,
            False,
            (DailyJob(EpiasJobStatus.FAILED, current_identity=False),),
            id="previous-identity-failure",
        ),
    ],
)
def test_production_source_reports_only_connection_and_latest_daily_update(
    monkeypatch: pytest.MonkeyPatch,
    has_connection: bool,
    connected: bool,
    update_failed: bool,
    jobs: tuple[DailyJob, ...],
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: DAILY_UPDATE_TIME)
    viewer = User.objects.create_user("production-viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant)
    accounts = [Client(), Client()]
    accounts[0].force_login(system.member)
    accounts[1].force_login(viewer)
    visitor, visit = operator_in_visit(system.tenant)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/production-source/"
    )
    if has_connection:
        connection = EpiasConnection.objects.create(
            plant=plant,
            provider_plant_id=803,
            settlement_plant_id=906,
            eic="40X0000000000001",
            name="Private directory identity",
            enabled=connected,
            revision=2,
            connected_by=visit.user,
        )
        for job in jobs:
            job.create(connection)

    def forbidden_provider(*args: object, **kwargs: object) -> None:
        pytest.fail("Reading production status must not acquire the market account.")

    monkeypatch.setattr(EpiasClient, "list_plants", forbidden_provider)
    monkeypatch.setattr(EpiasClient, "list_settlement_plants", forbidden_provider)
    for language in ("en", "tr"):
        for client in (*accounts, visitor):
            headers = {"Accept-Language": language}
            if client is visitor:
                headers.update(support_headers(visitor, visit))
            answer = client.get(url, headers=headers)
            assert answer.status_code == 200, answer.content
            assert answer.json() == {"connected": connected, "update_failed": update_failed}
            assert all(type(value) is bool for value in answer.json().values())


def test_production_source_refuses_unauthorized_sessions_and_a_read_only_visit_cannot_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    url = base + "production-source/"

    def forbidden_provider(*args: object, **kwargs: object) -> None:
        pytest.fail("Unauthorized requests must not use provider credentials.")

    monkeypatch.setattr(EpiasClient, "list_plants", forbidden_provider)
    monkeypatch.setattr(EpiasClient, "list_settlement_plants", forbidden_provider)
    foreign_tenant = Tenant.objects.create(name="Other workspace")
    outsider = User.objects.create_user("production-outsider")
    Membership.objects.create(user=outsider, tenant=foreign_tenant)
    foreign = Client()
    foreign.force_login(outsider)
    visitor, visit = operator_in_visit(system.tenant)
    for client in (foreign, visitor):
        response = client.get(url)
        assert response.status_code == 403, response.content

    anonymous = Client().get(url)
    assert anonymous.status_code == 401
    assert anonymous.headers["WWW-Authenticate"] == "Session"
    assert anonymous.json() == {"code": "not_authenticated", "message": "Sign in to continue."}

    headers = support_headers(visitor, visit)
    assert visitor.get(url, headers=headers).status_code == 200
    change = visitor.post(
        base + "production/changes/",
        {
            "configuration_id": plant.current_configuration_id,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": (NOW - timedelta(hours=1)).isoformat(),
                    "ends_at": NOW.isoformat(),
                    "action": "set",
                    "energy": 0,
                }
            ],
        },
        content_type="application/json",
        headers=headers,
    )
    assert (change.status_code, change.json()["code"]) == (403, "support_read_only")
    assert not ProductionObservation.objects.filter(plant=plant).exists()
    support.close(visit, SupportClosing.LEFT)
    ended = visitor.get(url, headers=headers)
    assert (ended.status_code, ended.json()["code"]) == (403, "support_ended")

    Region.objects.filter(pk=system.region.pk).update(deleted_at=timezone.now())
    member = Client()
    member.force_login(system.member)
    assert member.get(url).status_code == 404
