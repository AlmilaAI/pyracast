from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from itertools import product

import httpx
import numpy as np
import numpy.typing as npt

from pyracast.background.deadlines import HTTP_BODY_SECONDS

from ..client import OpenMeteoError
from ..series import HOUR, VARIABLES, Model, Point, Variable
from .cells import Cell, NativeGrid, RegularGrid, Site, read_site
from .child import HELD_UNUSABLE, NOT_READY
from .hours import HOUR_SECONDS, hourly_light, hourly_state
from .objects import (
    MAX_PART_BYTES,
    Limits,
    ObjectMissingError,
    SharedObjects,
    StoredArray,
    StoreObjects,
    unreadable,
)
from .sun import Floats, Seconds, diffuse_from_global, direct_normal

# Temperature falls by 6.5 degrees per kilometre between the cell's height and the site's.
LAPSE_PER_METRE = np.float32(0.0065)
SIDE_BY_SIDE = 10
BATCH_STREAMS = 64
# The reader of many runs of one point has the reader of live runs beside it in one container. More
# streams for its runs together made it no faster and took twice the processor time.
MANY_RUNS_STREAMS = 24
_BATCH_LIMITS = Limits(
    requests=10_000,
    bytes=64 * 1024 * 1024,
    part_bytes=MAX_PART_BYTES,
    seconds=HTTP_BODY_SECONDS,
    stalled_after_seconds=3,
)
_CLOUDS = (
    Variable.CLOUD_COVER,
    Variable.CLOUD_COVER_LOW,
    Variable.CLOUD_COVER_MID,
    Variable.CLOUD_COVER_HIGH,
)
_STATES = ("wind_u_component_10m", "wind_v_component_10m", "temperature_2m", *_CLOUDS)
# Wide of what the models give: the store holds a few hours of light slightly below zero.
_LIGHT_LIMITS = (-50, 1500)
_STATE_LIMITS: Mapping[str, tuple[int, int]] = {
    "wind_u_component_10m": (-150, 150),
    "wind_v_component_10m": (-150, 150),
    "temperature_2m": (-100, 70),
    **{name: (-1, 101) for name in _CLOUDS},
}
_DECIMALS = {"W/m²": 1, "°C": 1, "m/s": 2, "%": 0}


@dataclass(frozen=True, slots=True)
class Place:
    site: Site
    cell: Cell


def _attempt[Value](read: Callable[[], Value]) -> Value | OpenMeteoError:
    try:
        return read()
    except ObjectMissingError:
        return _not_ready()
    except OpenMeteoError as error:
        return error


@dataclass(frozen=True, slots=True)
class _Light:
    total: Floats
    direct: Floats
    diffuse: Floats


@dataclass(frozen=True, slots=True)
class _Domain:
    name: str
    grid: RegularGrid | NativeGrid
    step: timedelta
    light_names: tuple[str, ...]
    light: Callable[[_Reading], _Light]
    heights: str = ""

    @property
    def heights_path(self) -> str:
        return f"data/{self.heights or self.name}/static/HSURF.om"

    @property
    def step_seconds(self) -> int:
        return int(self.step.total_seconds())

    def path(self, run: datetime, file: str) -> str:
        return f"data_run/{self.name}/{run:%Y/%m/%d/%H%M}Z/{file}"


@dataclass(frozen=True, slots=True)
class _Reading:
    """The model's own steps at one cell, from the run on."""

    domain: _Domain
    run: datetime
    count: int
    cell: Cell
    steps: Mapping[str, Floats]

    @property
    def stamps(self) -> Seconds:
        return int(self.run.timestamp()) + np.arange(self.count) * HOUR_SECONDS

    def state(self, name: str, scale: int) -> Floats:
        steps = self.steps[name]
        if self.domain.step == HOUR:
            return steps[: self.count]
        return hourly_state(steps, self.domain.step_seconds, self.count, scale)


