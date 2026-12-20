import argparse
import hashlib
import json
import os
import statistics
import struct
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import isfinite
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import django
import numpy as np
from django.apps import apps
from django.core.management import call_command
from django.db import connection
from django.db.models import Count

from pyracast.forecast_method import irradiance, sun
from pyracast.forecast_method.chain import LINKE_TURBIDITY
from pyracast.forecast_method.contract import DatedLayout, FloatArray, Site
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasSnapshot
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.inputs import (
    latest_site_facts,
    recorded_call,
    recorded_inputs_match,
)
from pyracast.method_forecasts.replay_reads import output_reproduced, run_arm
from pyracast.plants.capacity import capacity_rows, in_force, latest_capacity
from pyracast.plants.comparison_figure import issued_hourly_forecast
from pyracast.plants.layout import dated_layouts_if_computable, method_cap_mw, plant_version
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
    Plant,
    ProductionImport,
    ProductionImportUnit,
)
from pyracast.provider_readings import decode_provider_reading

PLANTS_MIGRATION = "0037_production_observation_decimal_energy"
CHANGE_REQUESTS_MIGRATION = "0006_production_change_item_decimal_energy"
_QUARTER = timedelta(minutes=15)
_QUARTER_HALF_SECONDS = 450.0
_SHAPE_TEMPERATURE_C = 12.0
_MIN_POSITIVE_QUARTERS = 20
_CLEAR_CORRELATION_MIN = 0.97
_CLEAR_RATIO_FRACTION = 0.75
_CENTROID_TOLERANCE_MINUTES = 5.0
_ISSUE_DIGEST_KEYS = ("meter_sha256", "history_sha256", "facts_sha256", "layout_sha256")


def _ensure_django() -> None:
    if not apps.ready:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pyracast.settings")
        django.setup()


def _column_type(table: str, column: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT data_type, numeric_precision, numeric_scale
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
            """,
            [table, column],
        )
        row = cursor.fetchone()
    if row is None:
        raise ValueError(f"Column {table}.{column} was not found.")
    data_type, precision, scale = row
    if data_type == "numeric" and precision is not None and scale is not None:
        return f"numeric({precision},{scale})"
    return str(data_type)


def _format_energy_sum(value: object) -> str:
    if value is None:
        return "0.000000"
    if isinstance(value, Decimal):
        return f"{value:.6f}"
    if isinstance(value, (int, float)):
        rounded = round(float(value), 6)
        return f"{0.0 if rounded == 0 else rounded:.6f}"
    raise TypeError(f"Unexpected energy sum type: {type(value).__name__}")


def _stored_observations_summary(plant_id: int) -> dict[str, object]:
    all_digest = hashlib.sha256()
    current_digest = hashlib.sha256()
    row_count = 0
    current_count = 0
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT energy_mwh, is_current
            FROM plants_productionobservation
            WHERE plant_id = %s
            ORDER BY starts_at, ends_at, id
            """,
            [plant_id],
        )
        for energy, is_current in cursor:
            packed = struct.pack("!d", float(energy))
            all_digest.update(packed)
            row_count += 1
            if is_current:
                current_digest.update(packed)
                current_count += 1
    return {
        "column_type": _column_type("plants_productionobservation", "energy_mwh"),
        "row_count": row_count,
        "current_count": current_count,
        "float_sha256": all_digest.hexdigest(),
        "current_float_sha256": current_digest.hexdigest(),
    }


def _provider_readings_summary(plant_id: int) -> dict[str, object]:
    unquantized_digest = hashlib.sha256()
    quantized_digest = hashlib.sha256()
    snapshot_count = 0
    reading_count = 0
    changed_by_quantize = 0
    snapshots = (
        EpiasSnapshot.objects.filter(connection__plant_id=plant_id)
        .order_by("id")
        .only("id", "readings")
    )
    for snapshot in snapshots.iterator(chunk_size=200):
        snapshot_count += 1
        if not isinstance(snapshot.readings, list):
            continue
        for entry in snapshot.readings:
            decoded = decode_provider_reading(entry)
            if decoded is None:
                continue
            raw_total = entry["total_mwh"]
            raw_float = float(raw_total)
            if raw_float == 0:
                raw_float = 0.0
            quantized_float = float(decoded.energy_mwh)
            unquantized_digest.update(struct.pack("!d", raw_float))
            quantized_digest.update(struct.pack("!d", quantized_float))
            reading_count += 1
            if raw_float != quantized_float:
                changed_by_quantize += 1
    return {
        "snapshot_count": snapshot_count,
        "reading_count": reading_count,
        "changed_by_quantize": changed_by_quantize,
        "unquantized_float_sha256": unquantized_digest.hexdigest(),
        "quantized_float_sha256": quantized_digest.hexdigest(),
    }


