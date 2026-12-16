import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from importlib import import_module
from typing import Any, cast

import httpx
import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.test import Client
from django.utils import timezone

from pyracast.epias import TIMEZONE, EpiasClient
from pyracast.irradiance import local_day_bounds
from pyracast.metering.lookup import run_eic_lookup
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasSourceKind,
)
from pyracast.metering.official_schedules import (
    _production_plant_code,
    official_schedule_hours,
)
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants.calibration_data import build_calibration_dataset
from pyracast.plants.models import (
    CalibrationRun,
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.production import production_history
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, USERNAME
from tests.support.metering import connected
from tests.support.migrations import (
    clear_migration_rows,
    forward,
    migrate,
    migrate_schema,
)

pytestmark = pytest.mark.django_db(transaction=True)

PLANTS_BEFORE = ("plants", "0028_open_blend_v3_and_layout_refusals")
VALID_CODES = (
    "40W0000000000014",
    "40W000000000123R",
    "40W000000000788C",
    "11XRWENET12345-2",
    "11Y123456789012T",
    "10X1001A1001A450",
    "10YCB-TURKEY---V",
    "10XTR-TEIAS----9",
    "40X000000000002P",
    "40V000000000001I",
    "50WP00000000493N",
    "10T-1001-10010AS",
    "10Z-1001-10010AI",
    "11A0-0000-0001-W",
    "11W0-0000-0004-B",
    "22XWATTPLUS----G",
    "10YTR-TEIAS----W",
    "10X1001A1001A56W",
    "40X000000000001R",
    "40W000000000789A",
)


def _attr(obj: Any, name: str) -> Any:
    return getattr(obj, name)


def _proposal_mgr() -> Any:
    name = "PlantCodeProposal"
    return apps.get_model("metering", name)._default_manager


def _production_code_of(plant_id: int) -> str:
    return str(
        Plant.objects.filter(pk=plant_id)
        .annotate(prod_code=_production_plant_code(""))
        .values_list("prod_code", flat=True)
        .get()
    )


def _find_migrations() -> tuple[tuple[str, str], tuple[str, str], tuple[str, str]]:
    loader = MigrationLoader(connection)
    metering_name = next(
        (
            name
            for app, name in loader.disk_migrations
            if app == "metering" and name.endswith("_plant_code_proposal")
        ),
        None,
    )
    plants_name = next(
        (
            name
            for app, name in loader.disk_migrations
            if app == "plants" and name.endswith("_plant_code_run")
        ),
        None,
    )
    assert metering_name is not None, "metering plant_code_proposal migration does not exist"
    assert plants_name is not None, "plants plant_code_run migration does not exist"
    migration = loader.disk_migrations[("metering", metering_name)]
    parent = next(dep for dep in migration.dependencies if dep[0] == "metering")
    return parent, ("metering", metering_name), ("plants", plants_name)


def _seed_plant(
    hist_apps: Any,
    tenant: Any,
    member: Any,
    idx: int,
    *,
    eic: str = "",
    approved: bool = True,
    deleted_at: datetime | None = None,
    parameters_revision: int = 1,
    measurement_basis: str = MeasurementBasis.NET_EXPORT,
) -> tuple[Any, Any, Any]:
    region = hist_apps.get_model("regions", "Region")._default_manager.create(
        tenant_id=tenant.pk,
        name=f"Site {idx}",
        latitude=37.0 + idx * 0.1,
        longitude=29.0 + idx * 0.1,
        timezone=TIMEZONE.key,
        status="approved" if approved else "pending",
        revision=1,
        approved_revision=1 if approved else None,
        approved_at=NOW if approved else None,
        deleted_at=deleted_at,
    )
    plant = hist_apps.get_model("plants", "Plant")._default_manager.create(
        region_id=region.pk,
        name=f"Plant {idx}",
        parameters_revision=parameters_revision,
    )
    cfg = None
    if approved:
        cfg = hist_apps.get_model("plants", "PlantConfiguration")._default_manager.create(
            plant_id=plant.pk,
            region_id=region.pk,
            region_revision=1,
            latitude=region.latitude,
            longitude=region.longitude,
            timezone=region.timezone,
            created_by_id=member.pk,
            revision=1,
            production_start=date(2025, 10, 23),
            measurement_basis=measurement_basis,
            eic=eic,
        )
        plant.current_configuration_id = cfg.pk
        plant.save(update_fields=("current_configuration",))
    return region, plant, cfg


def _seed_snapshot(
    hist_apps: Any,
    conn: Any,
    cfg: Any,
    rev_num: int,
    day: date,
    source_kind: str,
    pid: int,
    noon_mwh: float,
    *,
    now: datetime = NOW,
    omit_hours: set[int] | None = None,
) -> Any:
    provider_plant = {"id": pid, "eic": conn.eic}
    job = hist_apps.get_model("metering", "EpiasCollectionJob")._default_manager.create(
        connection_id=conn.pk,
        plant_id=conn.plant_id,
        configuration_id=cfg.pk,
        connection_revision=rev_num,
        provider_plant=provider_plant,
        target_date=day,
        source_kind=source_kind,
        scheduled_for=now,
        available_at=now,
        status="succeeded",
    )
    start, _ = local_day_bounds(day, TIMEZONE.key)
    omitted = omit_hours or set()
    readings = [
        {
            "period_start": (start + timedelta(hours=h)).isoformat(),
            "period_end": (start + timedelta(hours=h + 1)).isoformat(),
            "total_mwh": None if h in omitted else (noon_mwh if h == 12 else 0.0),
            "sun_mwh": None if h in omitted else (noon_mwh if h == 12 else 0.0),
        }
        for h in range(24)
    ]
    return hist_apps.get_model("metering", "EpiasSnapshot")._default_manager.create(
        job_id=job.pk,
        attempt=1,
        connection_id=conn.pk,
        configuration_id=cfg.pk,
        target_date=day,
        source_kind=source_kind,
        provider_plant=provider_plant,
        collected_at=now,
        available_at=now,
        raw_payload={"items": []},
        readings=readings,
        content_sha256="a" * 64,
        complete=True,
    )


def _baseline_hourly_totals(
    plant_id: int, days: tuple[date, ...]
) -> dict[tuple[date, int], float | None]:
    """Computes effective hourly MWh on the pre-migration schema for parity checks."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT p.current_configuration_id, k.measurement_basis,
                   c.id, c.enabled, c.eic, c.provider_plant_id, c.settlement_plant_id
            FROM plants_plant p
            JOIN plants_plantconfiguration k ON k.id = p.current_configuration_id
            LEFT JOIN metering_epiasconnection c ON c.plant_id = p.id
            WHERE p.id = %s
            """,
            [plant_id],
        )
        row = cursor.fetchone()
        assert row is not None
        cfg_id, basis, conn_id, enabled, eic, rt_id, st_id = row
        totals: dict[tuple[date, int], float | None] = {}
        for day in days:
            day_start, day_end = local_day_bounds(day, TIMEZONE.key)
            # Manual current observations under current configuration.
            cursor.execute(
                """
                SELECT starts_at, energy_mwh, is_reverted
                FROM plants_productionobservation
                WHERE plant_id = %s AND configuration_id = %s AND is_current = true
                  AND starts_at >= %s AND starts_at < %s
                """,
                [plant_id, cfg_id, day_start, day_end],
            )
            manual: dict[int, float] = {}
            for starts_at, energy, reverted in cursor.fetchall():
                if not reverted:
                    hour = int((starts_at - day_start).total_seconds() // 3600)
                    manual[hour] = float(energy)

            provider_by_hour: dict[int, float] = {}
            if basis == MeasurementBasis.NET_EXPORT and conn_id and enabled:
                for kind, pid in (
                    (EpiasSourceKind.REALTIME_GENERATION, rt_id),
                    (EpiasSourceKind.SETTLEMENT_INJECTION, st_id),
                ):
                    if pid is None:
                        continue
                    cursor.execute(
                        """
                        SELECT readings
                        FROM metering_epiassnapshot
                        WHERE connection_id = %s AND target_date = %s AND source_kind = %s
                          AND provider_plant -> 'eic' = to_jsonb(%s::text)
                          AND provider_plant -> 'id' = to_jsonb(%s::bigint)
                        ORDER BY collected_at DESC, id DESC
                        LIMIT 1
                        """,
                        [conn_id, day, kind, eic, pid],
                    )
                    snap = cursor.fetchone()
                    if snap:
                        readings = json.loads(snap[0]) if isinstance(snap[0], str) else snap[0]
                        for entry in readings:
                            ps = datetime.fromisoformat(entry["period_start"])
                            hour = int((ps - day_start).total_seconds() // 3600)
                            if entry.get("total_mwh") is not None:
                                provider_by_hour[hour] = float(entry["total_mwh"])
            for h in range(24):
                if h in manual:
                    totals[(day, h)] = manual[h]
                elif h in provider_by_hour:
                    totals[(day, h)] = provider_by_hour[h]
                else:
                    totals[(day, h)] = None
        return totals


@pytest.mark.usefixtures("leaf")
def test_p13_classification_migration_plan_parity_and_production_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    metering_before, metering_target, _plants_target = _find_migrations()
    mod = import_module(f"pyracast.metering.migrations.{metering_target[1]}")
    classify = mod.classify

    hist_apps = migrate_schema(PLANTS_BEFORE, metering_before)
    member = User.objects.create_user(username="mig-member", email="mig@example.com")
    admin = User.objects.create_user(username="mig-admin", is_staff=True, is_superuser=True)
    tenant = hist_apps.get_model("accounts", "Tenant")._default_manager.create(name="Mig Tenant")
    hist_apps.get_model("accounts", "Membership")._default_manager.create(
        tenant_id=tenant.pk, user_id=member.pk, role="admin"
    )

    conn_mgr = hist_apps.get_model("metering", "EpiasConnection")._default_manager
    rev_mgr = hist_apps.get_model("metering", "EpiasConnectionRevision")._default_manager
    lookup_mgr = hist_apps.get_app_config("metering").get_model("EicLookup")._default_manager
    verif_mgr = hist_apps.get_app_config("metering").get_model("EicVerification")._default_manager
    cfg_mgr = hist_apps.get_model("plants", "PlantConfiguration")._default_manager
    sub_mgr = hist_apps.get_app_config("plants").get_model("PlantSubmission")._default_manager
    obs_mgr = hist_apps.get_model("plants", "ProductionObservation")._default_manager
    map_mgr = hist_apps.get_model("metering", "OfficialScheduleMapping")._default_manager
    basis_mgr = hist_apps.get_model("metering", "OfficialScheduleBasis")._default_manager
    unit_mgr = hist_apps.get_model("metering", "OfficialScheduleUnit")._default_manager
    osnap_mgr = hist_apps.get_model("metering", "OfficialScheduleSnapshot")._default_manager
    ohour_mgr = hist_apps.get_model("metering", "OfficialScheduleHour")._default_manager

    day1, day2, day3, day4 = (
        date(2026, 11, 1),
        date(2026, 11, 2),
        date(2026, 11, 3),
        date(2026, 11, 4),
    )
    day5, day6, day7 = date(2026, 11, 5), date(2026, 11, 6), date(2026, 11, 7)
    t1 = NOW - timedelta(days=10)
    t2 = NOW - timedelta(days=5)

    # Plant 1: L1 + K1 renumbered realtime id + earlier-period settlement + pre-connect K1 chain.
    _r1, p1, c1_cfg = _seed_plant(hist_apps, tenant, member, 1, eic=VALID_CODES[0])
    c1 = conn_mgr.create(
        plant_id=p1.pk,
        provider_plant_id=102,
        settlement_plant_id=501,
        eic=VALID_CODES[0],
        name="Plant One",
        enabled=True,
        revision=2,
        connected_by_id=admin.pk,
    )
    c1_rev1 = rev_mgr.create(
        connection_id=c1.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=101,
        eic=VALID_CODES[0],
        connected_at=t1,
    )
    c1_rev2 = rev_mgr.create(
        connection_id=c1.pk,
        revision=2,
        meter_period_start=2,
        provider_plant_id=102,
        eic=VALID_CODES[0],
        connected_at=t2,
    )
    l1 = lookup_mgr.create(
        plant_id=p1.pk,
        parameters_revision=1,
        eic=VALID_CODES[0],
        outcome="matched",
        provider_plant_id=102,
        settlement_plant_id=501,
        epias_name="Plant One",
        available_at=t2,
    )
    _seed_snapshot(hist_apps, c1, c1_cfg, 1, day1, EpiasSourceKind.REALTIME_GENERATION, 101, 10.0)
    _seed_snapshot(hist_apps, c1, c1_cfg, 1, day2, EpiasSourceKind.SETTLEMENT_INJECTION, 501, 12.0)
    _seed_snapshot(hist_apps, c1, c1_cfg, 2, day3, EpiasSourceKind.REALTIME_GENERATION, 102, 15.0)
    d4_start = local_day_bounds(day4, TIMEZONE.key)[0] + timedelta(hours=12)
    monkeypatch.setattr(timezone, "now", lambda: t1 - timedelta(days=1))
    obs_pre = obs_mgr.create(
        plant_id=p1.pk,
        configuration_id=c1_cfg.pk,
        starts_at=d4_start,
        ends_at=d4_start + timedelta(hours=1),
        energy_mwh=2.0,
        source="operator",
        recorded_by_id=member.pk,
        is_current=False,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    obs_post = obs_mgr.create(
        plant_id=p1.pk,
        configuration_id=c1_cfg.pk,
        starts_at=d4_start,
        ends_at=d4_start + timedelta(hours=1),
        energy_mwh=3.0,
        source="operator",
        recorded_by_id=member.pk,
        supersedes_id=obs_pre.pk,
        is_current=True,
    )
    m1 = map_mgr.create(
        plant_id=p1.pk,
        starts_on=day1,
        source="epias_pms",
        connection_revision_id=c1_rev1.pk,
        verified_revision_id=c1_rev1.pk,
        plant_eic=VALID_CODES[0],
        pms_plant_id=102,
    )
    map_mgr.filter(pk=m1.pk).update(verified_revision_id=c1_rev2.pk)
    basis_mgr.create(
        mapping_id=m1.pk,
        starts_on=day1,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        confirmed_by_id=admin.pk,
        confirmed_at=NOW,
    )
    unit_mgr.create(
        mapping_id=m1.pk, organization_id=31, uevcb_id=841, uevcb_eic="40W000000000841Z"
    )
    os1 = osnap_mgr.create(
        mapping_id=m1.pk, target_date=day3, retrieved_at=NOW, content_sha256="b" * 64
    )
    ohour_mgr.create(
        snapshot_id=os1.pk,
        interval_start=local_day_bounds(day3, TIMEZONE.key)[0] + timedelta(hours=12),
        planned_mwh=14,
    )

    # Plant 2: L1 mismatch latest revision row -> L3_open.
    _r2, p2, _c2_cfg = _seed_plant(hist_apps, tenant, member, 2, eic=VALID_CODES[1])
    c2 = conn_mgr.create(
        plant_id=p2.pk,
        provider_plant_id=201,
        eic=VALID_CODES[1],
        name="Plant Two",
        enabled=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c2.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=299,
        eic=VALID_CODES[1],
        connected_at=t1,
    )
    l2_mismatch = lookup_mgr.create(
        plant_id=p2.pk,
        parameters_revision=1,
        eic=VALID_CODES[1],
        outcome="matched",
        provider_plant_id=201,
        epias_name="Plant Two",
        available_at=t1,
    )

    # Plant 3: L4 disagreeing realtime id on enabled connection.
    r3, p3, _c3_cfg = _seed_plant(hist_apps, tenant, member, 3, eic=VALID_CODES[2])
    c3 = conn_mgr.create(
        plant_id=p3.pk,
        provider_plant_id=301,
        settlement_plant_id=351,
        eic=VALID_CODES[2],
        name="Plant Three",
        enabled=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c3.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=301,
        eic=VALID_CODES[2],
        connected_at=t1,
    )
    l4_rt = lookup_mgr.create(
        plant_id=p3.pk,
        parameters_revision=1,
        eic=VALID_CODES[2],
        outcome="matched",
        provider_plant_id=302,
        settlement_plant_id=351,
        epias_name="Plant Three",
        available_at=t1,
    )

    # Plant 4: L4 disagreeing settlement id on enabled connection.
    r4, p4, _c4_cfg = _seed_plant(hist_apps, tenant, member, 4, eic=VALID_CODES[3])
    c4 = conn_mgr.create(
        plant_id=p4.pk,
        provider_plant_id=401,
        settlement_plant_id=451,
        eic=VALID_CODES[3],
        name="Plant Four",
        enabled=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c4.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=401,
        eic=VALID_CODES[3],
        connected_at=t1,
    )
    l4_st = lookup_mgr.create(
        plant_id=p4.pk,
        parameters_revision=1,
        eic=VALID_CODES[3],
        outcome="matched",
        provider_plant_id=401,
        settlement_plant_id=452,
        epias_name="Plant Four",
        available_at=t1,
    )

    # Plant 5: Held same-code lookup with differing match -> L4 (precedes held L2).
    r5, p5, _c5_cfg = _seed_plant(hist_apps, tenant, member, 5, eic=VALID_CODES[4])
    c5 = conn_mgr.create(
        plant_id=p5.pk,
        provider_plant_id=501,
        eic=VALID_CODES[4],
        name="Plant Five",
        enabled=False,
        reconnect_required=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c5.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=501,
        eic=VALID_CODES[4],
        connected_at=t1,
    )
    l4_held = lookup_mgr.create(
        plant_id=p5.pk,
        parameters_revision=1,
        eic=VALID_CODES[4],
        outcome="matched",
        provider_plant_id=502,
        epias_name="Plant Five",
        available_at=t1,
    )

    # Plant 6: Matched lookup with queued verification on enabled same-code connection -> L3_open.
    _r6, p6, _c6_cfg = _seed_plant(hist_apps, tenant, member, 6, eic=VALID_CODES[5])
    c6 = conn_mgr.create(
        plant_id=p6.pk,
        provider_plant_id=601,
        eic=VALID_CODES[5],
        name="Plant Six",
        enabled=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c6.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=601,
        eic=VALID_CODES[5],
        connected_at=t1,
    )
    l3_queued = lookup_mgr.create(
        plant_id=p6.pk,
        parameters_revision=1,
        eic=VALID_CODES[5],
        outcome="matched",
        provider_plant_id=601,
        epias_name="Plant Six",
        available_at=t1,
    )
    v_keep = verif_mgr.create(
        lookup_id=l3_queued.pk,
        operator_id=admin.pk,
        action="reconnect",
        parameters_revision=1,
        connection_revision=1,
        expected_eic=VALID_CODES[5],
        provider_plant_id=601,
        available_at=t1,
    )

    # Plant 7: Binned plant -> L2_binned_superseded.
    _r7, p7, _c7_cfg = _seed_plant(hist_apps, tenant, member, 7, eic=VALID_CODES[6], deleted_at=NOW)
    c7 = conn_mgr.create(
        plant_id=p7.pk,
        provider_plant_id=701,
        eic=VALID_CODES[6],
        name="Plant Seven",
        enabled=False,
        reconnect_required=False,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c7.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=701,
        eic=VALID_CODES[6],
        connected_at=t1,
    )
    l2_bin = lookup_mgr.create(
        plant_id=p7.pk,
        parameters_revision=1,
        eic=VALID_CODES[6],
        outcome="pending",
        available_at=t1,
    )

    # Plant 8: Held connection with same-code lookup and no verification -> L2_held_superseded.
    _r8, p8, _c8_cfg = _seed_plant(hist_apps, tenant, member, 8, eic=VALID_CODES[7])
    c8 = conn_mgr.create(
        plant_id=p8.pk,
        provider_plant_id=801,
        eic=VALID_CODES[7],
        name="Plant Eight",
        enabled=False,
        reconnect_required=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c8.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=801,
        eic=VALID_CODES[7],
        connected_at=t1,
    )
    l2_held = lookup_mgr.create(
        plant_id=p8.pk,
        parameters_revision=1,
        eic=VALID_CODES[7],
        outcome="pending",
        available_at=t1,
    )

    # Plant 9: L3 other code + older-revision lookup with verification + already retired lookup.
    _r9, p9, _c9_cfg = _seed_plant(
        hist_apps, tenant, member, 9, eic=VALID_CODES[8], parameters_revision=3
    )
    c9 = conn_mgr.create(
        plant_id=p9.pk,
        provider_plant_id=901,
        eic=VALID_CODES[8],
        name="Plant Nine",
        enabled=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c9.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=901,
        eic=VALID_CODES[8],
        connected_at=t1,
    )
    l3_other = lookup_mgr.create(
        plant_id=p9.pk,
        parameters_revision=3,
        eic=VALID_CODES[9],
        outcome="not_found",
        available_at=t1,
    )
    l_older = lookup_mgr.create(
        plant_id=p9.pk,
        parameters_revision=2,
        eic=VALID_CODES[10],
        outcome="pending",
        available_at=t1,
    )
    v_drop = verif_mgr.create(
        lookup_id=l_older.pk,
        operator_id=admin.pk,
        action="connect",
        parameters_revision=2,
        connection_revision=None,
        expected_eic=VALID_CODES[10],
        provider_plant_id=902,
        available_at=t1,
    )
    l_retired = lookup_mgr.create(
        plant_id=p9.pk,
        parameters_revision=1,
        eic=VALID_CODES[11],
        outcome="pending",
        retired_at=t1,
        available_at=t1,
    )

    # Plant 10: K0 blank config + L3 no connection + run-0 observation.
    _r10, p10, c10_cfg = _seed_plant(hist_apps, tenant, member, 10, eic="")
    obs_k0 = obs_mgr.create(
        plant_id=p10.pk,
        configuration_id=c10_cfg.pk,
        starts_at=d4_start,
        ends_at=d4_start + timedelta(hours=1),
        energy_mwh=1.5,
        source="operator",
        recorded_by_id=member.pk,
    )
    l3_noconn = lookup_mgr.create(
        plant_id=p10.pk,
        parameters_revision=1,
        eic=VALID_CODES[12],
        outcome="not_found",
        available_at=t1,
    )

    # Plant 11: K2 config (test_plan_link_continuity:324-335 shape) + released connection.
    r11, p11, _c11_cfg1 = _seed_plant(hist_apps, tenant, member, 11, eic=VALID_CODES[13])
    c11 = conn_mgr.create(
        plant_id=p11.pk,
        provider_plant_id=1101,
        eic=VALID_CODES[13],
        name="Plant Eleven",
        enabled=False,
        reconnect_required=False,
        revision=1,
        connected_by_id=admin.pk,
    )
    c11_rev1 = rev_mgr.create(
        connection_id=c11.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=1101,
        eic=VALID_CODES[13],
        connected_at=t1,
    )
    c11_cfg2 = cfg_mgr.create(
        plant_id=p11.pk,
        region_id=r11.pk,
        region_revision=1,
        latitude=r11.latitude,
        longitude=r11.longitude,
        timezone=r11.timezone,
        created_by_id=member.pk,
        revision=2,
        production_start=date(2025, 10, 23),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        eic=VALID_CODES[14],
    )
    hist_apps.get_model("plants", "Plant")._default_manager.filter(pk=p11.pk).update(
        current_configuration_id=c11_cfg2.pk
    )
    obs_k2 = obs_mgr.create(
        plant_id=p11.pk,
        configuration_id=c11_cfg2.pk,
        starts_at=local_day_bounds(day3, TIMEZONE.key)[0] + timedelta(hours=12),
        ends_at=local_day_bounds(day3, TIMEZONE.key)[0] + timedelta(hours=13),
        energy_mwh=4.0,
        source="operator",
        recorded_by_id=member.pk,
    )
    lookup_mgr.create(
        plant_id=p11.pk,
        parameters_revision=1,
        eic=VALID_CODES[14],
        outcome="pending",
        available_at=t1,
    )
    m11 = map_mgr.create(
        plant_id=p11.pk,
        starts_on=day1,
        source="epias_pms",
        connection_revision_id=c11_rev1.pk,
        verified_revision_id=c11_rev1.pk,
        plant_eic=VALID_CODES[13],
        pms_plant_id=1101,
    )
    basis_mgr.create(
        mapping_id=m11.pk,
        starts_on=day1,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        confirmed_by_id=admin.pk,
        confirmed_at=NOW,
    )
    unit_mgr.create(
        mapping_id=m11.pk, organization_id=31, uevcb_id=851, uevcb_eic="40W000000000851Z"
    )
    os11 = osnap_mgr.create(
        mapping_id=m11.pk, target_date=day3, retrieved_at=NOW, content_sha256="c" * 64
    )
    ohour_mgr.create(
        snapshot_id=os11.pk,
        interval_start=local_day_bounds(day3, TIMEZONE.key)[0] + timedelta(hours=12),
        planned_mwh=10,
    )

    # Plant 12: Awaiting submission whose code differs from configuration and has no lookup.
    _r12, p12, c12_cfg = _seed_plant(hist_apps, tenant, member, 12, eic="")
    sub_mgr.create(
        plant_id=p12.pk,
        base_configuration_id=c12_cfg.pk,
        submitted_by_id=member.pk,
        production_start=date(2025, 10, 23),
        eic=VALID_CODES[15],
    )

    # Plant 13: Earlier K0 configuration holding run-0 entries -> D2 run0_fallback_entering_figures.
    r13, p13, c13_cfg1 = _seed_plant(hist_apps, tenant, member, 13, eic="")
    c13_cfg2 = cfg_mgr.create(
        plant_id=p13.pk,
        region_id=r13.pk,
        region_revision=1,
        latitude=r13.latitude,
        longitude=r13.longitude,
        timezone=r13.timezone,
        created_by_id=member.pk,
        revision=2,
        production_start=date(2025, 10, 23),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        eic=VALID_CODES[16],
    )
    hist_apps.get_model("plants", "Plant")._default_manager.filter(pk=p13.pk).update(
        current_configuration_id=c13_cfg2.pk
    )
    c13 = conn_mgr.create(
        plant_id=p13.pk,
        provider_plant_id=1301,
        eic=VALID_CODES[16],
        name="Plant Thirteen",
        enabled=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    rev_mgr.create(
        connection_id=c13.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=1301,
        eic=VALID_CODES[16],
        connected_at=t1,
    )
    d5_12 = local_day_bounds(day5, TIMEZONE.key)[0] + timedelta(hours=12)
    d5_13 = d5_12 + timedelta(hours=1)
    d6_12 = local_day_bounds(day6, TIMEZONE.key)[0] + timedelta(hours=12)
    d6_13 = d6_12 + timedelta(hours=1)
    obs_mgr.create(
        plant_id=p13.pk,
        configuration_id=c13_cfg1.pk,
        starts_at=d5_12,
        ends_at=d5_12 + timedelta(hours=1),
        energy_mwh=2.5,
        source="operator",
        recorded_by_id=member.pk,
    )
    obs_mgr.create(
        plant_id=p13.pk,
        configuration_id=c13_cfg1.pk,
        starts_at=d5_13,
        ends_at=d5_13 + timedelta(hours=1),
        energy_mwh=1.5,
        source="operator",
        recorded_by_id=member.pk,
    )
    obs_d6_13_base = obs_mgr.create(
        plant_id=p13.pk,
        configuration_id=c13_cfg1.pk,
        starts_at=d6_13,
        ends_at=d6_13 + timedelta(hours=1),
        energy_mwh=1.0,
        is_current=False,
        source="operator",
        recorded_by_id=member.pk,
    )
    obs_mgr.create(
        plant_id=p13.pk,
        configuration_id=c13_cfg1.pk,
        starts_at=d6_13,
        ends_at=d6_13 + timedelta(hours=1),
        energy_mwh=0.0,
        supersedes_id=obs_d6_13_base.pk,
        is_reverted=True,
        source="operator",
        recorded_by_id=member.pk,
    )
    obs_mgr.create(
        plant_id=p13.pk,
        configuration_id=c13_cfg2.pk,
        starts_at=d6_12,
        ends_at=d6_12 + timedelta(hours=1),
        energy_mwh=7.0,
        source="operator",
        recorded_by_id=member.pk,
    )
    _seed_snapshot(
        hist_apps,
        c13,
        c13_cfg2,
        1,
        day5,
        EpiasSourceKind.REALTIME_GENERATION,
        1301,
        10.0,
        omit_hours={13},
    )
    _seed_snapshot(
        hist_apps, c13, c13_cfg2, 1, day6, EpiasSourceKind.REALTIME_GENERATION, 1301, 10.0
    )
    _seed_snapshot(
        hist_apps, c13, c13_cfg2, 1, day7, EpiasSourceKind.REALTIME_GENERATION, 1301, 8.0
    )

    # Pre-migration classify + baseline parity snapshots.
    with connection.cursor() as cursor:
        counts = classify(cursor)
    assert counts["unclassified"] == 0
    assert counts["L1_connected"] == 1
    assert counts["L4_open_identity_differs"] == 3
    assert counts["L2_binned_superseded"] == 1
    assert counts["L2_held_superseded"] == 1
    assert counts["L3_open"] == 5
    assert counts["older_revision_to_replaced"] == 1
    assert counts["retired_to_superseded"] == 1
    assert counts["new_proposals_from_declared_code"] == 1
    assert counts["entered_values_before_first_connect"] == 1
    assert counts["run0_fallback_entering_figures_values"] == 2
    assert counts["run0_fallback_entering_figures_hours"] == 2
    assert counts["run0_fallback_entering_figures_days"] == 1

    p1_days = (day1, day2, day3, day4)
    p13_days = (day5, day6, day7)
    pre_p1 = _baseline_hourly_totals(p1.pk, p1_days)
    pre_p13 = _baseline_hourly_totals(p13.pk, p13_days)
    pre_prod_code_p1 = VALID_CODES[0]
    pre_prod_code_p11 = VALID_CODES[14]
    pre_plan_match_p1 = pre_prod_code_p1 == VALID_CODES[0]
    pre_plan_match_p11 = pre_prod_code_p11 == VALID_CODES[13]

    # Migrate forward to leaf!
    forward()

    proposal_mgr = _proposal_mgr()
    verif_model: Any = apps.get_model("metering", "EicVerification")._default_manager

    # Every migrated proposal has empty authorship and no acceptance.
    for row in proposal_mgr.all():
        assert (
            row.proposed_by_id,
            row.proposed_at,
            row.origin,
            row.accepted_by_id,
            row.accepted_at,
            row.accepted_origin,
            row.accepted_version,
        ) == (None, None, "", None, None, "", "")

    # Outcomes per lookup.
    l1_after = proposal_mgr.get(pk=l1.pk)
    assert (l1_after.resolution, l1_after.connected_revision) == ("connected", 2)
    assert proposal_mgr.get(pk=l2_mismatch.pk).retired_at is None
    for l4_pk in (l4_rt.pk, l4_st.pk, l4_held.pk):
        assert proposal_mgr.get(pk=l4_pk).retired_at is None
    assert proposal_mgr.get(pk=l3_queued.pk).retired_at is None
    assert verif_model.filter(pk=v_keep.pk).exists()
    assert proposal_mgr.get(pk=l2_bin.pk).resolution == "superseded"
    assert proposal_mgr.get(pk=l2_held.pk).resolution == "superseded"
    assert proposal_mgr.get(pk=l3_other.pk).retired_at is None
    assert proposal_mgr.get(pk=l_older.pk).resolution == "replaced"
    assert not verif_model.filter(pk=v_drop.pk).exists()
    assert proposal_mgr.get(pk=l_retired.pk).resolution == "superseded"
    assert proposal_mgr.get(pk=l3_noconn.pk).retired_at is None
    p12_new = proposal_mgr.get(plant_id=p12.pk, retired_at__isnull=True)
    assert p12_new.eic == VALID_CODES[15]

    # Ruling 1 code_run_start on Plant 1 revisions & configurations & observations.
    rev1_after = EpiasConnectionRevision.objects.get(connection_id=c1.pk, revision=1)
    rev2_after = EpiasConnectionRevision.objects.get(connection_id=c1.pk, revision=2)
    assert (_attr(rev1_after, "code_run_start"), rev1_after.meter_period_start) == (1, 1)
    assert (_attr(rev2_after, "code_run_start"), rev2_after.meter_period_start) == (1, 2)
    assert _attr(PlantConfiguration.objects.get(pk=c1_cfg.pk), "code_run") == 1
    assert _attr(ProductionObservation.objects.get(pk=obs_pre.pk), "code_run") == 1
    assert _attr(ProductionObservation.objects.get(pk=obs_post.pk), "code_run") == 1
    assert _attr(PlantConfiguration.objects.get(pk=c10_cfg.pk), "code_run") == 0
    assert _attr(ProductionObservation.objects.get(pk=obs_k0.pk), "code_run") == 0
    assert (
        PlantConfiguration.objects.get(pk=c11_cfg2.pk).eic,
        _attr(PlantConfiguration.objects.get(pk=c11_cfg2.pk), "code_run"),
    ) == (VALID_CODES[14], 0)
    assert _attr(ProductionObservation.objects.get(pk=obs_k2.pk), "code_run") == 0

    # Held connections on active plants have disconnect_cause == "operator"; others "".
    assert _attr(EpiasConnection.objects.get(pk=c5.pk), "disconnect_cause") == "operator"
    assert _attr(EpiasConnection.objects.get(pk=c8.pk), "disconnect_cause") == "operator"
    assert _attr(EpiasConnection.objects.get(pk=c1.pk), "disconnect_cause") == ""
    assert _attr(EpiasConnection.objects.get(pk=c7.pk), "disconnect_cause") == ""

    # L4 proposals are counted by waiting_steps and workspace Connect returns 409.
    steps = waiting_steps(NOW)
    ws_client = Client()
    ws_client.force_login(member)
    for region_row, plant_row, prop_pk in (
        (r3, p3, l4_rt.pk),
        (r4, p4, l4_st.pk),
        (r5, p5, l4_held.pk),
    ):
        assert WaitingStep.PLANT_CODE_UNRESOLVED in steps.get(region_row.pk, ())
        code_url = f"/api/tenants/{tenant.pk}/regions/{region_row.pk}/plants/{plant_row.pk}/code/"
        st = ws_client.get(code_url).json()
        assert st["proposal"]["state"] == "needs_review"
        resp = ws_client.post(
            code_url,
            {"operation": "connect", "proposal_id": prop_pk, "expected_version": st["version"]},
            content_type="application/json",
        )
        assert resp.status_code == 409

    # Pre/post _production_plant_code and plan-hour parity for Plants 1 & 11.
    p1_live = Plant.objects.select_related("current_configuration", "region").get(pk=p1.pk)
    p11_live = Plant.objects.select_related("current_configuration", "region").get(pk=p11.pk)
    assert _production_code_of(p1_live.pk) == pre_prod_code_p1
    assert _production_code_of(p11_live.pk) == pre_prod_code_p11
    d3_start, d3_end = local_day_bounds(day3, TIMEZONE.key)
    d3_noon = d3_start + timedelta(hours=12)
    h1 = next(
        row
        for row in official_schedule_hours(p1_live, d3_start, d3_end, known_by=NOW)
        if row.interval_start == d3_noon
    )
    h11 = next(
        row
        for row in official_schedule_hours(p11_live, d3_start, d3_end, known_by=NOW)
        if row.interval_start == d3_noon
    )
    assert h1.matches_meter is pre_plan_match_p1
    assert h11.matches_meter is pre_plan_match_p11

    # E3: Pre/post Production totals equal on every hour EXCEPT the exact union of read-7 hours.
    p13_live = Plant.objects.select_related("current_configuration", "region").get(pk=p13.pk)
    post_p1_hist = production_history(p1_live, start_date=day1, end_date=day4)
    p1_read7_hours = {(day2, h) for h in range(24)}
    for idx_day, day in enumerate(p1_days):
        for h in range(24):
            eff = post_p1_hist["intervals"][idx_day * 24 + h]["effective"]
            post_val = None if eff is None else float(eff["energy_mwh"])
            if (day, h) in p1_read7_hours:
                assert post_val is None
            else:
                assert post_val == pre_p1[(day, h)], (day, h, pre_p1[(day, h)], post_val)

    post_p13_hist = production_history(p13_live, start_date=day5, end_date=day7)
    p13_read7_hours = {(day5, 12), (day5, 13)}
    for idx_day, day in enumerate(p13_days):
        for h in range(24):
            eff = post_p13_hist["intervals"][idx_day * 24 + h]["effective"]
            post_val = None if eff is None else float(eff["energy_mwh"])
            if (day, h) in p13_read7_hours:
                assert post_val != pre_p13[(day, h)]
            else:
                assert post_val == pre_p13[(day, h)], (day, h, pre_p13[(day, h)], post_val)

    # Late look_up_eic message for L1 makes no HTTP request and writes nothing.
    calls: list[str] = []

    def fail_http(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise AssertionError(f"Unexpected HTTP call: {request.url}")

    run_eic_lookup(
        l1.pk,
        client=EpiasClient(
            httpx.Client(transport=httpx.MockTransport(fail_http)),
            username=USERNAME,
            password=PASSWORD,
        ),
    )
    assert calls == []
    assert proposal_mgr.get(pk=l1.pk).resolution == "connected"


@pytest.mark.usefixtures("leaf")
@pytest.mark.parametrize(
    "case",
    [
        "enabled_on_binned",
        "held_on_binned",
        "two_live_same_code",
        "non_canonical_code",
        "config_in_two_code_runs",
        "two_open_proposals",
    ],
)
def test_p13_migration_refuses_invalid_shapes_naming_counts_only(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    metering_before, _metering_target, _plants_target = _find_migrations()
    hist_apps = migrate_schema(PLANTS_BEFORE, metering_before)
    member = User.objects.create_user(username=f"ref-m-{case}")
    admin = User.objects.create_user(username=f"ref-a-{case}", is_staff=True, is_superuser=True)
    tenant = hist_apps.get_model("accounts", "Tenant")._default_manager.create(
        name="Sentinel Tenant"
    )
    hist_apps.get_model("accounts", "Membership")._default_manager.create(
        tenant_id=tenant.pk, user_id=member.pk, role="admin"
    )
    conn_mgr = hist_apps.get_model("metering", "EpiasConnection")._default_manager
    rev_mgr = hist_apps.get_model("metering", "EpiasConnectionRevision")._default_manager
    lookup_mgr = hist_apps.get_app_config("metering").get_model("EicLookup")._default_manager
    sub_mgr = hist_apps.get_app_config("plants").get_model("PlantSubmission")._default_manager

    sentinel_code = VALID_CODES[0]
    if case in {"enabled_on_binned", "held_on_binned"}:
        _r, p, _cfg = _seed_plant(hist_apps, tenant, member, 1, eic=sentinel_code, deleted_at=NOW)
        c = conn_mgr.create(
            plant_id=p.pk,
            provider_plant_id=10,
            eic=sentinel_code,
            name="Sentinel Plant Name",
            enabled=case == "enabled_on_binned",
            reconnect_required=case == "held_on_binned",
            revision=1,
            connected_by_id=admin.pk,
        )
        rev_mgr.create(
            connection_id=c.pk,
            revision=1,
            meter_period_start=1,
            provider_plant_id=10,
            eic=sentinel_code,
            connected_at=NOW,
        )
    elif case == "two_live_same_code":
        for idx in (1, 2):
            _r, p, _cfg = _seed_plant(hist_apps, tenant, member, idx, eic=sentinel_code)
            c = conn_mgr.create(
                plant_id=p.pk,
                provider_plant_id=10 + idx,
                eic=sentinel_code,
                name="Sentinel Plant Name",
                enabled=idx == 1,
                reconnect_required=idx == 2,
                revision=1,
                connected_by_id=admin.pk,
            )
            rev_mgr.create(
                connection_id=c.pk,
                revision=1,
                meter_period_start=1,
                provider_plant_id=10 + idx,
                eic=sentinel_code,
                connected_at=NOW,
            )
    elif case == "non_canonical_code":
        sentinel_code = "not-canonical"
        _r, p, _cfg = _seed_plant(hist_apps, tenant, member, 1, eic="")
        c = conn_mgr.create(
            plant_id=p.pk,
            provider_plant_id=10,
            eic=sentinel_code,
            name="Sentinel Plant Name",
            enabled=False,
            revision=1,
            connected_by_id=admin.pk,
        )
        rev_mgr.create(
            connection_id=c.pk,
            revision=1,
            meter_period_start=1,
            provider_plant_id=10,
            eic=sentinel_code,
            connected_at=NOW,
        )
    elif case == "config_in_two_code_runs":
        _r, p, _cfg = _seed_plant(hist_apps, tenant, member, 1, eic=VALID_CODES[0])
        c = conn_mgr.create(
            plant_id=p.pk,
            provider_plant_id=10,
            eic=VALID_CODES[0],
            name="Sentinel Plant Name",
            enabled=True,
            revision=3,
            connected_by_id=admin.pk,
        )
        rev_mgr.create(
            connection_id=c.pk,
            revision=1,
            meter_period_start=1,
            provider_plant_id=10,
            eic=VALID_CODES[0],
            connected_at=NOW - timedelta(days=3),
        )
        rev_mgr.create(
            connection_id=c.pk,
            revision=2,
            meter_period_start=2,
            provider_plant_id=20,
            eic=VALID_CODES[1],
            connected_at=NOW - timedelta(days=2),
        )
        rev_mgr.create(
            connection_id=c.pk,
            revision=3,
            meter_period_start=3,
            provider_plant_id=10,
            eic=VALID_CODES[0],
            connected_at=NOW - timedelta(days=1),
        )
    elif case == "two_open_proposals":
        _r, p, cfg = _seed_plant(hist_apps, tenant, member, 1, eic=VALID_CODES[0])
        lookup_mgr.create(
            plant_id=p.pk,
            parameters_revision=1,
            eic=VALID_CODES[0],
            outcome="pending",
            available_at=NOW,
        )
        sub_mgr.create(
            plant_id=p.pk,
            base_configuration_id=cfg.pk,
            submitted_by_id=member.pk,
            production_start=date(2025, 10, 23),
            eic=VALID_CODES[1],
        )

    with pytest.raises(ValueError, match=r".+") as refusal:
        forward()
    message = str(refusal.value)
    assert "Sentinel" not in message
    assert sentinel_code not in message
    assert any(ch.isdigit() for ch in message)


@pytest.mark.usefixtures("leaf")
def test_p13_test_only_reverse_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    metering_before, _metering_target, _plants_target = _find_migrations()

    # 1. Empty database steps back cleanly and forward again.
    clear_migration_rows()
    migrate(PLANTS_BEFORE, metering_before)
    forward()

    # 2. Single connected plant steps back cleanly to metering 0014 (invariant migration pattern).
    connected(monkeypatch)
    migrate(("metering", "0014_plan_link_continuity"))
    forward()

    # 3. Two proposal rows on one plant refuse metering reverse with ValueError.
    clear_migration_rows()
    _, plant2, _ = connected(monkeypatch)
    proposal_mgr = _proposal_mgr()
    proposal_mgr.create(
        plant=plant2,
        eic=VALID_CODES[1],
        outcome="pending",
        available_at=NOW,
        retired_at=NOW,
        resolution="withdrawn",
    )
    proposal_mgr.create(
        plant=plant2,
        eic=VALID_CODES[2],
        outcome="pending",
        available_at=NOW,
    )
    migrate(PLANTS_BEFORE)
    with pytest.raises(ValueError, match=r".+"):
        migrate(metering_before)
    forward()

    # 4. Overlapping current observations across code runs refuse plants reverse with ValueError.
    clear_migration_rows()
    system3, plant3, _ = connected(monkeypatch)
    cfg_id = plant3.current_configuration_id
    assert cfg_id is not None
    cfg = PlantConfiguration.objects.get(pk=cfg_id)
    start = datetime(2026, 11, 5, 9, 0, tzinfo=UTC)
    end = start + timedelta(hours=1)
    obs_fields: dict[str, Any] = {
        "plant": plant3,
        "configuration": cfg,
        "measurement_basis": cfg.measurement_basis,
        "starts_at": start,
        "ends_at": end,
        "energy_mwh": 1.0,
        "source": "operator",
        "recorded_by": system3.member,
    }
    ProductionObservation.objects.create(**{**obs_fields, "code_run": 0})
    ProductionObservation.objects.create(**{**obs_fields, "code_run": 1})
    with pytest.raises(ValueError, match=r".+"):
        migrate(PLANTS_BEFORE)
    forward()


@pytest.mark.usefixtures("leaf")
def test_classify_counts_distinct_plant_hour_buckets_for_run0_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    metering_before, metering_target, _ = _find_migrations()
    clear_migration_rows()
    hist_apps = migrate_schema(PLANTS_BEFORE, metering_before)
    classify = import_module(f"pyracast.metering.migrations.{metering_target[1]}").classify

    tenant = hist_apps.get_model("accounts", "Tenant")._default_manager.create(name="Bucket Co")
    member = hist_apps.get_model("auth", "User")._default_manager.create(username="bucket-member")
    admin = hist_apps.get_model("auth", "User")._default_manager.create(
        username="bucket-admin", is_staff=True, is_superuser=True
    )
    region, plant, cfg1 = _seed_plant(hist_apps, tenant, member, 1, eic="")
    cfg_mgr = hist_apps.get_model("plants", "PlantConfiguration")._default_manager
    cfg2 = cfg_mgr.create(
        plant_id=plant.pk,
        region_id=region.pk,
        region_revision=1,
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
        created_by_id=member.pk,
        revision=2,
        production_start=date(2025, 10, 23),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        eic=VALID_CODES[0],
    )
    hist_apps.get_model("plants", "Plant")._default_manager.filter(pk=plant.pk).update(
        current_configuration_id=cfg2.pk
    )
    conn = hist_apps.get_model("metering", "EpiasConnection")._default_manager.create(
        plant_id=plant.pk,
        provider_plant_id=101,
        eic=VALID_CODES[0],
        name="Bucket Plant",
        enabled=True,
        revision=1,
        connected_by_id=admin.pk,
    )
    hist_apps.get_model("metering", "EpiasConnectionRevision")._default_manager.create(
        connection_id=conn.pk,
        revision=1,
        meter_period_start=1,
        provider_plant_id=101,
        eic=VALID_CODES[0],
        connected_at=datetime(2026, 10, 20, 8, 0, tzinfo=UTC),
    )

    obs_mgr = hist_apps.get_model("plants", "ProductionObservation")._default_manager
    day_start = local_day_bounds(date(2026, 11, 2), TIMEZONE.key)[0]
    h10 = day_start + timedelta(hours=10)
    h10_30 = h10 + timedelta(minutes=30)
    h11 = h10 + timedelta(hours=1)
    h12_30 = day_start + timedelta(hours=12, minutes=30)
    h13_30 = h12_30 + timedelta(hours=1)
    h15 = day_start + timedelta(hours=15)
    h16 = h15 + timedelta(hours=1)

    # 1. Two adjacent half hours in one plant-hour report 2 values and 1 affected hour.
    first_half = obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg1.pk,
        starts_at=h10,
        ends_at=h10_30,
        energy_mwh=1.0,
        source="operator",
        recorded_by_id=member.pk,
    )
    second_half = obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg1.pk,
        starts_at=h10_30,
        ends_at=h11,
        energy_mwh=1.2,
        source="operator",
        recorded_by_id=member.pk,
    )
    with connection.cursor() as cursor:
        adjacent = classify(cursor)
    assert (
        adjacent["run0_fallback_entering_figures_values"],
        adjacent["run0_fallback_entering_figures_hours"],
        adjacent["run0_fallback_entering_figures_days"],
    ) == (2, 1, 1)

    # 2. A valid hour starting at half past (12:30-13:30) touches two hourly figures.
    obs_mgr.filter(pk__in=(first_half.pk, second_half.pk)).delete()
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg1.pk,
        starts_at=h12_30,
        ends_at=h13_30,
        energy_mwh=2.0,
        source="operator",
        recorded_by_id=member.pk,
    )
    with connection.cursor() as cursor:
        half_past = classify(cursor)
    assert (
        half_past["run0_fallback_entering_figures_values"],
        half_past["run0_fallback_entering_figures_hours"],
        half_past["run0_fallback_entering_figures_days"],
    ) == (1, 2, 1)

    # 3. A reverted current-config correction overlapping a live run-0 entry does NOT exclude it.
    obs_mgr.filter(plant_id=plant.pk).delete()
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg1.pk,
        starts_at=h15,
        ends_at=h16,
        energy_mwh=3.0,
        source="operator",
        recorded_by_id=member.pk,
    )
    h15_30 = h15 + timedelta(minutes=30)
    rev_base = obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg2.pk,
        starts_at=h15,
        ends_at=h15_30,
        energy_mwh=4.0,
        is_current=False,
        source="operator",
        recorded_by_id=member.pk,
    )
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg2.pk,
        starts_at=h15,
        ends_at=h15_30,
        energy_mwh=4.0,
        supersedes_id=rev_base.pk,
        is_reverted=True,
        source="operator",
        recorded_by_id=member.pk,
    )
    with connection.cursor() as cursor:
        reverted_overlap = classify(cursor)
    assert (
        reverted_overlap["run0_fallback_entering_figures_values"],
        reverted_overlap["run0_fallback_entering_figures_hours"],
        reverted_overlap["run0_fallback_entering_figures_days"],
    ) == (1, 1, 1)

    # 4. Combined: two adjacent half hours + one half-past hour + one reverted-overlap hour.
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg1.pk,
        starts_at=h12_30,
        ends_at=h13_30,
        energy_mwh=2.0,
        source="operator",
        recorded_by_id=member.pk,
    )
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg1.pk,
        starts_at=h10,
        ends_at=h10_30,
        energy_mwh=1.0,
        source="operator",
        recorded_by_id=member.pk,
    )
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=cfg1.pk,
        starts_at=h10_30,
        ends_at=h11,
        energy_mwh=1.2,
        source="operator",
        recorded_by_id=member.pk,
    )
    with connection.cursor() as cursor:
        combined = classify(cursor)
    assert (
        combined["run0_fallback_entering_figures_values"],
        combined["run0_fallback_entering_figures_hours"],
        combined["run0_fallback_entering_figures_days"],
    ) == (4, 4, 1)

    forward()


