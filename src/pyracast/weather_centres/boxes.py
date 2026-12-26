import numpy as np

from .models import WeatherNextBox
from .point_history import WeatherPoint
from .reading.child import ReadRun
from .reading.weathernext_files import BOX_SHAPE, HOURS, box_cell
from .values import MISSING_LIGHT, packed, unpacked


def cut_box(box: WeatherNextBox, points: list[WeatherPoint]) -> ReadRun | None:
    cells = {point: cell for point in points if (cell := box_cell(*point)) is not None}
    if not cells:
        return None
    rows, columns = np.array(list(cells.values())).T
    values = unpacked(bytes(box.content), BOX_SHAPE, 1)[:, rows, columns].T
    good = (values != MISSING_LIGHT).all(axis=1)
    if not good.any():
        return None
    values = values[good]
    return ReadRun(
        box.published_at,
        box.first_seen_at,
        0,
        {
            "points": [point for point, keep in zip(cells, good, strict=True) if keep],
            "hours_end_utc": list(range(1, HOURS + 1)),
            "shape": list(values.shape),
            "per_unit": 1,
        }
        | ({"refused_points": int((~good).sum())} if not good.all() else {}),
        packed(values, 1),
    )
