import argparse
import hashlib
import json
import platform
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np

from pyracast.forecast_method import chain, irradiance, sun
from pyracast.forecast_method.chain import ArrayInService, LayoutInService
from pyracast.forecast_method.contract import (
    BoolArray,
    DualAxisMount,
    FixedMount,
    FloatArray,
    HourlyWeather,
    Mount,
    PanelArray,
    SingleAxisMount,
    Site,
    TimeArray,
)
from pyracast.forecast_method.irradiance import Components

REPO_ROOT = Path(__file__).resolve().parents[1]
GOLDEN = REPO_ROOT / "tests/fixtures/forecast_method/chain_golden.json"
LAYOUT_GOLDEN = REPO_ROOT / "tests/fixtures/forecast_method/layout_golden.json"
LAYOUT_GOLDEN_MANIFEST = REPO_ROOT / "tests/fixtures/forecast_method/layout_golden.manifest.json"
LAYOUT_GOLDEN_NAMES = (
    "fixed semi-integrated roof",
    "east-west pair",
    "three-face roof",
    "custom single-axis tracker",
)
REFERENCE_ATOL = 1e-9
PORT_ATOL = 1e-6
SOLAR_FIELDS = ("zenith", "apparent_zenith", "azimuth", "apparent_elevation")
SKY_FIELDS = ("ghi", "dni", "dhi", "apparent_zenith", "azimuth")
ARRAY_FIELDS = ("surface_tilt", "surface_azimuth", "aoi", "effective", "cell_c")
PLANT_FIELDS = ("power_mw", "clear_mw")
GOLDEN_FIELDS = (*SKY_FIELDS, *ARRAY_FIELDS, *PLANT_FIELDS)


def _seconds(values: list[str]) -> TimeArray:
    return np.array([value.removesuffix("Z") for value in values], dtype="datetime64[s]")


def _compare(actual: FloatArray, expected: Any, atol: float, label: str) -> None:
    np.testing.assert_allclose(
        actual, np.asarray(expected, dtype=float), rtol=0, atol=atol, err_msg=label
    )


def _position(
    pvlib: ModuleType, site: Site, times: TimeArray, temperature: FloatArray | float = 12.0
) -> Any:
    return pvlib.solarposition.get_solarposition(
        times.ravel(),
        site.latitude,
        site.longitude,
        altitude=site.altitude_m,
        temperature=temperature,
    )


def _check_position(pvlib: ModuleType, case: dict[str, Any]) -> None:
    site = Site(**case["site"])
    times, temperature = _seconds(case["times"]), case["temperature_c"]
    reference = _position(pvlib, site, times, temperature)
    actual = sun.solar_positions(site, times, temperature)
    for field in SOLAR_FIELDS:
        label = f"solar {site} at {temperature} °C, {field}"
        expected = reference[field].to_numpy()
        _compare(expected, case[field], REFERENCE_ATOL, label)
        _compare(getattr(actual, field), expected, PORT_ATOL, label)
    _compare(
        actual.shape_zenith,
        _position(pvlib, site, times)["apparent_zenith"].to_numpy(),
        PORT_ATOL,
        f"solar {site} at 12 °C",
    )


def _check_daylight(pvlib: ModuleType, case: dict[str, Any]) -> None:
    site, starts = Site(**case["site"]), _seconds(case["starts"])
    samples = starts[:, None] + np.array([0, 15, 30, 45, 60], dtype="timedelta64[m]")
    position = _position(pvlib, site, samples)
    flags = (position["apparent_elevation"].to_numpy().reshape(samples.shape) > -0.27).any(axis=1)
    mid = _position(pvlib, site, starts + np.timedelta64(30, "m"))
    mid_elevation = 90 - mid["zenith"].to_numpy()
    np.testing.assert_array_equal(flags, case["daylight"])
    np.testing.assert_array_equal(sun.daylight_hours(site, starts), flags)
    _compare(mid_elevation, case["mid_elevation"], REFERENCE_ATOL, f"midpoint {site}")
    _compare(sun.hour_mid_elevation(site, starts), mid_elevation, PORT_ATOL, f"midpoint {site}")


