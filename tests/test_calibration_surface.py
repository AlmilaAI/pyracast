import json
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.api.permissions import Throttle
from tests.support.plant_operations import make_provider_plant, ready_run

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("GET", "calibrations/"),
        ("POST", "calibrations/"),
        ("GET", "calibrations/{run_id}/"),
        ("POST", "calibrations/{run_id}/activate/"),
        ("POST", "calibration/reset/"),
        ("GET", "calibration/automation/"),
        ("PATCH", "calibration/automation/"),
    ],
)
def test_calibration_operations_are_absent_from_the_customer_api(
    monkeypatch: pytest.MonkeyPatch, role: WorkspaceRole, method: str, suffix: str
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    run = ready_run(system, plant)
    actor = system.member
    if role == WorkspaceRole.VIEWER:
        actor = User.objects.create_user("viewer")
        Membership.objects.create(user=actor, tenant=system.tenant, role=role)
    client = Client()
    client.force_login(actor)
    path = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
        f"{suffix.format(run_id=run.pk)}"
    )
    body: dict[str, object] = {}
    if method == "POST" and suffix == "calibrations/":
        body = {
            "configuration_id": plant.current_configuration_id,
            "start_date": run.window_start.isoformat(),
            "end_date": run.window_end.isoformat(),
        }
    if method == "PATCH":
        body = {"enabled": True}
    response = client.generic(method, path, json.dumps(body), "application/json")
    assert response.status_code == 404, response.content


def test_api_has_no_calibration_throttle() -> None:
    assert "calibration" not in {scope.value for scope in Throttle}
    rates = cast(dict[str, str], settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])
    assert "calibration" not in rates


def calibration_terms(value: object, path: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    if isinstance(value, dict):
        for key, child in value.items():
            if "calibrat" in key.lower():
                yield (*path, key)
            yield from calibration_terms(child, (*path, key))
    elif isinstance(value, list):
        for child in value:
            yield from calibration_terms(child, path)
    elif isinstance(value, str) and "calibrat" in value.lower():
        yield (*path, value)


def test_customer_schema_only_keeps_calibration_references_in_existing_figures_and_enums() -> None:
    schema_path = Path(__file__).resolve().parents[1] / "web/openapi.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert not [path for path in schema["paths"] if "calibration" in path]
    schemas = schema["components"]["schemas"]
    removed = {
        "ActivationOutput",
        "SelectionStateEnum",
        "ActivationBlockerEnum",
        "AutomationCauseEnum",
    }
    assert not (removed & schemas.keys() | {name for name in schemas if "Calibration" in name})
    allowed: set[tuple[str, ...]] = set()
    values = {
        "PlantEventActionEnum": {
            "calibration_requested",
            "calibration_scheduled",
            "calibration_completed",
            "calibration_activated",
            "calibration_automatically_activated",
            "calibration_reset",
            "calibration_automation_enabled",
            "calibration_automation_disabled",
            "calibration_automatic_skipped",
        },
        "DispatcherPhaseEnum": {"calibration"},
        "ErrorCode": {"calibration_not_activatable"},
    }
    for name, enum_values in values.items():
        allowed.update((name, "enum", value) for value in enum_values)
        description = schemas[name]["description"]
        assert {
            line.split("`")[1] for line in description.splitlines() if "calibrat" in line.lower()
        } == enum_values
        allowed.add((name, "description", description))
    assert set(calibration_terms(schema)) == {("components", "schemas", *path) for path in allowed}
