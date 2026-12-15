from datetime import datetime, timedelta

import pytest

from pyracast.accounts.models import Tenant
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    EpiasSnapshot,
)
from pyracast.plants.measurements import production_identity_at, production_identity_current
from pyracast.plants.models import CalibrationRun, Plant
from pyracast.regions.models import Region
from tests.support.domain import NOW
from tests.support.historical_production_identity import record_identity
from tests.support.invariants import stored_again
from tests.support.plant_operations import make_plant
from tests.support.provisional_measurements import acquisition

pytestmark = pytest.mark.django_db(transaction=True)


SAMPLE_EIC = "40X000000000001R"
OTHER_EIC = "40X000000000002P"


def historical_source(
    monkeypatch: pytest.MonkeyPatch, kind: str = "realtime_generation"
) -> tuple[CalibrationRun, EpiasConnection, EpiasSnapshot, datetime]:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic=SAMPLE_EIC,
        name="Plant",
        connected_by=system.member,
    )
    record_identity(monkeypatch, connection, NOW)
    snapshot = acquisition((configuration, connection), kind)
    run = CalibrationRun(
        plant=plant, configuration=configuration, production_snapshot_ids=[snapshot.pk]
    )
    _, end = local_day_bounds(NOW.date(), configuration.timezone)
    return run, connection, snapshot, end - timedelta(microseconds=1)


@pytest.mark.parametrize("kind", ["realtime_generation", "settlement_injection"])
@pytest.mark.parametrize("after_cutoff", [False, True])
def test_day_end_identity_is_frozen_before_later_connection_changes(
    monkeypatch: pytest.MonkeyPatch, kind: str, after_cutoff: bool
) -> None:
    run, connection, _, cutoff = historical_source(monkeypatch, kind)
    assert production_identity_current(run)
    assert production_identity_at(run, cutoff)
    connection.provider_plant_id = 3
    connection.settlement_plant_id = 88
    connection.eic = OTHER_EIC
    connection.revision += 1
    stamp = cutoff + timedelta(minutes=30) if after_cutoff else cutoff - timedelta(minutes=30)
    record_identity(monkeypatch, connection, stamp)
    assert not production_identity_current(run)
    assert production_identity_at(run, cutoff) is after_cutoff


def test_later_identity_restoration_cannot_validate_an_invalid_day_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, connection, _, cutoff = historical_source(monkeypatch)
    connection.provider_plant_id = 3
    connection.eic = OTHER_EIC
    connection.revision += 1
    record_identity(monkeypatch, connection, cutoff - timedelta(minutes=30))
    connection.provider_plant_id = 2
    connection.eic = SAMPLE_EIC
    connection.revision += 1
    record_identity(monkeypatch, connection, cutoff + timedelta(minutes=30))
    assert not production_identity_current(run)
    assert not production_identity_at(run, cutoff)


def test_settlement_evidence_counts_only_in_the_code_run_that_collected_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, connection, snapshot, cutoff = historical_source(monkeypatch, "settlement_injection")
    # Renumbering realtime id under the same code keeps calibration evidence current (Ruling 1).
    connection.provider_plant_id = 3
    connection.revision += 1
    record_identity(monkeypatch, connection, cutoff - timedelta(minutes=30))
    assert production_identity_current(run)
    assert production_identity_at(run, cutoff)
    # Switching to another code starts a new code run and takes earlier evidence out of force.
    connection.eic = OTHER_EIC
    connection.revision += 1
    record_identity(monkeypatch, connection, cutoff - timedelta(minutes=15))
    assert not production_identity_current(run)
    assert not production_identity_at(run, cutoff)
    job = snapshot.job
    job.pk = None
    job.connection_revision = connection.revision
    job.provider_plant = {"id": 77, "eic": OTHER_EIC, "name": "Plant"}
    job.save()
    collected = EpiasSnapshot.objects.get(pk=snapshot.pk)
    collected.pk = None
    collected.job = job
    collected.provider_plant = {"id": 77, "eic": OTHER_EIC, "name": "Plant"}
    collected.save()
    recollected = CalibrationRun(
        plant=run.plant, configuration=run.configuration, production_snapshot_ids=[collected.pk]
    )
    assert not production_identity_at(run, cutoff)
    assert production_identity_current(recollected)
    assert production_identity_at(recollected, cutoff)
    EpiasCollectionJob.objects.filter(pk=job.pk).update(created_at=cutoff + timedelta(seconds=1))
    assert not production_identity_at(recollected, cutoff)


