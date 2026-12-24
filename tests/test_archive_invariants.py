import json
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import F

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.calculation import calculate
from pyracast.connections.contracts import ProviderData
from pyracast.connections.models import SiteBinding
from pyracast.db import violated_constraint
from pyracast.forecasts.models import (
    CollectionJob,
    ForecastSnapshot,
    HistoricalReferenceImport,
    ReferenceCapacityNormalization,
)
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
from tests.support.capacity_normalization import normalize, scaled_system
from tests.support.domain import NOW, FakeAdapter, ProviderSystem, make_system, with_provider_site
from tests.support.historical_reference_import import archive, power_file, system_for_import
from tests.support.invariants import (
    OBSERVATION_LINEAGE_RULE,
    archived_rows,
    rewritten_archive_rows,
    superseded_revisions,
    violations,
)
from tests.support.jobs import collect
from tests.support.metering import connected, day_data, run_admitted_epias_job
from tests.support.method_issues import SLOT, VERSION, capacity_of, enroll, neutral_plant
from tests.support.plant_operations import make_provider_plant, saved_actuals, snapshot_for
from tests.support.production_changes import edit, provider, revert_token, write
from tests.support.production_files import enter_observations
from tests.support.provider_actuals import actual_snapshot_for
from tests.support.provisional_measurements import DAY, acquisition
from tests.support.trash_operations import provider_sibling

pytestmark = pytest.mark.django_db(transaction=True)

IMMUTABLE = "are immutable"


def _reference_import(system: ProviderSystem) -> HistoricalReferenceImport:
    return HistoricalReferenceImport.objects.create(
        binding=system.binding,
        content_sha256="a" * 64,
        source_name="fixture",
        source_settings={},
        imported_by=system.admin,
        created_at=NOW,
        interval_count=1,
    )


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
    _, plant = make_provider_plant(monkeypatch)
    return PlantConfiguration.objects.get(plant=plant)


def _member(configuration: PlantConfiguration) -> User:
    return Membership.objects.get(tenant_id=configuration.plant.region.tenant_id).user


def _sibling_configuration(configuration: PlantConfiguration) -> PlantConfiguration:
    source = configuration.binding
    assert source is not None
    region, binding = provider_sibling(
        ProviderSystem(
            _member(configuration),
            _member(configuration),
            configuration.plant.region.tenant,
            configuration.plant.region,
            source.provider_account,
            source,
        )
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
                "binding",
                "region_revision",
                "latitude",
                "longitude",
                "timezone",
                "created_at",
            }
        },
        plant=plant,
        region=region,
        binding=binding,
        region_revision=binding.region_revision,
        latitude=binding.latitude,
        longitude=binding.longitude,
        timezone=binding.timezone,
    )


@pytest.mark.parametrize(
    "values", [{"source_name": "changed"}, {"interval_count": 2}, {"content_sha256": "b" * 64}]
)
def test_a_stored_historical_reference_import_is_never_rewritten(values: dict[str, Any]) -> None:
    record = _reference_import(with_provider_site(make_system()))
    rows = HistoricalReferenceImport.objects.filter(pk=record.pk)

    with pytest.raises(IntegrityError, match=IMMUTABLE), transaction.atomic():
        rows.update(**values)

    rows.delete()
    assert not HistoricalReferenceImport.objects.exists()


@pytest.mark.parametrize(
    "values",
    [{"readings": []}, {"complete": True}, {"available_at": NOW}, {"provider_plant": {}}],
)
def test_a_stored_epias_snapshot_is_never_rewritten(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, Any]
) -> None:
    _, plant = make_provider_plant(monkeypatch)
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


def _forecast_snapshot(**values: Any) -> ForecastSnapshot:
    system = with_provider_site(make_system())
    job = CollectionJob.objects.create(
        binding=system.binding, scheduled_for=NOW, target_date=NOW.date(), available_at=NOW
    )
    return ForecastSnapshot.objects.create(
        **{
            "job": job,
            "binding": system.binding,
            "raw_payload": {"provider": True},
            "normalized_intervals": [],
            "collected_at": NOW,
            "source_kind": "forecast",
        }
        | values
    )


