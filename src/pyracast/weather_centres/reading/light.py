from dataclasses import replace
from datetime import date
from typing import Any

import numpy as np

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.light import light_refusals, refusal_summary

from ..runs import Run, Source
from ..values import MISSING_LIGHT
from .content import LEAST_LIGHT, MOST_LIGHT, Content
from .weathernext_files import HOURS


class RefusedLightError(OpenMeteoError):
    def __init__(self, summary: tuple[int, str]) -> None:
        super().__init__("invalid_provider_schema", retryable=True)
        self.summary = summary


def _axis(spec: dict[str, Any]) -> np.ndarray:
    return float(spec["first"]) + float(spec["step"]) * np.arange(int(spec["count"]))


def screen(run: Run, content: Content, *, day: date | None = None) -> Content:
    values = content.values
    layout: dict[str, Any] = dict(content.layout)
    starts: np.ndarray
    midnight = run.starts_at.timestamp() + run.hours_to(0, day=day) * 3600
    if run.source == Source.CLOUD_LAYERS:
        reasons = np.where(((values >= 0) & (values <= 100)).all(axis=(1, 2)), "", "cloud_range")
    elif layout.get("light_is") == "at_the_stamp":
        reasons = np.full(values.shape[-2:], "")
    elif "points" in layout:
        coordinates = np.array(layout.get("cells", layout["points"]))
        if run.source == Source.ICON:
            starts, light = (
                run.starts_at.timestamp() + (np.array(layout["stamps"]) - 1) * 3600,
                values[:, 0],
            )
        else:
            starts, light = midnight + (np.array(layout["hours_end_utc"]) - 1) * 3600, values
        reasons = light_refusals(
            light, starts.astype(np.int64), coordinates[:, 0], coordinates[:, 1]
        )
    else:
        lat = _axis(layout["latitudes"])[:, None]
        lon = _axis(layout["longitudes"])[None, :]
        if run.source == Source.ENSEMBLE:
            starts, hours, light = np.array(layout["block_ends_utc"]) - 3, 3, values
        elif run.source == Source.MET_OFFICE:
            starts, hours, light = (
                np.array(layout["stamps_utc"]),
                1,
                values[0],
            )
        else:
            starts, hours, light = np.arange(HOURS), 1, values
        reasons = light_refusals(
            np.moveaxis(light, 0, -1),
            (midnight + starts * 3600).astype(np.int64),
            lat,
            lon,
            hours=hours,
            ensemble=run.source == Source.ENSEMBLE,
        )
    good = reasons == ""
    axes = tuple(range(1, values.ndim)) if "points" in layout else tuple(range(values.ndim - 2))
    good_storage = ((values >= LEAST_LIGHT) & (values <= MOST_LIGHT)).all(axis=axes)
    reasons = np.where(good & ~good_storage, "light_range", reasons)
    good &= good_storage
    if good.all():
        return replace(content, values=np.maximum(values, 0))
    summary = refusal_summary(reasons)
    # The older run that stands for the day meanwhile has all its light.
    renews_with_gaps = run.source == Source.MET_OFFICE and day is not None
    if renews_with_gaps or not good.any():
        raise RefusedLightError(summary)
    if "points" in layout:
        for key in ("points", "cells"):
            if key in layout:
                layout[key] = [value for value, keep in zip(layout[key], good, strict=True) if keep]
        values = values[good]
    else:
        values = np.where(good, values, MISSING_LIGHT)
    return replace(
        content, values=np.maximum(values, 0), layout=layout | {"refused_light": summary}
    )
