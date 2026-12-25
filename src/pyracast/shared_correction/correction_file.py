import io
import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from importlib.resources import files
from typing import Any

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import BoolArray, FloatArray

# One version keeps one file for good: a new fit is a new file under a new version.
FILE_NAME = "open_blend_v5_shared.npz"
FILE_SHA256 = "109384b73474fdb9c1ee3171d8f8b78c7eb3ca32b5b67eea461b31c301621afe"
FORMAT = "pyracast-shared-correction/1"
_KINDS = {
    "root": np.int32,
    "feature": np.uint8,
    "threshold": np.float64,
    "missing_left": np.bool_,
    "left": np.int32,
    "right": np.int32,
    "leaf": np.float64,
}


class DamagedCorrectionFileError(ValueError):
    pass


@dataclass(frozen=True)
class Trees:  # A child below zero is the leaf ~child.
    root: npt.NDArray[np.int32]
    feature: npt.NDArray[np.uint8]
    threshold: FloatArray
    missing_left: BoolArray
    left: npt.NDArray[np.int32]
    right: npt.NDArray[np.int32]
    leaf: FloatArray


@dataclass(frozen=True)
class CorrectionInput:
    name: str
    low: float
    high: float
    may_be_missing: bool


@dataclass(frozen=True)
class CorrectionModel:
    record_days: int  # the shortest record of the plants it was learnt for
    first_tree: int
    trees: int


@dataclass(frozen=True)
class SharedCorrection:
    bound: float
    inputs: tuple[CorrectionInput, ...]
    models: Mapping[str, CorrectionModel]
    trees: Trees

    def share(self, model: str, inputs: Mapping[str, FloatArray]) -> FloatArray:
        """Learnt miss per hour as a share of AC; NaN where a needed input is missing or any
        input lies outside what the trees were fitted to."""
        # The trees were fitted to float32 inputs; other rounding takes other branches.
        rows = np.column_stack([np.asarray(inputs[i.name], np.float32) for i in self.inputs])
        low = np.array([i.low for i in self.inputs], np.float32)
        high = np.array([i.high for i in self.inputs], np.float32)
        may_be_missing = np.array([i.may_be_missing for i in self.inputs])
        known = np.where(np.isnan(rows), may_be_missing, (rows >= low) & (rows <= high)).all(axis=1)
        share = np.full(len(rows), np.nan)
        total = self._sum_of_leaves(self.models[model], rows[known].astype(np.float64))
        share[known] = np.clip(total, -self.bound, self.bound)
        return share

    def _sum_of_leaves(self, model: CorrectionModel, rows: FloatArray) -> FloatArray:
        trees = self.trees
        node = np.tile(
            trees.root[model.first_tree : model.first_tree + model.trees], (len(rows), 1)
        )
        row = np.arange(len(rows))[:, None]
        while (inner := node >= 0).any():
            at = np.where(inner, node, 0)
            value = rows[row, trees.feature[at]]
            goes_left = np.where(
                np.isnan(value), trees.missing_left[at], value <= trees.threshold[at]
            )
            node = np.where(inner, np.where(goes_left, trees.left[at], trees.right[at]), node)
        total: FloatArray = trees.leaf[~node].sum(axis=1)
        return total


def _require(sound: object, fault: str) -> None:
    if not sound:
        raise DamagedCorrectionFileError(fault)


def _check_trees(trees: Trees, inputs: int) -> None:
    for name, kind in _KINDS.items():
        array = getattr(trees, name)
        _require(array.dtype == kind and array.ndim == 1, "wrong kind of numbers")
    nodes, leaves = len(trees.feature), len(trees.leaf)
    node_arrays = (trees.threshold, trees.missing_left, trees.left, trees.right)
    _require(all(len(array) == nodes for array in node_arrays), "lengths differ")
    # A threshold of +inf parts the hours that have an input from those that miss it.
    _require((trees.threshold > -np.inf).all() and np.isfinite(trees.leaf).all(), "missing number")
    for child in (trees.left, trees.right):
        # A child behind its parent: no walk can turn in a circle.
        inner = (child > np.arange(nodes)) & (child < nodes)
        _require((inner | ((child < 0) & (child >= -leaves))).all(), "a branch leads nowhere")
    _require(((trees.root >= -leaves) & (trees.root < nodes)).all(), "a tree without a root")
    _require((trees.feature < inputs).all(), "a branch asks for an unknown input")


def _check_models(models: Mapping[str, CorrectionModel], trees: int) -> None:
    following = 0
    for model in models.values():
        _require(model.first_tree == following and model.trees > 0, "models do not fit the trees")
        following += model.trees
    _require(following == trees, "models do not fit the trees")


def _check_limits(correction: SharedCorrection) -> None:
    _require(0 < correction.bound < np.inf, "no room for a correction")
    for rule in correction.inputs:
        _require(-np.inf < rule.low <= rule.high < np.inf, "an input without a range")


def _parsed(content: bytes) -> SharedCorrection:
    with np.load(io.BytesIO(content), allow_pickle=False) as stored:
        meta: dict[str, Any] = json.loads(bytes(stored["meta"]))
        trees = Trees(**{name: stored[name] for name in _KINDS})
    _require(meta["format"] == FORMAT, "another layout")
    return SharedCorrection(
        float(meta["bound"]),
        tuple(
            CorrectionInput(i["name"], float(i["low"]), float(i["high"]), bool(i["may_be_missing"]))
            for i in meta["inputs"]
        ),
        {
            m["name"]: CorrectionModel(m["record_days"], m["first_tree"], m["trees"])
            for m in meta["models"]
        },
        trees,
    )


def read_correction(content: bytes, expected_sha256: str) -> SharedCorrection:
    _require(sha256(content).hexdigest() == expected_sha256, "another fingerprint")
    try:
        correction = _parsed(content)
    except DamagedCorrectionFileError:
        raise
    except Exception as error:
        raise DamagedCorrectionFileError("unreadable") from error
    _check_limits(correction)
    _check_trees(correction.trees, len(correction.inputs))
    _check_models(correction.models, len(correction.trees.root))
    return correction


def packaged_content(name: str) -> bytes:
    try:
        return files(__name__.rpartition(".")[0]).joinpath(name).read_bytes()
    except OSError as error:
        raise DamagedCorrectionFileError("unreadable") from error


def packaged_correction(name: str, expected_sha256: str) -> SharedCorrection:
    return read_correction(packaged_content(name), expected_sha256)


@cache
def shared_correction() -> SharedCorrection:
    return packaged_correction(FILE_NAME, FILE_SHA256)
