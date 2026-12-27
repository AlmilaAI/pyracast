"""The one figure shown beside the forecast of a day with an outage, for page, mail and file."""

import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from math import isclose
from typing import Any, cast

from pyracast.background.failures import log_failure
from pyracast.forecast_method.contract import DatedFacts, PlantFacts, Site
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import PartialOutage, capacity_timeline
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.local_time import local_day_bounds
from pyracast.plants.incident_forecasts import KnownOutages
from pyracast.plants.issued_forecasts import capacity_for_source
from pyracast.plants.layout import dated_layouts, method_cap_mw
from pyracast.plants.method_outlook import issued_day, stops_laid_on
from pyracast.plants.models import MethodIssue, MethodIssueVersion, PlantConfiguration
from pyracast.plants.numerics import PowerInterval
from pyracast.stored_data import decoding

from .part_out import DayWithoutLosses, limits_mw, parts_in_service
from .payloads import power_payload, quarter_figures

logger = logging.getLogger(__name__)

# A full stop as its record says it, and a loss of a part of the plant as the forecast counted it.
type Outage = IncidentEvidence | PartialOutage

_KEPT_KEYS = ("factor", "model_version", "configuration", "provenance")


class Assumption(StrEnum):
    OUTAGE_OVER = "outage_over"
    OUTAGE_GOES_ON = "outage_goes_on"
    NO_OUTAGE = "no_outage"


@dataclass(frozen=True, slots=True)
class OtherFigure:
    assumption: Assumption
    result: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"assumption": self.assumption.value, "result": self.result}


def _covers(outage: Outage, start: datetime, end: datetime) -> bool:
    return outage.starts_at < end and (outage.ends_at is None or outage.ends_at > start)


def assumed_instead(
    outages: Sequence[Outage], start: datetime, end: datetime, now: datetime
) -> Iterator[tuple[Assumption, tuple[Outage, ...]]]:
    """What a reader of the day from `start` to `end` may have to reckon with besides the forecast,
    the likeliest first, and the outages it leaves: one without an end is over, else one that should
    end goes on, else none comes. The first two are nobody's question once the day has passed."""
    if now < end:
        running = [row for row in outages if row.starts_at <= now and _covers(row, now, end)]
        if open_ended := [row for row in running if row.ends_at is None]:
            yield Assumption.OUTAGE_OVER, tuple(r for r in outages if r not in open_ended)
        elif ending := [row for row in running if row.ends_at is not None and row.ends_at < end]:
            yield (
                Assumption.OUTAGE_GOES_ON,
                tuple(replace(row, ends_at=None) if row in ending else row for row in outages),
            )
    if any(_covers(row, start, end) for row in outages):
        yield Assumption.NO_OUTAGE, ()


def _with_losses(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    day: DayWithoutLosses,
    losses: tuple[PartialOutage, ...],
    stored: Mapping[str, Any],
    stored_steps: tuple[PowerInterval, ...],
) -> tuple[Mapping[str, Any], tuple[PowerInterval, ...]]:
    """The stored figures with other losses than the forecast counted."""
    configuration = cast(PlantConfiguration, issue.configuration)
    row = capacity_for_source(issue, version)
    zone, target, cap_mw = configuration.timezone, issue.target_date, day.whole.cap_mw
    parts = parts_in_service(
        capacity_timeline((row,), losses, zone), [step.start for step in stored_steps], cap_mw
    )
    steps = tuple(
        replace(step, power_mw=power)
        for step, power in zip(stored_steps, day.whole.left_by(parts), strict=True)
    )
    plant = PlantFacts(
        Site(configuration.latitude, configuration.longitude, day.altitude_m),
        zone,
        (DatedFacts(row.first_day, row.dc_capacity_mw, cap_mw),),
        dated_layouts((row,)),
    )
    result = power_payload(steps, target, plant, row, 60, configuration.measurement_basis)
    result |= {key: stored[key] for key in _KEPT_KEYS if key in stored}
    if stored["resolution_minutes"] == 15:
        limit_mw = method_cap_mw(row, configuration.measurement_basis)
        result = quarter_figures(result, steps, target, plant, limit_mw, limits_mw(parts, cap_mw))
    return result, steps


def _reads_the_same(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    def energies(result: Mapping[str, Any]) -> list[float | None]:
        return [row["energy_mwh"] for row in result["intervals"]]

    pairs = list(zip(energies(one), energies(other), strict=True))
    return all(
        a is b is None or (a is not None and b is not None and isclose(a, b, abs_tol=1e-9))
        for a, b in pairs
    )


def other_figure(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    now: datetime,
) -> OtherFigure | None:
    """`shown` is the forecast, full stops included. `known` holds the records that last beyond
    `now` or touch the day; an end stated since the forecast counts, though it moves no figure. None
    where nothing else would read differently, or the day's loss is not in the forecast yet."""
    configuration = cast(PlantConfiguration, issue.configuration)
    with decoding("method_issue", issue.pk):
        day = DayWithoutLosses.recorded((version or issue).stages)
    counted = day.losses if day else ()
    losses = counted if known.losses is None else partial_outages(known.losses)
    start, end = local_day_bounds(issue.target_date, configuration.timezone)
    if day is None and any(_covers(row, start, end) for row in losses):
        return None
    full_stops = tuple(row for row in known.stops if row.stops_plant)
    for assumption, left in assumed_instead((*full_stops, *losses), start, end, now):
        result: Mapping[str, Any]
        result, _, steps = issued_day(issue, version, shown["resolution_minutes"])
        left_losses = tuple(row for row in left if isinstance(row, PartialOutage))
        if day is not None and left_losses != counted:
            result, steps = _with_losses(issue, version, day, left_losses, result, steps)
        left_stops = tuple(
            row for row in left if isinstance(row, IncidentEvidence) and _covers(row, start, end)
        )
        if scenario := stops_laid_on(issue, version, result, steps, left_stops, now):
            result = scenario["result"]
        if not _reads_the_same(result, shown):
            return OtherFigure(assumption, dict(result))
    return None


def safe_other_figure(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    now: datetime,
) -> dict[str, Any] | None:
    """Beside the forecast, which it never holds back."""
    try:
        figure = other_figure(issue, version, shown, known, now)
    except Exception as error:
        log_failure(
            logger, "other_figure_failed", error, plant_id=issue.plant_id, issue_id=issue.pk
        )
        return None
    return None if figure is None else figure.as_dict()
