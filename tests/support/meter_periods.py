from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import QuerySet
from django.utils import timezone
from psycopg import sql

from pyracast.accounts.authorization import Member
from pyracast.epias import EpiasPlant
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    EpiasMeterEvidence,
    EpiasSnapshot,
)
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.operations import submit_region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, FakeAdapter, System, seed_binding
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connect
from tests.support.provisional_measurements import hourly_readings

CODE = PROVIDER_PLANT.eic or ""
OTHER_CODE = "40W000000000123R"

REVISION_TABLE = "metering_epiasconnectionrevision"
EVIDENCE_TABLE = "metering_epiasmeterevidence"
REVISION_PERIOD_GUARD = (REVISION_TABLE, "epiasconnectionrevision_meter_period_guard")
REVISION_OPENING_GUARD = (REVISION_TABLE, "epiasconnectionrevision_opening_evidence_chk")
EVIDENCE_INSERT_GUARD = (EVIDENCE_TABLE, "epiasmeterevidence_insert_guard")


def _assert_triggers_enabled(*triggers: tuple[str, str]) -> None:
    with connection.cursor() as cursor:
        for table, trigger in triggers:
            cursor.execute(
                "SELECT tgenabled FROM pg_trigger WHERE tgrelid = %s::regclass AND tgname = %s",
                [table, trigger],
            )
            assert cursor.fetchone() == ("O",), (table, trigger)


@contextmanager
def legacy_staging(*triggers: tuple[str, str]) -> Iterator[None]:
    """Disables only the named triggers inside one setup transaction to stage legacy pre-cutover
    histories on the final schema, then re-enables and verifies every trigger before acting."""
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            for table, trigger in triggers:
                cursor.execute(
                    sql.SQL("ALTER TABLE {} DISABLE TRIGGER {}").format(
                        sql.Identifier(table), sql.Identifier(trigger)
                    )
                )
        try:
            yield
        finally:
            if not connection.needs_rollback:
                with connection.cursor() as cursor:
                    for table, trigger in triggers:
                        cursor.execute(
                            sql.SQL("ALTER TABLE {} ENABLE TRIGGER {}").format(
                                sql.Identifier(table), sql.Identifier(trigger)
                            )
                        )
                _assert_triggers_enabled(*triggers)
    _assert_triggers_enabled(*triggers)


def seed_activation(
    connection: EpiasConnection, at: datetime | None = None, *, code_run_start: int = 1
) -> EpiasConnectionRevision:
    return seed_revision(
        connection=connection,
        revision=connection.revision,
        meter_period_start=connection.revision,
        code_run_start=code_run_start,
        provider_plant_id=connection.provider_plant_id,
        eic=connection.eic,
        connected_at=at or connection.updated_at,
    )


@transaction.atomic
def seed_revision(**values: Any) -> EpiasConnectionRevision:
    revision = EpiasConnectionRevision.objects.create(**values)
    previous = EpiasConnectionRevision.objects.filter(
        connection_id=revision.connection_id, revision=revision.revision - 1
    ).first()
    reason = ""
    if previous:
        if previous.eic != revision.eic:
            reason = "eic_changed"
        elif previous.provider_plant_id != revision.provider_plant_id:
            reason = "realtime_changed"
        elif revision.meter_period_start == revision.revision:
            reason = "settlement_changed"
    latest = (
        EpiasMeterEvidence.objects.filter(connection_id=revision.connection_id)
        .order_by("-known_at")
        .first()
    )
    identifier = revision.connection.settlement_plant_id
    EpiasMeterEvidence.objects.create(
        connection=revision.connection,
        connection_revision=revision,
        entry_kind="opening",
        source="activation",
        outcome="established" if identifier else "absent",
        settlement_plant_id=identifier,
        observed_at=revision.connected_at,
        known_at=max(revision.connected_at, latest.known_at) if latest else revision.connected_at,
        local_replacement_reason=reason,
        effective_at=revision.connected_at,
        operator=revision.connection.connected_by,
    )
    return revision


def record_settlement_identity(
    linked: EpiasConnection, identifier: int, *, at: datetime | None = None
) -> None:
    EpiasConnection.objects.filter(pk=linked.pk).update(settlement_plant_id=identifier)
    linked.refresh_from_db()
    revision = EpiasConnectionRevision.objects.get(connection=linked)
    stamp = at or revision.connected_at
    EpiasMeterEvidence.objects.create(
        connection=linked,
        connection_revision=revision,
        source="scheduled_settlement",
        entry_kind="update",
        outcome="established",
        settlement_plant_id=identifier,
        observed_at=stamp,
        effective_at=stamp,
        known_at=stamp,
    )


def meter_source(plant: Plant, actor: User, *, name: str = "Plant") -> EpiasConnection:
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="40X000000000001R",
        name=name,
        connected_by=actor,
    )
    configuration = plant.current_configuration
    assert configuration
    seed_activation(connection, configuration.created_at)
    return connection


