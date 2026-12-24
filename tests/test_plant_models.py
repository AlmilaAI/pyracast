from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError, connection, transaction

from pyracast.accounts.authorization import Member
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import CollectionJob
from pyracast.plants.models import (
    CalibrationRun,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.regions.operations import submit_region
from tests.support.domain import NOW, make_system, plant_today
from tests.support.provider_rows import with_provider_rows

pytestmark = pytest.mark.django_db(transaction=True)


def test_observation_overlap_is_scoped_to_plant_and_not_configuration() -> None:
    system = with_provider_rows(make_system())
    plant = Plant.objects.create(region=system.region, name="One")
    other_region = submit_region(
        Member(system.member),
        system.tenant.pk,
        name="Other",
        latitude=41,
        longitude=29,
    )
    other_binding = SiteBinding.objects.get(pk=system.binding.pk)
    other_binding.pk = None
    other_binding.region = other_region
    other_binding.save()
    other = Plant.objects.create(region=other_region, name="Two")
    config = PlantConfiguration.objects.create(
        production_start=plant_today(),
        region_id=plant.region_id,
        plant=plant,
        binding=system.binding,
        region_revision=system.region.revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        revision=1,
        created_by=system.member,
    )
    revised = PlantConfiguration.objects.create(
        production_start=plant_today(),
        region_id=plant.region_id,
        plant=plant,
        binding=system.binding,
        region_revision=system.region.revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        revision=2,
        created_by=system.member,
    )
    other_config = PlantConfiguration.objects.create(
        production_start=plant_today(),
        region_id=other.region_id,
        plant=other,
        binding=other_binding,
        region_revision=other_binding.region_revision,
        latitude=other_binding.latitude,
        longitude=other_binding.longitude,
        timezone=other_binding.timezone,
        revision=1,
        created_by=system.member,
    )
    ProductionObservation.objects.create(
        plant=plant,
        configuration=config,
        measurement_basis=config.measurement_basis,
        starts_at=NOW,
        ends_at=NOW + timedelta(hours=1),
        energy_mwh=1,
        source="meter",
        recorded_by=system.member,
    )
    ProductionObservation.objects.create(
        plant=other,
        configuration=other_config,
        measurement_basis=other_config.measurement_basis,
        starts_at=NOW,
        ends_at=NOW + timedelta(hours=1),
        energy_mwh=1,
        source="meter",
        recorded_by=system.member,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration=revised,
            measurement_basis=revised.measurement_basis,
            starts_at=NOW + timedelta(minutes=30),
            ends_at=NOW + timedelta(minutes=60),
            energy_mwh=1,
            source="meter",
            recorded_by=system.member,
        )
    ProductionObservation.objects.create(
        plant=plant,
        configuration=revised,
        measurement_basis=revised.measurement_basis,
        starts_at=NOW + timedelta(hours=1),
        ends_at=NOW + timedelta(hours=1, minutes=30),
        energy_mwh=1,
        source="meter",
        recorded_by=system.member,
    )


def test_database_rejects_invalid_values_and_duplicate_baseline_forecast() -> None:
    system = with_provider_rows(make_system(approved=True))
    plant = Plant.objects.create(region=system.region, name="One")
    capacity_rev = PlantCapacity.objects.create(
        plant=plant, revision=1, origin="workspace", recorded_at=NOW, actor=system.member
    )
    for capacity in (0.0, float("inf"), float("nan")):
        with pytest.raises(IntegrityError), transaction.atomic():
            PlantCapacityRow.objects.create(
                capacity=capacity_rev,
                entry=1,
                first_day=plant_today(),
                dc_capacity_mw=10.0,
                inverter_capacity_mw=capacity,
            )
    config = PlantConfiguration.objects.create(
        production_start=plant_today(),
        region_id=plant.region_id,
        plant=plant,
        binding=system.binding,
        region_revision=system.region.revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        revision=1,
        created_by=system.member,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration=config,
            measurement_basis=config.measurement_basis,
            starts_at=NOW,
            ends_at=NOW + timedelta(minutes=30),
            energy_mwh=Decimal("-1"),
            source="meter",
            recorded_by=system.member,
        )
    with pytest.raises((IntegrityError, DataError)), transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration=config,
            measurement_basis=config.measurement_basis,
            starts_at=NOW,
            ends_at=NOW + timedelta(minutes=30),
            energy_mwh=Decimal("1000000000"),
            source="meter",
            recorded_by=system.member,
        )
    for energy in (float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            ProductionObservation.objects.create(
                plant=plant,
                configuration=config,
                measurement_basis=config.measurement_basis,
                starts_at=NOW,
                ends_at=NOW + timedelta(minutes=30),
                energy_mwh=energy,
                source="meter",
                recorded_by=system.member,
            )
    for raw_sql_energy in ("-1", "1000000000", "Infinity", "NaN"):
        with (
            pytest.raises((IntegrityError, DataError)),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(
                """
                INSERT INTO plants_productionobservation (
                    plant_id, configuration_id, code_run, measurement_basis,
                    starts_at, ends_at, energy_mwh, quality, source,
                    recorded_by_id, created_at, is_current, is_reverted
                ) VALUES (
                    %s, %s, 0, %s, %s, %s, %s::numeric, 'valid', 'meter', %s, %s, true, false
                )
                """,
                [
                    plant.pk,
                    config.pk,
                    config.measurement_basis,
                    NOW,
                    NOW + timedelta(minutes=30),
                    raw_sql_energy,
                    system.member.pk,
                    NOW,
                ],
            )
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration=config,
            measurement_basis=config.measurement_basis,
            starts_at=NOW,
            ends_at=NOW + timedelta(minutes=10),
            energy_mwh=1,
            source="meter",
            recorded_by=system.member,
        )
    job = CollectionJob.objects.get()
    run = dict(
        plant=plant,
        configuration=config,
        binding=system.binding,
        requested_by=system.member,
        window_start=job.target_date,
        window_end=job.target_date,
        cutoff_at=NOW,
    )
    CalibrationRun.objects.create(**run)
    with pytest.raises(IntegrityError), transaction.atomic():
        CalibrationRun.objects.create(**run)


def test_database_enforces_supported_mounting() -> None:
    system = make_system(approved=True)
    plant = Plant.objects.create(region=system.region, name="Geometry")
    capacity = PlantCapacity.objects.create(
        plant=plant, revision=1, origin="workspace", recorded_at=NOW, actor=system.member
    )
    invalid: list[dict[str, Any]] = [
        {"mount": "tracking"},
        {"mount": "unknown"},
    ]
    for index, values in enumerate(invalid, start=1):
        with transaction.atomic():
            row = PlantCapacityRow.objects.create(
                capacity=capacity,
                entry=index,
                first_day=plant_today() + timedelta(days=index),
                dc_capacity_mw=10.0,
            )
            with pytest.raises(IntegrityError):
                PlantCapacityArray.objects.create(
                    row=row,
                    position=1,
                    dc_share=Decimal("1.000000"),
                    placement="ground",
                    **values,
                )
            transaction.set_rollback(True)
    with transaction.atomic():
        row = PlantCapacityRow.objects.create(
            capacity=capacity, entry=10, first_day=plant_today(), dc_capacity_mw=10.0
        )
        array = PlantCapacityArray.objects.create(
            row=row,
            position=1,
            dc_share=Decimal("1.000000"),
            placement="ground",
            mount="fixed",
            tilt=30.0,
            azimuth=180.0,
        )
    assert array.mount == "fixed"
