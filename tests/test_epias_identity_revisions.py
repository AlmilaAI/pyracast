from datetime import datetime, timedelta
from functools import partial
from typing import Any, cast

import pytest
from django.apps import apps
from django.db import IntegrityError, transaction
from django.utils import timezone

from pyracast.epias import EpiasClient, EpiasPlant
from pyracast.irradiance import local_day_bounds
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasMeterEvidence,
    PlantCodeProposal,
)
from pyracast.metering.plant_codes import connect_accepted_proposal
from pyracast.plants.measurements import production_identity_at
from pyracast.plants.models import CalibrationRun, Plant, PlantEvent
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.market_directory import check_proposal
from tests.support.meter_periods import seed_revision
from tests.support.metering import (
    PROVIDER_PLANT,
    FixtureClient,
    connect,
    connected,
    disconnect,
    verify_queued_meter,
)
from tests.support.plant_operations import make_plant
from tests.support.provisional_measurements import acquisition

pytestmark = pytest.mark.django_db(transaction=True)

RENAMED = EpiasPlant(8, "40X0000000000002", "Renamed plant", "Renamed")


def revisions() -> Any:
    return apps.get_model("metering", "EpiasConnectionRevision").objects


class TwoPlantsClient(FixtureClient):
    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return (PROVIDER_PLANT, RENAMED)


def identities(plant: Plant) -> list[tuple[int, int, str]]:
    return list(
        revisions()
        .filter(connection__plant=plant)
        .order_by("revision")
        .values_list("revision", "provider_plant_id", "eic")
    )


def test_connect_records_the_identity_revision_with_its_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, linked = connected(monkeypatch)

    revision = revisions().get()
    event = PlantEvent.objects.get(plant=plant, action="epias_connected")
    assert (revision.connection_id, revision.connected_at) == (linked.pk, event.created_at)
    assert identities(plant) == [(1, PROVIDER_PLANT.id, PROVIDER_PLANT.eic)]


@pytest.mark.parametrize("automatic", [False, True])
def test_a_failed_event_write_leaves_no_revision(
    monkeypatch: pytest.MonkeyPatch, automatic: bool
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    lookup = PlantCodeProposal.objects.open().get(plant=plant)
    if automatic:
        check_proposal(lookup.pk, client=cast(EpiasClient, FixtureClient()), now=NOW)
        version = workspace_code_state(plant).version
        PlantCodeProposal.objects.filter(pk=lookup.pk).update(
            accepted_eic=lookup.eic,
            accepted_realtime_id=PROVIDER_PLANT.id,
            accepted_registered_name=PROVIDER_PLANT.name,
            accepted_by=system.member,
            accepted_at=NOW,
            accepted_origin="workspace",
            accepted_version=version,
        )

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("event store unavailable")

    monkeypatch.setattr("pyracast.metering.models.record_plant_event", fail)
    write_connection = (
        partial(connect_accepted_proposal, lookup.pk)
        if automatic
        else partial(verify_queued_meter, plant, system.admin, FixtureClient())
    )
    with pytest.raises(RuntimeError, match="event store unavailable"):
        write_connection()

    open_proposals = PlantCodeProposal.objects.open().filter(pk=lookup.pk)
    assert open_proposals.exists()
    assert EicVerification.objects.filter(lookup=lookup).exists() is False
    assert not PlantEvent.objects.filter(plant=plant, action="epias_connected").exists()
    assert not revisions().exists()
    assert not EpiasConnection.objects.exists()


def test_an_identical_reconnect_writes_nothing_and_queues_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    jobs = set(EpiasCollectionJob.objects.values_list("pk", "status"))
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=1))

    again = connect(plant, system.admin)

    assert (again.pk, again.revision) == (linked.pk, linked.revision)
    assert PlantEvent.objects.filter(plant=plant, action="epias_connected").count() == 1
    assert set(EpiasCollectionJob.objects.values_list("pk", "status")) == jobs
    assert identities(plant) == [(1, PROVIDER_PLANT.id, PROVIDER_PLANT.eic)]


def test_a_changed_or_restored_connection_records_a_new_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    client = TwoPlantsClient()
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=1))
    assert RENAMED.eic is not None

    connect(plant, system.admin, client, identity=RENAMED)
    disconnect(plant, system.admin)
    disconnect(plant, system.admin)
    connect(plant, system.admin)

    assert identities(plant) == [
        (1, PROVIDER_PLANT.id, PROVIDER_PLANT.eic),
        (2, RENAMED.id, RENAMED.eic),
        (3, PROVIDER_PLANT.id, PROVIDER_PLANT.eic),
    ]
    assert PlantEvent.objects.filter(plant=plant, action="epias_disconnected").count() == 1
    assert PlantEvent.objects.filter(plant=plant, action="epias_connected").count() == 3


def test_a_revision_holds_only_a_usable_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(revision=2)
    for provider_id, code, constraint in (
        (0, "EIC", "epiasconnectionrevision_provider_plant_id_chk"),
        (7, "", "epiasconnectionrevision_eic_chk"),
    ):
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            revisions().create(
                connection=linked,
                revision=2,
                meter_period_start=2,
                code_run_start=2,
                provider_plant_id=provider_id,
                eic=code,
                connected_at=NOW,
            )
        cause = error.value.__cause__
        assert getattr(cause, "sqlstate", None) == "23514"
        assert getattr(getattr(cause, "diag", None), "constraint_name", None) == constraint


def day_end(plant: Plant) -> datetime:
    configuration = plant.current_configuration
    assert configuration is not None
    _, end = local_day_bounds(NOW.date(), configuration.timezone)
    return end - timedelta(microseconds=1)


def test_historical_identity_is_read_from_the_connection_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="40X000000000001R",
        name="Plant",
        connected_by=system.member,
    )
    seed_revision(
        connection=connection,
        revision=1,
        meter_period_start=1,
        code_run_start=1,
        provider_plant_id=2,
        eic="40X000000000001R",
        connected_at=NOW,
    )
    snapshot = acquisition((configuration, connection))
    run = CalibrationRun(
        plant=plant, configuration=configuration, production_snapshot_ids=[snapshot.pk]
    )
    cutoff = day_end(plant)

    assert not PlantEvent.objects.filter(action="epias_connected").exists()
    assert production_identity_at(run, cutoff)
    EpiasConnection.objects.filter(pk=connection.pk).update(revision=2)
    replacement = seed_revision(
        connection=connection,
        revision=2,
        meter_period_start=2,
        code_run_start=2,
        provider_plant_id=3,
        eic="40X000000000002P",
        connected_at=cutoff + timedelta(minutes=30),
    )
    assert production_identity_at(run, cutoff)
    earlier = cutoff - timedelta(minutes=30)
    with transaction.atomic():
        EpiasMeterEvidence.objects.filter(connection_revision=replacement).delete()
        stored_again(replacement, connected_at=earlier)
        EpiasMeterEvidence.objects.create(
            connection=connection,
            connection_revision=replacement,
            entry_kind="opening",
            source="activation",
            outcome="established",
            settlement_plant_id=77,
            local_replacement_reason="eic_changed",
            observed_at=earlier,
            effective_at=earlier,
            known_at=cutoff + timedelta(minutes=30),
            operator=system.member,
        )
    assert not production_identity_at(run, cutoff)
    EpiasMeterEvidence.objects.filter(connection=connection).delete()
    revisions().all().delete()
    assert not production_identity_at(run, cutoff)