def test_conflicting_settlement_job_identity_is_not_silently_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _, snapshot, cutoff = historical_source(monkeypatch, "settlement_injection")
    job = snapshot.job
    for provider in (
        {"id": 88, "eic": SAMPLE_EIC},
        {"id": False, "eic": SAMPLE_EIC},
        {"id": 77, "eic": OTHER_EIC},
    ):
        job.provider_plant = provider
        job.save(update_fields=("provider_plant",))
        assert not production_identity_at(run, cutoff)


def test_pinned_source_identity_and_service_must_be_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _, snapshot, cutoff = historical_source(monkeypatch)
    for identifier in (None, True, 0):
        snapshot = stored_again(snapshot, provider_plant={"id": identifier, "eic": SAMPLE_EIC})
        assert not production_identity_at(run, cutoff)
    snapshot = stored_again(snapshot, provider_plant={"id": 2, "eic": SAMPLE_EIC})
    snapshot.job.source_kind = "settlement_injection"
    snapshot.job.save(update_fields=("source_kind",))
    assert not production_identity_at(run, cutoff)


@pytest.mark.parametrize("change", ["revision", "source", "publication", "policy"])
def test_historical_identity_rejects_missing_or_mismatched_evidence(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    run, _, snapshot, cutoff = historical_source(monkeypatch)
    if change == "revision":
        EpiasMeterEvidence.objects.filter(connection__plant_id=run.plant_id).delete()
        EpiasConnectionRevision.objects.filter(connection__plant_id=run.plant_id).delete()
    elif change == "source":
        run.production_snapshot_ids = [snapshot.pk + 1000]
    elif change == "publication":
        stored_again(snapshot, available_at=cutoff + timedelta(seconds=1))
    else:
        stored_again(snapshot, normalization_policy="unknown")
    assert not production_identity_at(run, cutoff)


def test_historical_identity_cannot_use_another_tenants_matching_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, connection, _, cutoff = historical_source(monkeypatch)
    other_region = Region.objects.create(
        tenant=Tenant.objects.create(name="Other tenant"),
        name="Other region",
        latitude=40,
        longitude=29,
        timezone="Europe/Istanbul",
    )
    other_plant = Plant.objects.create(region=other_region, name="Other plant")
    EpiasConnection.objects.filter(pk=connection.pk).update(enabled=False, reconnect_required=False)
    other_connection = EpiasConnection.objects.create(
        plant=other_plant,
        provider_plant_id=connection.provider_plant_id,
        eic=connection.eic,
        name="Same provider identity",
        connected_by=connection.connected_by,
    )
    record_identity(monkeypatch, other_connection, NOW)
    run.plant = other_plant
    assert not production_identity_at(run, cutoff)


def test_manual_only_calibration_does_not_require_a_provider_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    run = CalibrationRun(plant=plant, configuration=plant.current_configuration)
    assert not EpiasConnection.objects.filter(plant=plant).exists()
    assert production_identity_current(run)
    assert production_identity_at(run, NOW)


@pytest.mark.parametrize("kind", ["realtime_generation", "settlement_injection"])
def test_matching_job_and_snapshot_cannot_invent_a_collecting_identity(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    run, _, snapshot, cutoff = historical_source(monkeypatch, kind)
    provider = snapshot.provider_plant | {"id": 99}
    EpiasCollectionJob.objects.filter(pk=snapshot.job_id).update(provider_plant=provider)
    replacement = stored_again(snapshot, provider_plant=provider)
    run.production_snapshot_ids = [replacement.pk]
    assert not production_identity_current(run)
    assert not production_identity_at(run, cutoff)