def _light_from_beam_and_diffuse(reading: _Reading) -> _Light:
    direct = np.maximum(reading.state("direct_radiation", 1), 0)
    diffuse = np.maximum(reading.state("diffuse_radiation", 1), 0)
    return _Light(direct + diffuse, direct, diffuse)


def _light_from_global_and_diffuse(reading: _Reading) -> _Light:
    total = reading.state("shortwave_radiation", 1)
    diffuse = np.maximum(reading.state("diffuse_radiation", 1), 0)
    return _Light(np.maximum(total, 0), np.maximum(total - diffuse, 0), diffuse)


def _light_from_global(reading: _Reading) -> _Light:
    cell = reading.cell
    total = hourly_light(
        reading.steps["shortwave_radiation"],
        reading.domain.step_seconds,
        reading.count,
        int(reading.run.timestamp()),
        cell.latitude,
        cell.longitude,
    )
    diffuse = diffuse_from_global(total, reading.stamps, cell.latitude, cell.longitude)
    return _Light(total, np.maximum(total - diffuse, 0), diffuse)


_QUARTER_DEGREE = RegularGrid(1440, 721, np.float32(-90), np.float32(0.25), np.float32(0.25))
_GFS_STEP = np.float32(0.11714935)
_DOMAINS = {
    Model.ICON_GLOBAL: _Domain(
        "dwd_icon_global_native",
        NativeGrid("data/dwd_icon_global_native/static/grid.bin", 2_949_120, 1111),
        HOUR,
        ("direct_radiation", "diffuse_radiation"),
        _light_from_beam_and_diffuse,
    ),
    Model.GFS_GLOBAL: _Domain(
        "ncep_gfs013",
        RegularGrid(
            3072, 1536, -_GFS_STEP * np.float32(1535) / 2, _GFS_STEP, np.float32(360 / 3072)
        ),
        HOUR,
        ("shortwave_radiation", "diffuse_radiation"),
        _light_from_global_and_diffuse,
    ),
    Model.ECMWF_IFS025: _Domain(
        "ecmwf_ifs025",
        _QUARTER_DEGREE,
        3 * HOUR,
        ("shortwave_radiation",),
        _light_from_global,
    ),
    Model.ECMWF_AIFS025_SINGLE: _Domain(
        "ecmwf_aifs025_single",
        _QUARTER_DEGREE,
        6 * HOUR,
        ("shortwave_radiation",),
        _light_from_global,
        heights="ecmwf_ifs025",
    ),
}


def _not_ready() -> OpenMeteoError:
    return OpenMeteoError(NOT_READY, retryable=True)


type PointAnswer = dict[str, object] | OpenMeteoError


@dataclass(frozen=True, slots=True)
class HeldCells:
    """The steps that `child.HeldSteps` sends along with an order."""

    row: int
    column: int
    steps: Mapping[str, list[list[list[float]]]]

    def at(self, name: str, cell: Cell, count: int) -> Floats:
        if name not in self.steps:
            return np.full(count, np.nan, dtype=np.float32)
        around = np.array(self.steps[name], dtype=np.float32)
        row, column = cell.row - self.row, cell.column - self.column
        rows, columns, held = around.shape
        if not (0 <= row < rows and 0 <= column < columns) or held < count:
            raise unreadable()
        steps: Floats = around[row, column, :count]
        return steps


@dataclass(frozen=True, slots=True)
class RunOrder:
    model: Model
    points: tuple[Point, ...]
    run: datetime
    hours: int
    held: HeldCells | None = None


def read_named_runs(
    client: httpx.Client, model: Model, points: Sequence[Point], run: datetime, hours: int
) -> list[PointAnswer]:
    return _read_alone(client, RunOrder(model, tuple(points), run, hours))


