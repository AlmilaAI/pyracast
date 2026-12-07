from datetime import UTC, date, datetime, time, timedelta
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied

from pyracast.accounts.authorization import Member, Platform, platform_accounts
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection, EpiasSnapshot
from pyracast.metering.status import (
    EpiasStatus,
    connection_reading_days,
    get_epias_status,
    production_source,
)
from pyracast.plants.models import Plant
from tests.support.epias import PLANT
from tests.support.plant_api import setup_plant

pytestmark = pytest.mark.django_db(transaction=True)
LAST_NIGHT = datetime(2026, 11, 9, 21, tzinfo=UTC)
NIGHT_BEFORE = LAST_NIGHT - timedelta(days=1)


class Source:
    def __init__(self) -> None:
        client, _, plant = setup_plant()
        self.member = User.objects.get(pk=client.session["_auth_user_id"])
        self.plant = Plant.objects.get(pk=plant["id"])
        self.connection: EpiasConnection | None = None

    def read(self) -> EpiasStatus:
        return get_epias_status(self.plant.pk, access=Platform(platform_accounts().get()))

    def connect(self) -> EpiasConnection:
        assert PLANT.eic is not None
        self.connection = EpiasConnection.objects.create(
            plant=self.plant,
            provider_plant_id=PLANT.id,
            eic=PLANT.eic,
            name=PLANT.name,
            connected_by=self.member,
        )
        return self.connection

    def job(
        self,
        day: date,
        status: str,
        batch: datetime,
        *,
        complete: bool | None = None,
        readings: list[object] | None = None,
    ) -> EpiasCollectionJob:
        connection, configuration = self.connection, self.plant.current_configuration
        assert connection is not None
        assert configuration is not None
        provider = {"id": connection.provider_plant_id, "eic": connection.eic}
        job = EpiasCollectionJob.objects.create(
            plant=self.plant,
            connection=connection,
            configuration=configuration,
            connection_revision=connection.revision,
            provider_plant=provider,
            target_date=day,
            scheduled_for=batch,
            available_at=batch,
            status=status,
        )
        if complete is not None:
            EpiasSnapshot.objects.create(
                job=job,
                attempt=1,
                connection=connection,
                configuration=job.configuration,
                provider_plant=provider,
                target_date=day,
                collected_at=batch,
                available_at=batch,
                readings=readings if readings is not None else [{"total_mwh": "1"}],
                raw_payload={},
                content_sha256="a" * 64,
                complete=complete,
            )
        return job


def status(payload: EpiasStatus) -> tuple[object, ...]:
    return (
        payload.state,
        payload.health,
        payload.complete_through.isoformat() if payload.complete_through else None,
        payload.failed_days,
        payload.disconnected_at,
    )


def test_a_workspace_member_cannot_read_detailed_meter_status() -> None:
    source = Source()
    source.connect()
    with pytest.raises(PermissionDenied):
        get_epias_status(source.plant.pk, access=cast(Platform, Member(source.member)))


def test_a_plant_without_a_production_source_was_never_connected() -> None:
    source = Source()

    assert status(source.read()) == ("never_connected", None, None, 0, None)


def test_a_connection_is_collecting_until_its_first_batch_ends_and_then_up_to_date() -> None:
    source = Source()
    source.connect()
    assert status(source.read()) == ("connected", "collecting", None, 0, None)

    source.job(date(2026, 11, 7), "succeeded", NIGHT_BEFORE, complete=True)
    source.job(date(2026, 11, 8), "succeeded", NIGHT_BEFORE, complete=False)
    newest = source.job(date(2026, 11, 9), "pending", LAST_NIGHT)
    assert status(source.read()) == ("connected", "collecting", "2026-11-07", 0, None)

    EpiasCollectionJob.objects.filter(pk=newest.pk).update(status="succeeded")
    assert status(source.read()) == ("connected", "up_to_date", "2026-11-07", 0, None)


def test_the_newest_batch_decides_between_waiting_and_attention() -> None:
    source = Source()
    source.connect()
    source.job(date(2026, 11, 6), "failed", NIGHT_BEFORE)
    waiting = source.job(date(2026, 11, 9), "awaiting_publication", LAST_NIGHT)
    source.job(date(2026, 11, 8), "succeeded", LAST_NIGHT, complete=True)
    assert status(source.read()) == ("connected", "waiting_for_publication", "2026-11-08", 0, None)

    EpiasCollectionJob.objects.filter(pk=waiting.pk).update(status="failed")
    source.job(date(2026, 11, 7), "failed", LAST_NIGHT)
    assert status(source.read()) == ("connected", "needs_attention", "2026-11-08", 2, None)


def test_a_disconnected_source_says_when_it_was_disconnected() -> None:
    source = Source()
    connection = source.connect()
    source.job(date(2026, 11, 8), "succeeded", LAST_NIGHT, complete=True)
    connection.enabled = False
    connection.save(update_fields=("enabled", "updated_at"))

    payload = source.read()

    assert status(payload)[:4] == ("disconnected", None, "2026-11-08", 0)
    assert payload.disconnected_at == connection.updated_at


def test_a_connected_source_waits_for_a_current_configuration() -> None:
    source = Source()
    source.connect()
    Plant.objects.filter(pk=source.plant.pk).update(current_configuration=None)
    result = production_source(source.plant.pk, access=Member(source.member))
    assert (result.connected, result.update_failed) == (True, False)
    assert (
        connection_reading_days(EpiasConnection.objects.get(plant=source.plant), LAST_NIGHT)
        == set()
    )


def test_connection_days_count_only_reported_nonnegative_energy_with_valid_bounds() -> None:
    source = Source()
    connection = source.connect()
    configuration = source.plant.current_configuration
    assert configuration is not None
    day = configuration.production_start
    start = datetime.combine(day, time(), ZoneInfo(configuration.timezone))
    batch = start + timedelta(days=7)

    def reading(offset: int, energy: object) -> dict[str, object]:
        begin = start + timedelta(days=offset)
        return {
            "period_start": begin.isoformat(),
            "period_end": (begin + timedelta(hours=1)).isoformat(),
            "total_mwh": energy,
        }

    source.job(
        day,
        "succeeded",
        batch,
        complete=False,
        readings=[
            reading(0, "0"),
            reading(1, None),
            reading(2, "-1"),
            reading(3, "NaN"),
            reading(4, "1") | {"reported": False},
            reading(5, "1") | {"period_end": "invalid"},
            reading(6, "1") | {"period_start": "invalid"},
            reading(7, "1"),
            reading(-1, "1"),
            "malformed reading",
        ],
    )

    assert connection_reading_days(connection, batch) == {day}
