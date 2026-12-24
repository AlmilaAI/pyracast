"""Total and direct light of the Met Office's global model, from its open NetCDF files."""

import io
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import numpy as np
import numpy.typing as npt
import pyfive  # type: ignore[import-untyped]

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.objects import (
    ObjectMissingError,
    StoreObjects,
    unreadable,
)

from ..runs import Run
from .content import Content, LateRunError, axis

# What the files are called, and the field inside.
FIELDS = {
    "total": (
        "radiation_flux_in_shortwave_total_downward_at_surface",
        "surface_downwelling_shortwave_flux_in_air",
    ),
    "direct": (
        "radiation_flux_in_shortwave_direct_downward_at_surface",
        "surface_direct_downwelling_shortwave_flux_in_air",
    ),
}
HOURS = range(3, 18)
STREAMS = 8
_PAGE = 16 * 1024
_GRID = (1920, 2560)
_LATITUDE_STEP, _LONGITUDE_STEP = 180 / 1920, 360 / 2560
_FIRST_LATITUDE, _FIRST_LONGITUDE = -90 + _LATITUDE_STEP / 2, -180 + _LONGITUDE_STEP / 2
# The box and the two cells around a place on its edge: 35.86 to 42.23 N, 25.66 to 45.35 E.
_ROWS, _COLUMNS = slice(1342, 1411), slice(1462, 1603)
# Measured against satellite light: until this run a value was the mean of the hour that begins
# at its stamp, from it on it is the light at the stamp itself. The files do not say so.
AT_THE_STAMP_FROM = datetime(2026, 1, 21, 12, tzinfo=UTC)


class _RemoteFile(io.RawIOBase):
    """An object as the file that the HDF5 reader expects, fetched by pages when they are read."""

    def __init__(self, objects: StoreObjects, path: str) -> None:
        self._objects, self._path = objects, path
        self._size, head = objects.opened(path, _PAGE)
        self._pages = {0: head}
        self._at = 0

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._at = offset + (0, self._at, self._size)[whence]
        return self._at

    def read(self, size: int = -1) -> bytes:
        start = max(self._at, 0)
        end = self._size if size < 0 else min(start + size, self._size)
        if end <= start:
            return b""
        first, last = start // _PAGE, (end - 1) // _PAGE
        absent = [page for page in range(first, last + 1) if page not in self._pages]
        if absent:
            low = absent[0] * _PAGE
            body = self._objects.part(
                self._path, low, min((absent[-1] + 1) * _PAGE, self._size) - low
            )
            for page in range(absent[0], absent[-1] + 1):
                self._pages[page] = body[page * _PAGE - low : (page + 1) * _PAGE - low]
        joined = b"".join(self._pages[page] for page in range(first, last + 1))
        self._at = end
        return joined[start - first * _PAGE : end - first * _PAGE]


def _path(run: Run, folder: str, hour: int, name: str) -> str:
    lead = run.hours_to(hour)
    at = run.starts_at + timedelta(hours=lead)
    return f"{folder}/{run.starts_at:%Y%m%dT%H00Z}/{at:%Y%m%dT%H00Z}-PT{lead:04}H00M-{name}.nc"


def _field(
    objects: StoreObjects, run: Run, path: str, hour: int, field: str
) -> tuple[npt.NDArray[np.float32], str]:
    remote = _RemoteFile(objects, path)
    try:
        held = pyfive.File(remote)
        light = held[field]
        said = (
            light.shape,
            light.attrs["units"],
            int(held["forecast_reference_time"][()]),
            int(held["time"][()]),
        )
        box = np.asarray(light[_ROWS, _COLUMNS], dtype=np.float32)
        corner = float(held["latitude"][_ROWS.start]), float(held["longitude"][_COLUMNS.start])
        version = bytes(held.attrs["um_version"]).decode()
    except OpenMeteoError, ObjectMissingError:
        raise
    except Exception as error:
        # Damaged bytes surface in the reader as nearly any exception.
        raise unreadable() from error
    stamp = run.starts_at + timedelta(hours=run.hours_to(hour))
    if said != (_GRID, b"W m-2", int(run.starts_at.timestamp()), int(stamp.timestamp())):
        raise unreadable()
    expected = (
        _FIRST_LATITUDE + _ROWS.start * _LATITUDE_STEP,
        _FIRST_LONGITUDE + _COLUMNS.start * _LONGITUDE_STEP,
    )
    if not np.allclose(corner, expected, atol=1e-3):
        raise unreadable()
    return box, version


def read_met_office(objects: StoreObjects, run: Run, folder: str, by: datetime) -> Content:
    wanted = [(hour, *names) for names in FIELDS.values() for hour in HOURS]

    def read(item: tuple[int, str, str]) -> tuple[npt.NDArray[np.float32], str]:
        hour, name, field = item
        return _field(objects, run, _path(run, folder, hour, name), hour, field)

    last = wanted.pop()
    # The last file first: it comes last, and a run that came too late is not worth the others.
    ending = read(last)
    if objects.newest_change and objects.newest_change > by:
        raise LateRunError(objects.newest_change)
    with ThreadPoolExecutor(STREAMS) as pool:
        parts = [*pool.map(read, wanted), ending]
    light = np.stack([box for box, _version in parts])
    rows, columns = light.shape[1:]
    return Content(
        light.reshape(len(FIELDS), len(HOURS), rows, columns),
        {
            "fields": list(FIELDS),
            "stamps_utc": list(HOURS),
            "latitudes": axis(_FIRST_LATITUDE + _ROWS.start * _LATITUDE_STEP, _LATITUDE_STEP, rows),
            "longitudes": axis(
                _FIRST_LONGITUDE + _COLUMNS.start * _LONGITUDE_STEP, _LONGITUDE_STEP, columns
            ),
            "light_is": "at_the_stamp"
            if run.starts_at >= AT_THE_STAMP_FROM
            else "mean_of_the_hour_from_the_stamp",
            "model_version": ending[1],
        },
        objects.newest_change,
    )
