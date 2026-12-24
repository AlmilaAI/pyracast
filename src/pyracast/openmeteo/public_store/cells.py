from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from .objects import StoredArray, StoreObjects, unreadable

type Floats = npt.NDArray[np.float32]

WEST = np.float32(-180)
EARTH_RADIUS_KM = 6371.229
SEA_HEIGHT = -999
# A surface that is land but has no stated height.
LAND_WITHOUT_HEIGHT = 9999
HEIGHT_GAP_ACCEPTED_M = 100
# A cell one kilometre farther away must match the site's height 30 metres better.
METRES_PER_KM = 30
WORST_SCORE = 1500
KM_PER_DEGREE = 111
REGULAR_REACH_KM = 50

NATIVE_REACH_KM = 20
NATIVE_CANDIDATES = 10
_NATIVE_POINT = np.dtype([("position", "<f4", 3), ("cell", "<u4")])
_NATIVE_HEADER_BYTES = 64
_NATIVE_BAND_BYTES = 16


@dataclass(frozen=True, slots=True)
class Cell:
    latitude: np.float32
    longitude: np.float32
    height_m: np.float32
    row: int
    column: int


@dataclass(frozen=True, slots=True)
class RegularGrid:
    columns: int
    rows: int
    south: np.float32
    latitude_step: np.float32
    longitude_step: np.float32

    @property
    def shape(self) -> tuple[int, int]:
        return self.rows, self.columns

    def cell(self, objects: StoreObjects, heights: str, site: Site) -> Cell:
        row = _nearest(site.latitude - self.south, self.latitude_step)
        column = _nearest(site.longitude - WEST, self.longitude_step) % self.columns
        rows = np.arange(max(row - 1, 0), min(row + 2, self.rows))
        columns = np.arange(max(column - 1, 0), min(column + 2, self.columns))
        around = StoredArray(objects, heights, self.shape).read(
            slice(int(rows[0]), int(rows[-1]) + 1), slice(int(columns[0]), int(columns[-1]) + 1)
        )
        centre = around[row - rows[0], column - columns[0]]
        latitudes = self.south + rows.astype(np.float32) * self.latitude_step
        longitudes = WEST + columns.astype(np.float32) * self.longitude_step
        kilometres = (
            np.sqrt(
                (latitudes[:, None] - site.latitude) ** 2 + (longitudes[None] - site.longitude) ** 2
            )
            * KM_PER_DEGREE
        )
        scores = np.where(kilometres < REGULAR_REACH_KM, _scores(around, kilometres, site), np.inf)
        best = int(np.argmin(scores))
        gap = abs(centre - site.height_m)
        if gap > HEIGHT_GAP_ACCEPTED_M and scores.flat[best] < min(gap, WORST_SCORE):
            row = int(rows[best // len(columns)])
            column = int(columns[best % len(columns)])
            centre = around.flat[best]
        return Cell(
            self.south + np.float32(row) * self.latitude_step,
            WEST + np.float32(column) * self.longitude_step,
            _height(centre),
            row,
            column,
        )


@dataclass(frozen=True, slots=True)
class NativeGrid:
    """A grid of triangles, listed in bands of equal latitude and columns of equal longitude."""

    path: str
    cells: int
    bands: int

    @property
    def shape(self) -> tuple[int, int]:
        return 1, self.cells

    def cell(self, objects: StoreObjects, heights: str, site: Site) -> Cell:
        points = self._around(objects, site)
        surface = StoredArray(objects, heights, self.shape)

        def height(cell: np.uint32) -> np.float32:
            return np.float32(surface.read(0, slice(int(cell), int(cell) + 1)).item())

        chosen, chosen_height = points[0], height(points[0]["cell"])
        if not (
            chosen_height > SEA_HEIGHT
            and abs(chosen_height - site.height_m) <= HEIGHT_GAP_ACCEPTED_M
        ):
            candidates = np.array(
                [chosen_height, *(height(point["cell"]) for point in points[1:])], dtype=np.float32
            )
            scores = _scores(candidates, _chord(points, site) * np.float32(EARTH_RADIUS_KM), site)
            best = int(np.lexsort((points["cell"], scores))[0])
            if scores[best] <= WORST_SCORE:
                chosen, chosen_height = points[best], candidates[best]
        x, y, z = chosen["position"].astype(np.float64)
        return Cell(
            np.float32(np.degrees(np.arctan2(z, np.hypot(x, y)))),
            np.float32(np.degrees(np.arctan2(y, x))),
            _height(chosen_height),
            0,
            int(chosen["cell"]),
        )

    def _around(self, objects: StoreObjects, site: Site) -> npt.NDArray[np.void]:
        directory = _NATIVE_HEADER_BYTES + self.bands * _NATIVE_BAND_BYTES
        head = objects.part(self.path, 0, directory)
        version, cells, bands, first, stored, buckets = np.frombuffer(head, "<u4", 6, 8)
        if (head[:8], version, cells, bands, first, stored) != (
            b"LATBAND1",
            1,
            self.cells,
            self.bands,
            0,
            self.bands,
        ):
            raise unreadable()
        table = np.frombuffer(head, "<u4", offset=_NATIVE_HEADER_BYTES).reshape(-1, 4).astype(int)
        band = int((float(site.latitude) + 90) * self.bands / 180)
        # Two bands on each side reach 32 kilometres.
        south, north = table[max(band - 2, 0)], table[min(band + 2, self.bands - 1)]
        start, end = south[3], north[3] + north[2]
        offsets = np.frombuffer(
            objects.part(self.path, int(directory + 4 * start), int(4 * (end - start + 1))), "<u4"
        ).astype(int)
        listed = -(-(directory + 4 * (int(buckets) + 1)) // 16) * 16
        size = _NATIVE_POINT.itemsize
        points = np.frombuffer(
            objects.part(
                self.path, int(listed + size * offsets[0]), int(size * (offsets[-1] - offsets[0]))
            ),
            _NATIVE_POINT,
        )
        distance = _chord(points, site)
        order = np.lexsort((points["cell"], distance))[:NATIVE_CANDIDATES]
        reach = _chord_of(NATIVE_REACH_KM * 1.5)
        near = points[order[distance[order] <= reach]]
        if not len(near) or _chord(near[:1], site)[0] > _chord_of(NATIVE_REACH_KM):
            raise unreadable()
        return near


@dataclass(frozen=True, slots=True)
class Site:
    latitude: np.float32
    longitude: np.float32
    height_m: np.float32


def read_site(objects: StoreObjects, latitude: float, longitude: float) -> Site:
    """The point with its ground height from the 90 metre terrain model."""
    lat, lon = np.float32(latitude), np.float32(longitude)
    degree = int(np.floor(lat))
    row = int(lat * np.float32(1200) + np.float32(90 * 1200)) % 1200
    columns = _terrain_columns(degree)
    column = int((lon + np.float32(180)) * np.float32(columns))
    heights = StoredArray(
        objects, f"data/copernicus_dem90/static/lat_{degree}.om", (1200, 360 * columns)
    )
    ground = heights.read(slice(row, row + 1), slice(column, column + 1)).item()
    return Site(lat, lon, np.float32(ground))


def _terrain_columns(degree: int) -> int:
    distance = degree if degree >= 0 else -degree - 1
    limits = ((50, 1200), (60, 800), (70, 600), (80, 400), (85, 240))
    return next((columns for limit, columns in limits if distance < limit), 120)


def _nearest(distance: np.float32, step: np.float32) -> int:
    return int(np.floor(float(distance / step) + 0.5))


def _height(stored: np.float32) -> np.float32:
    if np.isnan(stored):
        raise unreadable()
    if stored <= SEA_HEIGHT:
        return np.float32(0)
    return np.float32(np.nan) if stored >= LAND_WITHOUT_HEIGHT else stored


def _scores(heights: Floats, kilometres: Floats, site: Site) -> Floats:
    gaps = np.where(heights >= LAND_WITHOUT_HEIGHT, 0, abs(heights - site.height_m))
    scores: Floats = np.where(
        np.isfinite(heights) & (heights > SEA_HEIGHT), gaps + kilometres * METRES_PER_KM, np.inf
    )
    return scores


def _chord(points: npt.NDArray[np.void], site: Site) -> Floats:
    latitude, longitude = np.radians(float(site.latitude)), np.radians(float(site.longitude))
    direction = np.array(
        [
            np.cos(latitude) * np.cos(longitude),
            np.cos(latitude) * np.sin(longitude),
            np.sin(latitude),
        ],
        dtype=np.float32,
    )
    distances: Floats = np.sqrt(((points["position"] - direction) ** 2).sum(axis=1))
    return distances


def _chord_of(kilometres: float) -> float:
    return 2 * float(np.sin(kilometres / EARTH_RADIUS_KM / 2))