def _recorded_issues_summary(
    plant_id: int, *, replay_days: int, issue_ids: Sequence[int]
) -> list[dict[str, object]]:
    queryset = (
        MethodIssue.objects.filter(plant_id=plant_id, status=MethodIssueStatus.ISSUED)
        .select_related("facts", "capacity", "configuration", "plant")
        .order_by("-target_date", "-slot_at", "-id")
    )
    if issue_ids:
        queryset = queryset.filter(pk__in=list(issue_ids))
    elif replay_days > 0:
        queryset = queryset[:replay_days]

    results: list[dict[str, object]] = []
    for issue in queryset:
        call = recorded_call(issue)
        prepared = call.prepare()
        inputs_match = recorded_inputs_match(issue, prepared)
        digests = {
            key: str(prepared.manifest[key])
            for key in _ISSUE_DIGEST_KEYS
            if key in prepared.manifest
        }
        arm = run_arm(issue.version, prepared, call.site)
        day = arm.days.get(issue.target_date)
        payload_sha256: str | None = None
        matches_recorded_output = False
        replayed_status: str | None = arm.error
        if day is not None:
            replayed_status = day.status
            serialized_payload = canonical_json(
                {
                    "status": day.status,
                    "steps": day.steps,
                    "figure": [
                        [starts_at.isoformat(), ends_at.isoformat(), value]
                        for (starts_at, ends_at), value in sorted(day.figure.items())
                    ],
                }
            )
            payload_sha256 = hashlib.sha256(serialized_payload.encode("utf-8")).hexdigest()
            issued_figure = issued_hourly_forecast(issue, context="rehearse_decimal_energy")
            matches_recorded_output = output_reproduced(issue.steps, issued_figure, day)
        results.append(
            {
                "issue_id": issue.pk,
                "target_date": issue.target_date.isoformat(),
                "method_version": issue.version,
                "recorded_inputs_match": inputs_match,
                "digests": digests,
                "replayed_status": replayed_status,
                "replayed_payload_sha256": payload_sha256,
                "matches_recorded_output": matches_recorded_output,
            }
        )
    return results


def live_plant_snapshot(
    plant_id: int, *, replay_days: int = 5, issue_ids: Sequence[int] = ()
) -> dict[str, object]:
    if not Plant.objects.filter(pk=plant_id).exists():
        raise ValueError(f"Plant {plant_id} was not found.")
    return {
        "plant_id": plant_id,
        "stored_observations": _stored_observations_summary(plant_id),
        "provider_readings": _provider_readings_summary(plant_id),
        "recorded_issues": _recorded_issues_summary(
            plant_id, replay_days=replay_days, issue_ids=issue_ids
        ),
    }


