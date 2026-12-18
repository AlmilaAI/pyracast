import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest
from allauth.account.models import EmailAddress
from django.apps.registry import Apps
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.connections.operations import create_account
from pyracast.forecast_method.contract import DatedFacts, Member
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.validation import validate_binding
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.assemble import facts_digest, history_digest, meter_digest
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import prepare_recorded_issue, recorded_inputs_match
from pyracast.method_forecasts.outage_runtime import _claim, evaluate_claim
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.openmeteo.satellite import SATELLITE_MODEL
from pyracast.plants import tracking
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.forecasting import forecast_payload
from pyracast.plants.models import (
    ForecastSeries,
    MethodIssue,
    Plant,
    PlantMethodFacts,
    PlantRegimeEvidence,
    ProductionObservation,
    PublishedSeries,
)
from pyracast.plants.outage_signals import initial_checkpoint
from pyracast.regions.models import Region
from tests.support.approvals import approve_region
from tests.support.domain import FakeAdapter, System, seed_binding
from tests.support.method_issues import HISTORY_FROM, recorded_access
from tests.support.migrations import (
    checks,
    forward,
    historical_create,
    legacy_system,
    migrate,
    migrate_schema,
    reset_to_leaf,
    table_columns,
)
from tests.support.morning import DAY, HOUR, REFERENCE, TODAY, Morning, hold_run, morning_version
from tests.support.notifications import LOCAL_MAIL, member_set
from tests.support.outage_scan import decision_evidence, serve_ghi
from tests.support.plant_operations import snapshot_for

pytestmark = pytest.mark.django_db(transaction=True)

PREDECESSOR = ("plants", "0026_capacity_row_station_count")
TARGET = ("plants", "0027_capacity_layout")
TRACKER_PROVENANCE = {
    "placement": "assumed",
    "axis_azimuth": "assumed",
    "gcr": "assumed",
    "max_angle": "assumed",
    "backtrack": "assumed",
    "gamma_pdc": "assumed",
    "thermal_class": "assumed",
}
FIXED_PROVENANCE = {
    "placement": "assumed",
    "tilt": "assumed",
    "azimuth": "assumed",
    "gamma_pdc": "assumed",
    "thermal_class": "assumed",
}

BASELINE_ISSUES_SHA = "4dd9bc82e7009c84098afc64ec04e146d5543fce1db7ce1c4592d001ba98248b"
BASELINE_REF_A = {
    "configuration": {
        "dc_capacity_mw": 130.48,
        "export_limit_mw": 100.0,
        "inverter_capacity_mw": None,
        "measurement_basis": "net_export",
        "revision": 1,
    },
    "energy_mwh": 2148.35699948231,
    "limit_mw": 100.0,
    "model_version": "tracking-geometry-transfer-v1",
    "quality_flags": [
        "unvalidated_plant_proxy",
        "unvalidated_reference_transfer",
        "assumed_tracker_geometry",
        "uncalibrated",
    ],
}
BASELINE_REF_B = {
    "configuration": {
        "dc_capacity_mw": 130.48,
        "export_limit_mw": 100.0,
        "inverter_capacity_mw": 90.0,
        "measurement_basis": "net_export",
        "revision": 1,
    },
    "energy_mwh": 2077.6459078947832,
    "limit_mw": 90.0,
    "model_version": "tracking-geometry-transfer-v1",
    "quality_flags": [
        "unvalidated_plant_proxy",
        "unvalidated_reference_transfer",
        "assumed_tracker_geometry",
        "uncalibrated",
    ],
}
BASELINE_OUTAGE_STATE: dict[str, Any] = {
    "active": None,
    "baseline": None,
    "healthy_through": None,
    "onset": [],
    "recovery": [],
    "reference_model": f"{SATELLITE_MODEL}/{tracking.DEFAULT_MODEL}",
    "reference_source": OutageReferenceSource.SATELLITE.value,
    "seed": [],
}
BASELINE_EMAIL_SUBJECT = "Plant a: forecast for Fri 4 Dec"


def _historical(apps: Apps, app: str, name: str) -> Any:
    return cast("Any", apps.get_model(app, name))._default_manager


