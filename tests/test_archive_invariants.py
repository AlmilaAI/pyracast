from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.db import violated_constraint
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection, EpiasSnapshot
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.production_changes import ObservationInput
from pyracast.regions.models import Region
from tests.support.domain import NOW, System
from tests.support.invariants import (
    OBSERVATION_LINEAGE_RULE,
    archived_rows,
    rewritten_archive_rows,
    superseded_revisions,
    violations,
)
from tests.support.metering import connected, day_data, run_admitted_epias_job
from tests.support.method_issues import SLOT, VERSION, capacity_of, enroll, neutral_plant
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, provider, revert_token, write
from tests.support.production_files import enter_observations
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)

IMMUTABLE = "are immutable"


def _observation(configuration: PlantConfiguration, **values: Any) -> ProductionObservation:
    start = NOW - timedelta(days=2)
    return ProductionObservation.objects.create(
        **{
            "plant_id": configuration.plant_id,
            "configuration": configuration,
            "measurement_basis": configuration.measurement_basis,
            "starts_at": start,
            "ends_at": start + timedelta(hours=1),
            "energy_mwh": 1,
            "source": "manual",
            "recorded_by": _member(configuration),
        }
        | values
    )


def _configuration(monkeypatch: pytest.MonkeyPatch) -> PlantConfiguration:
    _, plant = make_plant(monkeypatch)
    return PlantConfiguration.objects.get(plant=plant)


def _member(configuration: PlantConfiguration) -> User:
    return Membership.objects.get(tenant_id=configuration.plant.region.tenant_id).user


def _sibling_configuration(configuration: PlantConfiguration) -> PlantConfiguration:
    source = configuration.plant.region
    region = Region.objects.create(
        tenant=source.tenant,
        name="Other site",
        latitude=source.latitude + 1,
        longitude=source.longitude,
        timezone=source.timezone,
    )
    plant = Plant.objects.create(region=region, name="Other plant")
    return PlantConfiguration.objects.create(
        **{
            field.name: getattr(configuration, field.name)
            for field in PlantConfiguration._meta.concrete_fields
            if field.name
            not in {
                "id",
                "plant",
                "region",
                "region_revision",
                "latitude",
                "longitude",
                "timezone",
                "created_at",
            }
        },
        plant=plant,
        region=region,
        region_revision=region.revision,
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
    )


@pytest.mark.parametrize(
    "values",
    [{"readings": []}, {"complete": True}, {"available_at": NOW}, {"provider_plant": {}}],
)
def test_a_stored_epias_snapshot_is_never_rewritten(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, Any]
) -> None:
    _, plant = make_plant(monkeypatch)
    configuration = PlantConfiguration.objects.get(plant=plant)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        eic="40X000000000001R",
        name="Plant",
        connected_by=_member(configuration),
    )
    snapshot = acquisition((configuration, connection))
    rows = EpiasSnapshot.objects.filter(pk=snapshot.pk)

    with pytest.raises(IntegrityError, match=IMMUTABLE), transaction.atomic():
        rows.update(**values)

    rows.delete()
    assert not EpiasSnapshot.objects.exists()


@pytest.mark.parametrize(
    "values",
    [
        {"energy_mwh": 2},
        {"quality": "curtailed"},
        {"created_at": NOW},
        {"source": "corrected"},
        {"is_current": False, "energy_mwh": 2},
    ],
)
def test_a_production_revision_changes_only_from_current_to_superseded(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, Any]
) -> None:
    observation = _observation(_configuration(monkeypatch))
    rows = ProductionObservation.objects.filter(pk=observation.pk)

    with pytest.raises(IntegrityError, match=IMMUTABLE), transaction.atomic():
        rows.update(**values)

    rows.update(is_current=False)
    with pytest.raises(IntegrityError, match=IMMUTABLE), transaction.atomic():
        rows.update(is_current=True)
    rows.delete()
    assert not ProductionObservation.objects.exists()


@pytest.mark.parametrize("shift", ["plant", "interval"])
def test_a_production_revision_supersedes_the_same_plant_and_interval(
    monkeypatch: pytest.MonkeyPatch, shift: str
) -> None:
    configuration = _configuration(monkeypatch)
    previous = _observation(configuration)
    ProductionObservation.objects.filter(pk=previous.pk).update(is_current=False)
    other = configuration if shift == "interval" else _sibling_configuration(configuration)
    starts = previous.starts_at + (timedelta(hours=1) if shift == "interval" else timedelta())

    with (
        pytest.raises(IntegrityError, match="same plant and interval"),
        transaction.atomic(),
    ):
        ProductionObservation.objects.create(
            plant_id=other.plant_id,
            configuration=other,
            measurement_basis=other.measurement_basis,
            starts_at=starts,
            ends_at=starts + timedelta(hours=1),
            energy_mwh=2,
            source="manual",
            recorded_by=previous.recorded_by,
            supersedes=previous,
        )

    revision = _observation(configuration, supersedes=previous, energy_mwh=2)
    assert revision.supersedes_id == previous.pk