class Meter(FixtureClient):
    """A market directory that lists one plant code with its real-time and settlement ids."""

    def __init__(
        self, realtime: int = PROVIDER_PLANT.id, settlement: int | None = None, code: str = CODE
    ) -> None:
        super().__init__()
        self.identity = EpiasPlant(realtime, code, "Solar plant", "Solar")
        self.settlement = settlement

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        self.calls += 1
        return (self.identity,)

    def resolve_settlement_plant(self, eic: str) -> EpiasPlant | None:
        if self.settlement is None:
            return None
        return EpiasPlant(self.settlement, eic, "Solar plant", "Solar")


def attach(
    monkeypatch: pytest.MonkeyPatch,
    plant: Plant,
    actor: User,
    at: datetime,
    meter: Meter | None = None,
) -> EpiasConnection:
    """Connect the meter as a platform administrator with the clock at `at`."""
    meter = Meter() if meter is None else meter
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        return connect(plant, actor, meter, identity=meter.identity)


def detach(monkeypatch: pytest.MonkeyPatch, plant: Plant, actor: User, at: datetime) -> None:
    from tests.support.metering import disconnect

    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        assert disconnect(plant, actor)


def release(monkeypatch: pytest.MonkeyPatch, plant: Plant, actor: User, at: datetime) -> None:
    detach(monkeypatch, plant, actor, at)
    remove(monkeypatch, plant, actor, at)


def remove(monkeypatch: pytest.MonkeyPatch, plant: Plant, actor: User, at: datetime) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.plant_codes import remove_code

    code = EpiasConnection.objects.get(plant=plant).eic
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        remove_code(
            Platform(actor),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            code=code,
            expected_version=plant_code_state(plant).version,
        )


PLACES = {"Neighbour": (41, 29), "Third": (39, 32), "Handed": (38, 30), "Holder": (37, 35)}
MORE_PLACES = {
    "Unproven": (39.5, 35),
    "Vetoed": (38.5, 33),
    "Live": (40.5, 31),
    "Decided": (37.5, 31),
    "Rejected": (36.5, 33),
    "Legacy": (39, 27),
    "Held": (37, 28),
    "Stray holder": (40, 33.5),
    "Stray pair": (38, 34.5),
    "Matched holder": (36.8, 29),
    "Matched pair": (41, 31.5),
    "Unusable revision": (39.8, 30),
    "Other identity": (38.2, 28.5),
    "No code": (37.8, 34),
    "Joined": (40.8, 27.5),
    "Two ids": (36.6, 30.5),
    "Text id": (37.2, 32.5),
    "Replaced id": (40.2, 28.8),
    "Out of order": (38.8, 31.2),
    "Rowless": (39.3, 34.2),
    "Listed evidence": (41.2, 33),
}