def _region(apps: Apps, tenant_id: int, name: str, lat: float, lon: float) -> Any:
    return historical_create(
        apps,
        Region,
        tenant_id=tenant_id,
        name=name,
        latitude=lat,
        longitude=lon,
        timezone="Europe/Istanbul",
    )


def _approved_plant(
    apps: Apps,
    system: System,
    region: Any,
    name: str,
    *,
    mounting_type: str,
    ac_mw: float | None,
    rows: list[tuple[int, date, float, float, int | None]],
) -> tuple[Any, Any, Any]:
    plant = _historical(apps, "plants", "Plant").create(region_id=region.pk, name=name)
    configuration = _historical(apps, "plants", "PlantConfiguration").create(
        plant_id=plant.pk,
        region_id=region.pk,
        binding_id=system.binding.pk if region.pk == system.region.pk else None,
        revision=1,
        region_revision=region.revision,
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
        mounting_type=mounting_type,
        inverter_capacity_mw=ac_mw,
        production_start=date(2025, 10, 23),
        measurement_basis="net_export",
        created_by_id=system.member.pk,
    )
    plant.current_configuration_id = configuration.pk
    plant.save(update_fields=("current_configuration",))
    capacity = _historical(apps, "plants", "PlantCapacity").create(
        plant_id=plant.pk,
        revision=1,
        recorded_at=REFERENCE - 4 * DAY,
        actor_id=system.admin.pk,
        origin="system",
    )
    for entry, first_day, export_mw, dc_mw, station_count in rows:
        _historical(apps, "plants", "PlantCapacityRow").create(
            capacity_id=capacity.pk,
            entry=entry,
            first_day=first_day,
            export_limit_mw=export_mw,
            dc_capacity_mw=dc_mw,
            inverter_station_count=station_count,
        )
    return plant, configuration, capacity