def _clear_reference(pvlib: ModuleType, site: Site, sky: Any, extra: FloatArray) -> Any:
    pressure = pvlib.atmosphere.alt2pres(site.altitude_m)
    airmass = pvlib.atmosphere.get_relative_airmass(sky["apparent_zenith"])
    absolute = pvlib.atmosphere.get_absolute_airmass(airmass, pressure)
    return pvlib.clearsky.ineichen(
        sky["apparent_zenith"],
        absolute,
        3.0,
        altitude=site.altitude_m,
        dni_extra=extra,
    ).fillna(0.0)


def _distribute(hourly: FloatArray, reference: FloatArray) -> FloatArray:
    clear = reference.reshape(hourly.size, 6)
    means = clear.mean(axis=1, keepdims=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        shaped = np.where(means > 5, hourly[:, None] * clear / means, hourly[:, None])
    return shaped.ravel()


def _reference_effective(
    pvlib: ModuleType,
    light: Components,
    angles: tuple[Any, Any, Any, Any],
    extra: FloatArray,
    aoi: Any,
) -> FloatArray:
    tilt, heading, zenith, azimuth = angles
    plane = pvlib.irradiance.get_total_irradiance(
        tilt,
        heading,
        zenith,
        azimuth,
        dni=light.dni,
        ghi=light.ghi,
        dhi=light.dhi,
        dni_extra=extra,
        airmass=pvlib.atmosphere.get_relative_airmass(zenith),
        model="perez",
        albedo=irradiance.ALBEDO,
    ).fillna(0.0)
    iam = pvlib.iam.physical(aoi, n=irradiance.GLASS_REFRACTIVE_INDEX).fillna(0.0)
    effective = (
        plane["poa_direct"] * iam
        + (plane["poa_sky_diffuse"] + plane["poa_ground_diffuse"]) * irradiance.DIFFUSE_IAM
    )
    return np.asarray(effective.clip(lower=0.0))


def _pvlib_orientation(
    pvlib: ModuleType, mount: Mount, zenith: Any, azimuth: Any
) -> tuple[FloatArray, FloatArray, FloatArray | None]:
    if isinstance(mount, FixedMount):
        orientation = pvlib.pvsystem.FixedMount(mount.tilt, mount.azimuth).get_orientation(
            zenith, azimuth
        )
        shape = np.shape(zenith)
        return (
            np.full(shape, float(orientation["surface_tilt"])),
            np.full(shape, float(orientation["surface_azimuth"])),
            None,
        )
    if not isinstance(mount, SingleAxisMount):
        raise ValueError("Golden fixtures cover fixed and horizontal single-axis arrays")
    orientation = pvlib.tracking.singleaxis(
        zenith,
        azimuth,
        axis_tilt=0,
        axis_azimuth=mount.axis_azimuth,
        max_angle=mount.max_angle,
        backtrack=mount.backtrack,
        gcr=mount.gcr,
        cross_axis_tilt=0,
    )
    return (
        orientation["surface_tilt"].fillna(0.0).to_numpy(),
        orientation["surface_azimuth"].fillna(90.0).to_numpy(),
        orientation["tracker_theta"].to_numpy(),
    )


def _as_matrices(
    values: dict[str, Any], hours: int, available: BoolArray, shape: tuple[int, ...]
) -> dict[str, FloatArray]:
    matrices = {}
    for field, value in values.items():
        matrix = np.full((hours, 6), np.nan)
        matrix[available] = np.asarray(value, dtype=float).reshape(shape)
        matrices[field] = matrix
    return matrices


def _pvlib_chain(
    pvlib: ModuleType,
    site: Site,
    arrays: tuple[PanelArray, ...],
    weather: HourlyWeather,
    dc_mw: FloatArray,
    available: BoolArray,
) -> tuple[dict[str, FloatArray], list[dict[str, FloatArray]], list[FloatArray | None]]:
    midpoints = weather.starts[available, None] + np.arange(
        5, 60, 10, dtype="int64"
    ) * np.timedelta64(1, "m")
    temperature = np.repeat(weather.temperature_c[available], 6)
    wind = np.repeat(weather.wind_ms[available], 6)
    wind = np.where(np.isnan(wind), 1.0, wind)
    dc = np.repeat(dc_mw[available], 6)
    sky = _position(pvlib, site, midpoints)
    extra = pvlib.irradiance.get_extra_radiation(sky.index)
    clear = _clear_reference(pvlib, site, sky, extra)
    cosine = np.cos(np.radians(sky["zenith"].to_numpy())).clip(min=0)
    ghi = _distribute(weather.ghi[available], clear["ghi"].to_numpy())
    dni = np.where(cosine > 0, _distribute(weather.dni[available], clear["dni"].to_numpy()), 0)
    dhi = np.maximum(ghi - dni * cosine, 0)
    shaped = Components(ghi, dni, dhi)
    clear_sky = Components(
        clear["ghi"].to_numpy(), clear["dni"].to_numpy(), clear["dhi"].to_numpy()
    )

    position = _position(pvlib, site, midpoints, temperature)
    zenith, azimuth = position["apparent_zenith"], position["azimuth"]
    hours = weather.starts.size

    def power_heated_by_effective_irradiance(
        array: PanelArray, angles: tuple[Any, Any, Any, Any], aoi: Any, light: Components
    ) -> tuple[FloatArray, FloatArray, FloatArray]:
        plane_effective = _reference_effective(pvlib, light, angles, extra, aoi)
        cell_temperature = pvlib.temperature.pvsyst_cell(
            plane_effective, temperature, wind, u_c=array.u_c, u_v=array.u_v
        )
        dc_power = pvlib.pvsystem.pvwatts_dc(
            plane_effective, cell_temperature, dc * array.dc_share, array.gamma_pdc
        )
        return np.maximum(np.asarray(dc_power), 0), plane_effective, np.asarray(cell_temperature)

    plant = {"power_mw": np.zeros(dc.shape), "clear_mw": np.zeros(dc.shape)}
    per_array, rotations = [], []
    for array in arrays:
        tilt, heading, rotation = _pvlib_orientation(pvlib, array.mount, zenith, azimuth)
        angles = (tilt, heading, zenith, azimuth)
        aoi = pvlib.irradiance.aoi(*angles)
        power, effective, cell = power_heated_by_effective_irradiance(array, angles, aoi, shaped)
        reference, _, _ = power_heated_by_effective_irradiance(array, angles, aoi, clear_sky)
        plant["power_mw"] = plant["power_mw"] + power
        plant["clear_mw"] = plant["clear_mw"] + reference
        values = {
            "surface_tilt": tilt,
            "surface_azimuth": heading,
            "aoi": aoi,
            "effective": effective,
            "cell_c": cell,
        }
        per_array.append(_as_matrices(values, hours, available, midpoints.shape))
        rotations.append(
            None
            if rotation is None
            else _as_matrices({"rotation": rotation}, hours, available, midpoints.shape)["rotation"]
        )
    sky_values = {"ghi": ghi, "dni": dni, "dhi": dhi, "apparent_zenith": zenith, "azimuth": azimuth}
    totals = _as_matrices({**sky_values, **plant}, hours, available, midpoints.shape)
    return totals, per_array, rotations


def _port_chain(
    site: Site,
    arrays: tuple[PanelArray, ...],
    weather: HourlyWeather,
    dc_mw: FloatArray,
    available: BoolArray,
) -> tuple[dict[str, FloatArray], list[dict[str, FloatArray]]]:
    layout = LayoutInService(
        slice(0, dc_mw.size),
        tuple(ArrayInService(array, dc_mw * array.dc_share) for array in arrays),
    )
    power = chain.hourly_chain(site, (layout,), weather)
    sky = chain.hour_sky(site, weather)
    position = sky.position

    def known(values: FloatArray) -> FloatArray:
        return np.where(available[:, None], values, np.nan)

    per_array = []
    for array in arrays:
        plane = irradiance.mount_plane(array.mount, position.apparent_zenith, position.azimuth)
        effective = irradiance.effective_irradiance(plane, sky.shaped, sky.extra)
        cell = chain.cell_temperature(weather, effective, array.u_c, array.u_v)
        values = {
            "surface_tilt": plane.tilt,
            "surface_azimuth": plane.azimuth,
            "aoi": plane.aoi,
            "effective": effective,
            "cell_c": cell,
        }
        per_array.append({field: known(value) for field, value in values.items()})
    sky_values = {
        "ghi": sky.shaped.ghi,
        "dni": sky.shaped.dni,
        "dhi": sky.shaped.dhi,
        "apparent_zenith": position.apparent_zenith,
        "azimuth": position.azimuth,
    }
    totals = {field: known(value) for field, value in sky_values.items()}
    return {**totals, "power_mw": power.power_mw, "clear_mw": power.clear_mw}, per_array


def _compare_azimuth(actual: FloatArray, expected: FloatArray, label: str) -> None:
    missing = np.isnan(expected)
    np.testing.assert_array_equal(np.isnan(actual), missing, err_msg=label, strict=True)
    circular = (actual[~missing] - expected[~missing] + 180) % 360 - 180
    _compare(circular, np.zeros_like(circular), PORT_ATOL, label)


@dataclass(frozen=True)
class LayoutCheck:
    reference: dict[str, FloatArray]
    reference_arrays: list[dict[str, FloatArray]]
    port: dict[str, FloatArray]
    rotations: list[FloatArray | None]


def _check_layout(
    pvlib: ModuleType, case: dict[str, Any], name: str, arrays: tuple[PanelArray, ...]
) -> LayoutCheck:
    site, weather, dc, available = _golden_weather(case)
    reference, reference_arrays, rotations = _pvlib_chain(
        pvlib, site, arrays, weather, dc, available
    )
    port, port_arrays = _port_chain(site, arrays, weather, dc, available)
    label = f"{case['name']} {name}"
    for field in (*SKY_FIELDS, *PLANT_FIELDS):
        _compare(port[field], reference[field], PORT_ATOL, f"{label} {field}")
    for index, (actual, expected) in enumerate(zip(port_arrays, reference_arrays, strict=True)):
        for field in ARRAY_FIELDS:
            field_label = f"{label} array {index} {field}"
            if field == "surface_azimuth":
                _compare_azimuth(actual[field], expected[field], field_label)
            else:
                _compare(actual[field], expected[field], PORT_ATOL, field_label)
    return LayoutCheck(reference, reference_arrays, port, rotations)


def _golden_weather(case: dict[str, Any]) -> tuple[Site, HourlyWeather, FloatArray, BoolArray]:
    hours = case["hours"]
    weather = HourlyWeather(
        _seconds(hours["starts"]),
        np.array(hours["ghi"], float),
        np.array(hours["dni"], float),
        np.array(hours["dhi"], float),
        np.array(hours["temperature_c"], float),
        np.array(hours["wind_ms"], float),
    )
    available = ~np.isnan(
        np.stack((weather.ghi, weather.dni, weather.dhi, weather.temperature_c))
    ).any(axis=0)
    return Site(**case["site"]), weather, np.array(case["dc_mw"], float), available


def _golden_tracker(case: dict[str, Any]) -> PanelArray:
    tracker = case["tracker"]
    assumptions = {
        "albedo": irradiance.ALBEDO,
        "linke_turbidity": chain.LINKE_TURBIDITY,
        "diffuse_iam": irradiance.DIFFUSE_IAM,
        "iam_n": irradiance.GLASS_REFRACTIVE_INDEX,
    }
    for name, value in assumptions.items():
        if tracker[name] != value:
            raise AssertionError(f"{case['name']}: golden {name} {tracker[name]} is not {value}")
    mount = SingleAxisMount(tracker["axis_azimuth"], tracker["gcr"], tracker["max_angle"], True)
    return PanelArray(1.0, mount, tracker["gamma_pdc"], tracker["u_c"], tracker["u_v"])


def _layouts(case: dict[str, Any]) -> dict[str, tuple[PanelArray, ...]]:
    equator = 180.0 if case["site"]["latitude"] >= 0 else 0.0

    def fixed(
        tilt: float, azimuth: float, share: float = 1.0, u_c: float = 29.0, u_v: float = 0.0
    ) -> PanelArray:
        return PanelArray(share, FixedMount(tilt, azimuth), -0.004, u_c, u_v)

    def oblique(axis_azimuth: float, backtrack: bool) -> PanelArray:
        return PanelArray(1.0, SingleAxisMount(axis_azimuth, 0.45, 30.0, backtrack), -0.0035, 29, 0)

    return {
        "fixed tilt 30 facing the equator": (fixed(30, equator),),
        "fixed semi-integrated roof": (
            PanelArray(1.0, FixedMount(10.0, 180.0), -0.0035, 20.0, 0.0),
        ),
        "fixed horizontal": (fixed(0, 180),),
        "fixed vertical facing east": (fixed(90, 90),),
        "east-west pair": (fixed(10, 90, 0.5, 15), fixed(10, 270, 0.5, 15)),
        "three-face roof": (
            PanelArray(0.333334, FixedMount(10.0, 90.0), -0.0035, 20.0, 0.0),
            PanelArray(0.333333, FixedMount(10.0, 270.0), -0.0035, 20.0, 0.0),
            PanelArray(0.333333, FixedMount(15.0, 180.0), -0.0035, 20.0, 0.0),
        ),
        "custom single-axis tracker": (
            PanelArray(1.0, SingleAxisMount(200.0, 0.40, 60.0, True), -0.0035, 29.0, 0.0),
        ),
        "mixed plant": (
            PanelArray(0.6, SingleAxisMount(180, 0.45, 55, False), -0.0035, 29, 0),
            fixed(15, 200, 0.4, 25, 1.2),
        ),
        "oblique tracker backtracking": (oblique(200, True),),
        "oblique tracker without backtracking": (oblique(200, False),),
        "reversed oblique tracker backtracking": (oblique(20, True),),
    }


def _stops(rotation: FloatArray | None, zenith: FloatArray) -> int:
    if rotation is None:
        raise AssertionError("A fixed plane has no rotation")
    return int(np.count_nonzero((np.abs(rotation) >= 30.0 - 1e-9) & (zenith <= 90)))


def _check_chain(pvlib: ModuleType, case: dict[str, Any]) -> dict[str, int]:
    golden = _check_layout(pvlib, case, "golden tracker", (_golden_tracker(case),))
    expected = {"power_mw": case["power_mw"], "clear_mw": case["clear_mw"], **case["sub"]}
    reference = {**golden.reference, **golden.reference_arrays[0]}
    if not sorted(reference) == sorted(expected) == sorted(GOLDEN_FIELDS):
        raise AssertionError(f"{case['name']}: golden fields changed")
    for field, values in expected.items():
        _compare(reference[field], values, REFERENCE_ATOL, f"{case['name']} {field}")

    checks = {
        name: _check_layout(pvlib, case, name, arrays) for name, arrays in _layouts(case).items()
    }
    forward = checks["oblique tracker backtracking"]
    reverse = checks["reversed oblique tracker backtracking"]
    for field in PLANT_FIELDS:
        label = f"{case['name']} reversed axis {field}"
        _compare(reverse.port[field], forward.port[field], PORT_ATOL, label)
        _compare(reverse.reference[field], forward.reference[field], PORT_ATOL, label)
    zenith = forward.reference["apparent_zenith"]
    stops = {
        "backtracking": _stops(forward.rotations[0], zenith),
        "without backtracking": _stops(
            checks["oblique tracker without backtracking"].rotations[0], zenith
        ),
    }
    if stops["without backtracking"] == 0:
        raise AssertionError(f"{case['name']}: the rotation limit never binds")
    return stops


def _serialize_matrix(values: FloatArray) -> list[list[float | None]]:
    return [[None if np.isnan(cell) else float(cell) for cell in row] for row in values]


def _serialize_array(array: PanelArray) -> dict[str, object]:
    if isinstance(array.mount, FixedMount):
        mount_fields: dict[str, object] = {
            "mount": "fixed",
            "tilt": array.mount.tilt,
            "azimuth": array.mount.azimuth,
        }
    elif isinstance(array.mount, SingleAxisMount):
        mount_fields = {
            "mount": "single_axis",
            "axis_azimuth": array.mount.axis_azimuth,
            "gcr": array.mount.gcr,
            "max_angle": array.mount.max_angle,
            "backtrack": array.mount.backtrack,
        }
    else:
        raise ValueError("Mount is outside the frozen layout fixtures")
    return {
        "dc_share": array.dc_share,
        **mount_fields,
        "gamma_pdc": array.gamma_pdc,
        "u_c": array.u_c,
        "u_v": array.u_v,
    }


def _deserialize_arrays(specs: list[dict[str, Any]]) -> tuple[PanelArray, ...]:
    built: list[PanelArray] = []
    for spec in specs:
        mount: FixedMount | SingleAxisMount
        if spec["mount"] == "fixed":
            mount = FixedMount(spec["tilt"], spec["azimuth"])
        else:
            mount = SingleAxisMount(
                spec["axis_azimuth"], spec["gcr"], spec["max_angle"], spec["backtrack"]
            )
        built.append(
            PanelArray(spec["dc_share"], mount, spec["gamma_pdc"], spec["u_c"], spec["u_v"])
        )
    return tuple(built)


def _check_layout_golden(
    pvlib: ModuleType, chain_cases: list[dict[str, Any]], layout_golden: dict[str, Any]
) -> None:
    by_name = {case["name"]: case for case in chain_cases}
    seen: set[tuple[str, str]] = set()
    for entry in layout_golden["layouts"]:
        day_name = entry["day"]
        layout_name = entry["layout"]
        seen.add((day_name, layout_name))
        case = by_name[day_name]
        arrays = _deserialize_arrays(entry["arrays"])
        checked = _check_layout(pvlib, case, f"golden {layout_name}", arrays)
        for field in PLANT_FIELDS:
            label = f"layout golden {day_name} {layout_name} {field}"
            _compare(checked.reference[field], entry[field], REFERENCE_ATOL, label)
            _compare(checked.port[field], entry[field], PORT_ATOL, label)
    expected = {(name, layout) for name in by_name for layout in LAYOUT_GOLDEN_NAMES}
    if seen != expected:
        raise AssertionError(f"Layout golden pairs {sorted(seen)} != {sorted(expected)}")


def _write_layout_golden(pvlib: ModuleType, chain_cases: list[dict[str, Any]]) -> None:
    pandas = import_module("pandas")
    scipy = import_module("scipy")
    entries: list[dict[str, object]] = []
    for case in chain_cases:
        site, weather, dc, available = _golden_weather(case)
        layouts = _layouts(case)
        for name in LAYOUT_GOLDEN_NAMES:
            arrays = layouts[name]
            reference, _, _ = _pvlib_chain(pvlib, site, arrays, weather, dc, available)
            entries.append(
                {
                    "day": case["name"],
                    "layout": name,
                    "arrays": [_serialize_array(array) for array in arrays],
                    "power_mw": _serialize_matrix(reference["power_mw"]),
                    "clear_mw": _serialize_matrix(reference["clear_mw"]),
                }
            )
    payload = {"pvlib": pvlib.__version__, "layouts": entries}
    raw = (json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    LAYOUT_GOLDEN.write_bytes(raw)
    script_path = Path(__file__).resolve()
    manifest = {
        "file": LAYOUT_GOLDEN.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "generator": {
            "path": script_path.relative_to(REPO_ROOT).as_posix(),
            "sha256": hashlib.sha256(script_path.read_bytes()).hexdigest(),
        },
        "inputs": {
            GOLDEN.relative_to(REPO_ROOT).as_posix(): hashlib.sha256(
                GOLDEN.read_bytes()
            ).hexdigest(),
        },
        "versions": {
            "python": platform.python_version(),
            "pvlib": pvlib.__version__,
            "numpy": np.__version__,
            "pandas": pandas.__version__,
            "scipy": scipy.__version__,
        },
        "written_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    LAYOUT_GOLDEN_MANIFEST.write_text(
        json.dumps(manifest, separators=(",", ":"), allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _dual_orientation(position: Any) -> tuple[FloatArray, FloatArray]:
    zenith = position["apparent_zenith"]
    tilt = zenith.clip(upper=60).where(zenith < 90, 0)
    heading = position["azimuth"].where(tilt > 0, 90)
    return np.asarray(tilt), np.asarray(heading)


def _dual_reference(
    pvlib: ModuleType, position: Any, extra: Any, light: Components
) -> dict[str, FloatArray]:
    angles = (*_dual_orientation(position), position["apparent_zenith"], position["azimuth"])
    poa = pvlib.irradiance.get_total_irradiance(
        *angles,
        dni=light.dni,
        ghi=light.ghi,
        dhi=light.dhi,
        dni_extra=extra,
        model="perez",
        albedo=0.20,
    ).fillna(0.0)
    iam = pvlib.iam.physical(pvlib.irradiance.aoi(*angles), n=1.526)
    diffuse = poa["poa_sky_diffuse"] + poa["poa_ground_diffuse"]
    effective = poa["poa_direct"] * iam + 0.96 * diffuse
    cell = pvlib.temperature.pvsyst_cell(effective, 12.0, 1.0, u_c=29.0, u_v=0.0)
    power = pvlib.pvsystem.pvwatts_dc(effective, cell, 1.0, -0.0035)
    return {
        "global": np.asarray(poa["poa_direct"] + diffuse),
        "effective": np.asarray(effective),
        "energy": np.asarray(power.clip(lower=0)),
    }


def _dual_hours(
    site: Site, weather: HourlyWeather, array: PanelArray, *, clear: bool
) -> dict[str, FloatArray]:
    dc = np.ones(weather.starts.size)
    layouts = (LayoutInService(slice(0, dc.size), (ArrayInService(array, dc),)),)
    power = chain.hourly_chain(site, layouts, weather)
    sky = chain.hour_sky(site, weather)
    angles = irradiance.mount_plane(array.mount, sky.position.apparent_zenith, sky.position.azimuth)
    light = sky.clear if clear else sky.shaped
    beam = np.maximum(light.dni * angles.projection, 0)
    diffuse = irradiance._perez(angles, light, sky.extra)
    ground = light.ghi * irradiance.ALBEDO * (1 - angles.cos_tilt) / 2
    return {
        "global": (beam + diffuse + ground).mean(axis=1),
        "effective": irradiance.effective_irradiance(angles, light, sky.extra).mean(axis=1),
        "energy": (power.clear_mw if clear else power.power_mw).sum(axis=1) / 6,
    }


def _dual_year(pvlib: ModuleType, name: str, site: Site) -> None:
    starts = np.arange("2025-01-01", "2026-01-01", dtype="datetime64[h]").astype("datetime64[s]")
    minutes = np.arange(5, 60, 10) * np.timedelta64(1, "m")
    times = starts[:, None] + minutes
    position = _position(pvlib, site, times)
    tilt, heading = _dual_orientation(position)
    solar = sun.solar_positions(site, times.ravel(), 12.0)
    plane = irradiance.mount_plane(DualAxisMount(), solar.apparent_zenith, solar.azimuth)
    _compare(plane.tilt, tilt, PORT_ATOL, f"{name} dual tilt")
    _compare_azimuth(plane.azimuth, heading, f"{name} dual azimuth")
    print(f"{name} dual plane n={tilt.size} parked={np.count_nonzero(tilt == 0)}")
    extra = pvlib.irradiance.get_extra_radiation(position.index)
    clear = _clear_reference(pvlib, site, position, extra)
    sunlight = Components(*(np.asarray(clear[k]) for k in ("ghi", "dni", "dhi")))
    scale = 0.65 + 0.25 * np.sin(np.arange(starts.size) / 17)
    ghi = scale * sunlight.ghi.reshape(-1, 6).mean(axis=1)
    dni = scale**2 * sunlight.dni.reshape(-1, 6).mean(axis=1)
    cosine = np.maximum(np.cos(np.radians(np.asarray(position["zenith"]))), 0)
    direct = np.where(cosine > 0, _distribute(dni, sunlight.dni), 0)
    global_light = _distribute(ghi, sunlight.ghi)
    shaped = Components(global_light, direct, np.maximum(global_light - direct * cosine, 0))
    weather = HourlyWeather(
        starts,
        ghi,
        dni,
        shaped.dhi.reshape(-1, 6).mean(axis=1),
        np.full(starts.size, 12.0),
        np.ones(starts.size),
    )
    dual = PanelArray(1, DualAxisMount(), -0.0035, 29, 0)
    for label, light in (("clear", sunlight), ("shaped", shaped)):
        expected = _dual_reference(pvlib, position, extra, light)
        actual = _dual_hours(site, weather, dual, clear=label == "clear")
        for key, values in actual.items():
            reference = expected[key].reshape(-1, 6).sum(axis=1) / 6
            _compare(values, reference, PORT_ATOL, f"{name} {label} {key}")
            print(
                f"{name} {label} {key} n={values.size} "
                f"max={np.abs(values - reference).max():.3g} sum={values.sum():.9f}"
            )
    _check_clear_order(name, site, weather, dual)


def _check_clear_order(name: str, site: Site, weather: HourlyWeather, dual: PanelArray) -> None:
    def energy(array: PanelArray, temperature: float = 12.0) -> FloatArray:
        dc = np.ones(weather.starts.size)
        layouts = (LayoutInService(slice(0, dc.size), (ArrayInService(array, dc),)),)
        hours = replace(weather, temperature_c=np.full(dc.size, temperature))
        return chain.hourly_chain(site, layouts, hours).clear_mw.sum(axis=1) / 6

    fixed = replace(dual, mount=FixedMount(30, 180))
    single = replace(dual, mount=SingleAxisMount(180, 0.45, 55, True))
    tracking = energy(dual)
    for comparison in (single, fixed):
        gap = energy(comparison) - tracking
        if np.any(gap > 1e-12):
            raise AssertionError(
                f"{name} {comparison.mount} wins {np.count_nonzero(gap > 1e-12)} hours"
            )
    if name == "Konya":
        east = energy(replace(dual, mount=FixedMount(80, 90)))
        dawn = np.searchsorted(weather.starts, np.datetime64("2025-04-02T04"))
        _compare(
            np.array([tracking[dawn], east[dawn]]), [0.516134, 0.543744], PORT_ATOL, "east at dawn"
        )
        hot_gap = energy(fixed, 45.0) - energy(dual, 45.0)
        sunset = np.searchsorted(weather.starts, np.datetime64("2025-10-19T15"))
        if np.count_nonzero(hot_gap > 1e-12) != 3 or hot_gap[sunset] <= 0:
            raise AssertionError("Hot sunset exception changed")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-layout-golden", action="store_true")
    args = parser.parse_args(argv if argv is not None else [])
    pvlib = import_module("pvlib")
    golden = json.loads(GOLDEN.read_text("utf-8"))
    if args.write_layout_golden:
        _write_layout_golden(pvlib, golden["chain"])
    for case in golden["solar_position"]:
        _check_position(pvlib, case)
    for case in golden["daylight"]:
        _check_daylight(pvlib, case)
    for case in golden["chain"]:
        stops = _check_chain(pvlib, case)
        print(f"{case['name']}: daylight sub-steps at the 30 degree stop {stops}")
    _check_layout_golden(pvlib, golden["chain"], json.loads(LAYOUT_GOLDEN.read_text("utf-8")))
    _dual_year(pvlib, "Konya", Site(37.87, 32.49, 1016))
    _dual_year(pvlib, "Istanbul", Site(41.01, 28.98, 40))
    print(
        f"Forecast chain matches the fixture and pvlib {pvlib.__version__} "
        f"for fixed, single-axis and dual-axis arrays"
    )


if __name__ == "__main__":
    import sys

    main(sys.argv[1:])
