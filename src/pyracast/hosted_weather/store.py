from typing import Literal

from django.db import IntegrityError, transaction

from pyracast.db import violated_constraint
from pyracast.openmeteo.series import ModelSeries, Point

from .models import RUN_UNIQUE, HostedRun
from .plan import HistoryItem
from .rows import SeriesMismatchError as SeriesMismatch
from .rows import row_sha256, row_values

__all__ = ["SeriesMismatch", "store_series"]


def store_series(
    item: HistoryItem, series: ModelSeries, point: Point, *, version: int = 1
) -> Literal["stored", "held"]:
    values = row_values(item, series)
    if point != Point(float(values["latitude"]), float(values["longitude"])):
        raise SeriesMismatch("The hourly series was requested at a different point.")
    digest = row_sha256(values)
    try:
        with transaction.atomic():
            HostedRun.objects.create(**values, sha256=digest, version=version)
    except IntegrityError as error:
        if violated_constraint(error) != RUN_UNIQUE:
            raise
        return "held"
    return "stored"
