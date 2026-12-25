"""The same choice of period for several firms, each with a plant of its own."""

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum

from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.errors import DomainError
from pyracast.outreach import departure
from pyracast.outreach.comparisons import (
    Compared,
    committed_mails,
    comparable_plants,
    compare_plant,
    reason_text,
    uses_us,
)
from pyracast.outreach.figures import Period
from pyracast.outreach.models import OutreachKind
from pyracast.outreach.people import Firm, NotWritten, Person, not_written, written_already
from pyracast.outreach.statement import span_name
from pyracast.plants.capacity import in_force, plant_capacity
from pyracast.plants.models import Plant

# All readings of one page, well inside the 90 seconds a request may take.
READING_TIME = timedelta(seconds=40)
# A press reads one plant for each company the page showed; a slow moment must not refuse it.
PRESS_READING_TIME = timedelta(seconds=60)


class Span(StrEnum):
    """Named like the periods of `Figures`."""

    MONTH = "month"
    QUARTER = "quarter"
    LONGEST = "longest"


@dataclass(frozen=True, slots=True)
class FirmFigures:
    """One plant of one firm: what goes to whom, and who gets nothing."""

    firm: Firm
    people: tuple[Person, ...]
    span: Span
    to_a_user: bool
    plants: tuple[Plant, ...] = ()
    compared: Compared | None = None
    # Why nobody of the firm gets these figures.
    obstacle: str = ""
    # Some of the firm who get nothing; the others stand in `people`.
    left: tuple[NotWritten, ...] = ()

    @property
    def sendable(self) -> bool:
        return bool(self.people) and not self.obstacle

    @property
    def without_a_mail(self) -> tuple[NotWritten, ...]:
        if not self.obstacle:
            return self.left
        return (not_written(self.people, self.about(self.obstacle)),)

    def about(self, reason: str) -> str:
        if self.plant is None or self.period is None:
            return reason
        return f"{self.plant.name}, {span_name(*self.period.span)}: {reason}"

    @property
    def plant(self) -> Plant | None:
        return self.compared.plant if self.compared else None

    @property
    def period(self) -> Period | None:
        return getattr(self.compared.figures, self.span) if self.compared else None


def figures_of_each(
    chosen: Mapping[Firm, Sequence[Person]],
    span: Span,
    plants: Mapping[Firm, str],
    reading_time: timedelta = READING_TIME,
) -> list[FirmFigures]:
    """`plants` holds the chosen plant's number; else it is the largest one that can be sent."""
    now, until = timezone.now(), time.monotonic() + reading_time.total_seconds()

    def in_time() -> bool:
        return time.monotonic() < until

    each: list[FirmFigures] = []
    written: dict[str, Firm] = {}
    for firm, people in chosen.items():
        figures = _of_firm(firm, tuple(people), span, plants.get(firm, ""), now, in_time)
        figures = _without_the_written(_without_earlier_readers(figures), written)
        if figures.sendable:
            written |= {person.address: firm for person in figures.people}
        each.append(figures)
    return each


def _of_firm(
    firm: Firm,
    people: tuple[Person, ...],
    span: Span,
    asked: str,
    now: datetime,
    in_time: Callable[[], bool],
) -> FirmFigures:
    plants = tuple(comparable_plants(firm))
    nothing = FirmFigures(firm, people, span, uses_us(firm), plants)
    if not plants:
        return replace(nothing, obstacle=_("No plant of this company can be compared."))
    tried = [plant for plant in plants if str(plant.pk) == asked] or _largest_first(plants, now)
    first: FirmFigures | None = None
    for plant in tried:
        if not in_time():
            break
        try:
            figures = _judged(replace(nothing, compared=compare_plant(plant, now)))
        except DomainError as refusal:
            figures = replace(nothing, obstacle=" ".join(refusal.messages))
        if figures.sendable:
            return figures
        first = first or figures
    return first or replace(
        nothing, obstacle=_("Reading all companies took too long. Choose fewer.")
    )


def _judged(figures: FirmFigures) -> FirmFigures:
    compared, period = figures.compared, figures.period
    assert compared is not None  # noqa: S101 -- set by the caller.
    assert period is not None  # noqa: S101 -- follows from the figures.
    if not period.may_be_sent(to_a_user=figures.to_a_user):
        return replace(figures, obstacle=reason_text(period))
    people, left = compared.readers(figures.people)
    return replace(figures, people=tuple(people), left=tuple(left))


def _without_earlier_readers(figures: FirmFigures) -> FirmFigures:
    """The plant stays the same: nobody gets a smaller one only because he read the largest."""
    if not figures.sendable or figures.period is None:
        return figures
    earlier = set(
        committed_mails(figures.plant, *figures.period.span)
        .exclude(kind=OutreachKind.TABLE)
        .values_list("address", flat=True)
    )
    again = [person for person in figures.people if person.address in earlier]
    if not again:
        return figures
    reason = figures.about(_("This comparison was sent or planned before."))
    return replace(
        figures,
        people=tuple(person for person in figures.people if person.address not in earlier),
        left=(*figures.left, not_written(again, reason)),
    )


def _without_the_written(figures: FirmFigures, written: Mapping[str, Firm]) -> FirmFigures:
    if figures.obstacle:
        return figures
    again = [person for person in figures.people if person.address in written]
    return replace(
        figures,
        people=tuple(person for person in figures.people if person.address not in written),
        left=(
            *figures.left,
            *(written_already(person, written[person.address]) for person in again),
        ),
    )


def _largest_first(plants: Sequence[Plant], now: datetime) -> list[Plant]:
    today = departure.local(now).date()
    return sorted(plants, key=lambda plant: _size(plant, today), reverse=True)


def _size(plant: Plant, day: date) -> float:
    row = in_force(plant_capacity(plant)[1], day)
    return float(row.dc_capacity_mw) if row else 0


def seen_of(going: Sequence[FirmFigures]) -> str:
    """Names exactly the people, texts and figures that go."""
    shown = [
        (
            figures.firm,
            [(person.key, person.name, person.address) for person in figures.people],
            figures.span.value,
            figures.to_a_user,
            figures.compared.seen([figures.period]) if figures.compared and figures.period else "",
        )
        for figures in going
    ]
    return hashlib.sha256(repr(shown).encode()).hexdigest()
