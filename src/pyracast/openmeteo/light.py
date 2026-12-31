import logging

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method import irradiance
from pyracast.openmeteo.public_store.sun import SOLAR_CONSTANT, sun_position

type Values = npt.NDArray[np.floating]
type Reasons = npt.NDArray[np.str_]

logger = logging.getLogger(__name__)


def light_refusals(
    light: Values,
    starts: npt.NDArray[np.int64],
    latitude: Values,
    longitude: Values,
    *,
    hours: int = 1,
    ensemble: bool = False,
    other_light: Values | None = None,
    clouds: Values | None = None,
    rounding: float = 0,
) -> Reasons:
    """One reason per point, with the time axis last and UTC starts in seconds. Steps cut from a
    sum, and a day's steps together, may be off by the sum's own `rounding`. A storm's step may
    then be zero, so only a point without any light is refused for it."""
    offsets = np.arange(300, 3600 * hours, 600)
    moments = starts[:, None] + offsets
    sun = sun_position(moments)
    lat, dec = np.radians(latitude[..., None, None]), np.radians(sun.declination)
    angle = np.radians((moments % 86400 / 3600 - 12 + sun.noon_shift_hours) * 15)
    up = np.clip(
        np.sin(lat) * np.sin(dec)
        + np.cos(lat) * np.cos(dec) * np.cos(angle + np.radians(longitude[..., None, None])),
        0,
        1,
    )
    extra = (SOLAR_CONSTANT / sun.distance**2).astype(np.float64)
    horizontal = (up * extra).mean(axis=-1)
    clear = irradiance.clear_sky(np.degrees(np.arccos(up)), 101325, 0, 3, extra).ghi.mean(axis=-1)
    mean_light = light.mean(axis=0) if ensemble else light
    dark = np.zeros(mean_light.shape[:-1], dtype=bool)
    bright = np.zeros(light.shape[:-1], dtype=bool)
    # The supported weather points use Istanbul local days.
    days = (starts + 3 * 3600) // 86400
    for day in np.unique(days):
        use = (days == day) & (starts + (3 + hours) * 3600 <= (day + 1) * 86400)
        known = np.isfinite(light[..., use])
        expected = np.where(known, horizontal[..., use], 0).sum(axis=-1)
        most = 1.25 * expected + rounding
        bright |= (expected > 0) & (np.nansum(light[..., use], axis=-1) > most)
        if np.count_nonzero(use) * hours == 24:
            dark |= np.isfinite(mean_light[..., use]).all(axis=-1) & (
                mean_light[..., use].sum(axis=-1) + rounding < 0.01 * clear[..., use].sum(axis=-1)
            )
    above_beam = (light > extra.mean(axis=-1)).any(axis=-1)
    negative = (light < -rounding).any(axis=-1)
    if ensemble:
        negative, above_beam, bright = (
            negative.any(axis=0),
            above_beam.any(axis=0),
            bright.any(axis=0),
        )
    if other_light is not None:
        negative |= (other_light < 0).any(axis=(-1, -2))
    zero = ((mean_light == 0) & (clear >= 200)).any(axis=-1)
    if rounding:
        zero &= (mean_light <= 0).all(axis=-1)
    bad_cloud = False if clouds is None else ((clouds < 0) | (clouds > 100)).any(axis=(-1, -2))
    return np.select(
        [
            negative,
            above_beam,
            bright,
            zero,
            dark,
            bad_cloud,
        ],
        [
            "negative_light",
            "above_atmosphere",
            "bright_day",
            "daylight_zero",
            "dark_day",
            "cloud_range",
        ],
        default="",
    )


def log_refusal(source: str, run: str, count: int, reason: str) -> None:
    logger.warning(
        "weather_refused source=%s run=%s points=%s reason=%s", source, run, count, reason
    )


def refusal_summary(reasons: Reasons) -> tuple[int, str]:
    failures = reasons[reasons != ""]
    return failures.size, ",".join(np.unique(failures))
