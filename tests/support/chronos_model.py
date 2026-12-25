"""A tiny model of the shipped file's build and the series asked of it, always the same numbers.

RandomState, because NumPy promises its stream for good.
"""

import json
from pathlib import Path

import numpy as np
import numpy.typing as npt

type Numbers = npt.NDArray[np.generic]
type Floats = npt.NDArray[np.float32]

MODEL, HIDDEN, LAYERS, HEADS, PATCH_HOURS, AHEAD = 128, 256, 2, 2, 16, 48


def tensors() -> dict[str, Numbers]:
    """As in the shipped file: large matrices in 8 bits with a factor a row, the others in 16."""
    random = np.random.RandomState(20261225)
    held: dict[str, Numbers] = {}

    def add(name: str, *shape: int, low: float = -0.1, high: float = 0.1) -> None:
        held[name] = random.uniform(low, high, shape).astype("<f2")

    def add_matrix(name: str, rows: int, columns: int) -> None:
        held[name] = random.randint(-127, 128, (rows, columns)).astype("i1")
        held[f"{name}#scale"] = random.uniform(0.0005, 0.0015, rows).astype("<f4")

    def add_residual(name: str, given: int, answered: int) -> None:
        for layer, rows, columns in (
            ("hidden_layer", HIDDEN, given),
            ("output_layer", answered, HIDDEN),
            ("residual_layer", answered, given),
        ):
            add(f"{name}.{layer}.weight", rows, columns)
            add(f"{name}.{layer}.bias", rows)

    for layer in range(LAYERS):
        block = f"encoder.block.{layer}.layer"
        for part in (0, 1):
            add(f"{block}.{part}.layer_norm.weight", MODEL, low=0.5, high=1.5)
            attention = f"{block}.{part}.self_attention"
            for matrix in "qkvo":
                add_matrix(f"{attention}.{matrix}.weight", MODEL, MODEL)
            for matrix in "qk":
                add(f"{attention}.{matrix}_norm.weight", MODEL // HEADS, low=0.2, high=0.6)
            add(f"{attention}.logn_gain", HEADS, low=0.5, high=1.5)
        add(f"{block}.1.series_rope.signal", HEADS, MODEL, low=-0.5, high=0.5)
        add(f"{block}.2.layer_norm.weight", MODEL, low=0.5, high=1.5)
        add_matrix(f"{block}.2.mlp.wi.weight", HIDDEN, MODEL)
        add_matrix(f"{block}.2.mlp.wo.weight", MODEL, HIDDEN)
    add("encoder.final_layer_norm.weight", MODEL, low=0.5, high=1.5)
    add_residual("input_patch_embedding", 3 * PATCH_HOURS, MODEL)
    add_residual("frame.mlp", 11, MODEL)
    add_residual("output_patch_embedding", MODEL, PATCH_HOURS)
    add("shared.weight", 2, MODEL)
    add("text.sentinel.weight", 1, MODEL)
    return held


def write(path: Path, held: dict[str, Numbers]) -> Path:
    names = {"i1": "I8", "f2": "F16", "f4": "F32", "f8": "F64"}
    head: dict[str, object] = {"__metadata__": {"format": "np"}}
    end = 0
    for name, numbers in held.items():
        head[name] = {
            "dtype": names[numbers.dtype.str[1:]],
            "shape": numbers.shape,
            "data_offsets": [end, end + numbers.nbytes],
        }
        end += numbers.nbytes
    text = json.dumps(head).encode()
    body = b"".join(numbers.tobytes() for numbers in held.values())
    path.write_bytes(len(text).to_bytes(8, "little") + text + body)
    return path


def series(days: int = 84) -> Floats:
    """Meter, our forecast, four weather models, sun, temperature; the meter ends two days early."""
    random = np.random.RandomState(days)
    hour = np.arange(days * 24 + AHEAD)
    sun = np.clip(np.sin((hour % 24 - 3) / 12 * np.pi), 0, None)
    forecasts = sun * random.uniform(0.3, 1, (5, len(hour)))
    meter = np.clip(forecasts[0] * random.uniform(0.7, 1.2, len(hour)), 0, 1)
    meter[-AHEAD:] = np.nan
    return np.vstack((meter, forecasts, sun, 10 + 8 * sun)).astype(np.float32)


def cases() -> dict[str, Floats]:
    asked = {
        name: series()
        for name in (
            "complete",
            "gaps in the meter",
            "a series that never changed before",
            "an empty first month",
            "a late start of every series",
            "a day without any value",
            "no reading at all",
        )
    }
    asked["gaps in the meter"][0, [*range(100, 130), *range(700, 703), 1500]] = np.nan
    asked["a series that never changed before"][3] = 0.4
    asked["a series that never changed before"][3, -24:] = 0.6
    asked["an empty first month"][0, : 30 * 24] = np.nan
    asked["a late start of every series"][:, : 30 * 24] = np.nan
    asked["a day without any value"][:, 480:528] = np.nan
    asked["no reading at all"][0] = np.nan
    return {**asked, "56 days": series(56)}
