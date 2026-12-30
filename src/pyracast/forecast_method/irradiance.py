# Derived from pvlib 0.16.1 irradiance and tracker models. See LICENSE-pvlib.txt.
from dataclasses import dataclass
from typing import assert_never

import numpy as np

from .contract import (
    DUAL_AXIS_MAX_TILT,
    DualAxisMount,
    FixedMount,
    FloatArray,
    Mount,
    SingleAxisMount,
    TimeArray,
)

ALBEDO = 0.20
DIFFUSE_IAM = 0.96
GLASS_REFRACTIVE_INDEX = 1.526

_PEREZ_BINS = (0.0, 1.065, 1.23, 1.5, 1.95, 2.8, 4.5, 6.2)
_PEREZ_ALLSITES_1990 = np.array(
    [
        [-0.008, 0.588, -0.062, -0.060, 0.072, -0.022],
        [0.130, 0.683, -0.151, -0.019, 0.066, -0.029],
        [0.330, 0.487, -0.221, 0.055, -0.064, -0.026],
        [0.568, 0.187, -0.295, 0.109, -0.152, -0.014],
        [0.873, -0.392, -0.362, 0.226, -0.462, 0.001],
        [1.132, -1.237, -0.412, 0.288, -0.823, 0.056],
        [1.060, -1.600, -0.359, 0.264, -1.127, 0.131],
        [0.678, -0.327, -0.250, 0.156, -1.377, 0.251],
        [np.nan, np.nan, np.nan, np.nan, np.nan, np.nan],
    ],
)


@dataclass(frozen=True)
class Components:
    ghi: FloatArray
    dni: FloatArray
    dhi: FloatArray


@dataclass(frozen=True, slots=True)
class Plane:
    tilt: FloatArray
    azimuth: FloatArray
    aoi: FloatArray
    projection: FloatArray
    zenith: FloatArray
    airmass: FloatArray
    zenith_rad: FloatArray
    zenith_term: FloatArray
    horizontal: FloatArray
    cos_tilt: FloatArray
    sin_tilt: FloatArray
    beam_iam: FloatArray


def relative_airmass(zenith: FloatArray) -> FloatArray:
    above_horizon = np.where(zenith > 90, np.nan, zenith)
    return 1.0 / (
        np.cos(np.radians(above_horizon)) + 0.50572 * (6.07995 + (90 - above_horizon)) ** -1.6364
    )


def extra_radiation(times: TimeArray) -> FloatArray:
    days = times.astype("datetime64[D]")
    jan_first = days.astype("datetime64[Y]").astype("datetime64[D]")
    days_since_jan_first = (days - jan_first).astype(np.float64)
    angle: FloatArray = (2 * np.pi / 365) * days_since_jan_first
    return 1366.1 * (
        1.00011
        + 0.034221 * np.cos(angle)
        + 0.00128 * np.sin(angle)
        + 0.000719 * np.cos(2 * angle)
        + 0.000077 * np.sin(2 * angle)
    )


def clear_sky(
    zenith: FloatArray, pressure: float, altitude: float, linke: float, extra: FloatArray
) -> Components:
    airmass = relative_airmass(zenith) * pressure / 101325
    cosine = np.maximum(np.cos(np.radians(zenith)), 0)
    fh1, fh2 = np.exp(-altitude / 8000), np.exp(-altitude / 1250)
    cg1, cg2 = 5.09e-5 * altitude + 0.868, 3.92e-5 * altitude + 0.0387
    attenuation = np.exp(-cg2 * airmass * (fh1 + fh2 * (linke - 1)))
    ghi = cg1 * extra * cosine * np.fmax(attenuation, 0)
    beam = (0.664 + 0.163 / fh1) * np.exp(-0.09 * airmass * (linke - 1))
    correction = 1 - (0.1 - 0.2 * np.exp(-linke)) / (0.1 + 0.882 / fh1)
    beam_limit = np.divide(correction, cosine, out=np.full_like(cosine, 1e20), where=cosine > 0)
    dni = np.minimum(extra * np.fmax(beam, 0), ghi * np.clip(beam_limit, 0, 1e20))
    return Components(ghi, dni, ghi - dni * cosine)


def fixed_orientation(mount: FixedMount, shape: tuple[int, ...]) -> tuple[FloatArray, FloatArray]:
    return np.full(shape, mount.tilt, np.float64), np.full(shape, mount.azimuth, np.float64)


def _backtracking_correction(ideal: FloatArray, gcr: float) -> FloatArray:
    spacing = np.abs((1 / gcr) * np.cos(np.radians(ideal)))
    correction: FloatArray = np.degrees(-np.sign(ideal) * np.arccos(np.minimum(spacing, 1)))
    return correction


