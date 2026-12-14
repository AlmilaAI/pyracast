from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
from django.conf import LazySettings
from django.test import Client
from django.urls import reverse

from pyracast.epias import EpiasCall, EpiasError
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.irradiance import local_day_bounds
from pyracast.metering import plausibility
from pyracast.method_forecasts.outage_runtime import _claim, evaluate_claim
from pyracast.method_forecasts.outage_sources import current_reference_series
from pyracast.openmeteo.satellite import SATELLITE_MODEL
from pyracast.plants import numerics, tracking
from pyracast.plants.calibration_runs import calibration_capacity
from pyracast.plants.capacity import Row, capacity_rows, current_capacity, first_difference
from pyracast.plants.forecasting import forecast_payload
from pyracast.plants.models import CalibrationRun, ProductionObservation
from pyracast.plants.numerics import MODEL_VERSION, PowerInterval
from pyracast.plants.outage_signals import initial_checkpoint
from pyracast.plants.transfer import HORIZONTAL_IRRADIANCE_MODEL
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.method_issues import neutral_plant
from tests.support.outage_scan import decision_evidence, serve_ghi
from tests.support.plant_operations import make_plant, snapshot_for

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2026, 11, 8)
HOUR = timedelta(hours=1)


def _declare(
    admin_client: Any,
    region_id: int,
    entry: int,
    revision: int,
    *,
    export_limit_mode: str = "value",
    export_limit_mw: str = "100",
    inverter_capacity_mw: str = "",
    arrays: list[dict[str, str]],
) -> None:
    url = reverse("admin:workspace_plant_layout", args=(region_id, entry))
    data: dict[str, str] = {
        "expected_revision": str(revision),
        "export_limit_mode": export_limit_mode,
        "export_limit_mw": export_limit_mw,
        "inverter_capacity_mw": inverter_capacity_mw,
        "storage_present": "no",
        "other_generation_present": "no",
        "arrays-TOTAL_FORMS": str(len(arrays)),
        "arrays-INITIAL_FORMS": str(len(arrays)),
        "arrays-MIN_NUM_FORMS": "1",
        "arrays-MAX_NUM_FORMS": "100",
        "stations-TOTAL_FORMS": "0",
        "stations-INITIAL_FORMS": "0",
        "stations-MIN_NUM_FORMS": "0",
        "stations-MAX_NUM_FORMS": "100",
        "form_action": "save",
    }
    for index, array in enumerate(arrays):
        for key, value in array.items():
            data[f"arrays-{index}-{key}"] = value
    response = admin_client.post(url, data)
    assert response.status_code == 302, response.content


def test_reference_path_tracks_any_single_axis_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    system.binding.dc_capacity_kw = 1.0
    system.binding.losses_percent = 0.0
    system.binding.save(update_fields=("dc_capacity_kw", "losses_percent"))
    cfg = plant.current_configuration
    assert cfg is not None
    cfg.binding = system.binding
    admin_client, _ = verified_admin()
    snap = snapshot_for(system, DAY, power_kw=0.5, collected_at=NOW - timedelta(days=2))

    # Custom single-axis geometry (gcr=0.4, max_angle=60) still uses tracker transfer.
    cap = current_capacity(plant.pk)
    _declare(
        admin_client,
        system.region.pk,
        1,
        cap.revision,
        arrays=[
            {
                "dc_share": "1",
                "placement": "ground",
                "mount": "single_axis",
                "axis_azimuth": "180",
                "gcr": "0.4",
                "max_angle": "60",
                "backtrack": "yes",
            }
        ],
    )
    rows = capacity_rows(current_capacity(plant.pk))
    payload = forecast_payload(
        cfg, snap, None, DAY, 60, model_version=tracking.DEFAULT_MODEL, rows=rows
    )
    assert "assumed_tracker_geometry" in cast(list[str], payload["quality_flags"])
    sat_models = {
        s.reference_model
        for s in current_reference_series(plant.pk)
        if s.reference_source == OutageReferenceSource.SATELLITE
    }
    assert sat_models == {f"{SATELLITE_MODEL}/{tracking.DEFAULT_MODEL}"}

    # Fixed, multi-array, dual-axis and other layouts use geometry_not_modeled / HORIZONTAL.
    for non_tracker_arrays in (
        [
            {
                "dc_share": "1",
                "placement": "ground",
                "mount": "fixed",
                "tilt": "25",
                "azimuth": "180",
            }
        ],
        [
            {
                "dc_share": "0.5",
                "placement": "ground",
                "mount": "single_axis",
                "axis_azimuth": "180",
                "gcr": "0.45",
                "max_angle": "55",
                "backtrack": "yes",
            },
            {
                "dc_share": "0.5",
                "placement": "ground",
                "mount": "single_axis",
                "axis_azimuth": "180",
                "gcr": "0.45",
                "max_angle": "55",
                "backtrack": "yes",
            },
        ],
        [{"dc_share": "1", "placement": "ground", "mount": "dual_axis"}],
        [
            {
                "dc_share": "1",
                "placement": "ground",
                "mount": "other",
                "other_description": "Vertical fence array.",
            }
        ],
    ):
        cap = current_capacity(plant.pk)
        _declare(admin_client, system.region.pk, 1, cap.revision, arrays=non_tracker_arrays)
        rows = capacity_rows(current_capacity(plant.pk))
        payload = forecast_payload(cfg, snap, None, DAY, 60, model_version=MODEL_VERSION, rows=rows)
        assert "geometry_not_modeled" in cast(list[str], payload["quality_flags"])
        sat_models = {
            s.reference_model
            for s in current_reference_series(plant.pk)
            if s.reference_source == OutageReferenceSource.SATELLITE
        }
        assert sat_models == {f"{SATELLITE_MODEL}/{HORIZONTAL_IRRADIANCE_MODEL}"}


