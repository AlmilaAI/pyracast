"""A small net that sees a plant's whole day at once and answers with the miss it expects."""

import io
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from importlib.resources import files
from typing import Any

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import BoolArray, FloatArray

from .correction_file import CorrectionInput, DamagedCorrectionFileError, _require

FILE_NAME = "open_blend_v6_net.npz"
FILE_SHA256 = "f2593e3558495f7b24bd98a6e156c44223d4a1cbae9bcf162204ced1906571a5"
FORMAT = "pyracast-day-net/1"
DAY_HOURS = 24
_NEAR_HOURS = (2, 1, 0, -1, -2)
_MOST_SPREADS = 6.0
_LEAST_VARIANCE = 1e-5
_DECIMALS = 6  # processors differ in the last digits of a sum


def _gelu(x: FloatArray) -> FloatArray:
    share = np.fromiter(map(math.erf, (x / math.sqrt(2)).ravel().tolist()), np.float64, x.size)
    gelu: FloatArray = x * 0.5 * (1 + share.reshape(x.shape))
    return gelu


@dataclass(frozen=True)
class DayNet:
    """Several nets of one form, side by side along the first axis of every weight."""

    bound: float
    inputs: tuple[CorrectionInput, ...]
    marked: tuple[int, ...]  # inputs whose absence the net is told of
    mean: FloatArray
    spread: FloatArray
    direct_share: FloatArray  # of the light, by clearness and sine of the sun's elevation
    weights: Mapping[str, FloatArray]

    def outside(self, inputs: Mapping[str, FloatArray], asked: BoolArray) -> tuple[str, ...]:
        """The inputs that leave what the net was fitted to in any of these hours. It sees the hours
        it is not asked for too; there the sun is lower and an input may be missing."""

        def left(rule: CorrectionInput) -> bool:
            # The precision the limits were learnt in: a mean of full power is a hair above one.
            values = inputs[rule.name].astype(np.float32)
            within = (values >= np.float32(rule.low)) & (values <= np.float32(rule.high))
            missing = rule.may_be_missing | ~asked
            unbound = ~asked & (rule.name == "sun")
            return not np.where(np.isnan(values), missing, within | unbound).all()

        return tuple(rule.name for rule in self.inputs if left(rule))

    def share(
        self, inputs: Mapping[str, FloatArray], hours: npt.NDArray[np.intp], asked: BoolArray
    ) -> FloatArray:
        """Expected miss as a share of AC for the daylight hours of one day, whose UTC hours are
        `hours`; `asked` are those the net learnt to answer for."""
        rows = np.column_stack([inputs[rule.name] for rule in self.inputs])
        scaled = np.nan_to_num((rows - self.mean) / self.spread)
        day = np.zeros((DAY_HOURS, rows.shape[1] + 2 + len(self.marked)))
        day[hours] = np.column_stack(
            [
                np.clip(scaled, -_MOST_SPREADS, _MOST_SPREADS),
                np.ones(len(rows)),
                asked,
                np.isnan(rows[:, self.marked]),
            ]
        )
        share = self._answers(day).mean(axis=0)[hours]
        return np.round(np.clip(share, -self.bound, self.bound), _DECIMALS)

    def _line(self, name: str, x: FloatArray) -> FloatArray:
        line: FloatArray = x @ self.weights[f"{name}.weight"] + self.weights[f"{name}.bias"]
        return line

    def _answers(self, day: FloatArray) -> FloatArray:
        """By net and hour."""
        state = self._line("enter", day[None])
        for block in range(sum(name.startswith("gain.") for name in self.weights)):
            axes = (1, 2)
            mean, variance = state.mean(axes, keepdims=True), state.var(axes, keepdims=True)
            even = (state - mean) / np.sqrt(variance + _LEAST_VARIANCE)
            even = even * self.weights[f"gain.{block}"] + self.weights[f"shift.{block}"]
            around = np.concatenate([np.roll(even, hours, axis=1) for hours in _NEAR_HOURS], axis=2)
            state = state + self._line(f"mix.{block}", _gelu(self._line(f"near.{block}", around)))
            state = state + self._line(f"whole.{block}", even.mean(axis=1, keepdims=True))
        return self._line("leave", state)[:, :, 0]


def _parsed(content: bytes) -> DayNet:
    with np.load(io.BytesIO(content), allow_pickle=False) as stored:
        arrays = {name: stored[name] for name in stored.files}
    meta: dict[str, Any] = json.loads(bytes(arrays.pop("meta")))
    _require(meta["format"] == FORMAT, "another layout")
    _require(all(np.isfinite(array).all() for array in arrays.values()), "missing number")
    numbers = {name: array.astype(np.float64) for name, array in arrays.items()}
    names = [rule["name"] for rule in meta["inputs"]]
    return DayNet(
        float(meta["bound"]),
        tuple(
            CorrectionInput(i["name"], float(i["low"]), float(i["high"]), bool(i["may_be_missing"]))
            for i in meta["inputs"]
        ),
        tuple(names.index(name) for name in meta["marked"]),
        numbers.pop("mean"),
        numbers.pop("spread"),
        numbers.pop("direct_share"),
        numbers,
    )


def _check(net: DayNet) -> None:
    count = len(net.inputs)
    _require(0 < net.bound < np.inf, "no room for a correction")
    _require(all(rule.low <= rule.high for rule in net.inputs), "an input without a range")
    _require(net.mean.shape == net.spread.shape == (count,), "lengths differ")
    _require((net.spread > 0).all(), "an input without a spread")
    _require(((net.direct_share >= 0) & (net.direct_share <= 1)).all(), "impossible light")
    answers = net._answers(np.zeros((DAY_HOURS, count + 2 + len(net.marked))))
    _require(answers.shape[1:] == (DAY_HOURS,), "layers do not fit together")


def read_net(content: bytes, expected_sha256: str) -> DayNet:
    _require(sha256(content).hexdigest() == expected_sha256, "another fingerprint")
    try:
        net = _parsed(content)
        _check(net)
    except DamagedCorrectionFileError:
        raise
    except Exception as error:
        raise DamagedCorrectionFileError("unreadable") from error
    return net


@cache
def day_net() -> DayNet:
    package = __name__.rpartition(".")[0]
    return read_net(files(package).joinpath(FILE_NAME).read_bytes(), FILE_SHA256)