ACQUISITION_CHANGES = [
    {"raw_payload": {}},
    {"normalized_intervals": [{"power_kw": 1}]},
    {"collected_at": NOW - timedelta(hours=1)},
    {"issued_at": NOW},
    {"source_kind": "estimated_actuals"},
    {"coverage_start": NOW, "coverage_end": NOW + timedelta(hours=1)},
]


@pytest.mark.parametrize(
    "values",
    [
        *ACQUISITION_CHANGES,
        {"available_at": NOW + timedelta(hours=1)},
        {"available_at": None},
    ],
)
def test_a_published_forecast_snapshot_is_never_rewritten(values: dict[str, Any]) -> None:
    rows = ForecastSnapshot.objects.filter(pk=_forecast_snapshot(available_at=NOW).pk)

    with pytest.raises(IntegrityError, match=IMMUTABLE), transaction.atomic():
        rows.update(**values)

    rows.delete()
    assert not ForecastSnapshot.objects.exists()


@pytest.mark.parametrize("values", ACQUISITION_CHANGES)
def test_an_unpublished_forecast_snapshot_takes_only_its_publication(
    values: dict[str, Any],
) -> None:
    rows = ForecastSnapshot.objects.filter(pk=_forecast_snapshot().pk)

    with pytest.raises(IntegrityError, match=IMMUTABLE), transaction.atomic():
        rows.update(**values)

    rows.update(available_at=NOW)
    assert rows.values_list("available_at", flat=True).get() == NOW


def test_a_capacity_normalization_stores_the_factor_of_its_capacities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, target = scaled_system(monkeypatch)
    actual_snapshot_for(system, date(2026, 11, 7))
    normalize(system, target)
    rows = ReferenceCapacityNormalization.objects.all()

    with (
        pytest.raises(
            IntegrityError, match="referencecapacitynormalization_target_over_source_chk"
        ),
        transaction.atomic(),
    ):
        rows.update(factor=F("factor") * 2)

    rows.update(target_capacity_kw=F("target_capacity_kw") * 2, factor=F("factor") * 2)
    assert rows.get().factor == 2000


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"endpoint": "historical_import"}, "collectionjob_reference_import_chk"),
        (
            {"endpoint": "historical_import", "status": "pending"},
            "collectionjob_reference_import_chk",
        ),
    ],
)
def test_only_reference_imports_use_the_historical_import_endpoint(
    values: dict[str, Any], constraint: str
) -> None:
    system = with_provider_site(make_system())
    job = CollectionJob.objects.create(
        binding=system.binding, scheduled_for=NOW, target_date=NOW.date(), available_at=NOW
    )

    with pytest.raises(IntegrityError, match=constraint), transaction.atomic():
        CollectionJob.objects.filter(pk=job.pk).update(**values)


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"endpoint": "forecasts"}, "collectionjob_reference_import_chk"),
        ({"status": "pending"}, "collectionjob_import_status_chk"),
        ({"status": "stale"}, "collectionjob_import_status_chk"),
    ],
)
def test_an_imported_reference_day_is_stored_as_a_succeeded_import(
    values: dict[str, Any], constraint: str
) -> None:
    system = with_provider_site(make_system())
    job = CollectionJob.objects.create(
        binding=system.binding,
        reference_import=_reference_import(system),
        endpoint="historical_import",
        scheduled_for=NOW,
        target_date=NOW.date(),
        available_at=NOW,
        status="succeeded",
    )

    with pytest.raises(IntegrityError, match=constraint), transaction.atomic():
        CollectionJob.objects.filter(pk=job.pk).update(**values)


type Writer = Callable[[pytest.MonkeyPatch, Path], Callable[[], object]]