def test_layout_migration_backfills_shapes_and_reverses() -> None:
    apps = migrate_schema(PREDECESSOR)
    try:
        system = legacy_system(apps)
        # (a) Production-like shape: 2 approved tracking plants, 3 capacity rows, AC/stations null.
        live_one, live_one_cfg, live_one_cap = _approved_plant(
            apps,
            system,
            system.region,
            "Live tracker one",
            mounting_type="tracking",
            ac_mw=None,
            rows=[
                (1, date(2025, 11, 1), 93.01, 121.08, None),
                (2, date(2026, 3, 8), 100.0, 130.48, None),
            ],
        )
        live_two_region = _region(apps, system.tenant.pk, "Live site two", 39.5, 34.5)
        live_two, _, _ = _approved_plant(
            apps,
            system,
            live_two_region,
            "Live tracker two",
            mounting_type="tracking",
            ac_mw=None,
            rows=[(1, date(2025, 11, 1), 100.0, 130.48, None)],
        )
        # Pre-migration MethodIssue without layout_sha256.
        facts = _historical(apps, "plants", "PlantMethodFacts").create(
            plant_id=live_one.pk,
            revision=1,
            altitude_m=1000.0,
            latitude=system.region.latitude,
            longitude=system.region.longitude,
            history_from=date(2025, 11, 1),
            recorded_at=REFERENCE - 4 * DAY,
            actor_id=system.admin.pk,
            reason="Pre-migration facts",
        )
        slot = datetime(2026, 11, 28, 5, 40, tzinfo=UTC)
        expected_facts = (
            DatedFacts(date(2025, 11, 1), 121.08, 93.01),
            DatedFacts(date(2026, 3, 8), 130.48, 100.0),
        )
        issue = _historical(apps, "plants", "MethodIssue").create(
            plant_id=live_one.pk,
            capacity_id=live_one_cap.pk,
            configuration_id=live_one_cfg.pk,
            facts_id=facts.pk,
            version="open-blend-v2",
            slot_at=slot,
            reference_at=slot,
            target_date=date(2026, 11, 29),
            cutoff_at=slot + DAY,
            issued_at=slot,
            mode="paid",
            status="issued",
            payloads={},
            outage_scenarios={},
            steps=[],
            inputs={
                "as_of": slot.isoformat(),
                "site": {
                    "latitude": system.region.latitude,
                    "longitude": system.region.longitude,
                    "timezone": system.region.timezone,
                },
                "history_sha256": history_digest(()),
                "weather_ids": [],
                "meter_sha256": meter_digest(()),
                "meter_snapshot_ids": [],
                "incident_revision_ids": [],
                "facts_sha256": facts_digest(expected_facts),
                "target_runs": {},
                "provider_outcomes": {},
            },
        )

        # (b) Fixed plant with AC 5.0 and inverter_station_count=3.
        fixed_region = _region(apps, system.tenant.pk, "Fixed site", 38.0, 32.0)
        fixed_plant, _, _ = _approved_plant(
            apps,
            system,
            fixed_region,
            "Fixed plant",
            mounting_type="fixed",
            ac_mw=5.0,
            rows=[(1, date(2025, 11, 1), 4.5, 6.0, 3)],
        )

        # (c) Approved tracking plant with a pending fixed submission (approved takes precedence).
        reapproval_region = _region(apps, system.tenant.pk, "Reapproval site", 37.5, 31.5)
        reapproval_plant, reapproval_cfg, _ = _approved_plant(
            apps,
            system,
            reapproval_region,
            "Approved tracker with pending fixed submission",
            mounting_type="tracking",
            ac_mw=None,
            rows=[(1, date(2025, 11, 1), 10.0, 12.0, None)],
        )
        _historical(apps, "plants", "PlantSubmission").create(
            plant_id=reapproval_plant.pk,
            mounting_type="fixed",
            inverter_capacity_mw=9.0,
            production_start=date(2025, 10, 23),
            measurement_basis="net_export",
            submitted_by_id=system.member.pk,
            base_configuration_id=reapproval_cfg.pk,
        )

        # (d) Never-approved pending plant with only PlantSubmission.
        pending_region = _region(apps, system.tenant.pk, "Pending site", 37.0, 31.0)
        pending_plant = _historical(apps, "plants", "Plant").create(
            region_id=pending_region.pk, name="Never approved fixed plant"
        )
        _historical(apps, "plants", "PlantSubmission").create(
            plant_id=pending_plant.pk,
            mounting_type="fixed",
            inverter_capacity_mw=4.5,
            production_start=date(2025, 10, 23),
            measurement_basis="net_export",
            submitted_by_id=system.member.pk,
            base_configuration_id=None,
        )
        pending_cap = _historical(apps, "plants", "PlantCapacity").create(
            plant_id=pending_plant.pk,
            revision=1,
            recorded_at=REFERENCE - 4 * DAY,
            actor_id=system.member.pk,
            origin="workspace",
        )
        _historical(apps, "plants", "PlantCapacityRow").create(
            capacity_id=pending_cap.pk,
            entry=1,
            first_day=date(2025, 11, 1),
            export_limit_mw=4.0,
            dc_capacity_mw=5.0,
            inverter_station_count=None,
        )

        # (e) Bare plant without any capacity revision (skipped forward, defaulted on reverse).
        bare_region = _region(apps, system.tenant.pk, "Bare site", 36.5, 30.5)
        _historical(apps, "plants", "Plant").create(region_id=bare_region.pk, name="Bare plant")

        migrate(TARGET)

        assert "mounting_type" not in table_columns("plants_plantconfiguration")
        assert "inverter_capacity_mw" not in table_columns("plants_plantconfiguration")
        assert "mounting_type" not in table_columns("plants_plantsubmission")
        assert "inverter_capacity_mw" not in table_columns("plants_plantsubmission")

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT cap.plant_id, r.entry, r.inverter_capacity_mw,
                       r.storage_present, r.other_generation_present, r.provenance,
                       a.position, a.dc_share, a.placement, a.mount,
                       a.tilt, a.azimuth, a.axis_azimuth, a.gcr, a.max_angle, a.backtrack,
                       a.gamma_pdc, a.thermal_class, a.provenance
                  FROM plants_plantcapacityrow r
                  JOIN plants_plantcapacity cap ON cap.id = r.capacity_id
                  JOIN plants_plantcapacityarray a ON a.row_id = r.id
                 ORDER BY cap.plant_id, r.entry, a.position
                """
            )
            migrated_rows = cursor.fetchall()
            assert len(migrated_rows) == 6
            by_plant: dict[int, list[tuple[Any, ...]]] = {}
            for item in migrated_rows:
                by_plant.setdefault(item[0], []).append(item)

            def _jsonb(value: Any) -> Any:
                return json.loads(value) if isinstance(value, str) else value

            for tracker_id, expected_entries in (
                (live_one.pk, [1, 2]),
                (live_two.pk, [1]),
                (reapproval_plant.pk, [1]),
            ):
                rows_for_plant = by_plant[tracker_id]
                assert [row[1] for row in rows_for_plant] == expected_entries
                for row in rows_for_plant:
                    assert (*row[2:5], _jsonb(row[5])) == (None, None, None, {})
                    assert (*row[6:18], _jsonb(row[18])) == (
                        1,
                        Decimal("1.000000"),
                        "ground",
                        "single_axis",
                        None,
                        None,
                        180.0,
                        0.45,
                        55.0,
                        True,
                        -0.0035,
                        "freestanding",
                        TRACKER_PROVENANCE,
                    )

            for fixed_id, expected_ac in ((fixed_plant.pk, 5.0), (pending_plant.pk, 4.5)):
                (row,) = by_plant[fixed_id]
                assert (*row[2:5], _jsonb(row[5])) == (expected_ac, None, None, {})
                assert (*row[6:18], _jsonb(row[18])) == (
                    1,
                    Decimal("1.000000"),
                    "ground",
                    "fixed",
                    30.0,
                    180.0,
                    None,
                    None,
                    None,
                    None,
                    -0.0035,
                    "freestanding",
                    FIXED_PROVENANCE,
                )

            cursor.execute(
                """
                SELECT cap.plant_id, s.number, s.name, s.ac_capacity_mw,
                       s.inverter_make, s.provenance
                  FROM plants_plantcapacitystation s
                  JOIN plants_plantcapacityrow r ON r.id = s.row_id
                  JOIN plants_plantcapacity cap ON cap.id = r.capacity_id
                 ORDER BY cap.plant_id, s.number
                """
            )
            stations = cursor.fetchall()
            assert [(*item[:5], _jsonb(item[5])) for item in stations] == [
                (fixed_plant.pk, number, "", None, "", {}) for number in (1, 2, 3)
            ]

            # Immutability trigger on PlantCapacityRow stays enabled after migration.
            with pytest.raises(IntegrityError), transaction.atomic():
                cursor.execute("UPDATE plants_plantcapacityrow SET dc_capacity_mw = 999")

        # Advance to leaf without flushing data and verify pre-migration MethodIssue replays equal.
        forward()
        stored_issue = MethodIssue.objects.select_related("capacity", "facts").get(pk=issue.pk)
        assert "layout_sha256" not in stored_issue.inputs
        replay = prepare_recorded_issue(stored_issue)
        assert recorded_inputs_match(stored_issue, replay)

        # Reverse migration back to predecessor restores fields and checks.
        migrate(PREDECESSOR)
        assert {"mounting_type", "inverter_capacity_mw"} <= set(
            table_columns("plants_plantconfiguration")
        )
        assert {"mounting_type", "inverter_capacity_mw"} <= set(
            table_columns("plants_plantsubmission")
        )
        assert {
            "plantconfiguration_mounting_type_chk",
            "plantconfiguration_inverter_capacity_mw_chk",
        } <= checks("plants_plantconfiguration")
        assert {
            "plantsubmission_mounting_type_chk",
            "plantsubmission_inverter_capacity_mw_chk",
        } <= checks("plants_plantsubmission")
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT plant_id, mounting_type, inverter_capacity_mw
                  FROM plants_plantconfiguration
                 ORDER BY plant_id
                """
            )
            configurations = cursor.fetchall()
            assert configurations == [
                (live_one.pk, "tracking", None),
                (live_two.pk, "tracking", None),
                (fixed_plant.pk, "fixed", 5.0),
                (reapproval_plant.pk, "tracking", None),
            ]
            cursor.execute(
                """
                SELECT plant_id, mounting_type, inverter_capacity_mw
                  FROM plants_plantsubmission
                 ORDER BY plant_id
                """
            )
            submissions = cursor.fetchall()
            assert submissions == [
                (reapproval_plant.pk, "tracking", None),
                (pending_plant.pk, "fixed", 4.5),
            ]
            with pytest.raises(IntegrityError), transaction.atomic():
                cursor.execute("UPDATE plants_plantcapacityrow SET dc_capacity_mw = 999")
    finally:
        reset_to_leaf()


