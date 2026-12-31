import numpy as np

from .models import WeatherNextBox, WeatherNextRenewal
from .point_history import WeatherPoint
from .reading.child import ReadRun
from .reading.content import RenewalSlice
from .reading.light import RefusedLightError, screen
from .reading.weathernext_files import BOX_SHAPE, HOURS, box_cell, renewal_points
from .runs import Run, Source, weathernext_arrival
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
    arrival = weathernext_arrival(Run(Source.WEATHERNEXT, box.starts_at), box.published_at)
    return ReadRun(
        arrival,
        box.first_seen_at,
        0,
        {
            "points": [point for point, keep in zip(cells, good, strict=True) if keep],
            "hours_end_utc": list(range(1, HOURS + 1)),
            "shape": list(values.shape),
            "per_unit": 1,
        }
        | ({"refused_points": int((~good).sum())} if not good.all() else {})
        | ({"written_at": box.published_at.isoformat()} if arrival != box.published_at else {}),
        packed(values, 1),
    )


def cut_renewal(
    run: Run,
    stored: WeatherNextRenewal,
    points: list[WeatherPoint],
) -> ReadRun | None:
    content = renewal_points(
        RenewalSlice(tuple(stored.versions), bytes(stored.content)),
        stored.day,
        points,
        stored.published_at,
    )
    try:
        clean = screen(run, content, day=stored.day)
    except RefusedLightError:
        return None
    layout = dict(clean.layout)
    layout.pop("refused_light", None)
    return ReadRun(
        stored.published_at,
        stored.first_seen_at,
        0,
        layout | {"shape": list(clean.values.shape), "per_unit": 1},
        packed(clean.values, 1),
    )