type Writer = Callable[[pytest.MonkeyPatch, Path], Callable[[], object]]


def _epias_acquisition(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], object]:
    connected(monkeypatch)
    EpiasCollectionJob.objects.update(available_at=NOW, retry_until=None)
    first, second = EpiasCollectionJob.objects.order_by("pk")[:2]
    assert run_admitted_epias_job(first.pk, fetch=day_data, now=NOW)
    return lambda: run_admitted_epias_job(second.pk, fetch=day_data, now=NOW)


def _observation_import(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], object]:
    system, plant = make_plant(monkeypatch)
    start = NOW - timedelta(days=2)

    def entered(hour: int) -> object:
        assert plant.current_configuration_id is not None
        moment = start + timedelta(hours=hour)
        return enter_observations(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=plant.current_configuration_id,
            unit="kWh",
            observations=[ObservationInput(moment, moment + timedelta(hours=1), Decimal(500))],
        )

    entered(0)
    return lambda: entered(1)


def _manual_production(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, datetime, int]:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    acquisition((configuration, provider(system, plant)))
    slot = local_day_bounds(DAY, system.region.timezone)[0] + timedelta(hours=10)
    return system, plant, slot, write(system, plant, [edit(slot, 3500)], unit="kWh")["ids"][0]


def _production_correction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], object]:
    system, plant, slot, first = _manual_production(monkeypatch)
    return lambda: write(system, plant, [edit(slot, 4, revision_id=first)])


def _production_revert(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], object]:
    system, plant, slot, first = _manual_production(monkeypatch)
    second = write(system, plant, [edit(slot, 4, revision_id=first)])["ids"][0]
    token = revert_token(plant, slot)
    return lambda: write(
        system,
        plant,
        [edit(slot, revision_id=second, action="revert", expected_revert_token=token)],
    )


@pytest.mark.parametrize(
    ("writer", "table", "superseded"),
    [
        (_epias_acquisition, "metering_epiassnapshot", 0),
        (_observation_import, "plants_productionobservation", 0),
        (_production_correction, "plants_productionobservation", 1),
        (_production_revert, "plants_productionobservation", 1),
    ],
)
def test_archive_writers_append_and_never_rewrite_stored_rows(
    writer: Writer,
    table: str,
    superseded: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run = writer(monkeypatch, tmp_path)
    before = archived_rows()
    assert before[table]

    run()

    after = archived_rows()
    assert rewritten_archive_rows(before, after) == {}
    assert len(after[table]) > len(before[table])
    assert len(superseded_revisions(before, after)) == superseded
    assert violations("plants_productionobservation", OBSERVATION_LINEAGE_RULE) == 0


def test_method_issue_rows_are_immutable_and_enforce_reference_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    capacity = capacity_of(plant)
    issue = MethodIssue.objects.create(
        plant=plant,
        configuration=configuration,
        facts=facts,
        capacity=capacity,
        version=VERSION,
        origin=MethodIssueOrigin.LIVE,
        target_date=SLOT.date() + timedelta(days=1),
        slot_at=SLOT,
        reference_at=SLOT,
        cutoff_at=SLOT + timedelta(days=1),
        issued_at=SLOT,
        mode="paid",
        status=MethodIssueStatus.TOO_FEW_MEMBERS,
        inputs={"digest": "stored"},
    )
    row = MethodIssue.objects.filter(pk=issue.pk)
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        row.update(status=MethodIssueStatus.METHOD_ERROR)
    assert row.values_list("status", flat=True).get() == MethodIssueStatus.TOO_FEW_MEMBERS

    with pytest.raises(IntegrityError) as bad_reference, transaction.atomic():
        MethodIssue.objects.create(
            plant=plant,
            configuration=configuration,
            facts=facts,
            capacity=capacity,
            version=VERSION,
            origin=MethodIssueOrigin.LIVE,
            target_date=SLOT.date() + timedelta(days=2),
            slot_at=SLOT,
            reference_at=SLOT + timedelta(minutes=1),
            cutoff_at=SLOT + timedelta(days=1),
            issued_at=SLOT,
            mode="paid",
            status=MethodIssueStatus.TOO_FEW_MEMBERS,
            inputs={"digest": "stored"},
        )
    assert violated_constraint(bad_reference.value) == "methodissue_reference_chk"
# Run once beside this change.