def _yearly_totals(plant_id: int, zone_name: str) -> dict[str, object]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*), COUNT(*) FILTER (WHERE is_current)
            FROM plants_productionobservation
            WHERE plant_id = %s
            """,
            [plant_id],
        )
        counts = cursor.fetchone()
        total_rows = int(counts[0]) if counts else 0
        current_rows = int(counts[1]) if counts else 0
        cursor.execute(
            """
            SELECT
                EXTRACT(YEAR FROM starts_at AT TIME ZONE %s)::int AS local_year,
                COUNT(*),
                SUM(energy_mwh)
            FROM plants_productionobservation
            WHERE plant_id = %s AND is_current = TRUE
            GROUP BY local_year
            ORDER BY local_year
            """,
            [zone_name, plant_id],
        )
        by_year = [
            {
                "year": int(year),
                "row_count": int(count),
                "sum_mwh": _format_energy_sum(total),
            }
            for year, count, total in cursor.fetchall()
        ]
    return {
        "column_type": _column_type("plants_productionobservation", "energy_mwh"),
        "total_rows": total_rows,
        "current_rows": current_rows,
        "by_year": by_year,
    }


def _imports_summary(plant_id: int) -> list[dict[str, object]]:
    grouped = (
        ProductionImport.objects.filter(plant_id=plant_id)
        .values("unit", "interval_minutes", "measurement_basis")
        .annotate(count=Count("id"))
        .order_by("unit", "interval_minutes", "measurement_basis")
    )
    return [
        {
            "unit": row["unit"],
            "interval_minutes": row["interval_minutes"],
            "measurement_basis": row["measurement_basis"],
            "count": int(row["count"]),
        }
        for row in grouped
    ]


def _capacity_summary(plant: Plant) -> dict[str, object]:
    configuration = plant.current_configuration
    basis = configuration.measurement_basis if configuration is not None else None
    capacity = latest_capacity(plant.pk)
    if capacity is None:
        return {
            "measurement_basis": basis,
            "in_force_capacity": None,
        }
    rows = capacity_rows(capacity)
    reference_day = datetime.now(ZoneInfo(plant.region.timezone)).date()
    active_row = in_force(rows, reference_day) or rows[-1]
    layouts = dated_layouts_if_computable(rows)
    cap_mw: float | None = None
    if basis is not None:
        try:
            cap_mw = method_cap_mw(active_row, basis)
        except ValueError:
            cap_mw = None
    return {
        "measurement_basis": basis,
        "in_force_capacity": {
            "capacity_revision": capacity.revision,
            "first_day": active_row.first_day.isoformat(),
            "dc_capacity_mw": active_row.dc_capacity_mw,
            "inverter_capacity_mw": active_row.inverter_capacity_mw,
            "export_limit_mw": active_row.export_limit_mw,
            "method_cap_mw": cap_mw,
            "array_count": len(active_row.arrays),
            "layout_computable": bool(layouts),
            "plant_version": plant_version(rows) if layouts else None,
        },
    }


def _modelled_clear_sky_curve(
    site: Site,
    midpoints: np.ndarray[tuple[int], np.dtype[np.datetime64]],
    layout: DatedLayout | None,
) -> FloatArray:
    position = sun.solar_positions(site, midpoints, _SHAPE_TEMPERATURE_C)
    extra = irradiance.extra_radiation(midpoints)
    clear = irradiance.clear_sky(
        position.shape_zenith,
        sun.pressure_pa(site.altitude_m),
        site.altitude_m,
        LINKE_TURBIDITY,
        extra,
    )
    if layout is None:
        return np.maximum(clear.ghi, 0.0)
    total: FloatArray = np.zeros(midpoints.shape, dtype=np.float64)
    for array in layout.arrays:
        plane = irradiance.mount_plane(array.mount, position.shape_zenith, position.azimuth)
        total = total + array.dc_share * irradiance.effective_irradiance(plane, clear, extra)
    return np.maximum(total, 0.0)


def _pearson(left: FloatArray, right: FloatArray) -> float | None:
    if left.size < 2:
        return None
    left_centered = left - left.mean()
    right_centered = right - right.mean()
    denom = float(np.sqrt(np.sum(left_centered**2) * np.sum(right_centered**2)))
    if denom <= 0 or not isfinite(denom):
        return None
    return float(np.sum(left_centered * right_centered) / denom)


def _clear_day_centroid(plant: Plant) -> dict[str, object]:
    zone_name = plant.region.timezone
    zone = ZoneInfo(zone_name)
    facts = latest_site_facts(plant.pk, plant.region)
    if facts is not None:
        site = Site(facts.latitude, facts.longitude, facts.altitude_m)
        site_source = "method_facts"
    else:
        site = Site(plant.region.latitude, plant.region.longitude, 0.0)
        site_source = "region_fallback"

    capacity = latest_capacity(plant.pk)
    layouts = dated_layouts_if_computable(capacity_rows(capacity)) if capacity is not None else ()
    curve_kind = "poa_layout" if layouts else "ghi_fallback"

    by_day: dict[date, list[tuple[datetime, float]]] = defaultdict(list)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT starts_at, energy_mwh
            FROM plants_productionobservation
            WHERE plant_id = %s
              AND is_current = TRUE
              AND ends_at - starts_at = INTERVAL '15 minutes'
            ORDER BY starts_at
            """,
            [plant.pk],
        )
        for starts_at, energy in cursor:
            local_day = starts_at.astimezone(zone).date()
            by_day[local_day].append((starts_at, float(energy)))

    candidates: list[tuple[float, float, float]] = []
    for local_day, entries in sorted(by_day.items()):
        positive = sum(1 for _, energy in entries if energy > 0)
        if positive < _MIN_POSITIVE_QUARTERS:
            continue
        day_start, _ = local_day_bounds(local_day, zone_name)
        midpoints = np.array(
            [
                np.datetime64(int(starts_at.timestamp() + _QUARTER_HALF_SECONDS), "s")
                for starts_at, _ in entries
            ],
            dtype="datetime64[s]",
        )
        t_mid_minutes = np.array(
            [
                ((starts_at - day_start).total_seconds() + _QUARTER_HALF_SECONDS) / 60.0
                for starts_at, _ in entries
            ],
            dtype=np.float64,
        )
        measured = np.array([energy for _, energy in entries], dtype=np.float64)
        layout = (in_force(layouts, local_day) or layouts[0]) if layouts else None
        modelled = _modelled_clear_sky_curve(site, midpoints, layout)
        daylight = modelled > 0
        if int(np.sum(daylight)) < _MIN_POSITIVE_QUARTERS:
            continue
        measured_sum = float(np.sum(measured[daylight]))
        modelled_sum = float(np.sum(modelled[daylight]))
        if measured_sum <= 0 or modelled_sum <= 0:
            continue
        correlation = _pearson(measured[daylight], modelled[daylight])
        if correlation is None:
            continue
        measured_centroid = (
            float(np.sum(t_mid_minutes[daylight] * measured[daylight])) / measured_sum
        )
        modelled_centroid = (
            float(np.sum(t_mid_minutes[daylight] * modelled[daylight])) / modelled_sum
        )
        candidates.append(
            (correlation, measured_sum / modelled_sum, measured_centroid - modelled_centroid)
        )

    if not candidates:
        return {
            "quarter_hour_days": len(by_day),
            "clear_days": 0,
            "median_offset_minutes": None,
            "min_offset_minutes": None,
            "max_offset_minutes": None,
            "within_5_minutes": False,
            "curve_kind": curve_kind,
            "site_source": site_source,
        }

    ratios = np.array([ratio for _, ratio, _ in candidates], dtype=np.float64)
    ratio_floor = float(np.percentile(ratios, 95)) * _CLEAR_RATIO_FRACTION
    clear_offsets = [
        offset
        for correlation, ratio, offset in candidates
        if correlation >= _CLEAR_CORRELATION_MIN and ratio >= ratio_floor
    ]
    if not clear_offsets:
        return {
            "quarter_hour_days": len(by_day),
            "clear_days": 0,
            "median_offset_minutes": None,
            "min_offset_minutes": None,
            "max_offset_minutes": None,
            "within_5_minutes": False,
            "curve_kind": curve_kind,
            "site_source": site_source,
        }

    median_offset = round(statistics.median(clear_offsets), 2)
    min_offset = round(min(clear_offsets), 2)
    max_offset = round(max(clear_offsets), 2)
    return {
        "quarter_hour_days": len(by_day),
        "clear_days": len(clear_offsets),
        "median_offset_minutes": 0.0 if median_offset == 0 else median_offset,
        "min_offset_minutes": 0.0 if min_offset == 0 else min_offset,
        "max_offset_minutes": 0.0 if max_offset == 0 else max_offset,
        "within_5_minutes": abs(median_offset) <= _CENTROID_TOLERANCE_MINUTES,
        "curve_kind": curve_kind,
        "site_source": site_source,
    }


