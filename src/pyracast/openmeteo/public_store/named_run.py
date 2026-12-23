"""One named model run at one point from the provider's public store, as its Single Runs answer."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
import numpy as np

from ..client import OpenMeteoError
from ..series import HOUR, VARIABLES, Model, Point, Variable, stamp
from .cells import Cell, NativeGrid, RegularGrid, Site, read_site
from .hours import HOUR_SECONDS, hourly_light, hourly_state
from .objects import ObjectMissingError, StoredArray, StoreObjects, unreadable
from .sun import Floats, Seconds, diffuse_from_global, direct_normal

# Temperature falls by 6.5 degrees per kilometre between the cell's height and the site's.
LAPSE_PER_METRE = np.float32(0.0065)
_CLOUDS = (
    Variable.CLOUD_COVER,
    Variable.CLOUD_COVER_LOW,
    Variable.CLOUD_COVER_MID,
    Variable.CLOUD_COVER_HIGH,
)
_DECIMALS = {"W/m²": 1, "°C": 1, "m/s": 2, "%": 0}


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
    light: Callable[[_Reading], _Light]
    heights: str = ""

    @property
    def heights_path(self) -> str:
        return f"data/{self.heights or self.name}/static/HSURF.om"


@dataclass(frozen=True, slots=True)
class _Reading:
    objects: StoreObjects
    domain: _Domain
    run: datetime
    count: int
    cell: Cell

    @property
    def step_seconds(self) -> int:
        return int(self.domain.step.total_seconds())

    @property
    def stamps(self) -> Seconds:
        return int(self.run.timestamp()) + np.arange(self.count) * HOUR_SECONDS

    def stored(self, name: str) -> Floats:
        """The model's own steps from the run on, two past the last hour where it has them."""
        array = StoredArray(self.objects, f"{_folder(self.domain, self.run)}/{name}.om")
        start = int(self.run.timestamp())
        last = -(-(self.count - 1) * HOUR_SECONDS // self.step_seconds)
        wanted = start + np.arange(last + 3) * self.step_seconds
        times = array.times()
        if array.reference_time() != start or array.shape[2:] != times.shape:
            raise unreadable()
        positions = np.searchsorted(times, wanted)
        held = times[np.minimum(positions, len(times) - 1)] == wanted
        if not held[1 : last + 1].all():
            raise not_published()
        first, end = int(positions[held][0]), int(positions[held][-1]) + 1
        series = array.read(self.cell.row, self.cell.column, slice(first, end))
        values = np.full(len(wanted), np.nan, dtype=np.float32)
        values[held] = series[positions[held] - first]
        return values

    def state(self, name: str, scale: int) -> Floats:
        values = self.stored(name)
        if self.domain.step == HOUR:
            return values[: self.count]
        return hourly_state(values, self.step_seconds, self.count, scale)


def _folder(domain: _Domain, run: datetime) -> str:
    return f"data_run/{domain.name}/{run:%Y/%m/%d/%H%M}Z"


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
        reading.stored("shortwave_radiation"),
        reading.step_seconds,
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
        _light_from_beam_and_diffuse,
    ),
    Model.GFS_GLOBAL: _Domain(
        "ncep_gfs013",
        RegularGrid(
            3072, 1536, -_GFS_STEP * np.float32(1535) / 2, _GFS_STEP, np.float32(360 / 3072)
        ),
        HOUR,
        _light_from_global_and_diffuse,
    ),
    Model.ECMWF_IFS025: _Domain("ecmwf_ifs025", _QUARTER_DEGREE, 3 * HOUR, _light_from_global),
    Model.ECMWF_AIFS025_SINGLE: _Domain(
        "ecmwf_aifs025_single",
        _QUARTER_DEGREE,
        6 * HOUR,
        _light_from_global,
        heights="ecmwf_ifs025",
    ),
}


def not_published() -> OpenMeteoError:
    return OpenMeteoError("provider_run_unavailable", retryable=False)


def read_named_run(
    client: httpx.Client, model: Model, point: Point, run: datetime, hours: int
) -> dict[str, object]:
    """The answer of the Single Runs service for ``hours`` stamps from the run on."""
    objects = StoreObjects(client)
    domain = _DOMAINS[model]
    try:
        _require_complete(objects, domain, run)
        site = read_site(objects, point.latitude, point.longitude)
        cell = domain.grid.cell(objects, domain.heights_path, site)
        values = _values(_Reading(objects, domain, run, hours, cell), site)
    except ObjectMissingError:
        raise not_published() from None
    units = {str(name): name.unit for name in VARIABLES}
    columns = {str(name): _column(values[name], _DECIMALS[name.unit]) for name in VARIABLES}
    return {
        "latitude": _printed(cell.latitude),
        "longitude": _printed(cell.longitude),
        "elevation": _printed(site.height_m),
        "utc_offset_seconds": 0,
        "hourly_units": {"time": "iso8601", **units},
        "hourly": {"time": [stamp(run + index * HOUR) for index in range(hours)], **columns},
    }


def _require_complete(objects: StoreObjects, domain: _Domain, run: datetime) -> None:
    # The store writes this description last, after every variable of the run.
    description = objects.document(f"{_folder(domain, run)}/meta.json")
    if not isinstance(description, dict) or description.get("reference_time") != (
        f"{run:%Y-%m-%dT%H:%M:%SZ}"
    ):
        raise unreadable()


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
