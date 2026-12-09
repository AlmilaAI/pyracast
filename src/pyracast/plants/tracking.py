from datetime import UTC, datetime
from math import acos, atan2, cos, degrees, pi, radians, sin, sqrt
from typing import NamedTuple

from astral import Observer, sun

# v1 feeds Astral's refraction-adjusted zenith to both the Erbs split and the tracker geometry;
# v2 feeds the true zenith to Erbs and the apparent zenith to the geometry. A result records
# its version and replays under it; a calibrated plant moves to the default only by a refit.
MODEL_V1 = "tracking-geometry-transfer-v1"
MODEL_V2 = "tracking-geometry-transfer-v2"
MODELS = (MODEL_V1, MODEL_V2)
DEFAULT_MODEL = MODEL_V1
# Assumed north-south horizontal axis with slope-free backtracking; not declared plant geometry.
GROUND_COVERAGE_RATIO = 0.40
MAX_ROTATION_DEGREES = 55.0
ALBEDO = 0.20
# reference_fraction = LINEAR * g + QUADRATIC * g**2, g = GHI / 1000 W/m2, fitted on the
# authorized horizontal loss-free reference case; it only sets the clearness index.
REFERENCE_LINEAR = 0.9964
REFERENCE_QUADRATIC = -0.1484
# Power change per W/m2 of plane irradiance above horizontal: -0.35 %/K at 29 W/m2/K.
RELATIVE_TEMPERATURE_PER_WM2 = -0.0035 / 29.0
MAX_ZENITH_DEGREES = 87.0
MIN_GHI_WM2 = 1.0
MAX_GAIN = 6.0
SOLAR_CONSTANT_WM2 = 1361.0
_MIN_COS_ZENITH = 0.065


def _extraterrestrial(day_of_year: int) -> float:
    angle = 2 * pi * (day_of_year - 1) / 365
    return SOLAR_CONSTANT_WM2 * (
        1.00011
        + 0.034221 * cos(angle)
        + 0.00128 * sin(angle)
        + 0.000719 * cos(2 * angle)
        + 0.000077 * sin(2 * angle)
    )


def _diffuse_fraction(clearness: float) -> float:
    """Erbs, Klein and Duffie (1982)."""
    if clearness <= 0.22:
        return 1 - 0.09 * clearness
    if clearness <= 0.8:
        return (
            0.9511
            - 0.1604 * clearness
            + 4.388 * clearness**2
            - 16.638 * clearness**3
            + 12.336 * clearness**4
        )
    return 0.165


def _rotation(across_axis: float, vertical: float) -> float:
    rotation = degrees(atan2(across_axis, vertical))
    shading_limit = abs(cos(radians(rotation))) / GROUND_COVERAGE_RATIO
    if shading_limit < 1:
        correction = degrees(acos(shading_limit))
        rotation += -correction if rotation >= 0 else correction
    return max(-MAX_ROTATION_DEGREES, min(MAX_ROTATION_DEGREES, rotation))


def reference_ghi(reference_fraction: float) -> float:
    """Horizontal irradiance in W/m2 that the reference curve maps to `reference_fraction`."""
    discriminant = REFERENCE_LINEAR**2 + 4 * REFERENCE_QUADRATIC * reference_fraction
    return 1000 * (sqrt(max(discriminant, 0.0)) - REFERENCE_LINEAR) / (2 * REFERENCE_QUADRATIC)


def plane_gain(
    ghi_wm2: float,
    decomposition_zenith: float,
    geometry_zenith: float,
    azimuth: float,
    day_of_year: int,
) -> float:
    """Ratio of tracker plane output to horizontal output for one interval mean GHI in W/m2.

    Angles are degrees with azimuth clockwise from north. The Erbs split takes
    `decomposition_zenith`, rotation and transposition take `geometry_zenith`. Low sun or
    darkness returns 1.
    """
    if ghi_wm2 <= MIN_GHI_WM2 or max(decomposition_zenith, geometry_zenith) >= MAX_ZENITH_DEGREES:
        return 1.0
    extraterrestrial = _extraterrestrial(day_of_year)
    cos_decomposition = cos(radians(decomposition_zenith))
    clearness = min(ghi_wm2 / (extraterrestrial * max(cos_decomposition, _MIN_COS_ZENITH)), 1.0)
    dhi = ghi_wm2 * _diffuse_fraction(clearness)
    dni = (ghi_wm2 - dhi) / cos_decomposition
    cos_zenith = cos(radians(geometry_zenith))
    across_axis = sin(radians(geometry_zenith)) * sin(radians(azimuth - 180))
    rotation = radians(_rotation(across_axis, cos_zenith))
    cos_incidence = max(across_axis * sin(rotation) + cos_zenith * cos(rotation), 0.0)
    anisotropy = min(dni / extraterrestrial, 1.0)
    sky_view = (1 + cos(rotation)) / 2
    plane = (
        dni * cos_incidence
        + dhi * (anisotropy * cos_incidence / cos_zenith + (1 - anisotropy) * sky_view)
        + ghi_wm2 * ALBEDO * (1 - sky_view)
    )
    excess = max(-200.0, min(600.0, plane - ghi_wm2))
    return min(plane / ghi_wm2, MAX_GAIN) * (1 + RELATIVE_TEMPERATURE_PER_WM2 * excess)


def tracking_gain(
    reference_fraction: float,
    decomposition_zenith: float,
    geometry_zenith: float,
    azimuth: float,
    day_of_year: int,
) -> float:
    """`plane_gain` of the irradiance behind `reference_fraction`, the loss-free horizontal
    reference power per unit DC capacity."""
    if reference_fraction <= 0:
        return 1.0
    return plane_gain(
        reference_ghi(reference_fraction),
        decomposition_zenith,
        geometry_zenith,
        azimuth,
        day_of_year,
    )


class _MidpointSun(NamedTuple):
    decomposition_zenith: float
    geometry_zenith: float
    azimuth: float
    day_of_year: int


def _midpoint_sun(
    start: datetime, end: datetime, latitude: float, longitude: float, model: str
) -> _MidpointSun:
    """The zeniths geometry version `model` takes at the interval midpoint for a sea-level
    observer."""
    if model not in MODELS:
        raise ValueError("Unknown tracker geometry version")
    midpoint = (start + (end - start) / 2).astimezone(UTC)
    observer = Observer(latitude, longitude, 0.0)
    apparent, azimuth = sun.zenith(observer, midpoint), sun.azimuth(observer, midpoint)
    decomposition = (
        apparent if model == MODEL_V1 else sun.zenith(observer, midpoint, with_refraction=False)
    )
    return _MidpointSun(decomposition, apparent, azimuth, midpoint.timetuple().tm_yday)


def interval_gain(
    start: datetime,
    end: datetime,
    reference_fraction: float,
    latitude: float,
    longitude: float,
    *,
    model: str,
) -> float:
    return tracking_gain(reference_fraction, *_midpoint_sun(start, end, latitude, longitude, model))


def interval_gain_from_ghi(
    start: datetime,
    end: datetime,
    ghi_wm2: float,
    latitude: float,
    longitude: float,
    *,
    model: str,
) -> float:
    return plane_gain(ghi_wm2, *_midpoint_sun(start, end, latitude, longitude, model))
