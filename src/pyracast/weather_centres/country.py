"""How a run of ECMWF's models is kept over the country: the steps of the provider's public store,
as whole numbers from the south-west corner on."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

import numpy as np
import numpy.typing as npt

from pyracast.openmeteo.public_store.child import HeldSteps

from .reading.content import EAST, NORTH, SOUTH, WEST
from .runs import HOUR, Road, Source
from .values import Values, unpacked

type Floats = npt.NDArray[np.float32]

COUNTRY_SOURCES = (Source.IFS, Source.AIFS)
# Google keeps every run and the time at which each came.
COUNTRY_ROADS = {
    Road.GOOGLE: "https://storage.googleapis.com/ecmwf-open-data",
    Road.AWS: "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
}
CELL_DEGREES = 0.25
# A point may read a neighbour of its nearest cell, so there is one more cell on each side. Rows
# count from the south pole and columns from 180 degrees west.
FIRST_ROW = round((SOUTH + 90) / CELL_DEGREES) - 1
FIRST_COLUMN = round((WEST + 180) / CELL_DEGREES) - 1
ROWS = round((NORTH - SOUTH) / CELL_DEGREES) + 3
COLUMNS = round((EAST - WEST) / CELL_DEGREES) + 3


@dataclass(frozen=True, slots=True)
class Field:
    """A stored number is the value less `least`, times `scale`: the precision of the store."""

    name: str
    scale: int
    least: int
    most: int


# The store keeps the steps that the packing of the sums puts below zero.
LIGHT = Field("shortwave_radiation", 1, -50, 1500)
TEMPERATURE = Field("temperature_2m", 20, -100, 70)
EASTWARD = Field("wind_u_component_10m", 10, -150, 150)
NORTHWARD = Field("wind_v_component_10m", 10, -150, 150)
FIELDS = (LIGHT, TEMPERATURE, EASTWARD, NORTHWARD)


@dataclass(frozen=True, slots=True)
class Steps:
    length: timedelta
    # From the run on, two past the 72 hours of a named run: its hours are interpolated.
    count: int

    @property
    def hours(self) -> int:
        return self.length // HOUR


STEPS = {Source.IFS: Steps(3 * HOUR, 27), Source.AIFS: Steps(6 * HOUR, 15)}


def stored_numbers(values: Mapping[Field, Floats]) -> Values:
    """`values` of each field as steps, rows and columns."""
    return np.stack(
        [
            np.rint(values[field].astype(np.float64) * field.scale) - field.least * field.scale
            for field in FIELDS
        ]
    )


def in_country(latitude: float, longitude: float) -> bool:
    return SOUTH <= latitude <= NORTH and WEST <= longitude <= EAST


def steps_around(
    source: Source, road: Road, content: bytes, latitude: float, longitude: float
) -> HeldSteps:
    """The nearest cell and those around it, of which the reader chooses the point's own."""
    row = round((latitude + 90) / CELL_DEGREES) - FIRST_ROW - 1
    column = round((longitude + 180) / CELL_DEGREES) - FIRST_COLUMN - 1
    whole = unpacked(content, (len(FIELDS), STEPS[source].count, ROWS, COLUMNS), 1)
    around = np.moveaxis(whole[:, :, row : row + 3, column : column + 3], 1, -1)
    steps = {}
    for field, counts in zip(FIELDS, around, strict=True):
        values = (counts + field.least * field.scale).astype(np.float32) / np.float32(field.scale)
        if field == LIGHT:
            # A mean over the step before has no value at the run itself.
            values[..., 0] = np.nan
        steps[field.name] = values.tolist()
    host = urlsplit(COUNTRY_ROADS[road]).netloc
    return HeldSteps(FIRST_ROW + row, FIRST_COLUMN + column, steps, host)
