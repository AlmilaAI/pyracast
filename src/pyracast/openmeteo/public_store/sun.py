"""The service's own derivation of direct, diffuse and direct normal light from hourly means."""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method import spa

type Floats = npt.NDArray[np.float32]
type Seconds = npt.NDArray[np.int64]

SOLAR_CONSTANT = np.float32(1367.7)
HOUR_WIDTH = math.radians(15)
SECONDS_PER_YEAR = 31_557_600
# The largest single-precision number below pi, as the service rounds it.
PI = np.float32(3.1415925)
HALF_TURN = np.float32(180)

# The service samples the sun's position every 20 days from 1950 and interpolates between.
_SAMPLES_FROM = -631_152_000
_SAMPLE_SECONDS = 20 * 86_400

_GAUSS = ((-math.sqrt(3 / 5), 5 / 9), (0.0, 8 / 9), (math.sqrt(3 / 5), 5 / 9))
# Direct normal light is limited near a clear sky's below 10 degrees, freely above 15 degrees.
_LIMIT_START = math.sin(math.radians(10))
_LIMIT_END = math.sin(math.radians(15))
_CLEAR_BASE = 0.7
_CLEAR_EXPONENT = 0.678
_TOLERANCE = 1.1


def hermite(a: Floats, b: Floats, c: Floats, d: Floats, fraction: Floats) -> Floats:
    cubic = -a / 2 + (3 * b) / 2 - (3 * c) / 2 + d / 2
    square = a - (5 * b) / 2 + 2 * c - d / 2
    slope = -a / 2 + c / 2
    curve = (
        cubic * fraction * fraction * fraction + square * fraction * fraction + slope * fraction + b
    )
    result: Floats = np.where(fraction == 0, b, curve)
    return result


@dataclass(frozen=True, slots=True)
class SunPosition:
    declination: Floats
    noon_shift_hours: Floats
    distance: Floats


def sun_position(times: Seconds) -> SunPosition:
    index, rest = np.divmod(times - _SAMPLES_FROM, _SAMPLE_SECONDS)
    samples = np.arange(index.min() - 1, index.max() + 3)
    declination, shift = _sampled_position(samples * _SAMPLE_SECONDS + _SAMPLES_FROM)
    fraction = rest.astype(np.float32) / np.float32(_SAMPLE_SECONDS)
    at = index - samples[0]
    day = (times % SECONDS_PER_YEAR).astype(np.float32) / np.float32(86_400) - 4 + 1
    angle = np.float32(360 / 365.256363) * day * PI / HALF_TURN

    def between(values: Floats) -> Floats:
        return hermite(values[at - 1], values[at], values[at + 1], values[at + 2], fraction)

    distance = 1 - np.float32(0.01672) * np.cos(angle)
    return SunPosition(between(declination), between(shift) / np.float32(60), distance)


def _sampled_position(times: Seconds) -> tuple[Floats, Floats]:
    ephemeris_day = spa.julian_ephemeris_day(spa.julian_day(times.astype(np.float64)), 60.0)
    century = spa.julian_ephemeris_century(ephemeris_day)
    millennium = spa.julian_ephemeris_millennium(century)
    nutation, tilt_change = spa.longitude_obliquity_nutation(
        century,
        spa.mean_elongation(century),
        spa.mean_anomaly_sun(century),
        spa.mean_anomaly_moon(century),
        spa.moon_argument_latitude(century),
        spa.moon_ascending_longitude(century),
    )
    tilt = spa.true_ecliptic_obliquity(spa.mean_ecliptic_obliquity(millennium), tilt_change)
    longitude = spa.apparent_sun_longitude(
        spa.geocentric_longitude(spa.heliocentric_longitude(millennium)),
        nutation,
        spa.aberration_correction(spa.heliocentric_radius_vector(millennium)),
    )
    latitude = spa.geocentric_latitude(spa.heliocentric_latitude(millennium))
    ascension = spa.geocentric_sun_right_ascension(longitude, tilt, latitude)
    mean_longitude = (
        np.polynomial.polynomial.polyval(
            millennium,
            (280.4664567, 360007.6982779, 0.03032028, 1 / 49931, -1 / 15300, -1 / 2000000),
        )
        % 360
    )
    minutes = 4 * (mean_longitude - 0.0057183 - ascension + nutation * np.cos(np.radians(tilt)))
    minutes = (minutes + 720) % 1440 - 720
    declination = spa.geocentric_sun_declination(longitude, tilt, latitude)
    return declination.astype(np.float32), minutes.astype(np.float32)