def second_plant(
    system: System, monkeypatch: pytest.MonkeyPatch, *, name: str = "Neighbour"
) -> Plant:
    """An approved plant of the same workspace in its own region, declared as the main plant."""
    latitude, longitude = (PLACES | MORE_PLACES)[name]
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW)
        region = submit_region(
            Member(system.member),
            system.tenant.pk,
            name=name,
            latitude=latitude,
            longitude=longitude,
        )
        binding = seed_binding(
            system.admin,
            region.pk,
            provider_account_id=system.account.pk,
            site_id=f"site-{name}",
            capacity_kw=1,
        )
        validate_binding(system.admin, binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
        approve_region(system.admin, region.pk, binding.pk, NOW, verified_market_code=False)
        clock.setattr(timezone, "now", lambda: NOW - timedelta(days=100))
        return create_plant(
            Member(system.member),
            system.tenant.pk,
            region.pk,
            PlantParameters(
                production_start=date(2025, 10, 23),
                name=name,
            ),
            Values(100, 130, date(2025, 10, 23), mounting_type="fixed"),
        )


def revision_rows(connection: EpiasConnection) -> QuerySet[EpiasConnectionRevision]:
    return EpiasConnectionRevision.objects.filter(connection=connection).order_by("revision")


def snapshot_of(
    job: EpiasCollectionJob,
    day: date,
    at: datetime,
    *,
    complete: bool = True,
    readings: list[dict[str, Any]] | None = None,
    attempt: int = 1,
) -> EpiasSnapshot:
    if readings is None:
        readings = hourly_readings(["1"] * 24, day) if complete else []
    return EpiasSnapshot.objects.create(
        job=job,
        attempt=attempt,
        connection_id=job.connection_id,
        configuration_id=job.configuration_id,
        target_date=day,
        source_kind=job.source_kind,
        provider_plant=job.provider_plant,
        collected_at=at,
        available_at=at,
        raw_payload={},
        readings=readings,
        content_sha256="0" * 64,
        complete=complete,
    )


def collected(
    jobs: Iterable[EpiasCollectionJob],
    at: datetime,
) -> None:
    """Store each job as the worker ends a complete reply: succeeded with a complete snapshot of
    every day it covers."""
    from pyracast.metering.models import MeterRequirement
    from tests.support.job_states import seed_completed_meter_history

    jobs = list(jobs)
    if not jobs:
        return
    checks = MeterRequirement.objects.filter(
        pk__in=[j.requirement_id for j in jobs if j.requirement_id],
        status="pending",
    )
    seed_completed_meter_history(checks, now=at)
    readings_by_day: dict[date, list[dict[str, Any]]] = {}
    snapshots: list[EpiasSnapshot] = []
    for job in jobs:
        last = job.period_end_day or job.target_date
        day = job.target_date
        while day <= last:
            readings = readings_by_day.get(day)
            if readings is None:
                readings = hourly_readings(["1"] * 24, day)
                readings_by_day[day] = readings
            snapshots.append(
                EpiasSnapshot(
                    job=job,
                    attempt=1,
                    connection_id=job.connection_id,
                    configuration_id=job.configuration_id,
                    target_date=day,
                    source_kind=job.source_kind,
                    provider_plant=job.provider_plant,
                    collected_at=at,
                    available_at=at,
                    raw_payload={},
                    readings=readings,
                    content_sha256="0" * 64,
                    complete=True,
                )
            )
            day += timedelta(days=1)
    if snapshots:
        EpiasSnapshot.objects.bulk_create(snapshots, batch_size=500)
    EpiasCollectionJob.objects.filter(pk__in=[job.pk for job in jobs]).update(
        status=EpiasJobStatus.SUCCEEDED, lease_token=None, lease_expires_at=None
    )


def job_for(
    connection: EpiasConnection,
    configuration: PlantConfiguration,
    kind: str,
    day: date,
    at: datetime,
    *,
    revision: int | None = None,
    status: str = EpiasJobStatus.PENDING,
    period_end_day: date | None = None,
    provider: dict[str, object] | None = None,
    retry_until: datetime | None = None,
    attempts: int = 0,
) -> EpiasCollectionJob:
    settlement = kind == "settlement_injection"
    lease = (
        {"lease_token": uuid4(), "lease_expires_at": at + timedelta(hours=1)}
        if status == EpiasJobStatus.RUNNING
        else {}
    )
    job = EpiasCollectionJob.objects.create(
        **lease,
        connection=connection,
        plant_id=connection.plant_id,
        configuration=configuration,
        connection_revision=connection.revision if revision is None else revision,
        provider_plant=provider
        if provider is not None
        else {
            "id": connection.settlement_plant_id if settlement else connection.provider_plant_id,
            "eic": connection.eic,
            "name": connection.name,
            "short_name": "",
        },
        source_kind=kind,
        target_date=day,
        period_end_day=period_end_day,
        scheduled_for=at,
        available_at=at,
        status=status,
        retry_until=retry_until,
        attempts=attempts,
    )
    if status == EpiasJobStatus.PENDING and retry_until is not None:
        from pyracast.epias import TIMEZONE
        from pyracast.metering.collection_models import OPEN
        from pyracast.metering.market_calendar import entry_floor
        from pyracast.metering.meter_periods import meter_period_start
        from pyracast.metering.models import (
            MeterCollection,
            MeterPeriod,
            MeterRequirement,
            MeterSubscription,
        )

        market_day = at.astimezone(TIMEZONE).date()
        feed, _ = MeterCollection.objects.get_or_create(
            eic=connection.eic,
            provider_plant_id=job.provider_plant["id"],
            source_kind=kind,
            defaults={"opened_at": at},
        )
        sub, _ = MeterSubscription.objects.get_or_create(
            connection=connection,
            source_kind=kind,
            meter_period_start=meter_period_start(connection),
            defaults={
                "plant_id": connection.plant_id,
                "collection": feed,
                "entered_at": at,
                "entry_market_day": market_day,
                "entry_floor_day": entry_floor(market_day, settlement=settlement),
            },
        )
        period, _ = MeterPeriod.objects.get_or_create(
            collection=feed,
            period_start=day,
            period_end=period_end_day or day,
        )
        MeterRequirement.objects.filter(period=period, status__in=OPEN).update(
            status="superseded", lease_token=None, lease_expires_at=None, active_meter_request=None
        )
        req = MeterRequirement.objects.create(
            period=period,
            scheduled_for=at,
            available_at=at,
            retry_until=retry_until,
            reason="nightly",
            check_key=f"manual:{period.meterrequirement_set.count()}:{at.isoformat()}",
            background=False,
        )
        job.subscription = sub
        job.requirement = req
        job.save(update_fields=("subscription", "requirement"))
    return job
