"""The median answer of Chronos-3 for one group of series without text, in NumPy.

It follows `chronos3/model.py` of chronos-forecasting 3.0.0 (Apache-2.0) and must give its numbers;
`tests/support/chronos_reference.py` compares the two.
"""

import math
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from .weights import Floats, Weights

HOURS_AHEAD = 48
_PATCH_HOURS = 16
_PATCHES_AHEAD = HOURS_AHEAD // _PATCH_HOURS
# Two places for a text, which stay empty here, and one for the level and spread of the series.
_PREFIX = 3
_HEAD = 64
_CLOCK_HOURS = 8192
_USUAL_POSITIONS = 129
_USUAL_SERIES = 16
_NORM_FLOOR = np.float32(1e-6)
_CONSTANT_SPREAD = np.float32(1e-5)
_LEAST_SPREAD = np.float32(1e-3)
_HIDDEN = np.finfo(np.float32).min

_SPEEDS = (10000.0 ** (-np.arange(0, _HEAD, 2) / _HEAD)).astype(np.float32)
# Of a head's 32 pairs the even ones turn with the hour, the odd ones with the series.
_TURNS_WITH_SERIES = np.arange(_HEAD // 2) % 2 == 1

type Flags = npt.NDArray[np.bool_]


@dataclass(frozen=True, slots=True)
class _Turn:
    """Angles by which attention turns the two halves of a head, one row for each position."""

    cos: Floats
    sin: Floats

    def __call__(self, x: Floats) -> Floats:
        first, second = x[..., : _HEAD // 2], x[..., _HEAD // 2 :]
        return np.concatenate(
            (first * self.cos - second * self.sin, second * self.cos + first * self.sin), -1
        )

    def last(self, positions: int) -> _Turn:
        return _Turn(self.cos[-positions:], self.sin[-positions:])


@dataclass(frozen=True, slots=True)
class _Layout:
    """What every layer needs beside its weights."""

    seen: Flags
    readable: Flags
    time_turn: _Turn
    time_reach: Floats
    series_reach: Floats


def median_ahead(weights: Weights, series: Floats) -> Floats:
    """The first of the series (rows, by the hour) over its last 48 hours, which it leaves NaN.

    The others hold their values there too. NaN is an unknown hour. The hours are whole patches.
    """
    past = series[:, :-HOURS_AHEAD]
    level, spread = _level_and_spread(past)
    patches, known = _patches(series, level, spread)
    layout = _layout(known[:, :-_PATCHES_AHEAD])
    states = _tokens(weights, patches, _facts(past, level, spread))
    for layer in range(weights.layers):
        last = layer == weights.layers - 1
        states = _layer(weights, layer, states, layout, _PATCHES_AHEAD if last else states.shape[1])
    ahead = _norm(states[0], weights("encoder.final_layer_norm.weight"))
    scaled = _residual(weights, "output_patch_embedding", ahead).reshape(-1)
    answer: Floats = np.sinh(scaled) * spread[0] + level[0]
    return answer


def _level_and_spread(past: Floats) -> tuple[Floats, Floats]:
    known = np.isfinite(past)
    count = np.maximum(known.sum(1, keepdims=True), 1).astype(np.float32)
    mean = np.where(known, past, 0).sum(1, keepdims=True) / count
    deviation = np.sqrt((np.where(known, past - mean, 0) ** 2).sum(1, keepdims=True) / count)
    highest = np.where(known, past, -np.inf).max(1, keepdims=True)
    constant = highest == np.where(known, past, np.inf).min(1, keepdims=True)
    level = np.where(constant, highest, mean)
    spread = np.where(constant | (deviation == 0), _CONSTANT_SPREAD, deviation)
    empty = ~known.any(1, keepdims=True)
    return level.astype(np.float32), np.where(empty, 1, spread).astype(np.float32)


def _patches(series: Floats, level: Floats, spread: Floats) -> tuple[Floats, Flags]:
    """Of each patch its hours' clock, scaled values and presence, and whether it has a value."""
    hours = series.shape[1]
    scaled = np.arcsinh((series - level) / spread)
    known = np.isfinite(scaled)
    clock = np.arange(HOURS_AHEAD - hours, HOURS_AHEAD, dtype=np.float32) / _CLOCK_HOURS
    parts = (np.broadcast_to(clock, series.shape), np.where(known, scaled, 0), known)
    cut = [part.reshape(len(series), -1, _PATCH_HOURS).astype(np.float32) for part in parts]
    return np.concatenate(cut, -1), cut[2].any(-1)


def _facts(past: Floats, level: Floats, spread: Floats) -> Floats:
    """What the prefix says of each series: its level, its spread and that of its latest parts."""
    safe = np.maximum(spread, _LEAST_SPREAD)
    windows = np.array([_window_spreads(row) for row in past], np.float32) / safe
    facts = (
        np.arcsinh(level / safe),
        np.sign(level) * np.log1p(np.abs(level)),
        np.log(safe),
        spread < _LEAST_SPREAD,
        np.log(np.maximum(windows, _LEAST_SPREAD)),
    )
    return np.concatenate(facts, 1).astype(np.float32)


def _window_spreads(row: Floats) -> list[float]:
    known = np.isfinite(row)
    length = len(row) - int(known.argmax()) if known.any() else 0
    spreads = []
    for part in (1, 2, 4, 8):
        window = row[len(row) - length // part :]
        values = window[np.isfinite(window)]
        enough = len(values) >= 2
        if part > 1:
            spreads.append(float(values.std()) if enough else 0.0)
        quarter, three_quarters = np.quantile(values, (0.25, 0.75)) if enough else (0.0, 0.0)
        spreads.append(float(three_quarters - quarter))
    return spreads


def _tokens(weights: Weights, patches: Floats, facts: Floats) -> Floats:
    embedded = _residual(weights, "input_patch_embedding", patches)
    shape = (len(patches), 1, embedded.shape[-1])
    no_text = np.broadcast_to(weights("text.sentinel.weight"), shape)
    now = np.broadcast_to(weights("shared.weight")[1], shape)
    frame = _residual(weights, "frame.mlp", facts)[:, None]
    past, ahead = embedded[:, :-_PATCHES_AHEAD], embedded[:, -_PATCHES_AHEAD:]
    return np.concatenate((no_text, no_text, frame, past, now, ahead), 1)


def _layout(seen: Flags) -> _Layout:
    series, patches = seen.shape
    readable = np.ones((series, _PREFIX + patches + 1 + _PATCHES_AHEAD), bool)
    readable[:, _PREFIX : _PREFIX + patches] = seen
    first = int(seen.any(0).argmax())
    position = np.arange(readable.shape[1], dtype=np.float32) - _PREFIX
    position[:_PREFIX] = first - 1
    angle = position[:, None, None] * np.where(_TURNS_WITH_SERIES, 0, _SPEEDS)
    return _Layout(
        seen,
        readable,
        _Turn(np.cos(angle), np.sin(angle)),
        _reach(readable[:, :-_PATCHES_AHEAD].sum(1), _USUAL_POSITIONS),
        _reach(readable.sum(0), _USUAL_SERIES),
    )


def _reach(count: npt.NDArray[np.int64], usual: int) -> Floats:
    """The sharpness of attention grows with the number of keys it reads; one row, any column."""
    sharpness = 1 + np.log(np.maximum(count, 1) / usual) / math.log(usual)
    return sharpness.astype(np.float32)[:, None]


def _layer(weights: Weights, layer: int, states: Floats, layout: _Layout, asked: int) -> Floats:
    """The states after this layer at the last `asked` positions."""
    name = f"encoder.block.{layer}.layer"
    normed = _norm(states, weights(f"{name}.0.layer_norm.weight"))
    by_time = _attention(
        weights,
        f"{name}.0.self_attention",
        (normed[:, -asked:], layout.time_turn.last(asked)),
        (normed, layout.time_turn),
        layout.readable,
        layout.time_reach,
    )
    after = states[:, -asked:] + by_time
    whole = states if asked < states.shape[1] else after
    turn = _series_turn(weights(f"{name}.1.series_rope.signal"), whole, layout.seen).last(asked)
    each_hour = _norm(after, weights(f"{name}.1.layer_norm.weight")).transpose(1, 0, 2), turn
    by_series = _attention(
        weights,
        f"{name}.1.self_attention",
        each_hour,
        each_hour,
        layout.readable.T[-asked:],
        layout.series_reach[-asked:],
    )
    after = after + by_series.transpose(1, 0, 2)
    normed = _norm(after, weights(f"{name}.2.layer_norm.weight"))
    hidden = _silu(normed @ weights(f"{name}.2.mlp.wi.weight").T)
    return after + hidden @ weights(f"{name}.2.mlp.wo.weight").T


def _attention(
    weights: Weights,
    name: str,
    asking: tuple[Floats, _Turn],
    read: tuple[Floats, _Turn],
    readable: Flags,
    reach: Floats,
) -> Floats:
    """In each row every asking state reads the readable ones."""
    asking_states, turn_asking = asking
    read_states, turn_read = read

    def heads(x: Floats, matrix: str) -> Floats:
        return (x @ weights(f"{name}.{matrix}.weight").T).reshape(*x.shape[:-1], -1, _HEAD)

    sharpness = (reach[..., None] * weights(f"{name}.logn_gain"))[..., None]
    query = turn_asking(
        _norm(heads(asking_states, "q"), weights(f"{name}.q_norm.weight")) * sharpness
    )
    key = turn_read(_norm(heads(read_states, "k"), weights(f"{name}.k_norm.weight")))
    fit = query.transpose(0, 2, 1, 3) @ key.transpose(0, 2, 3, 1)
    score: Floats = np.where(readable[:, None, None, :], fit, _HIDDEN)
    score -= score.max(-1, keepdims=True)
    np.exp(score, out=score)
    score /= score.sum(-1, keepdims=True)
    answer: Floats = (score @ heads(read_states, "v").transpose(0, 2, 1, 3)).transpose(0, 2, 1, 3)
    return answer.reshape(*asking_states.shape[:-1], -1) @ weights(f"{name}.o.weight").T


def _series_turn(signal: Floats, states: Floats, seen: Flags) -> _Turn:
    """The angle of each series and head, from the rhythm of its past; the prefix is not turned."""
    patches = seen.shape[1]
    past = states[:, _PREFIX : _PREFIX + patches]
    said = _normed(past) @ signal.T * seen[..., None]
    clock = np.arange(-patches, 0, dtype=np.float32)[:, None] * _SPEEDS
    count = np.maximum(seen.sum(1), 1).astype(np.float32)[:, None, None]
    real = 1 + said.transpose(0, 2, 1) @ np.cos(clock) / count
    imaginary = -(said.transpose(0, 2, 1) @ np.sin(clock)) / count
    size = np.sqrt(np.maximum(real**2 + imaginary**2, np.finfo(np.float32).tiny))
    cos = np.where(_TURNS_WITH_SERIES, real / size, np.float32(1))
    sin = np.where(_TURNS_WITH_SERIES, imaginary / size, np.float32(0))
    turned = (np.arange(states.shape[1]) >= _PREFIX)[:, None, None, None]
    return _Turn(np.where(turned, cos, np.float32(1)), np.where(turned, sin, np.float32(0)))


def _residual(weights: Weights, name: str, x: Floats) -> Floats:
    def linear(layer: str, x: Floats) -> Floats:
        return x @ weights(f"{name}.{layer}.weight").T + weights(f"{name}.{layer}.bias")

    return linear("output_layer", _silu(linear("hidden_layer", x))) + linear("residual_layer", x)


def _silu(x: Floats) -> Floats:
    answer: Floats = x / (1 + np.exp(-x))
    return answer


def _normed(x: Floats) -> Floats:
    mean: Floats = np.mean(x * x, axis=-1, keepdims=True)
    size: Floats = np.sqrt(mean + _NORM_FLOOR)
    return x / size


def _norm(x: Floats, gain: Floats) -> Floats:
    return _normed(x) * gain