def test_migrated_tracker_plant_produces_identical_forecasts_outage_caps_and_email(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    apps = migrate_schema(PREDECESSOR)
    try:
        recorded_access(monkeypatch, settings)
        settings.MAILERS = LOCAL_MAIL
        monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 4 * DAY)

        def seed_historical_tracker(label: str, ac_mw: float | None) -> tuple[int, int, int, int]:
            member = User.objects.create(username=f"{label}-member", email=f"{label}@example.com")
            EmailAddress.objects.create(
                user=member, email=member.email, primary=True, verified=True
            )
            admin = User.objects.create(username=f"{label}-admin", is_staff=True, is_superuser=True)
            tenant = _historical(apps, "accounts", "Tenant").create(name=f"Tenant {label}")
            _historical(apps, "accounts", "Membership").create(
                tenant_id=tenant.pk, user_id=member.pk, role="admin"
            )
            region = _historical(apps, "regions", "Region").create(
                tenant_id=tenant.pk,
                name=f"Site {label}",
                latitude=39.0,
                longitude=35.0,
                timezone="Europe/Istanbul",
                revision=1,
                status="approved",
                approved_revision=1,
                approved_at=REFERENCE - 4 * DAY,
            )
            account = _historical(apps, "connections", "ProviderAccount").create(
                provider="fixture", external_account_id=f"{label}-acct"
            )
            binding = _historical(apps, "connections", "SiteBinding").create(
                region_id=region.pk,
                provider_account_id=account.pk,
                region_revision=1,
                latitude=39.0,
                longitude=35.0,
                timezone="Europe/Istanbul",
                site_id=f"{label}-site",
                capacity_kw=1.0,
                dc_capacity_kw=1.0,
                losses_percent=0.0,
                capacity_semantics_verified=True,
                settings_verification_reference="fixture-development-only",
                health="healthy",
                validated_at=REFERENCE - 4 * DAY - timedelta(hours=1),
                validated_credential_revision=1,
            )
            region.approved_binding_id = binding.pk
            region.save(update_fields=("approved_binding",))
            plant = _historical(apps, "plants", "Plant").create(
                region_id=region.pk, name=f"Plant {label}"
            )
            cfg = _historical(apps, "plants", "PlantConfiguration").create(
                plant_id=plant.pk,
                region_id=region.pk,
                binding_id=binding.pk,
                revision=1,
                region_revision=1,
                latitude=39.0,
                longitude=35.0,
                timezone="Europe/Istanbul",
                mounting_type="tracking",
                inverter_capacity_mw=ac_mw,
                production_start=date(2025, 10, 23),
                measurement_basis="net_export",
                created_by_id=member.pk,
            )
            plant.current_configuration_id = cfg.pk
            plant.save(update_fields=("current_configuration",))
            cap = _historical(apps, "plants", "PlantCapacity").create(
                plant_id=plant.pk,
                revision=1,
                recorded_at=REFERENCE - 4 * DAY,
                actor_id=admin.pk,
                origin="system",
            )
            _historical(apps, "plants", "PlantCapacityRow").create(
                capacity_id=cap.pk,
                entry=1,
                first_day=HISTORY_FROM,
                export_limit_mw=100.0,
                dc_capacity_mw=130.48,
                inverter_station_count=None,
            )
            facts = _historical(apps, "plants", "PlantMethodFacts").create(
                plant_id=plant.pk,
                revision=1,
                altitude_m=1000.0,
                latitude=39.0,
                longitude=35.0,
                history_from=HISTORY_FROM,
                recorded_at=REFERENCE - 4 * DAY,
                actor_id=admin.pk,
                reason="Baseline",
            )
            return plant.pk, facts.pk, member.pk, admin.pk

        plant_a_id, facts_a_id, member_a_id, admin_a_id = seed_historical_tracker("a", None)
        plant_b_id, _, member_b_id, admin_b_id = seed_historical_tracker("b", 90.0)

        migrate(TARGET)
        forward()

        plant_a = Plant.objects.select_related(
            "region__tenant", "region__approved_binding__provider_account", "current_configuration"
        ).get(pk=plant_a_id)
        plant_b = Plant.objects.select_related(
            "region__tenant", "region__approved_binding__provider_account", "current_configuration"
        ).get(pk=plant_b_id)
        facts_a = PlantMethodFacts.objects.get(pk=facts_a_id)
        member_a = User.objects.get(pk=member_a_id)
        admin_a = User.objects.get(pk=admin_a_id)
        member_b = User.objects.get(pk=member_b_id)
        admin_b = User.objects.get(pk=admin_b_id)
        assert plant_a.region.approved_binding is not None
        assert plant_b.region.approved_binding is not None
        sys_a = System(
            member_a,
            admin_a,
            plant_a.region.tenant,
            plant_a.region,
            plant_a.region.approved_binding.provider_account,
            plant_a.region.approved_binding,
        )
        sys_b = System(
            member_b,
            admin_b,
            plant_b.region.tenant,
            plant_b.region,
            plant_b.region.approved_binding.provider_account,
            plant_b.region.approved_binding,
        )

        # Also create an identical fresh tracker plant via the live customer API.
        member_c = User.objects.create(username="c-member", email="c@example.com")
        EmailAddress.objects.create(
            user=member_c, email=member_c.email, primary=True, verified=True
        )
        admin_c = User.objects.create(username="c-admin", is_staff=True, is_superuser=True)
        tenant_c = Tenant.objects.create(name="Tenant c")
        Membership.objects.create(user=member_c, tenant=tenant_c, role=WorkspaceRole.ADMIN)
        client_c = Client()
        client_c.force_login(member_c)
        created = client_c.post(
            f"/api/tenants/{tenant_c.pk}/sites/",
            {
                "name": "Plant c",
                "latitude": 39.0,
                "longitude": 35.0,
                "mount_card": "tracker",
                "production_start": HISTORY_FROM.isoformat(),
                "dc_capacity_mw": 130.48,
                "permitted_power_mw": 100.0,
                "licence_choice": "licensed",
                "seller": "self",
                "site_equipment": "none",
            },
            content_type="application/json",
        )
        assert created.status_code == 201, created.content
        region_c = Region.objects.get(pk=created.json()["id"])
        acct_c = create_account(
            admin_c, provider="fixture", external_account_id="c-acct", api_key=""
        )
        binding_c = seed_binding(
            admin_c,
            region_c.pk,
            provider_account_id=acct_c.pk,
            site_id="c-site",
            capacity_kw=1.0,
            dc_capacity_kw=1.0,
            losses_percent=0.0,
            capacity_semantics_verified=True,
        )
        validate_binding(
            admin_c, binding_c.pk, FakeAdapter(), REFERENCE - 4 * DAY - timedelta(hours=1)
        )
        PlantRegimeEvidence.objects.create(
            plant=Plant.objects.get(region=region_c),
            checked_by=admin_c,
            checked_at=REFERENCE - 4 * DAY,
            kind="epdk_licence",
            reference="Regime",
        )
        approve_region(
            admin_c, region_c.pk, binding_c.pk, REFERENCE - 4 * DAY, verified_market_code=False
        )
        CollectionJob.objects.filter(binding=binding_c).update(status="succeeded")
        plant_c = Plant.objects.select_related("region__tenant", "current_configuration").get(
            region=region_c
        )
        facts_c = PlantMethodFacts.objects.create(
            plant=plant_c,
            revision=1,
            altitude_m=1000.0,
            latitude=39.0,
            longitude=35.0,
            history_from=HISTORY_FROM,
            recorded_at=REFERENCE - 4 * DAY,
            actor=admin_c,
            reason="Fresh baseline",
        )
        sys_c = System(member_c, admin_c, tenant_c, region_c, acct_c, binding_c)

        PublishedSeries.objects.create(
            plant=plant_a,
            series=ForecastSeries.OPEN_BLEND_V2,
            first_day=TODAY - 4 * DAY,
            recorded_at=REFERENCE - 4 * DAY,
            actor=admin_a,
            reason="Published",
        )
        configure_reminders(
            WorkspaceMember(member_a),
            sys_a.tenant.pk,
            sys_a.region.pk,
            expected_member_set=member_set(sys_a.tenant.pk),
            language="en",
            enabled=True,
            recipients=[member_a.email],
            times=["10:00"],
            now=REFERENCE - timedelta(minutes=10),
        )
        scenario_a = Morning(sys_a, plant_a, facts_a, monkeypatch)
        monkeypatch.setattr(timezone, "now", lambda: scenario_a.now)
        clock = SimpleNamespace(now=lambda _: scenario_a.now)
        monkeypatch.setattr("pyracast.forecasts.runtime.datetime", clock)
        monkeypatch.setattr("pyracast.notifications.runtime.datetime", clock)
        scenario_a.transport()
        scenario_a.hold_previous()
        for member_name in Member:
            hold_run(member_name, gate_run(member_name, REFERENCE), REFERENCE)
        morning_version(scenario_a)
        scenario_a.meter_day(TODAY - 2 * DAY, energy_mwh=25.0)
        scenario_c = Morning(sys_c, plant_c, facts_c, monkeypatch)
        scenario_c.meter_day(TODAY - 2 * DAY, energy_mwh=25.0)
        scenario_a.cycle(REFERENCE)

        def issue_digest(plant_obj: Plant) -> str:
            payload_rows = [
                {
                    "target_date": row.target_date.isoformat(),
                    "status": row.status,
                    "version": row.version,
                    "mode": row.mode,
                    "facts_sha256": row.inputs["facts_sha256"],
                    "payload_60": {
                        key: ({**val, "id": 1} if key == "configuration" else val)
                        for key, val in cast(dict[str, Any], row.payloads)["60"].items()
                        if key != "provenance"
                    },
                    "steps": row.steps,
                }
                for row in MethodIssue.objects.filter(plant=plant_obj).order_by("target_date")
            ]
            assert len(payload_rows) == 3
            return hashlib.sha256(json.dumps(payload_rows, sort_keys=True).encode()).hexdigest()

        assert issue_digest(plant_a) == BASELINE_ISSUES_SHA
        assert issue_digest(plant_c) == BASELINE_ISSUES_SHA

        for expected_ref, sys_x, plant_x in (
            (BASELINE_REF_A, sys_a, plant_a),
            (BASELINE_REF_A, sys_c, plant_c),
            (BASELINE_REF_B, sys_b, plant_b),
        ):
            cfg = plant_x.current_configuration
            assert cfg is not None
            rows = capacity_rows(current_capacity(plant_x.pk))
            snap = snapshot_for(
                sys_x, TODAY, power_kw=0.65, collected_at=REFERENCE - timedelta(hours=2)
            )
            payload = forecast_payload(
                cfg,
                snap,
                None,
                TODAY,
                60,
                model_version=tracking.DEFAULT_MODEL,
                rows=rows,
            )
            cfg_payload = cast(dict[str, Any], payload["configuration"])
            actual_ref = {
                "model_version": payload["model_version"],
                "limit_mw": payload["limit_mw"],
                "energy_mwh": payload["energy_mwh"],
                "quality_flags": payload["quality_flags"],
                "configuration": {k: v for k, v in cfg_payload.items() if k != "id"},
            }
            assert actual_ref == expected_ref

        from pyracast.plants.outage_signals import daily_comparison as orig_dc

        for expected_caps, sys_x, plant_x in (
            ([100.0, 100.0], sys_a, plant_a),
            ([100.0, 100.0], sys_c, plant_c),
            ([90.0, 90.0], sys_b, plant_b),
        ):
            cfg = plant_x.current_configuration
            assert cfg is not None
            OutageReferenceDecision.objects.create(
                configuration=cfg,
                meter_identity_id=None,
                source=OutageReferenceSource.SATELLITE,
                evidence=decision_evidence(cfg),
            )
            scan = OutageDetectionScan.objects.create(
                plant=plant_x,
                configuration=cfg,
                next_scan_at=REFERENCE,
                processed_through=TODAY - 3 * DAY,
                data_status=DetectionDataStatus.PENDING,
                checkpoint={
                    "detector": {
                        **initial_checkpoint(),
                        "reference_source": OutageReferenceSource.SATELLITE.value,
                        "reference_model": f"{SATELLITE_MODEL}/{tracking.DEFAULT_MODEL}",
                    },
                    "meter_identity": None,
                },
            )
            if plant_x.pk == plant_b.pk:
                start, _ = local_day_bounds(TODAY - 2 * DAY, sys_x.region.timezone)
                ProductionObservation.objects.bulk_create(
                    ProductionObservation(
                        plant=plant_x,
                        configuration=cfg,
                        measurement_basis=cfg.measurement_basis,
                        starts_at=start + offset * HOUR,
                        ends_at=start + (offset + 1) * HOUR,
                        energy_mwh=25.0,
                        source="Plant meter",
                        recorded_by=sys_x.member,
                    )
                    for offset in range(24)
                )
            serve_ghi(monkeypatch, settings)
            seen_caps: list[float] = []

            def wrapped_dc(
                *args: Any,
                _caps: list[float] = seen_caps,
                **kwargs: Any,
            ) -> Any:
                _caps.append(kwargs["cap_mw"])
                return orig_dc(*args, **kwargs)

            monkeypatch.setattr(outage_runtime, "daily_comparison", wrapped_dc)
            claim = _claim(scan.pk, REFERENCE)
            assert claim is not None
            result = evaluate_claim(claim, REFERENCE)
            monkeypatch.setattr(outage_runtime, "daily_comparison", orig_dc)
            assert seen_caps == expected_caps
            assert result.status == DetectionDataStatus.MISSING_PRODUCTION
            assert result.processed_through == date(2026, 12, 1)
            assert result.state == BASELINE_OUTAGE_STATE

        email_slot = datetime(2026, 12, 3, 7, 0, tzinfo=UTC)
        scenario_a.now = email_slot
        delivery_ids = enqueue_due(email_slot)
        assert len(delivery_ids) == 1
        mail.outbox.clear()
        delivered = process_notification(delivery_ids[0], email_slot)
        assert delivered
        assert len(mail.outbox) == 1
        assert mail.outbox[0].subject == BASELINE_EMAIL_SUBJECT + " · Tenant a"
        expected_body = (
            "Plant a: generation forecast\n"
            "Workspace: Tenant a\n\n"
            "Tomorrow (Fri 4 Dec 2026): 600.00 MWh\n"
            "Assumes: whole plant in service (130.48 MWp of panel capacity) since 1 Nov 2025\n"
            "Grid export limit: 100 MW · Meter point: Energy delivered to the grid · "
            "History used: 1 Nov 2025 \u2013 2 Dec 2026 (30 measured days)\n"
            "Today (Thu 3 Dec 2026): 600.00 MWh\n"
            "Assumes: whole plant in service (130.48 MWp of panel capacity) since 1 Nov 2025\n"
            "Grid export limit: 100 MW · Meter point: Energy delivered to the grid · "
            "History used: 1 Nov 2025 \u2013 1 Dec 2026 (30 measured days)\n\n"
            "Forecast data: 3 Dec 2026, 08:40 (UTC+3)\n"
            "Hourly values are in the attached Excel file.\n\n"
            "Open forecast in Pyracast:\n"
            f"https://testserver/app/w/{sys_a.tenant.pk}/plants/{sys_a.region.pk}"
            "/forecast/?date=2026-12-04\n\n"
            "--\n"
            "Forecast email of Plant a in Tenant a. "
            "The workspace's administrators manage who receives it."
        )
        assert mail.outbox[0].body == expected_body
    finally:
        reset_to_leaf()
