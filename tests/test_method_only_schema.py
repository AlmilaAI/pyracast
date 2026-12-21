import json
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client

from pyracast.accounts.models import Membership, WorkspaceRole
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

REGION = "/api/tenants/{tenant_id}/regions/{region_id}"
PLANT = f"{REGION}/plants/{{plant_id}}"
PRIVATE_FIELDS = {
    "data_source",
    "snapshot_id",
    "issuance_id",
    "calibration_id",
    "regional_irradiance",
    "production_diagnostic",
    "provenance",
    "model_version",
    "factor",
    "version",
    "source_snapshot_ids",
    "source_kinds",
    "ghi_wm2",
}
REMOVED_VALUES = {"satellite", "estimated_actuals", "mixed", "connection_inactive"}


@pytest.fixture(scope="module")
def customer_schema() -> dict[str, Any]:
    output = StringIO()
    call_command("spectacular", format="openapi-json", stdout=output)
    schema: dict[str, Any] = json.loads(output.getvalue())
    return schema


def _properties_and_values(node: Any, schema: dict[str, Any], visited: set[str]) -> Iterator[str]:
    if isinstance(node, dict):
        yield from node.get("properties", ())
        yield from (value for value in node.get("enum", ()) if isinstance(value, str))
        if node.get("in") == "query":
            yield node["name"]
        if (reference := node.get("$ref")) and reference not in visited:
            visited.add(reference)
            target: Any = schema
            for part in reference.removeprefix("#/").split("/"):
                target = target[part]
            yield from _properties_and_values(target, schema, visited)
        for value in node.values():
            yield from _properties_and_values(value, schema, visited)
    elif isinstance(node, list):
        for value in node:
            yield from _properties_and_values(value, schema, visited)


def test_region_forecast_is_absent_from_the_customer_schema(
    customer_schema: dict[str, Any],
) -> None:
    assert f"{REGION}/forecast/" not in customer_schema["paths"]


@pytest.mark.parametrize("endpoint", ["forecast", "days", "performance"])
def test_customer_forecast_schema_exposes_only_issued_figures(
    customer_schema: dict[str, Any], endpoint: str
) -> None:
    operation = customer_schema["paths"][f"{PLANT}/{endpoint}/"]["get"]
    visible = set(_properties_and_values(operation, customer_schema, set()))

    assert not visible & (PRIVATE_FIELDS | REMOVED_VALUES)


def test_client_schema_describes_only_current_forecast_fields() -> None:
    schema_path = Path(__file__).resolve().parents[1] / "web" / "openapi.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schemas = schema["components"]["schemas"]
    assert "ForecastSourceKindEnum" not in schemas
    assert "connection_inactive" not in set(_properties_and_values(schema, schema, set()))
    assert "estimated_actuals_unavailable" in schemas["ErrorCode"]["enum"]
    for endpoint in ("forecast", "days", "performance"):
        response = schema["paths"][f"{PLANT}/{endpoint}/"]["get"]["responses"]["200"]
        assert "estimated_actuals_unavailable" not in set(
            _properties_and_values(response, schema, set())
        )


def test_comparison_days_expose_the_issue_time_instead_of_a_saved_forecast_id(
    customer_schema: dict[str, Any],
) -> None:
    schemas = customer_schema["components"]["schemas"]
    properties = schemas["PerformanceDay"]["properties"]
    assert "forecast_id" not in properties
    assert "issue" not in properties
    slot = properties["forecast_slot_at"]
    assert slot["type"] == "string"
    assert slot["format"] == "date-time"
    assert slot["nullable"] is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
@pytest.mark.parametrize(
    ("endpoint", "status"), [("region-forecast", 404), ("forecast", 400), ("performance", 400)]
)
def test_workspace_roles_cannot_request_a_region_forecast_or_choose_the_data_source(
    series_reads: SeriesReads, role: WorkspaceRole, endpoint: str, status: int
) -> None:
    system = series_reads.system
    actor = system.member
    if role == WorkspaceRole.VIEWER:
        actor = User.objects.create_user("viewer")
        Membership.objects.create(user=actor, tenant=system.tenant, role=role)
    client = Client()
    client.force_login(actor)
    if endpoint == "region-forecast":
        path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/forecast/"
        response = client.get(path, {"date": local_day(0).isoformat()})
    else:
        query = (
            {"date": local_day(0).isoformat()}
            if endpoint == "forecast"
            else {"start_date": local_day(-1).isoformat(), "end_date": local_day(-1).isoformat()}
        )
        response = client.get(series_reads.path(endpoint), {**query, "data_source": "satellite"})

    assert response.status_code == status, response.content
    if status == 400:
        assert response.json()["code"] == "invalid_request"
