import struct
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import psycopg
import pytest
from django.db import DatabaseError, DataError, IntegrityError, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

from pyracast.energy import quantize_energy_mwh
from pyracast.schema_catalog import differences, read_catalog, recorded

pytestmark = pytest.mark.django_db(transaction=True)

PREDECESSOR = [
    ("plants", "0036_shadow_method_issues"),
    ("change_requests", "0005_outage_effect"),
]


def _db_prefix() -> str:
    source = str(connections["default"].settings_dict["NAME"])
    prefix = source.removeprefix("test_")[:24]
    assert prefix
    return prefix


def _admin_params() -> dict[str, Any]:
    params = dict(connections["default"].get_connection_params())
    params["dbname"] = "postgres"
    return params


@contextmanager
def _disposable_database(label: str) -> Iterator[str]:
    db_name = f"{_db_prefix()}_{label}_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(**_admin_params(), autocommit=True) as admin:
        admin.execute("SET statement_timeout = '300s'")
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    alias = f"disposable_{uuid.uuid4().hex[:12]}"
    base = connections.databases["default"]
    connections.databases[alias] = {
        **base,
        "NAME": db_name,
        "OPTIONS": dict(cast(dict[str, object], base.get("OPTIONS", {}))),
    }
    connections[alias].connect()
    try:
        yield alias
    finally:
        try:
            connections[alias].close()
        finally:
            with suppress(AttributeError):
                del connections[alias]
            connections.databases.pop(alias, None)
        with psycopg.connect(**_admin_params(), autocommit=True) as admin:
            admin.execute("SET statement_timeout = '300s'")
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


