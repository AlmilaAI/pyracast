"""ECMWF's open files of one run, written here message by message from plain formulas."""

import json
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import numpy as np
import numpy.typing as npt

from pyracast.openmeteo.public_store.sun import clear_sky_mean
from pyracast.weather_centres.runs import Run, Source
from tests.support.public_store import StoredObject, part_of, whole

type Field = npt.NDArray[np.floating[Any]]

FOLDERS = {Source.IFS: "ifs", Source.AIFS: "aifs-single"}
STEP_HOURS = {Source.IFS: 3, Source.AIFS: 6}
LAST_STEP = {Source.IFS: 78, Source.AIFS: 84}
LATITUDES = 90 - np.arange(721) * 0.25
# Category, number, surface and its height, of discipline 0.
_CODES = {
    "ssrd": (4, 7, 1, 0),
    "2t": (0, 0, 103, 2),
    "10u": (2, 2, 103, 10),
    "10v": (2, 3, 103, 10),
}
# Of a message of an instant; that of a sum also says when it ends.
_LENGTH = 16 + 21 + 72 + 34 + 21 + 6 + 5 + 721 * 1440 * 3 // 2 + 4


def temperature(latitude: Field | float, longitude: Field | float, step: int) -> Field:
    """Celsius, in whole twentieths, so that each cell of the country has a value of its own."""
    cells = np.round(np.asarray(latitude) * 4) * 80 + np.round(np.asarray(longitude) * 4)
    place: Field = (cells % 700 + step) / 20
    return place


def wind(latitude: Field | float, longitude: Field | float, step: int) -> Field:
    cells = np.round(np.asarray(latitude) * 4) * 3 - np.round(np.asarray(longitude) * 4)
    place: Field = (cells % 200 - 100 + step) / 10
    return place


def mean_light(run: Run, step: int) -> float:
    """W/m² over the step that ends at `step`, a round half of the clear sky in mid-country."""
    if step == 0:
        return 0
    end = np.array([int(run.starts_at.timestamp()) + step * 3600])
    seconds = STEP_HOURS[run.source] * 3600
    clear = clear_sky_mean(end, seconds, np.float32(39), np.float32(35.5))
    return float(np.round(600 * clear[0]))


def _signed(degrees: float) -> int:
    whole = round(abs(degrees) * 1_000_000)
    return whole | 0x80000000 if degrees < 0 else whole


def message(
    param: str,
    starts_at: datetime,
    step: int,
    values: Field,
    first_longitude: float = 180,
    sum_begins: int = 0,
) -> bytes:
    category, number, surface, height = _CODES[param]
    one = struct.pack(
        ">IBHHBBBHBBBBBBB",
        *(21, 1, 98, 0, 1, 0, 1, starts_at.year, starts_at.month, starts_at.day),
        *(starts_at.hour, 0, 0, 0, 1),
    )
    last_longitude = (first_longitude + 359.75) % 360
    three = struct.pack(">IBBIBBH", 72, 3, 0, 721 * 1440, 0, 0, 0) + struct.pack(
        ">BBIBIBIIIIIIIBIIIIB",
        *(6, 0, 0, 0, 0, 0, 0, 1440, 721, 0, 0xFFFFFFFF, _signed(90), _signed(first_longitude)),
        *(48, _signed(-90), _signed(last_longitude), 250_000, 250_000, 0),
    )
    total = param == "ssrd"
    four = struct.pack(
        ">IBHHBBBBBHBBIBBIBBI",
        *(58 if total else 34, 4, 0, 8 if total else 0, category, number, 2, 0, 0, 0, 0, 1),
        *(sum_begins if total else step, surface, 0, height, 255, 0, 0),
    )
    if total:
        end = starts_at + timedelta(hours=step)
        four += struct.pack(
            ">HBBBBBBIBBBIBI",
            *(end.year, end.month, end.day, end.hour, 0, 0, 1, 0, 1, 2, 1, step, 255, 0),
        )
    lowest = float(np.float32(values.min()))
    # Twelve bits a value keep the files of a run as small as the real ones.
    scale = int(np.ceil(np.log2(max(float(values.max()) - lowest, 1e-3) / 4095)))
    exponent = abs(scale) | (0x8000 if scale < 0 else 0)
    five = struct.pack(">IBIHfHHBB", 21, 5, 721 * 1440, 0, lowest, exponent, 0, 12, 0)
    numbers = np.rint((values - lowest) / 2.0**scale).clip(0, 4095).astype(np.uint16).reshape(-1, 2)
    high, low = numbers[:, 0], numbers[:, 1]
    packed = (
        np.stack([high >> 4, (high & 15) << 4 | low >> 8, low & 255], axis=1)
        .astype(np.uint8)
        .tobytes()
    )
    body = one + three + four + five + struct.pack(">IBB", 6, 6, 255)
    body += struct.pack(">IB", 5 + len(packed), 7) + packed + b"7777"
    return b"GRIB\0\0\0\2" + struct.pack(">Q", 16 + len(body)) + body