@pytest.mark.usefixtures("leaf")
def test_migrated_calibration_preserves_pre_connection_observations_after_code_run_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    metering_before, _, _ = _find_migrations()
    clear_migration_rows()
    hist_apps = migrate_schema(PLANTS_BEFORE, metering_before)
    try:
        tenant = hist_apps.get_model("accounts", "Tenant")._default_manager.create(name="CalUp Co")
        member = hist_apps.get_model("auth", "User")._default_manager.create(username="cal-member")
        admin = hist_apps.get_model("auth", "User")._default_manager.create(
            username="cal-admin", is_staff=True, is_superuser=True
        )
        region, plant, cfg1 = _seed_plant(hist_apps, tenant, member, 1, eic="")
        account = hist_apps.get_model("connections", "ProviderAccount")._default_manager.create(
            provider="fixture", external_account_id="cal-up-acct"
        )
        binding = hist_apps.get_model("connections", "SiteBinding")._default_manager.create(
            region_id=region.pk,
            provider_account_id=account.pk,
            region_revision=1,
            latitude=region.latitude,
            longitude=region.longitude,
            timezone=region.timezone,
            site_id="cal-up-site",
            capacity_kw=10000.0,
            dc_capacity_kw=10000.0,
            losses_percent=0.0,
        )
        cfg2 = hist_apps.get_model("plants", "PlantConfiguration")._default_manager.create(
            plant_id=plant.pk,
            region_id=region.pk,
            binding_id=binding.pk,
            region_revision=1,
            latitude=region.latitude,
            longitude=region.longitude,
            timezone=region.timezone,
            created_by_id=member.pk,
            revision=2,
            production_start=date(2025, 10, 23),
            measurement_basis=MeasurementBasis.NET_EXPORT,
            eic=VALID_CODES[0],
        )
        hist_apps.get_model("plants", "Plant")._default_manager.filter(pk=plant.pk).update(
            current_configuration_id=cfg2.pk
        )
        capacity = hist_apps.get_model("plants", "PlantCapacity")._default_manager.create(
            plant_id=plant.pk,
            revision=1,
            recorded_at=datetime(2026, 10, 1, 0, 0, tzinfo=UTC),
            actor_id=member.pk,
            origin="workspace",
        )
        with transaction.atomic():
            cap_row = hist_apps.get_model("plants", "PlantCapacityRow")._default_manager.create(
                capacity_id=capacity.pk,
                entry=1,
                first_day=date(2025, 10, 23),
                export_limit_mw=10.0,
                dc_capacity_mw=10.0,
                inverter_capacity_mw=10.0,
                inverter_station_count=None,
            )
            hist_apps.get_model("plants", "PlantCapacityArray")._default_manager.create(
                row_id=cap_row.pk,
                position=1,
                dc_share=Decimal("1"),
                placement="ground",
                mount="fixed",
                tilt=30.0,
                azimuth=180.0,
            )

        obs_day = date(2026, 11, 2)
        day_start, day_end = local_day_bounds(obs_day, TIMEZONE.key)
        h10 = day_start + timedelta(hours=10)
        h11 = h10 + timedelta(hours=1)
        h12 = h11 + timedelta(hours=1)
        h13 = h12 + timedelta(hours=1)
        h14 = h13 + timedelta(hours=1)
        cutoff = h14 + timedelta(hours=1)
        obs_mgr = hist_apps.get_model("plants", "ProductionObservation")._default_manager
        monkeypatch.setattr(timezone, "now", lambda: cutoff - timedelta(hours=2))
        obs_earlier = obs_mgr.create(
            plant_id=plant.pk,
            configuration_id=cfg1.pk,
            starts_at=h10,
            ends_at=h11,
            energy_mwh=1.5,
            source="operator",
            recorded_by_id=member.pk,
        )
        monkeypatch.setattr(timezone, "now", lambda: cutoff - timedelta(hours=1))
        obs_pre1 = obs_mgr.create(
            plant_id=plant.pk,
            configuration_id=cfg2.pk,
            starts_at=h11,
            ends_at=h12,
            energy_mwh=2.1,
            source="operator",
            recorded_by_id=member.pk,
        )
        monkeypatch.setattr(timezone, "now", lambda: cutoff - timedelta(minutes=30))
        obs_pre2 = obs_mgr.create(
            plant_id=plant.pk,
            configuration_id=cfg2.pk,
            starts_at=h12,
            ends_at=h13,
            energy_mwh=2.4,
            source="operator",
            recorded_by_id=member.pk,
        )
        monkeypatch.setattr(timezone, "now", lambda: cutoff)
        cal_run = hist_apps.get_model("plants", "CalibrationRun")._default_manager.create(
            plant_id=plant.pk,
            capacity_id=capacity.pk,
            configuration_id=cfg2.pk,
            binding_id=binding.pk,
            requested_by_id=member.pk,
            cutoff_at=cutoff,
            window_start=obs_day,
            window_end=obs_day,
            observation_id_cutoff=obs_pre2.pk,
            production_snapshot_ids=[],
            reference_snapshot_ids={},
            incident_revision_ids=[],
        )
        monkeypatch.setattr(timezone, "now", lambda: cutoff + timedelta(hours=1))
        obs_late = obs_mgr.create(
            plant_id=plant.pk,
            configuration_id=cfg2.pk,
            starts_at=h13,
            ends_at=h14,
            energy_mwh=2.9,
            source="operator",
            recorded_by_id=member.pk,
        )
        monkeypatch.setattr(timezone, "now", lambda: NOW)
        # First connection lands strictly AFTER the calibration cutoff.
        conn = hist_apps.get_model("metering", "EpiasConnection")._default_manager.create(
            plant_id=plant.pk,
            provider_plant_id=501,
            eic=VALID_CODES[0],
            name="CalUp Plant",
            enabled=True,
            revision=1,
            connected_by_id=admin.pk,
        )
        hist_apps.get_model("metering", "EpiasConnectionRevision")._default_manager.create(
            connection_id=conn.pk,
            revision=1,
            meter_period_start=1,
            provider_plant_id=501,
            eic=VALID_CODES[0],
            connected_at=cutoff + timedelta(hours=2),
        )

        # Pre-upgrade selection was strictly configuration-scoped up to cutoff and watermark.
        before_ids = list(
            obs_mgr.filter(
                configuration_id=cfg2.pk,
                is_current=True,
                is_reverted=False,
                created_at__lte=cutoff,
                ends_at__lte=cutoff,
                pk__lte=obs_pre2.pk,
                starts_at__lt=day_end,
                ends_at__gt=day_start,
            )
            .order_by("starts_at", "pk")
            .values_list("pk", flat=True)
        )
        assert before_ids == [obs_pre1.pk, obs_pre2.pk]
        assert obs_earlier.pk not in before_ids
        assert obs_late.pk not in before_ids

        forward()

        upgraded_cfg = PlantConfiguration.objects.get(pk=cfg2.pk)
        upgraded_run = CalibrationRun.objects.select_related("binding", "capacity").get(
            pk=cal_run.pk
        )
        assert upgraded_cfg.code_run == 1
        assert list(
            ProductionObservation.objects.filter(pk__in=before_ids).values_list(
                "code_run", flat=True
            )
        ) == [1, 1]
        assert upgraded_run.code_run is None

        dataset = build_calibration_dataset(upgraded_run, upgraded_cfg)
        after_entries = cast(list[dict[str, Any]], dataset.manifest["observations"])
        after_ids = [entry["observation_id"] for entry in after_entries]
        assert after_ids == before_ids
    finally:
        forward()
