import copy
import json
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from django.conf import LazySettings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.forecast_method import irradiance, sun
from pyracast.forecast_method.chain import LINKE_TURBIDITY
from pyracast.forecast_method.contract import Site
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Values, capacity_rows, current_capacity
from pyracast.plants.layout import dated_layouts_if_computable
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    Plant,
    PlantMethodFacts,
    ProductionImportJob,
    ProductionObservation,
    SellerKind,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ProductionChange, change_production
from pyracast.plants.production_import_jobs import review_action, upload
from pyracast.plants.production_import_runtime import deliver_production_import
from pyracast.plants.regime import InitialRegime
from scripts.rehearse_decimal_energy import (
    capture_snapshot,
    compare_snapshots,
    live_plant_snapshot,
    main,
    verify_plant_snapshot,
)
from tests.support.domain import System, make_system
from tests.support.forecast_replay import FIRST, ReplayPlant, replay_plant
from tests.support.method_issues import LIVE_SLOT

pytestmark = pytest.mark.django_db(transaction=True)

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
CLEAR_DAYS = (date(2026, 6, 18), date(2026, 6, 19), date(2026, 6, 20))
VERIFY_START = date(2025, 1, 1)


def _upload_kw_csv(system: System, plant: Plant, text: str, name: str) -> ProductionImportJob:
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    job, created = upload(*scope, SimpleUploadedFile(name, text.encode("utf-8")))
    assert isinstance(job, ProductionImportJob)
    if created:
        deliver_production_import(
            job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        job.refresh_from_db()
        if job.status == "review" and job.review.get("writable", 0) > 0:
            review_action(*scope, job.pk, "confirm", {"review_version": job.review_version})
            deliver_production_import(
                job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
            )
            job.refresh_from_db()
    return job


def _clear_sky_kw_csv(
    *,
    site: Site,
    zone_name: str,
    days: tuple[date, ...],
    layout: Any,
    shift_minutes: int = 0,
) -> tuple[str, Decimal, int]:
    zone = ZoneInfo(zone_name)
    lines = ["Start,End,Actual (kW),Status,Source"]
    total_mwh = Decimal("0.000000")
    row_count = 0
    for day in days:
        start, end = local_day_bounds(day, zone_name)
        starts: list[datetime] = []
        current = start
        while current < end:
            starts.append(current)
            current += timedelta(minutes=15)
        midpoints = np.array(
            [np.datetime64(int(item.timestamp() + 450), "s") for item in starts],
            dtype="datetime64[s]",
        )
        position = sun.solar_positions(site, midpoints, 12.0)
        extra = irradiance.extra_radiation(midpoints)
        clear = irradiance.clear_sky(
            position.shape_zenith,
            sun.pressure_pa(site.altitude_m),
            site.altitude_m,
            LINKE_TURBIDITY,
            extra,
        )
        poa = np.zeros(midpoints.shape, dtype=np.float64)
        for array in layout.arrays:
            plane = irradiance.mount_plane(array.mount, position.shape_zenith, position.azimuth)
            poa = poa + array.dc_share * irradiance.effective_irradiance(plane, clear, extra)
        poa = np.maximum(poa, 0.0)
        for interval_start, value in zip(starts, poa, strict=True):
            kw = round(float(value) * 12.0, 2)
            stamped_start = (interval_start + timedelta(minutes=shift_minutes)).astimezone(zone)
            stamped_end = stamped_start + timedelta(minutes=15)
            lines.append(
                f"{stamped_start.strftime('%Y-%m-%d %H:%M')},"
                f"{stamped_end.strftime('%Y-%m-%d %H:%M')},{kw:.2f},valid,meter"
            )
            mwh = (Decimal(f"{kw:.2f}") * Decimal("0.25") / Decimal("1000")).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            )
            total_mwh += mwh
            row_count += 1
    return "\n".join(lines) + "\n", total_mwh, row_count


def _make_verify_plant(monkeypatch: pytest.MonkeyPatch, label: str) -> tuple[System, Plant]:
    now = datetime(2026, 7, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    system = make_system(approved=True, label=label)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: datetime(2025, 1, 1, tzinfo=UTC))
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(
                production_start=VERIFY_START,
                name=f"Verify Plant {label}",
                measurement_basis=MeasurementBasis.NET_EXPORT,
            ),
            Values(
                export_limit_mw=14.0,
                dc_capacity_mw=15.0,
                first_day=VERIFY_START,
                inverter_capacity_mw=14.0,
                mounting_type="fixed",
            ),
            regime=InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        )
    PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        altitude_m=850.0,
        history_from=VERIFY_START,
        recorded_at=datetime(2025, 1, 1, tzinfo=UTC),
        actor=system.admin,
        reason="Initial site facts",
    )
    return system, plant


