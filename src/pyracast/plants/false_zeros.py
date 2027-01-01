"""Zeros of the meter of which a person said that the plant was running."""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from pyracast.plants.incident_forecasts import FalseZeros
from pyracast.plants.intervals import Span, merge_spans
from pyracast.plants.standing import ProducingLine

_HOUR = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class ExplainedZeros:
    """The hours of one answered question, and those left out because the plant was running."""

    asked: Span
    left_out: tuple[Span, ...]


def explained_zeros(
    zeros: FalseZeros, line: ProducingLine, energy_mwh: Mapping[datetime, float]
) -> ExplainedZeros:
    """What the run leaves out of the metered hours, whether the plant has produced since or not."""
    producing = producing_hours(line, energy_mwh)
    left_out = list(without_whole_hours((zeros.asked[0], zeros.until), producing))
    if zeros.going_on and energy_mwh:
        back = next((hour for hour in producing if hour >= zeros.until), None)
        end = max(energy_mwh) + _HOUR if back is None else back
        if zeros.until < end:
            left_out.append((zeros.until, end))
    return ExplainedZeros(zeros.asked, tuple(left_out))


def false_zero_spans(
    runs: Iterable[FalseZeros], line: ProducingLine, energy_mwh: Mapping[datetime, float]
) -> list[Span]:
    return merge_spans(
        span for zeros in runs for span in explained_zeros(zeros, line, energy_mwh).left_out
    )


def producing_hours(line: ProducingLine, energy_mwh: Mapping[datetime, float]) -> list[datetime]:
    return [hour for hour, energy in sorted(energy_mwh.items()) if line.produced(energy, hour)]


def without_whole_hours(span: Span, hours: Iterable[datetime]) -> Iterator[Span]:
    """The parts of the span beside those of the hours, in time order, that lie wholly in it."""
    start, end = span
    for hour in hours:
        if start <= hour and hour + _HOUR <= end:
            if start < hour:
                yield start, hour
            start = hour + _HOUR
    if start < end:
        yield start, end