def _reference_import_correction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[], object]:
    system = system_for_import(monkeypatch)
    path = power_file(tmp_path)
    archive(system, path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["estimated_actuals"][1]["pv_power_rooftop"] = 0.25
    path.write_text(json.dumps(payload), encoding="utf-8")
    return lambda: archive(system, path)


def _capacity_normalization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[], object]:
    system, target = scaled_system(monkeypatch)
    actual_snapshot_for(system, date(2026, 11, 7))
    return lambda: normalize(system, target)


def _epias_acquisition(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], object]:
    connected(monkeypatch)
    EpiasCollectionJob.objects.update(available_at=NOW, retry_until=None)
    first, second = EpiasCollectionJob.objects.order_by("pk")[:2]
    assert run_admitted_epias_job(first.pk, fetch=day_data, now=NOW)
    return lambda: run_admitted_epias_job(second.pk, fetch=day_data, now=NOW)


def _observation_import(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], object]:
    system, plant = make_provider_plant(monkeypatch)
    start = NOW - timedelta(days=2)
    saved_actuals(system, start.astimezone(ZoneInfo(system.binding.timezone)).date())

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
) -> tuple[ProviderSystem, Plant, datetime, int]:
    system, plant = make_provider_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    acquisition((configuration, provider(system, plant)))
    slot = local_day_bounds(DAY, system.binding.timezone)[0] + timedelta(hours=10)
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
        (_reference_import_correction, "forecasts_historicalreferenceimport", 0),
        (_capacity_normalization, "forecasts_forecastsnapshot", 0),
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


def test_a_collection_publishes_its_staged_snapshot_without_rewriting_the_acquisition() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()

    def fail(binding: SiteBinding, day: object, data: ProviderData) -> dict[str, object]:
        raise ValueError("retry calculation")

    assert not collect(job.pk, FakeAdapter(), fail, NOW)
    staged = archived_rows()
    (acquired,) = staged["forecasts_forecastsnapshot"].values()
    assert acquired["available_at"] is None

    assert collect(job.pk, FakeAdapter(), calculate, NOW + timedelta(minutes=2))

    published = archived_rows()
    assert rewritten_archive_rows(staged, published) == {}
    (stored,) = published["forecasts_forecastsnapshot"].values()
    assert stored["available_at"] is not None
    assert stored | {"available_at": None} == acquired


def test_two_source_revisions_of_one_slot_normalize_onto_one_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, target = scaled_system(monkeypatch)
    second = SiteBinding.objects.get(pk=system.binding.pk)
    second.pk = None
    second.region_revision = target.region_revision + 1
    second.save()
    SiteBinding.objects.filter(pk=target.pk).update(region_revision=F("region_revision") + 2)
    Region.objects.filter(pk=system.region.pk).update(revision=F("revision") + 2)
    day = date(2026, 11, 7)
    first_source = actual_snapshot_for(system, day)
    second_source = actual_snapshot_for(replace(system, binding=second), day)
    CollectionJob.objects.filter(pk=second_source.job_id).update(
        scheduled_for=first_source.job.scheduled_for
    )
    copies = normalize(system, target)
    copies += normalize(replace(system, binding=second), target)

    assert len(copies) == 2
    assert {
        snapshot.job.scheduled_for
        for snapshot in ForecastSnapshot.objects.filter(pk__in=copies).select_related("job")
    } == {first_source.job.scheduled_for}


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


def test_forecast_snapshot_publication_guard_allows_publishing_once_and_refuses_unpublishing() -> (
    None
):
    system = with_provider_site(make_system())
    staged = snapshot_for(system, NOW.date())
    published = snapshot_for(system, NOW.date() + timedelta(days=1), available_at=NOW)
    rows = ForecastSnapshot.objects.filter(pk=staged.pk)

    with pytest.raises(IntegrityError, match=IMMUTABLE), transaction.atomic():
        rows.update(raw_payload={"changed": True})
    rows.update(available_at=NOW)
    for snapshot in (staged, published):
        with pytest.raises(IntegrityError, match=IMMUTABLE), transaction.atomic():
            ForecastSnapshot.objects.filter(pk=snapshot.pk).update(available_at=None)