@dataclass(frozen=True, slots=True)
class _SunHour:
    """The hour up to a stamp: height of the sun = base + swing * cos(hour angle), in radians."""

    base: float
    swing: float
    start: float
    end: float
    beam_outside: float

    def height(self, angle: float) -> float:
        return self.base + self.swing * math.cos(angle)

    @property
    def lowest(self) -> float:
        if self.start <= -math.pi:
            return self.base - self.swing
        return min(self.height(self.start), self.height(self.end))

    def sunlit(self) -> list[tuple[float, float]]:
        if -self.base >= self.swing:
            return []
        limit = math.pi if self.base >= self.swing else math.acos(-self.base / self.swing)
        # An hour across midnight can hold the end of one bright day and the start of the next.
        spans = ((max(self.start, -limit), min(self.end, limit)), (self.start + 2 * math.pi, limit))
        return [(start, end) for start, end in spans if start < end]

    def projection(self) -> tuple[float, float]:
        integral = width = 0.0
        for start, end in self.sunlit():
            width += end - start
            integral += self.base * (end - start) + self.swing * (math.sin(end) - math.sin(start))
        return integral, width


def _sun_hours(times: Seconds, latitude: np.float32, longitude: np.float32) -> list[_SunHour]:
    sun = sun_position(times)
    site_latitude, site_longitude = math.radians(float(latitude)), math.radians(float(longitude))
    clock = (times % 86_400).astype(np.float32) / np.float32(3600)
    hours = []
    for declined, shift, distance, hour in zip(
        sun.declination.tolist(),
        sun.noon_shift_hours.tolist(),
        sun.distance.tolist(),
        clock.tolist(),
        strict=True,
    ):
        declination = math.radians(declined)
        angle = 15 * (hour - 12 + shift) * (math.pi / 180) + site_longitude
        end = math.remainder(angle, 2 * math.pi)
        hours.append(
            _SunHour(
                math.sin(site_latitude) * math.sin(declination),
                math.cos(site_latitude) * math.cos(declination),
                end - HOUR_WIDTH,
                end,
                float(SOLAR_CONSTANT) / distance**2,
            )
        )
    return hours


def diffuse_from_global(
    light: Floats, times: Seconds, latitude: np.float32, longitude: np.float32
) -> Floats:
    values = [
        _diffuse(value, hour) if value > 0 else value
        for value, hour in zip(light, _sun_hours(times, latitude, longitude), strict=True)
    ]
    return np.array(values, dtype=np.float32)


def _diffuse(light: np.float32, hour: _SunHour) -> np.float32:
    integral, sunlit = hour.projection()
    outside = np.float32(hour.beam_outside * integral / HOUR_WIDTH)
    if not outside > 5:
        return light
    clearness = light / min(outside, np.float32(0.95) * SOLAR_CONSTANT)
    angle = np.arccos(np.float32(min(1.0, integral / sunlit)))
    share = (
        np.float32(1.58) * clearness
        + np.float32(0.991) * angle
        + np.float32(-5.084) * clearness**2
        + np.float32(-2.11) * clearness * angle
        + np.float32(-1.16) * angle**2
        + np.float32(2.918) * clearness**3
        + np.float32(1.307) * clearness**2 * angle
        + np.float32(0.762) * clearness * angle**2
        + np.float32(0.432) * angle**3
        + np.float32(0.718)
    )
    return np.float32(min(max(share * light, np.float32(0)), light))


def direct_normal(
    direct: Floats, times: Seconds, latitude: np.float32, longitude: np.float32
) -> Floats:
    values = [
        _direct_normal(float(value), hour) if value > 0 else value
        for value, hour in zip(direct, _sun_hours(times, latitude, longitude), strict=True)
    ]
    return np.array(values, dtype=np.float32)


