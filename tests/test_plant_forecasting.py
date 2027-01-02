from datetime import date
from typing import Any

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import power_limit
from pyracast.plants.history import plant_outlook
from pyracast.plants.models import (
    PlantConfiguration,
)
from tests.support.domain import NOW
from tests.support.immutable_rows import replace_rows
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 11, 8)


def test_absent_configuration_and_source_are_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    access = Member(system.member)
    result = plant_outlook(
        access,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        target_date=DAY,
        resolution_minutes=15,
    )
    assert result["freshness"] == "missing"
    assert result["unavailable_reason"] == "forecast_unavailable"
    assert result["result"] is None
    replace_rows(PlantConfiguration.objects, created_at=NOW)
    result = plant_outlook(
        access,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        target_date=DAY,
        resolution_minutes=60,
    )
    assert result["freshness"] == "missing"
    assert result["unavailable_reason"] == "configuration_unavailable"
    assert result["configuration_id"] is None
    assert result["result"] is None


@pytest.mark.parametrize(
    "arguments",
    [
        {"resolution_minutes": 30},
        {"resolution_minutes": True},
        {"target_date": date(2025, 1, 1)},
        {"target_date": date(2027, 1, 1)},
    ],
)
def test_forecast_input_bounds(monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]) -> None:
    system, plant = make_plant(monkeypatch)
    values: dict[str, Any] = {"target_date": DAY, "resolution_minutes": 60}
    values.update(arguments)
    membership = Membership.objects.get(user=system.member, tenant=system.tenant)
    with pytest.raises(ValidationError):
        plant_outlook(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            **values,
        )
    membership.delete()
    with pytest.raises(PermissionDenied):
        plant_outlook(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            **values,
        )


def test_measurement_basis_determines_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    configuration = PlantConfiguration.objects.get(pk=plant.current_configuration_id)
    capacity = Row(1, DAY, 100.0, 120.0, inverter_capacity_mw=110.0)
    assert power_limit(configuration, capacity) == 100
    configuration.measurement_basis = "ac_generation"
    assert power_limit(configuration, capacity) == 110
    assert power_limit(configuration, Row(1, DAY, 100.0, 120.0, inverter_capacity_mw=None)) is None
