import io
import json
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from importlib.resources import files
from typing import Any

import numpy as np
import pytest

from pyracast.shared_correction import correction_file
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS, OPEN_BLEND_V7, centre_trees
from pyracast.shared_correction.correction_file import (
    DamagedCorrectionFileError,
    SharedCorrection,
    read_correction,
)

FIT = CENTRE_VERSIONS[OPEN_BLEND_V7].fits[-1]
SHIPPED = files("pyracast.shared_correction").joinpath(FIT.trees)

type Arrays = dict[str, Any]


@pytest.mark.parametrize("sign", [-1, 1])
def test_the_sum_of_the_trees_stays_within_the_fitted_bound(sign: int) -> None:
    correction = centre_trees(FIT)
    trees = correction.trees
    large = replace(trees, leaf=np.full_like(trees.leaf, sign * 2 * correction.bound))
    inputs = {rule.name: np.array([(rule.low + rule.high) / 2]) for rule in correction.inputs}

    for name in correction.models:
        share = replace(correction, trees=large).share(name, inputs)
        np.testing.assert_array_equal(share, [sign * correction.bound])


@pytest.mark.parametrize(
    ("name", "value", "speaks"),
    [
        ("kb", np.nan, False),
        ("d_icon", np.nan, True),
        ("sun", np.sin(np.radians(4.99)), False),
        ("sun", np.sin(np.radians(5.01)), True),
        ("dcac", 1.129, False),
        ("dcac", 1.13, True),
        ("dcac", 1.8, True),
        ("dcac", 1.801, False),
        ("temp", 288.15, False),
        ("before", 3.1, False),
    ],
)
def test_an_hour_outside_what_the_trees_have_seen_gets_no_correction(
    name: str, value: float, *, speaks: bool
) -> None:
    correction = centre_trees(FIT)
    inputs = {rule.name: np.full(10, (rule.low + rule.high) / 2) for rule in correction.inputs}
    inputs[name] = np.where(np.arange(len(inputs[name])) == 7, value, inputs[name])

    share = correction.share(next(iter(correction.models)), inputs)

    assert np.isfinite(share[7]) == speaks
    assert np.isfinite(np.delete(share, 7)).all()


def test_the_file_is_read_once_a_process(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[str] = []

    def counted(content: bytes, expected: str) -> SharedCorrection:
        reads.append(expected)
        return read_correction(content, expected)

    monkeypatch.setattr(correction_file, "read_correction", counted)
    centre_trees.cache_clear()

    first, second = centre_trees(FIT), centre_trees(FIT)

    assert first is second
    assert reads == [FIT.trees_sha256]


def test_a_file_with_one_byte_changed_is_refused() -> None:
    content = bytearray(SHIPPED.read_bytes())
    content[len(content) // 2] ^= 1

    with pytest.raises(DamagedCorrectionFileError, match="another fingerprint"):
        read_correction(bytes(content), FIT.trees_sha256)


def _set(name: str, index: int, value: float) -> Callable[[Arrays], None]:
    def change(arrays: Arrays) -> None:
        arrays[name][index] = value

    return change


def _meta(change: Callable[[dict[str, Any]], object]) -> Callable[[Arrays], None]:
    def rewrite(arrays: Arrays) -> None:
        meta = json.loads(bytes(arrays["meta"]))
        change(meta)
        arrays["meta"] = np.frombuffer(json.dumps(meta).encode(), np.uint8)

    return rewrite


def _first_input(**limits: float) -> Callable[[Arrays], None]:
    return _meta(lambda meta: meta["inputs"][0].update(limits))


@pytest.mark.parametrize(
    ("change", "fault"),
    [
        (lambda arrays: arrays.pop("leaf"), "unreadable"),
        (_meta(lambda meta: meta.pop("inputs")), "unreadable"),
        (_meta(lambda meta: meta.update(format="another/1")), "another layout"),
        pytest.param(
            _meta(lambda meta: meta.update(bound=0.0)), "no room for a correction", id="no-bound"
        ),
        pytest.param(
            _meta(lambda meta: meta.update(bound=np.inf)),
            "no room for a correction",
            id="endless-bound",
        ),
        pytest.param(
            _first_input(low=2.0, high=1.0), "an input without a range", id="crossed-range"
        ),
        pytest.param(_first_input(low=-np.inf), "an input without a range", id="endless-range"),
        pytest.param(_first_input(high=np.nan), "an input without a range", id="unknown-limit"),
        (
            lambda arrays: arrays.update(threshold=arrays["threshold"].astype(np.float32)),
            "wrong kind of numbers",
        ),
        (lambda arrays: arrays.update(right=arrays["right"][:-1]), "lengths differ"),
        pytest.param(_set("threshold", 3, np.nan), "missing number", id="threshold"),
        pytest.param(_set("leaf", 3, np.nan), "missing number", id="leaf"),
        pytest.param(_set("left", 9, 4), "a branch leads nowhere", id="branch-pointing-back"),
        pytest.param(_set("right", 9, 10**8), "a branch leads nowhere", id="branch-to-no-node"),
        (_set("root", 0, 10**8), "a tree without a root"),
        (_set("feature", 0, 200), "a branch asks for an unknown input"),
        (lambda arrays: arrays.update(root=arrays["root"][:-1]), "models do not fit the trees"),
        (
            _meta(lambda meta: meta["models"][0].update(first_tree=1)),
            "models do not fit the trees",
        ),
    ],
)
def test_a_malformed_file_is_refused(change: Callable[[Arrays], object], fault: str) -> None:
    with np.load(io.BytesIO(SHIPPED.read_bytes()), allow_pickle=False) as stored:
        arrays: Arrays = {name: stored[name].copy() for name in stored.files}
    change(arrays)
    out = io.BytesIO()
    np.savez(out, **arrays)
    content = out.getvalue()

    with pytest.raises(DamagedCorrectionFileError, match=fault):
        read_correction(content, sha256(content).hexdigest())
