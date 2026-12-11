import json
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import (
    ActedBy,
    Platform,
    lock_platform_operator,
    require_platform_admin,
)
from pyracast.epias import TIMEZONE, EpiasClient, EpiasDay, EpiasPlant, EpiasReading
from pyracast.errors import DomainError, ErrorCode
from pyracast.metering.jobs import Fetcher, run_epias_job
from pyracast.metering.lookup import current_eic_lookup, run_eic_lookup
from pyracast.metering.market_admission import reserve
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
from pyracast.metering.operations import (
    VerifiedMeter,
    _write_connection,
    connect_epias,
    disconnect_epias,
    lock_metering_codes,
    locked_connection,
    locked_metering_plant,
    metering_configuration_is_current,
)
from pyracast.metering.scheduler import enqueue_connection
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.plant_operations import make_plant

PROVIDER_PLANT = EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar")


NEXT_NIGHT = NOW + timedelta(hours=11)


class FixtureClient:
    def __init__(self, action: Callable[[], None] = lambda: None) -> None:
        self.calls = 0
        self.action = action

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        assert not connection.in_atomic_block
        self.calls += 1
        self.action()
        return (PROVIDER_PLANT,)

    def resolve_settlement_plant(self, eic: str) -> EpiasPlant | None:
        return None

    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        assert not connection.in_atomic_block
        return ()

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float | None = None) -> EpiasDay:
        assert not connection.in_atomic_block
        return day_data(plant, day)


def day_data(plant: EpiasPlant, day: date) -> EpiasDay:
    timestamp = datetime.combine(day, datetime.min.time(), tzinfo=TIMEZONE)
    return EpiasDay(
        plant,
        day,
        tuple(
            EpiasReading(timestamp + timedelta(hours=i), f"{i:02}:00", Decimal("1.5"), None)
            for i in range(24)
        ),
        NOW,
        json.dumps({"items": [{"total": "1.5", "sun": None}]}),
    )


def connect(
    plant: Plant,
    actor: User,
    client: FixtureClient | EpiasClient | None = None,
    *,
    identity: EpiasPlant = PROVIDER_PLANT,
) -> EpiasConnection:
    require_platform_admin(actor)
    provider = client if client is not None else FixtureClient()
    assert identity.eic is not None
    selected = next(row for row in provider.list_plants() if row.id == identity.id)
    assert selected.eic == identity.eic
    settlement = provider.resolve_settlement_plant(identity.eic)
    meter = VerifiedMeter(
        identity.eic, selected.id, settlement.id if settlement else None, selected.name
    )
    with transaction.atomic():
        if lock_platform_operator(actor.pk) is None:
            require_platform_admin(User.objects.get(pk=actor.pk))
        locked = locked_metering_plant(plant.pk)
        if locked is None or not metering_configuration_is_current(locked):
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        lock_metering_codes(locked, meter.eic)
        _write_connection(
            locked,
            locked_connection(locked),
            meter,
            ActedBy(actor, ActingRole.PLATFORM),
            replace=True,
        )
    return EpiasConnection.objects.get(plant=plant)


def disconnect(plant: Plant, actor: User) -> bool:
    require_platform_admin(actor)
    revision = (
        EpiasConnection.objects.filter(plant=plant).values_list("revision", flat=True).first()
    )
    if revision is None:
        return False
    return disconnect_epias(
        plant.pk,
        access=Platform(actor),
        parameters_revision=plant.parameters_revision,
        connection_revision=revision,
    )


def verify_queued_meter(
    plant: Plant,
    actor: User,
    client: FixtureClient,
    *,
    provider_plant_id: int = PROVIDER_PLANT.id,
) -> None:
    assert PROVIDER_PLANT.eic is not None
    connect_epias(
        plant.pk,
        access=Platform(actor),
        parameters_revision=plant.parameters_revision,
        connection_revision=None,
        expected_eic=PROVIDER_PLANT.eic,
        provider_plant_id=provider_plant_id,
    )
    lookup = current_eic_lookup(plant)
    assert lookup is not None
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", lookup.pk)
    run_eic_lookup(lookup.pk, client=cast(EpiasClient, client))


def unconnected(
    monkeypatch: pytest.MonkeyPatch, *, mounting_type: str = "fixed"
) -> tuple[System, Plant]:
    monkeypatch.setattr("pyracast.metering.settlement_directory.get_epias_client", FixtureClient)
    return make_plant(monkeypatch, mounting_type=mounting_type)


def connected(
    monkeypatch: pytest.MonkeyPatch, *, mounting_type: str = "fixed"
) -> tuple[System, Plant, EpiasConnection]:
    system, plant = unconnected(monkeypatch, mounting_type=mounting_type)
    return system, plant, connect(plant, system.admin)


def allow_background_production(_job_id: int, _now: datetime) -> bool:
    return True


def run_admitted_epias_job(
    job_id: int, *, fetch: Fetcher | None = None, now: datetime | None = None
) -> bool:
    return run_epias_job(job_id, fetch=fetch, now=now, admit_background=allow_background_production)


def foreground_jobs_ready_at(
    linked: EpiasConnection, now: datetime
) -> QuerySet[EpiasCollectionJob]:
    jobs = EpiasCollectionJob.objects.filter(
        pk__in=enqueue_connection(linked, NEXT_NIGHT),
        background=False,
        target_date__lt=now.astimezone(TIMEZONE).date(),
    )
    jobs.update(available_at=now, retry_until=None)
    return jobs.order_by("pk")
