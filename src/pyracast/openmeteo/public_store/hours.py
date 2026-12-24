import numpy as np
import numpy.typing as npt

from .sun import SOLAR_CONSTANT, Floats, Seconds, clear_sky_mean, hermite

HOUR_SECONDS = 3600
type _Index = npt.NDArray[np.int64]


def _at(values: Floats, index: _Index) -> Floats:
    inside = (index >= 0) & (index < len(values))
    result: Floats = np.where(
        inside, values[np.clip(index, 0, len(values) - 1)], np.float32(np.nan)
    )
    return result


def _rounded(values: Floats, scale: int) -> Floats:
    """Half away from zero, at the precision that the store keeps."""
    scaled = (values * np.float32(scale)).astype(np.float64)
    whole = np.copysign(np.floor(abs(scaled) + 0.5), scaled).astype(np.float32)
    result: Floats = whole / np.float32(scale)
    return result


def _first(*choices: Floats) -> Floats:
    result = choices[0]
    for other in choices[1:]:
        result = np.where(np.isnan(result), other, result)
    return result


def hourly_state(values: Floats, step: int, count: int, scale: int) -> Floats:
    """A state such as temperature at each hour from the run on; ``values`` start at the run."""
    index, rest = np.divmod(np.arange(count) * HOUR_SECONDS, step)
    fraction = rest.astype(np.float32) / np.float32(step)
    here, after = _at(values, index), _at(values, index + 1)
    before = _first(_at(values, index - 1), here)
    beyond = np.where(index + 2 >= len(values), after, _first(_at(values, index + 2), here))
    curve = hermite(before, here, after, beyond, fraction)
    return _rounded(np.where((rest != 0) & np.isnan(after), np.float32(np.nan), curve), scale)


def hourly_light(
    values: Floats,
    step: int,
    count: int,
    run: int,
    latitude: np.float32,
    longitude: np.float32,
) -> Floats:
    """Mean light of each hour up to the stamp, from means over the longer steps of the model.

    The share of the clear sky's light is interpolated between the middles of the steps.
    """
    ends: Seconds = np.arange(count) * HOUR_SECONDS
    last = (len(values) - 1) * step
    index, rest = np.divmod(np.minimum(ends + (step - HOUR_SECONDS) // 2, last), step)
    here, after = _at(values, index), _at(values, np.minimum(index + 1, len(values) - 1))
    absent = (np.isnan(here) & (ends - HOUR_SECONDS < index * step)) | (
        np.isnan(after) & (ends > index * step)
    )

    source_clear = clear_sky_mean(run + np.arange(len(values)) * step, step, latitude, longitude)
    dim = source_clear <= 5 / SOLAR_CONSTANT
    shares = np.where(dim, np.float32(np.nan), values / np.where(dim, 1, source_clear))
    a, b, c, d = (
        _at(shares, np.minimum(index + shift, len(values) - 1)) for shift in (-1, 0, 1, 2)
    )
    a = _first(a, b, c, d)
    b = _first(b, a, c, d)
    c = _first(c, b, d, a)
    d = _first(d, c, b, a)
    curve = hermite(a, b, c, d, rest.astype(np.float32) / np.float32(step))
    share = np.clip(curve, np.minimum(b, c), np.maximum(b, c))
    clear = clear_sky_mean(run + ends, HOUR_SECONDS, latitude, longitude)
    # The store holds a few steps slightly below zero.
    light = np.where(clear > 0, np.maximum(_rounded(share * clear, 1), 0), np.float32(0))
    result: Floats = np.where(absent, np.float32(np.nan), light)
    return result