def _direct_normal(direct: float, hour: _SunHour) -> float:
    integral, _ = hour.projection()
    if integral <= 0:
        return 0.0
    beam = min(direct * HOUR_WIDTH / integral, hour.beam_outside)
    if hour.lowest >= _LIMIT_END:
        return beam
    crossings = [_angle_at(hour, height) for height in _limit_heights(beam, hour.beam_outside)]
    energy = 0.0
    for start, end in hour.sunlit():
        inside = (cut for cut in _both_sides(crossings) if start < cut < end)
        for left, right in pairwise(sorted({start, end, *inside})):
            centre, half = (left + right) / 2, (right - left) / 2
            for node, weight in _GAUSS:
                height = hour.height(centre + node * half)
                energy += half * weight * _limited(beam, height, hour.beam_outside)
    return energy / HOUR_WIDTH


def _both_sides(angles: Sequence[float]) -> list[float]:
    return [side * angle for angle in angles for side in (-1, 1)]


def _angle_at(hour: _SunHour, height: float) -> float:
    if not hour.base - hour.swing < height < hour.base + hour.swing:
        return math.inf
    return math.acos((height - hour.base) / hour.swing)


def _clear_share(height: float) -> float:
    return _CLEAR_BASE ** ((1 / height) ** _CLEAR_EXPONENT) if height > 0 else 0.0


def _limit_heights(beam: float, outside: float) -> tuple[float, float, float]:
    share = beam / (_TOLERANCE * outside)
    crossing = (
        (math.log(_CLEAR_BASE) / math.log(share)) ** (1 / _CLEAR_EXPONENT)
        if share < _clear_share(_LIMIT_END)
        else math.inf
    )
    return crossing, _LIMIT_START, _LIMIT_END


def _limited(beam: float, height: float, outside: float) -> float:
    limit = _TOLERANCE * outside * _clear_share(height)
    if height >= _LIMIT_END or beam <= limit:
        return beam
    if height <= _LIMIT_START:
        return limit
    way = (height - _LIMIT_START) / (_LIMIT_END - _LIMIT_START)
    return limit + way * way * (3 - 2 * way) * (beam - limit)


def clear_sky_mean(
    times: Seconds, step_seconds: int, latitude: np.float32, longitude: np.float32
) -> Floats:
    """The clear sky's mean light over the step up to each stamp; 1 is the solar constant."""
    sun = sun_position(times)
    site_angle = (90 - latitude) * PI / HALF_TURN
    sun_angle = (90 - sun.declination) * PI / HALF_TURN
    base = np.cos(site_angle) * np.cos(sun_angle)
    swing = np.maximum(0, np.sin(site_angle) * np.sin(sun_angle))
    clock = (times % 86_400).astype(np.float32) / np.float32(3600)
    hours = np.float32(step_seconds) / np.float32(3600)
    lower = -15 * (clock - 12 + sun.noon_shift_hours) * PI / HALF_TURN
    upper = -15 * (clock - hours - 12 + sun.noon_shift_hours) * PI / HALF_TURN
    centre: Floats = np.full(times.shape, longitude * PI / HALF_TURN, dtype=np.float32)
    centre = np.where(centre < lower - PI, centre + 2 * PI, centre)
    centre = np.where(centre > lower + PI, centre - 2 * PI, centre)
    limit = np.arccos(np.clip(-base / swing, -1, 1))
    total: Floats = np.zeros(times.shape, dtype=np.float32)
    for middle in (centre, centre + 2 * PI):
        start = np.maximum(lower, middle - limit)
        end = np.maximum(start, np.minimum(upper, middle + limit))
        total += _clear_integral(base, swing, start, end, centre)
    result: Floats = total / (sun.distance * sun.distance * (upper - lower))
    return result


def _clear_integral(
    base: Floats, swing: Floats, start: Floats, end: Floats, centre: Floats
) -> Floats:
    middle, half = (start + end) * np.float32(0.5), (end - start) * np.float32(0.5)
    offset = half * np.float32(0.77459667)

    def clear(angle: Floats) -> Floats:
        height = base + swing * np.cos(angle - centre)
        safe = np.maximum(height, np.float32(0.005))
        profile: Floats = np.where(height < 0.005, 0, safe * np.exp(np.float32(-0.057) / safe))
        return profile

    ends = clear(middle - offset) + clear(middle + offset)
    integral: Floats = half * (np.float32(5 / 9) * ends + np.float32(8 / 9) * clear(middle))
    return integral