def verify_plant_snapshot(plant_id: int) -> dict[str, object]:
    plant = (
        Plant.objects.select_related("region", "current_configuration").filter(pk=plant_id).first()
    )
    if plant is None:
        raise ValueError(f"Plant {plant_id} was not found.")
    imports = _imports_summary(plant.pk)
    return {
        "plant_id": plant.pk,
        "yearly_totals": _yearly_totals(plant.pk, plant.region.timezone),
        "imports": imports,
        "all_imports_kw": bool(imports)
        and all(item["unit"] == ProductionImportUnit.KW for item in imports),
        "capacity_and_basis": _capacity_summary(plant),
        "clear_day_centroid": _clear_day_centroid(plant),
    }


def capture_snapshot(
    *,
    live_plant_ids: Sequence[int],
    verify_plant_ids: Sequence[int],
    replay_days: int = 5,
    issue_ids: Sequence[int] = (),
) -> dict[str, Any]:
    return {
        "schema_columns": {
            "plants_productionobservation.energy_mwh": _column_type(
                "plants_productionobservation", "energy_mwh"
            ),
            "change_requests_productionchangeitem.energy_mwh": _column_type(
                "change_requests_productionchangeitem", "energy_mwh"
            ),
            "change_requests_productionchangeitem.baseline_energy_mwh": _column_type(
                "change_requests_productionchangeitem", "baseline_energy_mwh"
            ),
        },
        "live_plants": {
            str(plant_id): live_plant_snapshot(
                plant_id, replay_days=replay_days, issue_ids=issue_ids
            )
            for plant_id in live_plant_ids
        },
        "verify_plants": {
            str(plant_id): verify_plant_snapshot(plant_id) for plant_id in verify_plant_ids
        },
    }


