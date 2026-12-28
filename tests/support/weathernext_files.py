"""The open copy of Google's WeatherNext 3 files as it answered in December 2026."""

import json
import re
from collections.abc import Callable, Mapping
from compression import zstd
from dataclasses import replace
from typing import Any

import httpx
import numpy as np
import pytest

from pyracast.weather_centres.reading import roads
from pyracast.weather_centres.runs import Run
from tests.support.public_store import StoredObject, part_of, whole

HOST = "wn.dynamical.org"
FIELD = "surface_solar_radiation_downwards_1hr_mean"
NOTE: dict[str, Any] = {
    "shape": [360, 1801, 3600],
    "data_type": "float32",
    "chunk_grid": {"name": "regular", "configuration": {"chunk_shape": [1, 1801, 3600]}},
    "chunk_key_encoding": {"name": "default", "configuration": {"separator": "/"}},
    "fill_value": "NaN",
    "codecs": [
        {"name": "bytes", "configuration": {"endian": "little"}},
        {"name": "zstd", "configuration": {"level": 0, "checksum": False}},
    ],
    "attributes": {
        "long_name": "Mean of surface solar radiation downwards (1hr)",
        "units": "J m**-2",
        "grid_degrees": 0.1,
        "step_type": "accumulated",
        "parameter_conversion_statistic": "mean",
        "coordinates": "datetime init_time",
        "_FillValue": "AAAAAAAA+H8=",
    },
    "dimension_names": ["lead_time", "lat_0p1", "lon_0p1"],
    "zarr_format": 3,
    "node_type": "array",
    "storage_transformers": [],
}


def init_time_note(units: str) -> dict[str, Any]:
    return {
        "shape": [],
        "data_type": "int64",
        "chunk_grid": {"name": "regular", "configuration": {"chunk_shape": []}},
        "chunk_key_encoding": {"name": "default", "configuration": {"separator": "/"}},
        "fill_value": 0,
        "codecs": [
            {"name": "bytes", "configuration": {"endian": "little"}},
            {"name": "zstd", "configuration": {"level": 0, "checksum": False}},
        ],
        "attributes": {
            "long_name": "Forecast initialization time",
            "standard_name": "forecast_reference_time",
            "units": units,
            "calendar": "proleptic_gregorian",
        },
        "zarr_format": 3,
        "node_type": "array",
        "storage_transformers": [],
    }


def root_note(init_note: dict[str, Any]) -> dict[str, Any]:
    return {
        "zarr_format": 3,
        "node_type": "group",
        "consolidated_metadata": {
            "kind": "inline",
            "must_understand": False,
            "metadata": {"init_time": init_note},
        },
    }


type Cell = tuple[int, int]


def globe(light: Mapping[Cell, float]) -> bytes:
    """An hour's file with W/m² at some cells and darkness elsewhere."""
    joules = np.zeros((1801, 3600), "<f4")
    for cell, watts in light.items():
        joules[cell] = watts * 3600
    return zstd.compress(joules.tobytes())


class WeatherNextFiles:
    def __init__(self, run: Run, light: Mapping[Cell, tuple[float, ...]]) -> None:
        folder = (
            "chunks/weathernext_3_0_0_statistics/zarr/2026_to_present/"
            f"{run.starts_at:%Y%m%d_%H}hr_01_preds/predictions.zarr"
        )
        self._run, self._root, self._folder = run, folder, f"{folder}/{FIELD}"
        self.leads = f"{folder}/lead_time/c/0"
        self.init_time = f"{folder}/init_time/c"
        self.root_zarr = f"{folder}/zarr.json"
        self.objects: dict[str, StoredObject] = {
            self.leads: whole(zstd.compress(np.arange(1, 361, dtype="<i8").tobytes())),
            self.init_time: whole(zstd.compress(np.array(0, dtype="<i8").tobytes())),
        }
        self.write_note(NOTE)
        self.write_init_time(init_time_note(f"days since {run.starts_at:%Y-%m-%d %H:%M:%S}"))
        for end in range(1, 25):
            said = {cell: day[end - 1] for cell, day in light.items()}
            self.objects[self.hour(end)] = whole(globe(said))
        self.requests: list[httpx.Request] = []
        self.probes = 0
        self.failed_ranges: list[tuple[str, int]] = []
        self.bulk_bytes: dict[tuple[str, str], int] = {}
        self.generations: dict[str, int] = {}
        self.before_answer: Callable[[str], None] = lambda _: None

    def hour(self, end: int) -> str:
        """The file of the hour of the run's day that ends then."""
        return f"{self._folder}/c/{self._run.hours_to(end) - 1}/0/0"

    def write_note(self, note: object) -> None:
        self.objects[f"{self._folder}/zarr.json"] = whole(json.dumps(note).encode())

    def write_root_note(self, note: object) -> None:
        self.objects[self.root_zarr] = whole(json.dumps(note).encode())

    def write_init_time(self, note: dict[str, Any], value: int = 0) -> None:
        self.write_root_note(root_note(note))
        self.objects[self.init_time] = whole(zstd.compress(np.array(value, dtype="<i8").tobytes()))

    def replace(self, path: str, body: bytes) -> None:
        self.objects[path] = replace(whole(body), etag='"written-anew"')

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.scheme, request.url.host) == ("GET", "https", HOST)
        assert re.fullmatch(r"bytes=\d+-\d+", request.headers["Range"])
        self.requests.append(request)
        path = request.url.path.removeprefix("/")
        self.before_answer(path)
        response = part_of(self.objects.get(path), request)
        if path.endswith("/0/0"):
            if request.headers["Range"] == "bytes=0-63":
                self.probes += 1
            elif response.status_code == 206:
                key = path, response.headers["ETag"]
                self.bulk_bytes[key] = self.bulk_bytes.get(key, 0) + len(response.content)
            if response.status_code != 206:
                self.failed_ranges.append((path, response.status_code))
        if path in self.generations:
            response.headers["x-goog-generation"] = str(self.generations[path])
        return response


def serve(monkeypatch: pytest.MonkeyPatch, files: WeatherNextFiles) -> WeatherNextFiles:
    monkeypatch.setattr(
        roads,
        "store_client",
        lambda address, _params: httpx.Client(
            base_url=address, transport=httpx.MockTransport(files)
        ),
    )
    return files