def test_decimal_energy_migration_converts_rows_in_place_and_preserves_guards_and_parity() -> None:
    with _disposable_database("dec_mig") as alias:
        db = connections[alias]
        executor = MigrationExecutor(db)
        executor.migrate(PREDECESSOR)
        apps = executor.loader.project_state(PREDECESSOR).apps

        User = apps.get_model("auth", "User")
        Tenant = apps.get_model("accounts", "Tenant")
        Membership = apps.get_model("accounts", "Membership")
        Region = apps.get_model("regions", "Region")
        ProviderAccount = apps.get_model("connections", "ProviderAccount")
        SiteBinding = apps.get_model("connections", "SiteBinding")
        Plant = apps.get_model("plants", "Plant")
        PlantConfiguration = apps.get_model("plants", "PlantConfiguration")
        ChangeRequest = apps.get_model("change_requests", "ChangeRequest")

        user = User.objects.using(alias).create(username="mig_admin")
        tenant = Tenant.objects.using(alias).create(name="Mig Workspace")
        membership = Membership.objects.using(alias).create(user=user, tenant=tenant, role="admin")
        now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
        region = Region.objects.using(alias).create(
            tenant=tenant,
            name="Mig Region",
            latitude=39.0,
            longitude=32.0,
            timezone="Europe/Istanbul",
            status="approved",
            revision=1,
            approved_revision=1,
            approved_at=now,
        )
        account = ProviderAccount.objects.using(alias).create(
            provider="fixture",
            external_account_id="acct-mig",
            encrypted_api_key="",
            authorization_reference="ref",
            daily_quota=10,
            enabled=True,
            credential_revision=1,
        )
        binding = SiteBinding.objects.using(alias).create(
            provider_account=account,
            region=region,
            region_revision=1,
            site_id="site-mig",
            latitude=39.0,
            longitude=32.0,
            timezone="Europe/Istanbul",
            capacity_kw=1000.0,
            azimuth_degrees=180.0,
            losses_percent=14.0,
            power_basis="dc",
            capacity_semantics_verified=True,
            settings_verification_reference="ref",
            health="healthy",
        )
        plant = Plant.objects.using(alias).create(
            region=region,
            name="Mig Plant",
            parameters_revision=1,
            automatic_calibration_enabled=False,
        )
        config = PlantConfiguration.objects.using(alias).create(
            plant=plant,
            region=region,
            region_revision=1,
            binding=binding,
            revision=1,
            latitude=39.0,
            longitude=32.0,
            timezone="Europe/Istanbul",
            production_start=datetime(2025, 1, 1, tzinfo=UTC).date(),
            measurement_basis="net_export",
            code_run=0,
            eic="",
            created_by=user,
        )
        Plant.objects.using(alias).filter(pk=plant.pk).update(current_configuration=config)

        live_region = Region.objects.using(alias).create(
            tenant=tenant,
            name="Synthetic Hourly Region",
            latitude=39.1,
            longitude=32.1,
            timezone="Europe/Istanbul",
            status="approved",
            revision=1,
            approved_revision=1,
            approved_at=now,
        )
        live_binding = SiteBinding.objects.using(alias).create(
            provider_account=account,
            region=live_region,
            region_revision=1,
            site_id="site-live",
            latitude=39.1,
            longitude=32.1,
            timezone="Europe/Istanbul",
            capacity_kw=1000.0,
            azimuth_degrees=180.0,
            losses_percent=14.0,
            power_basis="dc",
            capacity_semantics_verified=True,
            settings_verification_reference="ref",
            health="healthy",
        )
        live_plant = Plant.objects.using(alias).create(
            region=live_region,
            name="Synthetic Hourly Plant",
            parameters_revision=1,
            automatic_calibration_enabled=False,
        )
        live_config = PlantConfiguration.objects.using(alias).create(
            plant=live_plant,
            region=live_region,
            region_revision=1,
            binding=live_binding,
            revision=1,
            latitude=39.1,
            longitude=32.1,
            timezone="Europe/Istanbul",
            production_start=datetime(2025, 1, 1, tzinfo=UTC).date(),
            measurement_basis="net_export",
            code_run=0,
            eic="",
            created_by=user,
        )
        Plant.objects.using(alias).filter(pk=live_plant.pk).update(
            current_configuration=live_config
        )

        change_request = ChangeRequest.objects.using(alias).create(
            plant=plant,
            configuration=config,
            kind="production",
            status="pending",
            proposed_by=user,
            proposer_membership_id=membership.pk,
            idempotency_key=uuid.uuid4(),
            reason="Migration seed",
            payload_sha256="a" * 64,
        )

        base_start = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
        seeded_doubles = [
            0.0000004,
            0.0000005,
            0.0000015,
            float(Decimal("0.03179249999999975")),
            float(Decimal("0.031792499999999995")),
            0.0317925,
            float(Decimal("0.03179250000000025")),
            0.1 + 0.2,
            float(Decimal("0.0000004999999999999999")),
            12345678.901234,
            999999999.0,
            0.0,
            -0.0,
        ]
        seeded_values = [repr(x) for x in seeded_doubles]
        expected_decimals = [quantize_energy_mwh(Decimal(repr(x))) for x in seeded_doubles]
        assert expected_decimals[3] == Decimal("0.031792")
        assert expected_decimals[4] == Decimal("0.031792")
        assert expected_decimals[5] == Decimal("0.031793")
        assert expected_decimals[6] == Decimal("0.031793")
        assert expected_decimals[7] == Decimal("0.300000")
        assert expected_decimals[8] == Decimal("0.000000")

        with db.cursor() as cursor:
            # Seed a superseded revision chain on hour 0 (is_current=False -> True)
            cursor.execute(
                """
                INSERT INTO plants_productionobservation (
                    plant_id, configuration_id, code_run, measurement_basis,
                    starts_at, ends_at, energy_mwh, quality, source,
                    recorded_by_id, created_at, is_current, is_reverted
                ) VALUES (
                    %s, %s, 0, 'net_export', %s, %s, '0.0317925'::double precision,
                    'valid', 'meter', %s, %s, false, false
                ) RETURNING id
                """,
                [plant.pk, config.pk, base_start, base_start + timedelta(hours=1), user.pk, now],
            )
            (superseded_id,) = cursor.fetchone()
            cursor.execute(
                """
                INSERT INTO plants_productionobservation (
                    plant_id, configuration_id, code_run, measurement_basis,
                    starts_at, ends_at, energy_mwh, quality, source,
                    recorded_by_id, created_at, supersedes_id, is_current, is_reverted
                ) VALUES (
                    %s, %s, 0, 'net_export', %s, %s, %s::double precision,
                    'valid', 'meter', %s, %s, %s, true, false
                )
                """,
                [
                    plant.pk,
                    config.pk,
                    base_start,
                    base_start + timedelta(hours=1),
                    seeded_values[0],
                    user.pk,
                    now,
                    superseded_id,
                ],
            )
            for idx, raw in enumerate(seeded_values[1:], start=1):
                slot_start = base_start + timedelta(hours=idx)
                cursor.execute(
                    """
                    INSERT INTO plants_productionobservation (
                        plant_id, configuration_id, code_run, measurement_basis,
                        starts_at, ends_at, energy_mwh, quality, source,
                        recorded_by_id, created_at, is_current, is_reverted
                    ) VALUES (
                        %s, %s, 0, 'net_export', %s, %s, %s::double precision,
                        'valid', 'meter', %s, %s, true, false
                    )
                    """,
                    [
                        plant.pk,
                        config.pk,
                        slot_start,
                        slot_start + timedelta(hours=1),
                        raw,
                        user.pk,
                        now,
                    ],
                )

            # Seed ProductionChangeItem rows with non-null and NULL baseline_energy_mwh
            for idx, raw in enumerate(seeded_values):
                slot_start = base_start + timedelta(hours=idx)
                baseline = None if idx == 0 else raw
                cursor.execute(
                    """
                    INSERT INTO change_requests_productionchangeitem (
                        request_id, starts_at, ends_at, action, energy_mwh,
                        quality, source, baseline_energy_mwh, baseline_source_kind
                    ) VALUES (
                        %s, %s, %s, 'set', %s::double precision,
                        'valid', 'operator', %s::double precision, ''
                    )
                    """,
                    [
                        change_request.pk,
                        slot_start,
                        slot_start + timedelta(hours=1),
                        raw,
                        baseline,
                    ],
                )

            # Seed synthetic hourly plant (24 hourly readings with 2-/3-decimal MWh values)
            hourly_raw = [
                f"{(hour * 1.235):.3f}" if 6 <= hour <= 18 else "0.0" for hour in range(24)
            ]
            for hour, raw in enumerate(hourly_raw):
                slot_start = base_start + timedelta(hours=hour)
                cursor.execute(
                    """
                    INSERT INTO plants_productionobservation (
                        plant_id, configuration_id, code_run, measurement_basis,
                        starts_at, ends_at, energy_mwh, quality, source,
                        recorded_by_id, created_at, is_current, is_reverted
                    ) VALUES (
                        %s, %s, 0, 'net_export', %s, %s, %s::double precision,
                        'valid', 'meter', %s, %s, true, false
                    )
                    """,
                    [
                        live_plant.pk,
                        live_config.pk,
                        slot_start,
                        slot_start + timedelta(hours=1),
                        raw,
                        user.pk,
                        now,
                    ],
                )
            cursor.execute(
                "SELECT energy_mwh FROM plants_productionobservation "
                "WHERE plant_id = %s ORDER BY starts_at",
                [live_plant.pk],
            )
            live_before = [float(row[0]) for row in cursor.fetchall()]

        # Migrate forward to the leaf nodes of plants and change_requests
        executor.loader.build_graph()
        target_leaves = [
            leaf
            for leaf in executor.loader.graph.leaf_nodes()
            if leaf[0] in {"plants", "change_requests"}
        ]
        executor.migrate(target_leaves)

        with db.cursor() as cursor:
            cursor.execute(
                """
                SELECT table_name, column_name, data_type, numeric_precision, numeric_scale
                FROM information_schema.columns
                WHERE (table_name = 'plants_productionobservation' AND column_name = 'energy_mwh')
                   OR (table_name = 'change_requests_productionchangeitem'
                       AND column_name IN ('energy_mwh', 'baseline_energy_mwh'))
                ORDER BY table_name, column_name
                """
            )
            assert cursor.fetchall() == [
                ("change_requests_productionchangeitem", "baseline_energy_mwh", "numeric", 15, 6),
                ("change_requests_productionchangeitem", "energy_mwh", "numeric", 15, 6),
                ("plants_productionobservation", "energy_mwh", "numeric", 15, 6),
            ]

            cursor.execute(
                "SELECT energy_mwh FROM plants_productionobservation "
                "WHERE plant_id = %s AND is_current = true ORDER BY starts_at",
                [plant.pk],
            )
            obs_after = [row[0] for row in cursor.fetchall()]
            assert obs_after == expected_decimals
            assert all(isinstance(v, Decimal) for v in obs_after)
            assert not obs_after[-1].is_signed()

            cursor.execute(
                "SELECT energy_mwh FROM plants_productionobservation WHERE id = %s",
                [superseded_id],
            )
            assert cursor.fetchone() == (Decimal("0.031793"),)

            cursor.execute(
                "SELECT count(*) FROM plants_productionobservation WHERE plant_id = %s",
                [plant.pk],
            )
            assert cursor.fetchone() == (len(seeded_values) + 1,)

            cursor.execute(
                "SELECT energy_mwh, baseline_energy_mwh "
                "FROM change_requests_productionchangeitem ORDER BY starts_at"
            )
            items_after = cursor.fetchall()
            assert len(items_after) == len(seeded_values)
            assert [row[0] for row in items_after] == expected_decimals
            assert items_after[0][1] is None
            assert [row[1] for row in items_after[1:]] == expected_decimals[1:]
            assert not items_after[-1][0].is_signed()
            assert not items_after[-1][1].is_signed()

            # Synthetic hourly plant floats must read back bit-for-bit identical
            cursor.execute(
                "SELECT energy_mwh FROM plants_productionobservation "
                "WHERE plant_id = %s ORDER BY starts_at",
                [live_plant.pk],
            )
            live_after = [float(row[0]) for row in cursor.fetchall()]
            assert [struct.pack("!d", v) for v in live_after] == [
                struct.pack("!d", v) for v in live_before
            ]

            # Revision guard trigger still enabled and still rejects energy_mwh mutation
            cursor.execute(
                """
                SELECT tgenabled FROM pg_trigger
                WHERE tgname = 'productionobservation_revision_guard'
                  AND tgrelid = 'plants_productionobservation'::regclass
                """
            )
            assert cursor.fetchone() == ("O",)
            with pytest.raises(DatabaseError), transaction.atomic(using=alias):
                cursor.execute(
                    "UPDATE plants_productionobservation SET energy_mwh = 1.0 WHERE id = %s",
                    [superseded_id],
                )

            # New < 1e9 check constraints reject overflow
            with pytest.raises((IntegrityError, DataError)), transaction.atomic(using=alias):
                cursor.execute(
                    """
                    INSERT INTO plants_productionobservation (
                        plant_id, configuration_id, code_run, measurement_basis,
                        starts_at, ends_at, energy_mwh, quality, source,
                        recorded_by_id, created_at, is_current, is_reverted
                    ) VALUES (
                        %s, %s, 0, 'net_export', %s, %s, 1000000000,
                        'valid', 'meter', %s, %s, true, false
                    )
                    """,
                    [
                        plant.pk,
                        config.pk,
                        base_start + timedelta(days=2),
                        base_start + timedelta(days=2, hours=1),
                        user.pk,
                        now,
                    ],
                )
            with pytest.raises((IntegrityError, DataError)), transaction.atomic(using=alias):
                cursor.execute(
                    """
                    INSERT INTO change_requests_productionchangeitem (
                        request_id, starts_at, ends_at, action, energy_mwh,
                        quality, source, baseline_energy_mwh, baseline_source_kind
                    ) VALUES (
                        %s, %s, %s, 'set', 1000000000, 'valid', 'operator', NULL, ''
                    )
                    """,
                    [
                        change_request.pk,
                        base_start + timedelta(days=2),
                        base_start + timedelta(days=2, hours=1),
                    ],
                )

        # Migrate remaining apps to leaf nodes and verify schema catalog matches byte for byte
        fresh_executor = MigrationExecutor(db)
        fresh_executor.migrate(fresh_executor.loader.graph.leaf_nodes())
        assert differences(read_catalog(db), recorded()) == []