def _line(param: str, offset: int, length: int) -> str:
    return json.dumps({"param": param, "levtype": "sfc", "_offset": offset, "_length": length})


@dataclass
class EcmwfFiles:
    """The files of one run on every road; `changed` is when the centre wrote the last of them."""

    run: Run
    changed: datetime
    stream: str = "oper"
    first_longitude: float = 180
    light: float = 1
    warmer: float = 0
    # W/m² of single steps, by their ends, in place of the formula's.
    means: Mapping[int, float] = field(default_factory=dict)
    # The hour of the run from which a sum of light says that it counts.
    sum_begins: int = 0
    missing_step: int | None = None
    written_as: datetime | None = None
    # What becomes of each index and each message, by the name of its file.
    spoilt: Callable[[str, bytes], bytes] = lambda _name, body: body
    requests: list[httpx.Request] = field(default_factory=list)

    def _values(self, param: str, step: int) -> Field:
        longitudes = (self.first_longitude + np.arange(1440) * 0.25 + 180) % 360 - 180
        latitude, longitude = LATITUDES[:, None], longitudes[None, :]
        if param == "2t":
            return temperature(latitude, longitude, step) + 273.15 + self.warmer
        if param == "ssrd":
            hours = STEP_HOURS[self.run.source]
            ends = range(0, step + 1, hours)
            means = [self.means.get(at, mean_light(self.run, at) * self.light) for at in ends]
            return np.full((721, 1440), sum(means) * hours * 3600)
        sign = 1 if param == "10u" else -1
        return sign * wind(latitude, longitude, step)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        at, source = self.run.starts_at, self.run.source
        name = request.url.path.rpartition("/")[2]
        folder = f"/{at:%Y%m%d}/{at:%H}z/{FOLDERS[source]}/0p25/{self.stream}/"
        step_name = name.removeprefix(f"{at:%Y%m%d%H}0000-").partition("h-")[0]
        if not request.url.path.endswith(folder + name) or int(step_name) == self.missing_step:
            return httpx.Response(404)
        step = int(step_name)
        assert step <= LAST_STEP[source]
        params = [param for param in _CODES if step or param != "ssrd"]
        # The first message of a file is one that the reader does not ask for.
        offset, lines, places = 100, [_line("tp", 0, 100)], {}
        for param in params:
            length = _LENGTH + (24 if param == "ssrd" else 0)
            lines.append(_line(param, offset, length))
            places[offset] = param
            offset += length
        if name.endswith(".index"):
            held = whole(self.spoilt(name, "\n".join(lines).encode()))
        else:
            start = int(request.headers["Range"].removeprefix("bytes=").partition("-")[0])
            param, values = places[start], self._values(places[start], step)
            body = message(
                param,
                self.written_as or at,
                step,
                values,
                self.first_longitude,
                self.sum_begins,
            )
            held = StoredObject(offset, ((start, self.spoilt(name, body)),))
        response = part_of(held, request)
        changed = self.changed - timedelta(minutes=LAST_STEP[source] - step)
        response.headers["Last-Modified"] = format_datetime(changed, usegmt=True)
        return response