def _read_alone(client: httpx.Client, order: RunOrder) -> list[PointAnswer]:
    batch = len(order.points) > 1
    objects = SharedObjects(client, _BATCH_LIMITS) if batch else StoreObjects(client)
    pool = ThreadPoolExecutor(BATCH_STREAMS if batch else SIDE_BY_SIDE)
    try:
        return _read_run(objects, pool, order)
    finally:
        pool.shutdown(cancel_futures=True)


def read_orders(
    client: httpx.Client, orders: Sequence[RunOrder]
) -> list[list[PointAnswer] | OpenMeteoError]:
    """Each run has its own answer; the ground and the grid that runs share are read once."""
    if len(orders) == 1:
        (only,) = orders
        return [_attempt(lambda: _read_alone(client, only))]
    objects = SharedObjects(client, _BATCH_LIMITS)
    # A run waits for its parts and no part waits for a run, so the two need separate threads.
    parts = ThreadPoolExecutor(MANY_RUNS_STREAMS)
    runs = ThreadPoolExecutor(len(orders))
    try:
        return list(
            runs.map(lambda order: _attempt(lambda: _read_run(objects, parts, order)), orders)
        )
    finally:
        runs.shutdown(cancel_futures=True)
        parts.shutdown(cancel_futures=True)


def _read_run(objects: StoreObjects, pool: Executor, order: RunOrder) -> list[PointAnswer]:
    model, points, run, hours = order.model, order.points, order.run, order.hours
    domain = _DOMAINS[model]
    names = (*domain.light_names, *_STATES)
    if held := order.held:
        count = _last_step(domain, hours) + 3

        def answer_held(point: Point) -> dict[str, object]:
            place = read_place(objects, model, point)
            try:
                steps = {name: held.at(name, place.cell, count) for name in names}
                return run_answer(model, run, hours, place, steps)
            except OpenMeteoError as error:
                raise OpenMeteoError(HELD_UNUSABLE, retryable=True) from error

        return [_attempt(partial(answer_held, point)) for point in points]
    try:
        _require_complete(objects, domain, run)
        opening = {
            name: pool.submit(_open_field, objects, domain, run, hours, name) for name in names
        }
        locating = pool.map(
            lambda point: _attempt(lambda: read_place(objects, model, point)), points
        )
        files = {name: waiting.result() for name, waiting in opening.items()}
        places = list(locating)
        cells = {
            (place.cell.row, place.cell.column): place.cell
            for place in places
            if isinstance(place, Place)
        }
        jobs = list(product(cells, names))
        values = dict(
            zip(
                jobs,
                pool.map(lambda job: _attempt(lambda: files[job[1]].at(cells[job[0]])), jobs),
                strict=True,
            )
        )
    except ObjectMissingError:
        raise _not_ready() from None

    def answer(place: Place | OpenMeteoError) -> PointAnswer:
        if isinstance(place, OpenMeteoError):
            return place
        at = (place.cell.row, place.cell.column)
        series = {}
        for name in names:
            held = values[at, name]
            if isinstance(held, OpenMeteoError):
                return held
            series[name] = held
        return _attempt(lambda: run_answer(model, run, hours, place, series))

    return [answer(place) for place in places]


def _open_field(
    objects: StoreObjects, domain: _Domain, run: datetime, hours: int, name: str
) -> _Field:
    array = StoredArray(objects, domain.path(run, f"{name}.om"), domain.grid.shape)
    return _field(array, domain, run, hours)


def read_place(objects: StoreObjects, model: Model, point: Point) -> Place:
    domain = _DOMAINS[model]
    site = read_site(objects, point.latitude, point.longitude)
    return Place(site, domain.grid.cell(objects, domain.heights_path, site))