def test_migration_uses_shortest_text_with_zero_extra_float_digits() -> None:
    seeded_doubles = [
        float(Decimal("0.03179249999999975")),
        float(Decimal("0.031792499999999995")),
        0.0317925,
        0.1 + 0.2,
        float(Decimal("0.03179250000000025")),
        float(Decimal("0.0000004999999999999999")),
        0.0,
        -0.0,
    ]
    expected_decimals = [quantize_energy_mwh(Decimal(repr(x))) for x in seeded_doubles]

    with _disposable_database("dec_mig_efd0") as alias:
        db = connections[alias]
        executor = MigrationExecutor(db)
        executor.migrate(PREDECESSOR)
        apps = executor.loader.project_state(PREDECESSOR).apps

        User = apps.get_model("auth", "User")
        Tenant = apps.get_model("accounts", "Tenant")
        Membership = apps.get_model("accounts", "Membership")
        Region = apps.get_model("regions", "Region")
        ProviderAccount = apps.get_model("connections", "ProviderAccount")
        SiteBinding = apps.get_model("connections", "SiteBinding")
        Plant = apps.get_model("plants", "Plant")
        PlantConfiguration = apps.get_model("plants", "PlantConfiguration")
        ChangeRequest = apps.get_model("change_requests", "ChangeRequest")

        user = User.objects.using(alias).create(username="mig_efd0")
        tenant = Tenant.objects.using(alias).create(name="EFD0 Workspace")
        membership = Membership.objects.using(alias).create(user=user, tenant=tenant, role="admin")
        now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
        region = Region.objects.using(alias).create(
            tenant=tenant,
            name="EFD0 Region",
            latitude=39.0,
            longitude=32.0,
            timezone="Europe/Istanbul",
            status="approved",
            revision=1,
            approved_revision=1,
            approved_at=now,
        )
        account = ProviderAccount.objects.using(alias).create(
            provider="fixture",
            external_account_id="acct-efd0",
            encrypted_api_key="",
            authorization_reference="ref",
            daily_quota=10,
            enabled=True,
            credential_revision=1,
        )
        binding = SiteBinding.objects.using(alias).create(
            provider_account=account,
            region=region,
            region_revision=1,
            site_id="site-efd0",
            latitude=39.0,
            longitude=32.0,
            timezone="Europe/Istanbul",
            capacity_kw=1000.0,
            azimuth_degrees=180.0,
            losses_percent=14.0,
            power_basis="dc",
            capacity_semantics_verified=True,
            settings_verification_reference="ref",
            health="healthy",
        )
        plant = Plant.objects.using(alias).create(
            region=region,
            name="EFD0 Plant",
            parameters_revision=1,
            automatic_calibration_enabled=False,
        )
        config = PlantConfiguration.objects.using(alias).create(
            plant=plant,
            region=region,
            region_revision=1,
            binding=binding,
            revision=1,
            latitude=39.0,
            longitude=32.0,
            timezone="Europe/Istanbul",
            production_start=datetime(2025, 1, 1, tzinfo=UTC).date(),
            measurement_basis="net_export",
            code_run=0,
            eic="",
            created_by=user,
        )
        Plant.objects.using(alias).filter(pk=plant.pk).update(current_configuration=config)
        change_request = ChangeRequest.objects.using(alias).create(
            plant=plant,
            configuration=config,
            kind="production",
            status="pending",
            proposed_by=user,
            proposer_membership_id=membership.pk,
            idempotency_key=uuid.uuid4(),
            reason="EFD0 seed",
            payload_sha256="b" * 64,
        )

        base_start = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
        with db.cursor() as cursor:
            for idx, val in enumerate(seeded_doubles):
                slot_start = base_start + timedelta(hours=idx)
                raw = repr(val)
                cursor.execute(
                    """
                    INSERT INTO plants_productionobservation (
                        plant_id, configuration_id, code_run, measurement_basis,
                        starts_at, ends_at, energy_mwh, quality, source,
                        recorded_by_id, created_at, is_current, is_reverted
                    ) VALUES (
                        %s, %s, 0, 'net_export', %s, %s, %s::double precision,
                        'valid', 'meter', %s, %s, true, false
                    )
                    """,
                    [
                        plant.pk,
                        config.pk,
                        slot_start,
                        slot_start + timedelta(hours=1),
                        raw,
                        user.pk,
                        now,
                    ],
                )
                baseline = None if idx == 0 else raw
                cursor.execute(
                    """
                    INSERT INTO change_requests_productionchangeitem (
                        request_id, starts_at, ends_at, action, energy_mwh,
                        quality, source, baseline_energy_mwh, baseline_source_kind
                    ) VALUES (
                        %s, %s, %s, 'set', %s::double precision,
                        'valid', 'operator', %s::double precision, ''
                    )
                    """,
                    [change_request.pk, slot_start, slot_start + timedelta(hours=1), raw, baseline],
                )
            cursor.execute("SET extra_float_digits = 0")
            cursor.execute("SELECT current_setting('extra_float_digits')")
            assert cursor.fetchone() == ("0",)

        executor.loader.build_graph()
        target_leaves = [
            leaf
            for leaf in executor.loader.graph.leaf_nodes()
            if leaf[0] in {"plants", "change_requests"}
        ]
        executor.migrate(target_leaves)

        with db.cursor() as cursor:
            cursor.execute("SELECT current_setting('extra_float_digits')")
            assert cursor.fetchone() == ("0",)
            cursor.execute(
                "SELECT energy_mwh FROM plants_productionobservation "
                "WHERE plant_id = %s ORDER BY starts_at",
                [plant.pk],
            )
            obs_after = [row[0] for row in cursor.fetchall()]
            assert obs_after == expected_decimals
            assert not obs_after[-1].is_signed()

            cursor.execute(
                "SELECT energy_mwh, baseline_energy_mwh "
                "FROM change_requests_productionchangeitem ORDER BY starts_at"
            )
            items_after = cursor.fetchall()
            assert [row[0] for row in items_after] == expected_decimals
            assert items_after[0][1] is None
            assert [row[1] for row in items_after[1:]] == expected_decimals[1:]
            assert not items_after[-1][0].is_signed()
            assert not items_after[-1][1].is_signed()