def test_reference_forecast_handles_zero_and_unknown_export_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 11, 8, 6, 0, tzinfo=UTC)
    end = datetime(2026, 11, 8, 8, 0, tzinfo=UTC)
    intervals = (
        PowerInterval(start, start + HOUR, 10.0),
        PowerInterval(start + HOUR, end, 12.0),
    )
    zero_num = numerics.forecast(
        intervals, start=start, end=end, resolution_minutes=60, limit_mw=0.0
    )
    assert zero_num["energy_mwh"] == 0.0
    assert zero_num["limit_mw"] == 0.0

    system, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    admin_client, _ = verified_admin()
    snap = snapshot_for(system, DAY, power_kw=0.5, collected_at=NOW - timedelta(days=2))
    fixed_array = [
        {"dc_share": "1", "placement": "ground", "mount": "fixed", "tilt": "30", "azimuth": "180"}
    ]

    # export_limit_mw=None with AC=None leaves limit_mw=None and appends output_limit_unknown.
    _declare(
        admin_client,
        system.region.pk,
        1,
        current_capacity(plant.pk).revision,
        export_limit_mode="unknown",
        export_limit_mw="",
        inverter_capacity_mw="",
        arrays=fixed_array,
    )
    unknown_payload = forecast_payload(
        cfg,
        snap,
        None,
        DAY,
        60,
        model_version=MODEL_VERSION,
        rows=capacity_rows(current_capacity(plant.pk)),
    )
    assert unknown_payload["limit_mw"] is None
    assert "output_limit_unknown" in cast(list[str], unknown_payload["quality_flags"])

    # export_limit_mw=0 on net_export yields 0.0 MWh cleanly.
    _declare(
        admin_client,
        system.region.pk,
        1,
        current_capacity(plant.pk).revision,
        export_limit_mode="zero",
        export_limit_mw="",
        inverter_capacity_mw="",
        arrays=fixed_array,
    )
    zero_payload = forecast_payload(
        cfg,
        snap,
        None,
        DAY,
        60,
        model_version=MODEL_VERSION,
        rows=capacity_rows(current_capacity(plant.pk)),
    )
    assert zero_payload["limit_mw"] == 0.0
    assert zero_payload["energy_mwh"] == 0.0


@pytest.mark.parametrize("historical_mode", ["zero", "unknown"])
def test_outage_scan_refuses_zero_or_unknown_historical_cap(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, historical_mode: str
) -> None:
    system, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    workspace_client = Client()
    workspace_client.force_login(system.member)
    # Add a second row effective on NOW.date() with positive 10 MW cap.
    added = workspace_client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
        {
            "operation": "add",
            "revision": 1,
            "first_day": NOW.date().isoformat(),
            "dc_capacity_mw": 130.0,
            "export_limit_mw": 10.0,
        },
        content_type="application/json",
    )
    assert added.status_code == 200, added.content

    # Set the earlier row (entry 1) to zero or unknown export limit via console layout form.
    admin_client, _ = verified_admin()
    _declare(
        admin_client,
        system.region.pk,
        1,
        current_capacity(plant.pk).revision,
        export_limit_mode=historical_mode,
        export_limit_mw="",
        inverter_capacity_mw="",
        arrays=[
            {
                "dc_share": "1",
                "placement": "ground",
                "mount": "fixed",
                "tilt": "30",
                "azimuth": "180",
            }
        ],
    )

    OutageReferenceDecision.objects.create(
        configuration=cfg,
        meter_identity_id=None,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(cfg),
    )
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=cfg,
        next_scan_at=NOW,
        processed_through=DAY - timedelta(days=1),
        data_status=DetectionDataStatus.PENDING,
        checkpoint={
            "detector": {
                **initial_checkpoint(),
                "reference_source": OutageReferenceSource.SATELLITE.value,
                "reference_model": f"{SATELLITE_MODEL}/{HORIZONTAL_IRRADIANCE_MODEL}",
            },
            "meter_identity": None,
        },
    )
    start, _ = local_day_bounds(DAY, system.region.timezone)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        measurement_basis=cfg.measurement_basis,
        starts_at=start + 9 * HOUR,
        ends_at=start + 10 * HOUR,
        energy_mwh=1.0,
        source="Plant meter",
        recorded_by=system.member,
    )
    serve_ghi(monkeypatch, settings)
    claim = _claim(scan.pk, NOW)
    assert claim is not None
    result = evaluate_claim(claim, NOW)
    assert result.status == DetectionDataStatus.UNSUPPORTED_CONFIGURATION


