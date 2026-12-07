from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from .contract import BoolArray, ChainMatrices, FloatArray, Member

MIN_MEMBERS = 2


@dataclass(frozen=True)
class Blend:
    power_mw: FloatArray
    clear_mw: FloatArray
    hard_mw: FloatArray
    spread_mw: FloatArray


def _weighted(
    values: FloatArray, weights: FloatArray, total_weight: FloatArray, eligible: BoolArray
) -> FloatArray:
    total = (np.where(weights > 0, values, 0.0) * weights).sum(axis=0)
    return np.divide(total, total_weight, out=np.full_like(total, np.nan), where=eligible)


def blend_members(
    chains: Mapping[Member, ChainMatrices],
    levels: Mapping[Member, FloatArray],
    day_index: npt.NDArray[np.intp],
    cap_mw: FloatArray,
) -> Blend:
    power = np.stack(
        [chains[member].power_mw * level[day_index, None] for member, level in levels.items()]
    )
    clear = np.stack(
        [chains[member].clear_mw * level[day_index, None] for member, level in levels.items()]
    )
    whole = np.isfinite(power).all(axis=2) & np.isfinite(clear).all(axis=2)
    eligible = whole.sum(axis=0) >= MIN_MEMBERS
    weights = np.where(whole, 1.0 / len(levels), 0.0)
    total_weight = weights.sum(axis=0)
    hard = np.minimum(power, cap_mw[None, :, None]).mean(axis=2)
    means = power.mean(axis=2)
    has_power = np.isfinite(means).any(axis=0)
    spread = np.full(len(cap_mw), np.nan)
    spread[has_power] = np.nanstd(means[:, has_power], axis=0)
    return Blend(
        _weighted(power, weights[:, :, None], total_weight[:, None], eligible[:, None]),
        _weighted(clear, weights[:, :, None], total_weight[:, None], eligible[:, None]),
        _weighted(hard, weights, total_weight, eligible),
        spread,
    )
