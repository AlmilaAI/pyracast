import json
import os
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np

from pyracast.forecast_method import chain, irradiance, sun
from pyracast.forecast_method.chain import ArrayInService, LayoutInService
from pyracast.forecast_method.contract import (
    BoolArray,
    FixedMount,
    FloatArray,
    HourlyWeather,
    PanelArray,
    SingleAxisMount,
    Site,
    TimeArray,
)
from pyracast.forecast_method.irradiance import Components

GOLDEN = Path(__file__).resolve().parents[1] / "tests/fixtures/forecast_method/chain_golden.json"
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
        chain.LINKE_TURBIDITY,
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
    pvlib: ModuleType, mount: FixedMount | SingleAxisMount, zenith: Any, azimuth: Any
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
        "fixed horizontal": (fixed(0, 180),),
        "fixed vertical facing east": (fixed(90, 90),),
        "east-west pair": (fixed(10, 90, 0.5, 15), fixed(10, 270, 0.5, 15)),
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


def main() -> None:
    with ExitStack() as libraries:
        if sys.platform == "win32":
            dll_directory = os.add_dll_directory(str(Path(os.environ["HDF5_DIR"]) / "bin"))
            libraries.enter_context(dll_directory)
        pvlib = import_module("pvlib")
        golden = json.loads(GOLDEN.read_text("utf-8"))
        for case in golden["solar_position"]:
            _check_position(pvlib, case)
        for case in golden["daylight"]:
            _check_daylight(pvlib, case)
        for case in golden["chain"]:
            stops = _check_chain(pvlib, case)
            print(f"{case['name']}: daylight sub-steps at the 30 degree stop {stops}")
    print(
        f"Forecast chain matches the fixture and pvlib {pvlib.__version__} "
        f"for fixed and single-axis arrays"
    )


if __name__ == "__main__":
    main()