def run_answer(
    model: Model, run: datetime, hours: int, place: Place, series: Mapping[str, Floats]
) -> dict[str, object]:
    """The service's answer from the model's own steps, which start at the run."""
    site, cell = place.site, place.cell
    for name, held in series.items():
        low, high = _STATE_LIMITS.get(name, _LIGHT_LIMITS)
        if (held < low).any() or (held > high).any():
            raise unreadable()
    reading = _Reading(_DOMAINS[model], run, hours, cell, series)
    values = _values(reading, site)
    units = {str(name): name.unit for name in VARIABLES}
    columns = {str(name): _column(values[name], _DECIMALS[name.unit]) for name in VARIABLES}
    times = np.datetime_as_string(reading.stamps.astype("datetime64[s]"), unit="m").tolist()
    return {
        "latitude": _printed(cell.latitude),
        "longitude": _printed(cell.longitude),
        "elevation": _printed(site.height_m),
        "utc_offset_seconds": 0,
        "hourly_units": {"time": "iso8601", **units},
        "hourly": {"time": times, **columns},
    }


def _require_complete(objects: StoreObjects, domain: _Domain, run: datetime) -> None:
    # The store writes this description last, after every variable of the run.
    description = objects.document(domain.path(run, "meta.json"))
    if not isinstance(description, dict) or description.get("reference_time") != (
        f"{run:%Y-%m-%dT%H:%M:%SZ}"
    ):
        raise unreadable()


@dataclass(frozen=True, slots=True)
class _Field:
    array: StoredArray
    first: int
    end: int
    positions: npt.NDArray[np.int64]
    held: npt.NDArray[np.bool_]

    def at(self, cell: Cell) -> Floats:
        series = self.array.read(cell.row, cell.column, slice(self.first, self.end))
        steps = np.full(len(self.held), np.nan, dtype=np.float32)
        steps[self.held] = series[self.positions]
        return steps


def _last_step(domain: _Domain, hours: int) -> int:
    return -(-(hours - 1) * HOUR_SECONDS // domain.step_seconds)


def _field(array: StoredArray, domain: _Domain, run: datetime, count: int) -> _Field:
    """The steps from the run on, two past the last hour where the file has them."""
    start = int(run.timestamp())
    last = _last_step(domain, count)
    wanted = start + np.arange(last + 3) * domain.step_seconds
    times = array.times()
    if array.reference_time() != start or array.shape[2:] != times.shape:
        raise unreadable()
    positions = np.searchsorted(times, wanted)
    held = times[np.minimum(positions, len(times) - 1)] == wanted
    if not held[1 : last + 1].all():
        raise _not_ready()
    first, end = int(positions[held][0]), int(positions[held][-1]) + 1
    return _Field(array, first, end, positions[held] - first, held)


def _values(reading: _Reading, site: Site) -> dict[Variable, Floats]:
    cell = reading.cell
    light = reading.domain.light(reading)
    eastward = reading.state("wind_u_component_10m", 10)
    northward = reading.state("wind_v_component_10m", 10)
    above_site = np.nan_to_num(cell.height_m - site.height_m)
    temperature = reading.state("temperature_2m", 20) + above_site * LAPSE_PER_METRE
    return {
        Variable.SHORTWAVE_RADIATION: light.total,
        Variable.DIRECT_RADIATION: light.direct,
        Variable.DIFFUSE_RADIATION: light.diffuse,
        Variable.DIRECT_NORMAL_IRRADIANCE: direct_normal(
            light.direct, reading.stamps, cell.latitude, cell.longitude
        ),
        Variable.TEMPERATURE_2M: temperature,
        Variable.WIND_SPEED_10M: np.sqrt(eastward**2 + northward**2),
        **{name: np.clip(reading.state(name, 1), 0, 100) for name in _CLOUDS},
    }


def _printed(value: np.float32) -> float:
    return float(str(value))


def _column(values: Floats, decimals: int) -> list[float | None]:
    scale = 10**decimals
    column: list[float | None] = []
    for value in values * np.float32(scale):
        whole = np.floor(abs(float(value)) + 0.5) if np.isfinite(value) else None
        column.append(None if whole is None else float(np.copysign(whole, value)) / scale + 0.0)
    return column
