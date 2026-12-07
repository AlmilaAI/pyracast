import json
import os
import sys
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np

from pyracast.forecast_method import chain, irradiance, sun
from pyracast.forecast_method.contract import BoolArray, FloatArray, HourlyWeather, Site, TimeArray
from pyracast.forecast_method.contract import TrackerParams as Tracker
from pyracast.forecast_method.irradiance import Components

GOLDEN = Path(__file__).resolve().parents[1] / "tests/fixtures/forecast_method/chain_golden.json"
REFERENCE_ATOL = 1e-9
PORT_ATOL = 1e-6
SOLAR_FIELDS = ("zenith", "apparent_zenith", "azimuth", "apparent_elevation")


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


def _clear_reference(
    pvlib: ModuleType, site: Site, tracker: Tracker, sky: Any, extra: FloatArray
) -> Any:
    pressure = pvlib.atmosphere.alt2pres(site.altitude_m)
    airmass = pvlib.atmosphere.get_relative_airmass(sky["apparent_zenith"])
    absolute = pvlib.atmosphere.get_absolute_airmass(airmass, pressure)
    return pvlib.clearsky.ineichen(
        sky["apparent_zenith"],
        absolute,
        tracker.linke_turbidity,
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
    tracker: Tracker,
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
        albedo=tracker.albedo,
    ).fillna(0.0)
    iam = pvlib.iam.physical(aoi, n=tracker.iam_n).fillna(0.0)
    effective = (
        plane["poa_direct"] * iam
        + (plane["poa_sky_diffuse"] + plane["poa_ground_diffuse"]) * tracker.diffuse_iam
    )
    return np.asarray(effective.clip(lower=0.0))


def _pvlib_chain(
    pvlib: ModuleType,
    site: Site,
    tracker: Tracker,
    weather: HourlyWeather,
    dc_mw: FloatArray,
    available: BoolArray,
) -> dict[str, FloatArray]:
    midpoints = weather.starts[available, None] + np.arange(
        5, 60, 10, dtype="int64"
    ) * np.timedelta64(1, "m")
    temperature = np.repeat(weather.temperature_c[available], 6)
    wind = np.repeat(weather.wind_ms[available], 6)
    wind = np.where(np.isnan(wind), 1.0, wind)
    dc = np.repeat(dc_mw[available], 6)
    sky = _position(pvlib, site, midpoints)
    extra = pvlib.irradiance.get_extra_radiation(sky.index)
    clear = _clear_reference(pvlib, site, tracker, sky, extra)
    cosine = np.cos(np.radians(sky["zenith"].to_numpy())).clip(min=0)
    ghi = _distribute(weather.ghi[available], clear["ghi"].to_numpy())
    dni = np.where(cosine > 0, _distribute(weather.dni[available], clear["dni"].to_numpy()), 0)
    dhi = np.maximum(ghi - dni * cosine, 0)

    position = _position(pvlib, site, midpoints, temperature)
    zenith, azimuth = position["apparent_zenith"], position["azimuth"]
    orientation = pvlib.tracking.singleaxis(
        zenith,
        azimuth,
        axis_tilt=0,
        axis_azimuth=tracker.axis_azimuth,
        max_angle=tracker.max_angle,
        backtrack=True,
        gcr=tracker.gcr,
        cross_axis_tilt=0,
    )
    tilt = orientation["surface_tilt"].fillna(0.0)
    heading = orientation["surface_azimuth"].fillna(90.0)
    angles = (tilt, heading, zenith, azimuth)
    aoi = pvlib.irradiance.aoi(*angles)

    def evaluate(light: Components) -> tuple[FloatArray, FloatArray, FloatArray]:
        plane_effective = _reference_effective(pvlib, tracker, light, angles, extra, aoi)
        cell_temperature = pvlib.temperature.pvsyst_cell(
            plane_effective, temperature, wind, u_c=tracker.u_c, u_v=tracker.u_v
        )
        dc_power = np.maximum(
            dc * plane_effective / 1000 * (1 + tracker.gamma_pdc * (cell_temperature - 25)), 0
        )
        return dc_power, plane_effective, cell_temperature

    power, effective, cell = evaluate(Components(ghi, dni, dhi))
    reference, _, _ = evaluate(
        Components(clear["ghi"].to_numpy(), clear["dni"].to_numpy(), clear["dhi"].to_numpy())
    )
    values = {
        "ghi": ghi,
        "dni": dni,
        "dhi": dhi,
        "apparent_zenith": zenith,
        "azimuth": azimuth,
        "surface_tilt": tilt,
        "surface_azimuth": heading,
        "aoi": aoi,
        "effective": effective,
        "cell_c": cell,
        "power_mw": power,
        "clear_mw": reference,
    }
    matrices = {}
    for field, value in values.items():
        matrix = np.full((weather.starts.size, 6), np.nan)
        matrix[available] = np.array(value).reshape(midpoints.shape)
        matrices[field] = matrix
    return matrices


def _port_chain(
    site: Site,
    tracker: Tracker,
    weather: HourlyWeather,
    dc_mw: FloatArray,
    available: BoolArray,
) -> dict[str, FloatArray]:
    power = chain.hourly_chain(site, tracker, weather, dc_mw)
    geometry = chain.hour_geometry(site, tracker, weather)
    shaped = chain.disaggregate_radiation(weather, geometry.clear, geometry.cos_true_zenith)
    plane = geometry.plane
    effective = irradiance.effective_irradiance(plane, shaped, geometry.extra, tracker)
    cell = chain.cell_temperature(tracker, weather, effective)
    substeps = {
        "ghi": shaped.ghi,
        "dni": shaped.dni,
        "dhi": shaped.dhi,
        "apparent_zenith": geometry.position.apparent_zenith,
        "azimuth": geometry.position.azimuth,
        "surface_tilt": plane.tilt,
        "surface_azimuth": plane.azimuth,
        "aoi": plane.aoi,
        "effective": effective,
        "cell_c": cell,
    }
    return {
        "power_mw": power.power_mw,
        "clear_mw": power.clear_mw,
        **{
            field: np.where(available[:, None], values, np.nan)
            for field, values in substeps.items()
        },
    }


def _check_chain(pvlib: ModuleType, case: dict[str, Any]) -> None:
    site, tracker = Site(**case["site"]), Tracker(**case["tracker"])
    hours = case["hours"]
    weather = HourlyWeather(
        _seconds(hours["starts"]),
        np.array(hours["ghi"], float),
        np.array(hours["dni"], float),
        np.array(hours["dhi"], float),
        np.array(hours["temperature_c"], float),
        np.array(hours["wind_ms"], float),
    )
    dc = np.array(case["dc_mw"], float)
    available = ~np.isnan(
        np.stack((weather.ghi, weather.dni, weather.dhi, weather.temperature_c))
    ).any(axis=0)
    reference = _pvlib_chain(pvlib, site, tracker, weather, dc, available)
    port = _port_chain(site, tracker, weather, dc, available)
    expected = {"power_mw": case["power_mw"], "clear_mw": case["clear_mw"], **case["sub"]}
    np.testing.assert_array_equal(sorted(reference), sorted(expected))
    for field, values in expected.items():
        label = f"{case['name']} {field}"
        _compare(reference[field], values, REFERENCE_ATOL, label)
        _compare(port[field], reference[field], PORT_ATOL, label)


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
            _check_chain(pvlib, case)
    print(f"Forecast chain matches the fixture and pvlib {pvlib.__version__}")


if __name__ == "__main__":
    main()
