"""`open-blend-v6`: the runs of two weather centres in the base, corrected by trees and a net."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from functools import cache
from typing import cast

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import BoolArray, DayForecast, FloatArray

from .base_record import BaseRecord
from .centre_base import CentreBase
from .centre_light import DAY_HOURS, CentreWeather
from .correction_file import SharedCorrection, packaged_correction
from .day_net import day_net
from .hourly_inputs import WEATHER_MODELS, weather_inputs
from .version import NewBaseDiagnostics, base_forecast, plant_inputs, with_misses

type Hours = npt.NDArray[np.intp]

OPEN_BLEND_V6 = "open-blend-v6"
TREES_NAME = "open_blend_v6_trees.npz"
TREES_SHA256 = "5f5e08a65be54edd65a91efba2f58e0378b22d29a2881dd05872f278ca954d86"
CENTRE_MODEL = "centres"
CLOUD_LAYERS = ("low", "mid", "high")


class WithheldError(ValueError):
    """The version does not answer for the day; the reason goes into the log."""


@cache
def centre_trees() -> SharedCorrection:
    return packaged_correction(TREES_NAME, TREES_SHA256)


def _net_only_inputs(record: BaseRecord, centre: CentreWeather, day: int) -> dict[str, FloatArray]:
    """Power and light of each weather model and the clouds, at the hours of the day."""
    world = record.world
    target = world.day_index == day
    count, cap_mw = int(target.sum()), world.cap_mw[target]
    out: dict[str, FloatArray] = {}
    for name, member in WEATHER_MODELS.items():
        run, level = record.weather.get(member), record.base.level(member)
        absent = np.full(count, np.nan)
        out[f"{name}_dni"] = absent if run is None else run.dni[target]
        out[f"{name}_dhi"] = absent if run is None else run.dhi[target]
        if run is None or level is None:
            out[f"{name}_power"] = absent
        else:
            power = record.chains[member].power_mw[target] * level[day]
            out[f"{name}_power"] = np.minimum(power, cap_mw[:, None]).mean(axis=1) / cap_mw
    clouds = centre.clouds.get(world.days[day], np.full((len(CLOUD_LAYERS), DAY_HOURS), np.nan))
    hours = _utc_hours(record, day)
    return out | {
        f"cloud_{layer}": cover[hours] for layer, cover in zip(CLOUD_LAYERS, clouds, strict=True)
    }


def _utc_hours(record: BaseRecord, day: int) -> Hours:
    starts = record.world.starts[record.world.day_index == day]
    hours: Hours = (starts.astype("datetime64[h]").astype(np.int64) % DAY_HOURS).astype(np.intp)
    return hours


def _misses(
    base: FloatArray, inputs: Mapping[str, FloatArray], hours: Hours, light: BoolArray
) -> FloatArray:
    """The mean of what trees and net expect the base to miss, as a share of the cap; NaN where
    the base stays. Each is held between zero and the cap by itself."""
    trees, net = centre_trees(), day_net()
    sun = next(rule for rule in trees.inputs if rule.name == "sun")
    asked = light & (inputs["sun"].astype(np.float32) >= sun.low) & np.isfinite(inputs["kb"])
    if not asked.any():
        raise WithheldError("no_hour_to_answer_for")
    by_light = {name: values[light] for name, values in inputs.items()}
    # The net is asked for everything that the trees are, inside the same limits.
    if outside := net.outside(by_light, asked[light]):
        raise WithheldError(f"outside_what_was_learnt:{'+'.join(outside)}")
    at_asked = {name: values[asked] for name, values in inputs.items()}
    by_trees = np.mean([trees.share(model, at_asked) for model in trees.models], axis=0)
    by_net = net.share(by_light, hours[light], asked[light])[asked[light]]
    known = base[asked]
    misses = np.full(len(base), np.nan)
    misses[asked] = np.mean(
        [np.clip(known + miss, 0, 1) - known for miss in (by_trees, by_net)], axis=0
    )
    return misses


def open_blend_v6(record: BaseRecord, centre: CentreWeather, day: date) -> DayForecast:
    """The base of `open-blend-v5` with the weather centres' runs beside the weather models, and
    the mean of what decision trees and a net, learnt from other solar plants, make of it."""
    world = record.world
    index = world.days.index(day)
    centres = CentreBase(record, centre, day_net().direct_share)
    if not centres.held_on(index):
        raise WithheldError("no_run_of_a_weather_centre")
    base = base_forecast(record, day, centres.base)
    if base.status != "issued":
        raise WithheldError(base.status)

    target = world.day_index == index
    cap_mw = world.cap_mw[target]
    base_mw = np.array([hour.power_mw for hour in base.hours], np.float64)
    weather = weather_inputs(record.site, world.starts, record.weather)
    past_mw = centres.base.past_mw(index, index)
    inputs = {
        **plant_inputs(record, weather, index, base_mw, past_mw),
        **_net_only_inputs(record, centre, index),
        "ens_spread": centres.spread[target],
    }
    light, hours = world.daylight[target], _utc_hours(record, index)
    misses = _misses(base_mw / cap_mw, inputs, hours, light)
    named = replace(
        base, diagnostics=replace(cast(NewBaseDiagnostics, base.diagnostics), model=CENTRE_MODEL)
    )
    return with_misses(named, misses * cap_mw, record)