def test_plausibility_ceiling_falls_back_on_zero_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    monkeypatch.setattr(
        plausibility, "capacity_rows", lambda _cap: (Row(1, date(2025, 10, 23), 0.0, 10.0),)
    )
    call = EpiasCall.REALTIME_GENERATION
    start = datetime(2026, 11, 8, 9, 0, tzinfo=UTC)

    # Small positive export blip (0.01 MWh) on a zero-export 10 MWp plant is accepted.
    plausibility.refuse_implausible_energy(cfg, [(start, Decimal("0.01"))], call)
    # 150 MWh (> 10 * 10 MWp) is still refused as an implausible unit shift.
    with pytest.raises(EpiasError) as refused:
        plausibility.refuse_implausible_energy(cfg, [(start, Decimal("150"))], call)
    assert str(refused.value) == "epias_energy_implausible"


def test_dated_inverter_ac_drives_calibration_and_outage_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    workspace_client = Client()
    workspace_client.force_login(system.member)
    # Two rows with identical export (100 MW) and DC (120 MWp), differing AC (90 MW -> 100 MW).
    step_day = date(2026, 6, 1)
    assert (
        workspace_client.post(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
            {
                "operation": "correct",
                "revision": 1,
                "entry": 1,
                "first_day": "2025-10-23",
                "dc_capacity_mw": 120.0,
                "export_limit_mw": 100.0,
                "inverter_station_count": None,
            },
            content_type="application/json",
        ).status_code
        == 200
    )
    assert (
        workspace_client.post(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
            {
                "operation": "add",
                "revision": 2,
                "first_day": step_day.isoformat(),
                "dc_capacity_mw": 121.0,
                "export_limit_mw": 100.0,
            },
            content_type="application/json",
        ).status_code
        == 200
    )

    admin_client, _ = verified_admin()
    fixed_array = [
        {"dc_share": "1", "placement": "ground", "mount": "fixed", "tilt": "30", "azimuth": "180"}
    ]
    _declare(
        admin_client,
        system.region.pk,
        1,
        current_capacity(plant.pk).revision,
        export_limit_mw="100",
        inverter_capacity_mw="90",
        arrays=fixed_array,
    )
    _declare(
        admin_client,
        system.region.pk,
        2,
        current_capacity(plant.pk).revision,
        export_limit_mw="100",
        inverter_capacity_mw="100",
        arrays=fixed_array,
    )
    # Now align row 2's DC back to 120.0 MWp so both rows share identical export=100 and DC=120,
    # differing ONLY in inverter_capacity_mw (90 vs 100).
    assert (
        workspace_client.post(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
            {
                "operation": "correct",
                "revision": current_capacity(plant.pk).revision,
                "entry": 2,
                "first_day": step_day.isoformat(),
                "dc_capacity_mw": 120.0,
                "export_limit_mw": 100.0,
                "inverter_station_count": None,
            },
            content_type="application/json",
        ).status_code
        == 200
    )

    before_rows = capacity_rows(current_capacity(plant.pk))
    run = CalibrationRun.objects.create(
        plant=plant,
        capacity=current_capacity(plant.pk),
        configuration=cfg,
        binding=system.binding,
        requested_by=system.member,
        window_start=date(2026, 11, 1),
        window_end=date(2026, 11, 7),
        cutoff_at=NOW,
    )
    chosen = calibration_capacity(run, cfg)
    assert chosen.first_day == step_day
    chosen_any: Any = chosen
    assert chosen_any.inverter_capacity_mw == 100.0

    snap = snapshot_for(system, DAY, power_kw=0.95, collected_at=NOW - timedelta(days=2))
    payload = forecast_payload(
        cfg, snap, None, DAY, 60, model_version=MODEL_VERSION, rows=before_rows
    )
    assert payload["limit_mw"] == 100.0

    # Changing row 2 AC to 95 MW triggers first_difference on step_day.
    _declare(
        admin_client,
        system.region.pk,
        2,
        current_capacity(plant.pk).revision,
        export_limit_mw="100",
        inverter_capacity_mw="95",
        arrays=fixed_array,
    )
    after_rows = capacity_rows(current_capacity(plant.pk))
    assert first_difference(before_rows, after_rows) == step_day