def single_axis_orientation(
    mount: SingleAxisMount, zenith: FloatArray, azimuth: FloatArray
) -> tuple[FloatArray, FloatArray]:
    zenith_rad, azimuth_rad = np.radians(zenith), np.radians(azimuth)
    axis_rad = np.radians(mount.axis_azimuth)
    sin_zenith, cos_zenith = np.sin(zenith_rad), np.cos(zenith_rad)
    east, north = sin_zenith * np.sin(azimuth_rad), sin_zenith * np.cos(azimuth_rad)
    across_axis = east * np.cos(axis_rad) - north * np.sin(axis_rad)
    ideal = np.degrees(np.arctan2(across_axis, cos_zenith))
    tracked = ideal + _backtracking_correction(ideal, mount.gcr) if mount.backtrack else ideal
    rotation = np.clip(tracked, -mount.max_angle, mount.max_angle)

    sin_rotation = np.sin(np.radians(rotation))
    tilt = np.degrees(np.arccos(np.cos(np.radians(rotation))))
    heading = np.degrees(
        np.arctan2(np.cos(-axis_rad) * sin_rotation, np.sin(-axis_rad) * sin_rotation)
    )
    heading = np.mod(np.where(tilt == 0, mount.axis_azimuth - 90, heading), 360)
    daylight = zenith <= 90
    return np.where(daylight, tilt, 0.0), np.where(daylight, heading, 90.0)


def mount_plane(mount: Mount, zenith: FloatArray, sun_azimuth: FloatArray) -> Plane:
    match mount:
        case FixedMount():
            tilt, azimuth = fixed_orientation(mount, zenith.shape)
        case SingleAxisMount():
            tilt, azimuth = single_axis_orientation(mount, zenith, sun_azimuth)
        case DualAxisMount():
            tilt = np.where(zenith < 90, np.minimum(zenith, DUAL_AXIS_MAX_TILT), 0.0)
            azimuth = np.where(tilt == 0, 90.0, sun_azimuth)
        case _:
            assert_never(mount)
    return plane_angles(tilt, azimuth, zenith, sun_azimuth)


def plane_angles(
    tilt: FloatArray, azimuth: FloatArray, zenith: FloatArray, sun_azimuth: FloatArray
) -> Plane:
    zenith_rad = np.radians(zenith)
    tilt_rad = np.radians(tilt)
    cos_tilt, sin_tilt = np.cos(tilt_rad), np.sin(tilt_rad)
    cos_zenith = np.cos(zenith_rad)
    projection = np.clip(
        cos_tilt * cos_zenith
        + sin_tilt * np.sin(zenith_rad) * np.cos(np.radians(sun_azimuth - azimuth)),
        -1,
        1,
    )
    aoi = np.degrees(np.arccos(projection))
    return Plane(
        tilt,
        azimuth,
        aoi,
        projection,
        zenith,
        relative_airmass(zenith),
        zenith_rad=zenith_rad,
        zenith_term=1.041 * zenith_rad**3,
        horizontal=np.maximum(cos_zenith, np.cos(np.radians(85))),
        cos_tilt=cos_tilt,
        sin_tilt=sin_tilt,
        beam_iam=_physical_iam(aoi, GLASS_REFRACTIVE_INDEX),
    )


def _perez(plane: Plane, light: Components, extra: FloatArray) -> FloatArray:
    brightness = light.dhi * plane.airmass / extra
    zenith_term = plane.zenith_term
    with np.errstate(divide="ignore", invalid="ignore"):
        clearness = ((light.dhi + light.dni) / light.dhi + zenith_term) / (1 + zenith_term)
    bins = np.where(np.isnan(clearness), 0, np.digitize(clearness, _PEREZ_BINS)) - 1
    f1a, f1b, f1c, f2a, f2b, f2c = np.moveaxis(_PEREZ_ALLSITES_1990[bins], -1, 0)
    f1: FloatArray = np.maximum(f1a + f1b * brightness + f1c * plane.zenith_rad, 0)
    f2: FloatArray = f2a + f2b * brightness + f2c * plane.zenith_rad
    projected = np.maximum(plane.projection, 0)
    isotropic = 0.5 * (1 - f1) * (1 + plane.cos_tilt)
    circumsolar = f1 * projected / plane.horizontal
    horizon = f2 * plane.sin_tilt
    sky: FloatArray = np.fmax(light.dhi * (isotropic + circumsolar + horizon), 0)
    return sky


def _physical_iam(aoi: FloatArray, index: float) -> FloatArray:
    front = aoi < 90
    cos_incidence = np.where(front, np.cos(np.radians(aoi)), 1)
    sin_refraction = np.sqrt(1 - cos_incidence**2) / index
    cos_refraction = np.sqrt(np.maximum(1 - sin_refraction**2, 0))
    s = ((cos_incidence - index * cos_refraction) / (cos_incidence + index * cos_refraction)) ** 2
    p = ((cos_refraction - index * cos_incidence) / (cos_refraction + index * cos_incidence)) ** 2
    normal = ((1 - index) / (1 + index)) ** 2
    through_glass = np.exp(
        np.divide(
            -0.008,
            cos_refraction,
            where=cos_refraction > 0,
            out=np.full_like(cos_refraction, -np.inf),
        )
    )
    incident = ((1 - s) * through_glass + (1 - p) * through_glass) / 2
    return np.where(front, incident / ((1 - normal) * np.exp(-0.008)), 0)


def effective_irradiance(plane: Plane, light: Components, extra: FloatArray) -> FloatArray:
    direct = np.fmax(light.dni * plane.projection, 0)
    sky = _perez(plane, light, extra)
    ground = light.ghi * ALBEDO * (1 - plane.cos_tilt) * 0.5
    return np.maximum(
        direct * plane.beam_iam + (sky + np.where(np.isnan(ground), 0.0, ground)) * DIFFUSE_IAM,
        0,
    )