def test_rehearsal_proves_live_plant_input_and_payload_parity_with_decimal_storage(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    replay: ReplayPlant = replay_plant(monkeypatch, settings)
    replay.register()
    for day in HISTORY_DAYS:
        replay.meters(day, kind="realtime_generation", value="19.345")

    day_start, _ = local_day_bounds(HISTORY_DAYS[0], replay.plant.region.timezone)
    replay.at(LIVE_SLOT - timedelta(hours=1))
    change_production(
        Member(replay.system.member),
        replay.system.tenant.pk,
        replay.system.region.pk,
        replay.plant.pk,
        configuration_id=replay.configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                starts_at=day_start + timedelta(hours=10),
                ends_at=day_start + timedelta(hours=11),
                expected_revision_id=None,
                action="set",
                energy=Decimal("12.345"),
                quality="valid",
                source="meter",
            )
        ],
    )
    replay.morning()

    snapshot = live_plant_snapshot(replay.plant.pk, replay_days=5)
    stored = snapshot["stored_observations"]
    assert isinstance(stored, dict)
    assert stored["column_type"] == "numeric(15,6)"
    assert stored["row_count"] == 1
    assert stored["current_count"] == 1

    provider = snapshot["provider_readings"]
    assert isinstance(provider, dict)
    assert provider["reading_count"] == 72
    assert provider["changed_by_quantize"] == 0
    assert provider["unquantized_float_sha256"] == provider["quantized_float_sha256"]

    issues = snapshot["recorded_issues"]
    assert isinstance(issues, list)
    assert len(issues) >= 1
    first_issue = next(item for item in issues if item["target_date"] == FIRST.isoformat())
    assert first_issue["recorded_inputs_match"] is True
    assert first_issue["matches_recorded_output"] is True
    assert first_issue["replayed_payload_sha256"] is not None
    assert {"meter_sha256", "history_sha256", "facts_sha256", "layout_sha256"} <= set(
        first_issue["digests"]
    )

    before = capture_snapshot(live_plant_ids=[replay.plant.pk], verify_plant_ids=[])
    after = copy.deepcopy(before)
    assert compare_snapshots(before, after)["passed"] is True

    drifted = copy.deepcopy(before)
    drifted["live_plants"][str(replay.plant.pk)]["stored_observations"]["float_sha256"] = "0" * 64
    result = compare_snapshots(before, drifted)
    assert result["passed"] is False
    assert result["live_plants"][str(replay.plant.pk)]["stored_float_digest_equal"] is False


def test_rehearsal_verifies_quarter_hour_kw_plant_yearly_sums_capacity_and_centroid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    system, plant = _make_verify_plant(monkeypatch, "aligned")
    capacity = current_capacity(plant.pk)
    assert capacity is not None
    (layout,) = dated_layouts_if_computable(capacity_rows(capacity))
    site = Site(plant.region.latitude, plant.region.longitude, 850.0)
    csv_text, expected_total_mwh, expected_rows = _clear_sky_kw_csv(
        site=site,
        zone_name=plant.region.timezone,
        days=CLEAR_DAYS,
        layout=layout,
        shift_minutes=0,
    )

    job = _upload_kw_csv(system, plant, csv_text, "clear_days_kw.csv")
    assert job.status == "succeeded", job.review
    assert ProductionObservation.objects.filter(plant=plant, is_current=True).count() == (
        expected_rows
    )

    snapshot = verify_plant_snapshot(plant.pk)
    totals = snapshot["yearly_totals"]
    assert isinstance(totals, dict)
    assert totals["column_type"] == "numeric(15,6)"
    assert totals["total_rows"] == expected_rows
    assert totals["current_rows"] == expected_rows
    assert totals["by_year"] == [
        {
            "year": 2026,
            "row_count": expected_rows,
            "sum_mwh": f"{expected_total_mwh:.6f}",
        }
    ]
    assert snapshot["all_imports_kw"] is True
    assert snapshot["imports"] == [
        {
            "unit": "kW",
            "interval_minutes": 15,
            "measurement_basis": MeasurementBasis.NET_EXPORT,
            "count": 1,
        }
    ]
    capacity_info = snapshot["capacity_and_basis"]
    assert isinstance(capacity_info, dict)
    assert capacity_info["measurement_basis"] == MeasurementBasis.NET_EXPORT
    assert capacity_info["in_force_capacity"]["dc_capacity_mw"] == 15.0
    assert capacity_info["in_force_capacity"]["inverter_capacity_mw"] == 14.0
    assert capacity_info["in_force_capacity"]["export_limit_mw"] == 14.0
    assert capacity_info["in_force_capacity"]["method_cap_mw"] == 14.0
    assert capacity_info["in_force_capacity"]["layout_computable"] is True

    centroid = snapshot["clear_day_centroid"]
    assert isinstance(centroid, dict)
    assert centroid["clear_days"] == 3
    assert centroid["curve_kind"] == "poa_layout"
    assert centroid["site_source"] == "method_facts"
    assert abs(centroid["median_offset_minutes"]) < 1.0
    assert centroid["within_5_minutes"] is True

    before_path = tmp_path / "before.json"
    after_path = tmp_path / "after.json"
    report_path = tmp_path / "compare.json"
    assert main(["snapshot", "--verify-plant-id", str(plant.pk), "--output", str(before_path)]) == 0
    assert main(["snapshot", "--verify-plant-id", str(plant.pk), "--output", str(after_path)]) == 0
    assert (
        main(
            [
                "compare",
                "--before",
                str(before_path),
                "--after",
                str(after_path),
                "--output",
                str(report_path),
            ]
        )
        == 0
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["passed"] is True

    # A 15-minute end-stamped shift is caught by the centroid tolerance check.
    shifted_system, shifted_plant = _make_verify_plant(monkeypatch, "shifted")
    shifted_csv, _, _ = _clear_sky_kw_csv(
        site=site,
        zone_name=shifted_plant.region.timezone,
        days=CLEAR_DAYS,
        layout=layout,
        shift_minutes=15,
    )
    shifted_job = _upload_kw_csv(shifted_system, shifted_plant, shifted_csv, "shifted_kw.csv")
    assert shifted_job.status == "succeeded", shifted_job.review
    shifted_snapshot = verify_plant_snapshot(shifted_plant.pk)
    shifted_centroid = shifted_snapshot["clear_day_centroid"]
    assert isinstance(shifted_centroid, dict)
    assert abs(shifted_centroid["median_offset_minutes"]) > 10.0
    assert shifted_centroid["within_5_minutes"] is False