def apply_decimal_energy_migrations() -> dict[str, float]:
    started = time.perf_counter()
    call_command("migrate", "plants", PLANTS_MIGRATION, verbosity=0)
    plants_seconds = round(time.perf_counter() - started, 4)

    started = time.perf_counter()
    call_command("migrate", "change_requests", CHANGE_REQUESTS_MIGRATION, verbosity=0)
    change_requests_seconds = round(time.perf_counter() - started, 4)
    return {
        "plants_0037_seconds": plants_seconds,
        "change_requests_0006_seconds": change_requests_seconds,
        "total_seconds": round(plants_seconds + change_requests_seconds, 4),
    }


def _compare_live_plant(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    before_obs = before["stored_observations"]
    after_obs = after["stored_observations"]
    before_prov = before["provider_readings"]
    after_prov = after["provider_readings"]

    before_issues = {item["issue_id"]: item for item in before["recorded_issues"]}
    after_issues = {item["issue_id"]: item for item in after["recorded_issues"]}
    issue_ids_equal = set(before_issues) == set(after_issues)
    all_inputs_match = bool(after_issues) and all(
        before_issues[issue_id]["recorded_inputs_match"]
        and after_issues[issue_id]["recorded_inputs_match"]
        for issue_id in before_issues
        if issue_id in after_issues
    )
    all_digests_equal = issue_ids_equal and all(
        before_issues[issue_id]["digests"] == after_issues[issue_id]["digests"]
        for issue_id in before_issues
    )
    all_replayed_payloads_equal = issue_ids_equal and all(
        before_issues[issue_id]["replayed_payload_sha256"] is not None
        and before_issues[issue_id]["replayed_payload_sha256"]
        == after_issues[issue_id]["replayed_payload_sha256"]
        for issue_id in before_issues
    )

    stored_row_count_equal = (
        before_obs["row_count"] == after_obs["row_count"]
        and before_obs["current_count"] == after_obs["current_count"]
    )
    stored_float_digest_equal = (
        before_obs["float_sha256"] == after_obs["float_sha256"]
        and before_obs["current_float_sha256"] == after_obs["current_float_sha256"]
    )
    provider_quantize_noop = (
        after_prov["changed_by_quantize"] == 0
        and before_prov["quantized_float_sha256"] == after_prov["quantized_float_sha256"]
        and after_prov["unquantized_float_sha256"] == after_prov["quantized_float_sha256"]
    )
    passed = (
        stored_row_count_equal
        and stored_float_digest_equal
        and provider_quantize_noop
        and issue_ids_equal
        and all_inputs_match
        and all_digests_equal
        and all_replayed_payloads_equal
    )
    return {
        "passed": passed,
        "stored_row_count_equal": stored_row_count_equal,
        "stored_float_digest_equal": stored_float_digest_equal,
        "provider_quantize_noop": provider_quantize_noop,
        "issue_count": len(after_issues),
        "all_inputs_match": all_inputs_match,
        "all_digests_equal": all_digests_equal,
        "all_replayed_payloads_equal": all_replayed_payloads_equal,
    }


def _compare_verify_plant(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    before_totals = before["yearly_totals"]
    after_totals = after["yearly_totals"]
    total_rows_equal = before_totals["total_rows"] == after_totals["total_rows"]
    current_rows_equal = before_totals["current_rows"] == after_totals["current_rows"]
    before_counts = [(item["year"], item["row_count"]) for item in before_totals["by_year"]]
    after_counts = [(item["year"], item["row_count"]) for item in after_totals["by_year"]]
    yearly_row_counts_equal = before_counts == after_counts
    centroid = after["clear_day_centroid"]
    centroid_ok = centroid["within_5_minutes"] if centroid["quarter_hour_days"] > 0 else True
    passed = total_rows_equal and current_rows_equal and yearly_row_counts_equal and centroid_ok
    return {
        "passed": passed,
        "total_rows_equal": total_rows_equal,
        "current_rows_equal": current_rows_equal,
        "yearly_row_counts_equal": yearly_row_counts_equal,
        "yearly_totals_before": before_totals["by_year"],
        "yearly_totals_after": after_totals["by_year"],
        "imports": after["imports"],
        "all_imports_kw": after["all_imports_kw"],
        "capacity_and_basis": after["capacity_and_basis"],
        "clear_day_centroid": centroid,
    }


def compare_snapshots(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    live_results = {
        plant_id: _compare_live_plant(
            before["live_plants"][plant_id], after["live_plants"][plant_id]
        )
        for plant_id in sorted(set(before["live_plants"]) & set(after["live_plants"]))
    }
    verify_results = {
        plant_id: _compare_verify_plant(
            before["verify_plants"][plant_id], after["verify_plants"][plant_id]
        )
        for plant_id in sorted(set(before["verify_plants"]) & set(after["verify_plants"]))
    }
    keys_match = set(before["live_plants"]) == set(after["live_plants"]) and set(
        before["verify_plants"]
    ) == set(after["verify_plants"])
    passed = (
        keys_match
        and all(item["passed"] for item in live_results.values())
        and all(item["passed"] for item in verify_results.values())
    )
    return {
        "passed": passed,
        "schema_before": before["schema_columns"],
        "schema_after": after["schema_columns"],
        "live_plants": live_results,
        "verify_plants": verify_results,
    }


def rehearse(
    *,
    live_plant_ids: Sequence[int],
    verify_plant_ids: Sequence[int],
    replay_days: int = 5,
    issue_ids: Sequence[int] = (),
) -> dict[str, Any]:
    before = capture_snapshot(
        live_plant_ids=live_plant_ids,
        verify_plant_ids=verify_plant_ids,
        replay_days=replay_days,
        issue_ids=issue_ids,
    )
    migration_timings = apply_decimal_energy_migrations()
    after = capture_snapshot(
        live_plant_ids=live_plant_ids,
        verify_plant_ids=verify_plant_ids,
        replay_days=replay_days,
        issue_ids=issue_ids,
    )
    comparison = compare_snapshots(before, after)
    return {
        "passed": comparison["passed"],
        "migration_timings": migration_timings,
        "comparison": comparison,
        "before": before,
        "after": after,
    }


def _add_plant_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--live-plant-id", type=int, action="append", default=[])
    parser.add_argument("--verify-plant-id", type=int, action="append", default=[])
    parser.add_argument("--replay-days", type=int, default=5)
    parser.add_argument("--issue-id", type=int, action="append", default=[])


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Rehearse the decimal interval energy migration on a throwaway database copy."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    snapshot_parser = subparsers.add_parser("snapshot", help="Capture counts, sums and digests.")
    _add_plant_args(snapshot_parser)
    snapshot_parser.add_argument("--output", type=Path, default=None)

    migrate_parser = subparsers.add_parser("migrate", help="Apply and time the two migrations.")
    migrate_parser.add_argument("--output", type=Path, default=None)

    compare_parser = subparsers.add_parser("compare", help="Compare before and after snapshots.")
    compare_parser.add_argument("--before", type=Path, required=True)
    compare_parser.add_argument("--after", type=Path, required=True)
    compare_parser.add_argument("--output", type=Path, default=None)

    rehearse_parser = subparsers.add_parser(
        "rehearse", help="Snapshot before, apply both migrations, snapshot after, and compare."
    )
    _add_plant_args(rehearse_parser)
    rehearse_parser.add_argument("--output", type=Path, default=None)

    return parser


def _emit(payload: Mapping[str, Any], output: Path | None) -> None:
    rendered = json.dumps(payload, indent=2, sort_keys=True)
    if output is not None:
        output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "compare":
        before = json.loads(args.before.read_text(encoding="utf-8"))
        after = json.loads(args.after.read_text(encoding="utf-8"))
        result = compare_snapshots(before, after)
        _emit(result, args.output)
        return 0 if result["passed"] else 1

    _ensure_django()
    if args.command == "snapshot":
        result = capture_snapshot(
            live_plant_ids=args.live_plant_id,
            verify_plant_ids=args.verify_plant_id,
            replay_days=args.replay_days,
            issue_ids=args.issue_id,
        )
        _emit(result, args.output)
        return 0
    if args.command == "migrate":
        result = apply_decimal_energy_migrations()
        _emit(result, args.output)
        return 0
    if args.command == "rehearse":
        result = rehearse(
            live_plant_ids=args.live_plant_id,
            verify_plant_ids=args.verify_plant_id,
            replay_days=args.replay_days,
            issue_ids=args.issue_id,
        )
        _emit(result, args.output)
        return 0 if result["passed"] else 1
    raise ValueError(f"Unsupported command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
