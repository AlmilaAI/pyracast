import json
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.api.serializers import FiniteFloat
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import CollectionJob, ForecastSnapshot
from pyracast.plants.models import (
    CapacityOrigin,
    ForecastIssuance,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.serializers import AwareDateTime
from pyracast.regions.models import Region
from tests.support.browser import (
    issue_forecast_days,
    seed_forecast_days,
    seeded_hourly_rows,
)
from tests.support.domain import make_system, plant_today
from tests.support.method_issues import capacity_of
from tests.support.plant_api import setup_plant
from tests.support.plant_operations import publish_snapshot

pytestmark = pytest.mark.django_db(transaction=True)


def test_the_plant_declaration_is_validated_and_versioned_in_api() -> None:
    client, base, plant = setup_plant()
    configuration = plant["current_configuration"]
    assert plant["parameters"]["mounting_type"] == "tracking"
    assert plant["capacity"]["rows"][0]["arrays"][0]["mount"] == "single_axis"
    assert "eic" not in configuration
    assert plant["market_code"] is None
    values = {
        "name": "Fixed PV",
        "mounting_type": "fixed",
        "production_start": configuration["production_start"],
        "inverter_capacity_mw": 95,
        "expected_revision": plant["parameters_revision"],
    }
    detail = f"{base}{plant['id']}/"
    response = client.put(detail, values, content_type="application/json")
    assert response.status_code == 200, response.content
    fixed_body = response.json()
    values["expected_revision"] = fixed_body["parameters_revision"]
    fixed = fixed_body["current_configuration"]
    assert fixed_body["parameters"]["mounting_type"] == "fixed"
    assert fixed_body["capacity"]["rows"][0]["arrays"][0]["mount"] == "fixed"
    assert "eic" not in fixed
    assert fixed_body["capacity"]["revision"] == plant["capacity"]["revision"] + 1
    assert fixed_body["parameters"]["inverter_capacity_mw"] == 95
    assert fixed_body["capacity"]["rows"][0]["inverter_capacity_mw"] == 95
    for invalid in (
        {"mounting_type": "unknown"},
        {"mounting_type": "dual_axis"},
        {"eic": "40W0000000000014"},
        {"eic": "123"},
        {"surface_tilt_degrees": 91},
        {"surface_azimuth_degrees": 360},
    ):
        response = client.put(detail, values | invalid, content_type="application/json")
        assert response.status_code == 400, response.content
        assert client.get(base).json()["results"][0]["current_configuration"]["id"] == fixed["id"]
    response = client.put(
        detail,
        values
        | {
            "mounting_type": "tracking",
            "inverter_capacity_mw": None,
            "measurement_basis": "ac_generation",
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    tracking_body = response.json()
    tracking = tracking_body["current_configuration"]
    assert tracking_body["parameters"]["mounting_type"] == "tracking"
    assert tracking_body["capacity"]["rows"][0]["arrays"][0]["mount"] == "single_axis"
    assert tracking_body["parameters"]["inverter_capacity_mw"] is None
    assert tracking["measurement_basis"] == "ac_generation"
    assert tracking["revision"] == fixed["revision"] + 1
    assert tracking_body["capacity"]["revision"] == fixed_body["capacity"]["revision"] + 1


def test_settings_save_after_forecast_enrollment_adds_one_capacity_revision() -> None:
    system = make_system()
    days = seed_forecast_days(system)
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
    created = client.post(
        base,
        {
            "name": "Browser plant",
            "mount_card": "tracker",
            "dc_capacity_mw": 130,
            "permitted_power_mw": 100,
            "production_start": "2025-01-01",
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    created_body = created.json()
    plant = Plant.objects.select_related("current_configuration").get(pk=created_body["id"])
    issue_forecast_days(plant, days, system.admin)

    saved = client.put(
        f"{base}{plant.pk}/",
        {
            "name": "Browser plant",
            "mounting_type": "fixed",
            "production_start": "2024-12-31",
            "inverter_capacity_mw": 100,
            "measurement_basis": "net_export",
            "expected_revision": created_body["parameters_revision"],
        },
        content_type="application/json",
    )
    assert saved.status_code == 200, saved.content

    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    capacity = capacity_of(plant)
    row = capacity.rows.get()
    assert list(
        PlantCapacity.objects.filter(plant=plant)
        .order_by("revision")
        .values_list("revision", "origin")
    ) == [
        (1, CapacityOrigin.WORKSPACE),
        (2, CapacityOrigin.SYSTEM),
        (3, CapacityOrigin.WORKSPACE),
    ]
    assert capacity.revision == 3
    assert row.dc_capacity_mw == 130
    assert row.export_limit_mw == 100
    assert row.inverter_capacity_mw == 100
    assert row.arrays.get().mount == "fixed"
    assert configuration.revision == 2
    assert configuration.production_start == date(2024, 12, 31)


def test_new_plant_forecast_reports_unavailable_history_without_rejecting_capacities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    now = datetime(2026, 11, 10, 7, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
    created = client.post(
        base,
        {
            "name": "New plant",
            "mount_card": "ground_fixed",
            "direction": "south",
            "dc_capacity_mw": 130,
            "permitted_power_mw": 100,
            "production_start": plant_today(),
            "licence_choice": "unlicensed_own_site",
            "surplus_to_grid": "yes",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert created.status_code == 201
    plant = created.json()
    configuration = plant["current_configuration"]
    assert plant["capacity"]["rows"][0]["dc_capacity_mw"] == 130
    assert plant["parameters"]["inverter_capacity_mw"] == 100
    assert plant["capacity"]["rows"][0]["inverter_capacity_mw"] == 100
    assert plant["capacity"]["rows"][0]["export_limit_mw"] == 100
    detail = f"{base}{plant['id']}/forecast/"
    today = client.get(detail, {"date": "2026-11-10", "resolution_minutes": "15"})
    assert today.status_code == 200, today.content
    assert today.json()["freshness"] == "missing"
    assert today.json()["unavailable_reason"] == "configuration_unavailable"
    assert today.json()["configuration_id"] is None
    assert today.json()["result"] is None
    assert today.json()["timezone"] == "Europe/Istanbul"
    assert datetime.fromisoformat(today.json()["as_of"]) == now
    tomorrow = client.get(detail, {"date": "2026-11-11", "resolution_minutes": "60"})
    assert tomorrow.status_code == 200
    assert tomorrow.json()["configuration_id"] == configuration["id"]
    assert tomorrow.json()["unavailable_reason"] == "forecast_unavailable"
    assert tomorrow.json()["result"] is None


def test_tenant_scope_and_production_input_validation() -> None:
    client, base, plant = setup_plant()
    detail = f"{base}{plant['id']}/"
    rows = client.get(base).json()
    assert rows["count"] == 1
    assert rows["results"][0]["current_configuration"]["revision"] == 1
    observation = {
        "action": "set",
        "expected_revision_id": None,
        "starts_at": "2020-01-01T09:00:00Z",
        "ends_at": "2020-01-01T09:30:00Z",
        "energy": 500,
        "quality": "valid",
        "source": "meter",
    }
    payload = {
        "configuration_id": plant["current_configuration"]["id"],
        "unit": "kWh",
        "changes": [observation],
    }
    preview = detail + "production/changes/preview/"
    configuration = PlantConfiguration.objects.get(pk=payload["configuration_id"])
    other_region = Region.objects.create(
        tenant_id=configuration.region.tenant_id,
        name="Other location",
        latitude=41,
        longitude=30,
        timezone="UTC",
    )
    binding_id = configuration.binding_id
    assert binding_id is not None
    other_binding = SiteBinding.objects.get(pk=binding_id)
    other_binding.pk = None
    other_binding.region = other_region
    other_binding.latitude = other_region.latitude
    other_binding.longitude = other_region.longitude
    other_binding.timezone = other_region.timezone
    other_binding.save()
    other_plant = Plant.objects.create(region=other_region, name="Other PV")
    foreign_configuration = PlantConfiguration.objects.create(
        production_start=plant_today(),
        plant=other_plant,
        region=other_region,
        binding=other_binding,
        region_revision=other_binding.region_revision,
        latitude=other_binding.latitude,
        longitude=other_binding.longitude,
        timezone=other_binding.timezone,
        revision=1,
        created_by=configuration.created_by,
    )
    assert (
        client.post(
            preview,
            {**payload, "configuration_id": foreign_configuration.pk},
            content_type="application/json",
        ).status_code
        == 404
    )
    for change in (
        {"energy": True},
        {"energy": "NaN"},
        {"starts_at": "2020-01-01T09:00:00"},
        {"extra": 1},
    ):
        invalid = {**payload, "changes": [{**observation, **change}]}
        assert client.post(preview, invalid, content_type="application/json").status_code == 400
    assert (
        client.post(
            preview, {**payload, "unit": "watts"}, content_type="application/json"
        ).status_code
        == 400
    )
    assert (
        client.put(
            detail,
            {"name": "PV", "inverter_capacity_mw": 1, "expected_revision": 1, "tenant_id": 1},
            content_type="application/json",
        ).status_code
        == 400
    )
    assert not ProductionObservation.objects.exists()
    other = Tenant.objects.create(name="Other")
    user = User.objects.create_user(username="other")
    Membership.objects.create(tenant=other, user=user, role=WorkspaceRole.ADMIN)
    client.force_login(user)
    assert client.get(base).status_code == 403
    assert client.post(preview, payload, content_type="application/json").status_code == 403
    own_scope = f"/api/tenants/{other.pk}/regions/{plant['region_id']}/plants/{plant['id']}/"
    assert (
        client.post(
            own_scope + "production/changes/preview/", payload, content_type="application/json"
        ).status_code
        == 404
    )


def test_forecast_query_validation_and_plant_edit_csrf() -> None:
    client, base, plant = setup_plant()
    detail = f"{base}{plant['id']}/"
    assert client.get(detail + "forecast/?date=2020-01-01&resolution_minutes=30").status_code == 400
    assert (
        client.get(detail + "forecast/?date=2020-01-01&as_of=2020-01-01T09:00:00").status_code
        == 400
    )
    assert (
        client.put(
            detail,
            {
                "name": "PV",
                "inverter_capacity_mw": True,
                "expected_revision": 1,
                "mounting_type": "fixed",
                "production_start": plant_today(),
            },
            content_type="application/json",
        ).status_code
        == 400
    )
    guarded = Client(enforce_csrf_checks=True)
    guarded.force_login(User.objects.get(username="member"))
    assert (
        guarded.put(
            detail,
            {
                "name": "PV",
                "inverter_capacity_mw": 1,
                "expected_revision": 1,
                "production_start": plant_today(),
                "mounting_type": "fixed",
            },
            content_type="application/json",
        ).status_code
        == 403
    )


def test_provider_archive_keeps_the_clipped_figures_at_each_resolution() -> None:
    client, base, plant = setup_plant()
    detail = f"{base}{plant['id']}/"
    row = plant["capacity"]["rows"][0]
    response = client.post(
        detail + "capacity/",
        {
            "operation": "correct",
            "entry": row["entry"],
            "revision": plant["capacity"]["revision"],
            "first_day": row["first_day"],
            "dc_capacity_mw": 1,
            "export_limit_mw": 0.5,
            "inverter_station_count": row["inverter_station_count"],
        },
        content_type="application/json",
    )
    assert response.status_code == 200
    configuration = Plant.objects.get(pk=plant["id"]).current_configuration
    assert configuration is not None
    binding = configuration.binding
    assert binding is not None
    now = timezone.now()
    target = now.astimezone(ZoneInfo("Europe/Istanbul")).date() + timedelta(days=1)
    start = datetime.combine(target, time.min, ZoneInfo("Europe/Istanbul"))
    job = CollectionJob.objects.create(
        binding=binding, target_date=target, scheduled_for=now, available_at=now
    )
    snapshot = ForecastSnapshot.objects.create(
        job=job,
        binding=binding,
        source_kind="forecast",
        collected_at=now,
        raw_payload={},
        normalized_intervals=[
            {
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=30)).isoformat(),
                "power_kw": 1,
            },
            {
                "start": (start + timedelta(minutes=30)).isoformat(),
                "end": (start + timedelta(hours=1)).isoformat(),
                "power_kw": 0.2,
            },
        ],
    )
    from pyracast.plants.forecasting import power_intervals
    from pyracast.plants.numerics import MODEL_VERSION
    from tests.support.method_issues import rows_at

    publish_snapshot(snapshot)
    stored = ForecastIssuance.objects.get(snapshot=snapshot)
    rows = rows_at(configuration.plant_id, snapshot.collected_at)
    assert [
        interval.power_mw
        for interval in power_intervals(
            snapshot, configuration, model_version=MODEL_VERSION, rows=rows
        )
    ] == [1.0, 0.2]
    import math

    assert set(stored.payloads) == {"15", "60"}
    assert stored.payloads["60"]["intervals"][0]["energy_mwh"] == 0.5 * 0.5 + 0.2 * 0.5
    assert stored.payloads["15"]["resolution_minutes"] == 15
    assert (
        math.fsum(row["energy_mwh"] for row in stored.payloads["15"]["intervals"][:4])
        == stored.payloads["60"]["intervals"][0]["energy_mwh"]
    )
    query = f"{detail}forecast/?date={target.isoformat()}"
    quarter = client.get(query + "&resolution_minutes=15")
    hour = client.get(query + "&resolution_minutes=60")
    assert client.get(query + "&resolution_minutes=30").status_code == 400
    assert quarter.status_code == 200
    assert hour.status_code == 200
    assert quarter.json()["result"] is quarter.json()["issue"] is None
    assert hour.json()["result"] is hour.json()["issue"] is None


def test_numeric_and_datetime_fields_reject_invalid_values() -> None:
    for value in (float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            FiniteFloat().run_validation(value)
    for timestamp in (42, "2020-99-01T00:00:00Z", "nonsense"):
        with pytest.raises(ValidationError):
            AwareDateTime().run_validation(timestamp)


def test_openapi_exposes_only_the_plant_forecast_component() -> None:
    output = StringIO()
    call_command(
        "spectacular", format="openapi-json", validate=True, fail_on_warn=True, stdout=output
    )
    schema = json.loads(output.getvalue())
    components = schema["components"]["schemas"]
    assert "ForecastOutput" not in components
    assert "regional_irradiance" not in components["PlantForecastOutput"]["properties"]
    assert "binding_id" not in components["PlantForecastOutput"]["properties"]


def test_plant_creation_requires_regime_answers_and_accepts_optional_feeds_consumer() -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
    payload = {
        "name": "Direct Regime Plant",
        "mount_card": "ground_fixed",
        "direction": "south",
        "dc_capacity_mw": 10.0,
        "permitted_power_mw": 8.0,
        "production_start": plant_today().isoformat(),
        "site_equipment": "none",
    }

    missing = client.post(base, payload, content_type="application/json")
    assert missing.status_code == 400
    assert "licence_choice" in missing.json()["fields"]

    mismatched = client.post(
        base,
        {**payload, "licence_choice": "licensed", "seller": "none"},
        content_type="application/json",
    )
    assert mismatched.status_code == 400
    assert "seller" in mismatched.json()["fields"]

    licensed_surplus = client.post(
        base,
        {
            **payload,
            "licence_choice": "licensed",
            "seller": "self",
            "surplus_to_grid": "yes",
        },
        content_type="application/json",
    )
    assert licensed_surplus.status_code == 400
    assert "surplus_to_grid" in licensed_surplus.json()["fields"]

    created = client.post(
        base,
        {
            **payload,
            "licence_choice": "unlicensed_all_grid",
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    regime = created.json()["regime"]
    assert regime["revision"] == 1
    row = regime["rows"][0]
    assert row["first_day"] == plant_today().isoformat()
    assert row["licence_kind"] == "unlicensed"
    assert row["seller"] == "incumbent_supplier"
    assert row["feeds_consumer_at_connection_point"] is False
    assert row["field_sources"]["feeds_consumer_at_connection_point"] == "declared"


def test_browser_seeded_forecast_reads_without_faults_or_malformed_evidence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    system = make_system()
    days = seed_forecast_days(system)
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
    created = client.post(
        base,
        {
            "name": "Browser plant",
            "mount_card": "tracker",
            "dc_capacity_mw": 130,
            "permitted_power_mw": 100,
            "production_start": "2025-01-01",
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    plant = Plant.objects.select_related("current_configuration").get(pk=created.json()["id"])
    issue_forecast_days(plant, days, system.admin)

    assert seeded_hourly_rows(system.binding, days.target) == 12
    assert seeded_hourly_rows(system.binding, days.today) == 24

    with caplog.at_level("WARNING"):
        for target_day in (days.target, days.today):
            response = client.get(
                f"{base}{plant.pk}/forecast/",
                {"date": target_day.isoformat(), "resolution_minutes": "60"},
            )
            assert response.status_code == 200, response.content
            body = response.json()
            assert body["assumed_state"] is not None
            assert body["assumed_state"]["whole_plant"] is True
            assert body["assumed_state"]["panels_mwp"] == 130
            assert (body["forecast_update"] or {}).get("state") != "failed"

        outage_start = timezone.now() - timedelta(minutes=10)
        reported = client.post(
            f"{base}{plant.pk}/outages/",
            {
                "kind": "inverter",
                "title": "Browser inverter outage",
                "starts_at": outage_start.isoformat(),
                "effect": "plant_stopped",
            },
            content_type="application/json",
        )
        assert reported.status_code == 201, reported.content
        outage = reported.json()
        ended = client.post(
            f"{base}{plant.pk}/outages/{outage['id']}/resolve/",
            {
                "ends_at": (outage_start + timedelta(minutes=5)).isoformat(),
                "expected_revision": outage["revision"],
            },
            content_type="application/json",
        )
        assert ended.status_code == 200, ended.content

        for target_day in (days.target, days.today):
            response = client.get(
                f"{base}{plant.pk}/forecast/",
                {"date": target_day.isoformat(), "resolution_minutes": "60"},
            )
            assert response.status_code == 200, response.content
            body = response.json()
            assert body["assumed_state"] is not None
            assert (body["forecast_update"] or {}).get("state") != "failed"

    messages = [record.getMessage() for record in caplog.records]
    assert not any("forecast_read_fault" in msg for msg in messages), messages
    assert not any("forecast_update_malformed_evidence" in msg for msg in messages), messages
