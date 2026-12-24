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
    comparable_plants,
    compare_plant,
    reason_text,
    uses_us,
)
from pyracast.outreach.figures import Period
from pyracast.outreach.people import Firm, Person
from pyracast.plants.capacity import in_force, plant_capacity
from pyracast.plants.models import Plant

# All readings of one page, well inside the 90 seconds a request may take.
READING_TIME = timedelta(seconds=40)


class Span(StrEnum):
    """Named like the periods of `Figures`."""

    MONTH = "month"
    QUARTER = "quarter"
    LONGEST = "longest"


@dataclass(frozen=True, slots=True)
class FirmFigures:
    """One plant of one firm: what goes to whom, or why nothing does."""

    firm: Firm
    people: tuple[Person, ...]
    span: Span
    to_a_user: bool
    plants: tuple[Plant, ...] = ()
    compared: Compared | None = None
    obstacle: str = ""

    @property
    def plant(self) -> Plant | None:
        return self.compared.plant if self.compared else None

    @property
    def period(self) -> Period | None:
        return getattr(self.compared.figures, self.span) if self.compared else None


def figures_of_each(
    chosen: Mapping[Firm, Sequence[Person]], span: Span, plants: Mapping[Firm, str]
) -> list[FirmFigures]:
    """`plants` holds the chosen plant's number; else it is the largest one that can be sent."""
    now, until = timezone.now(), time.monotonic() + READING_TIME.total_seconds()

    def in_time() -> bool:
        return time.monotonic() < until

    each: list[FirmFigures] = []
    written: dict[str, Firm] = {}
    for firm, people in chosen.items():
        figures = _of_firm(firm, tuple(people), span, plants.get(firm, ""), now, in_time)
        figures = _without_the_written(figures, written)
        if not figures.obstacle:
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
        if not figures.obstacle:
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
    if compared.public:
        return figures
    team = tuple(person for person in figures.people if person.member_id is not None)
    if team:
        return replace(figures, people=team)
    return replace(
        figures,
        obstacle=_("This plant's production is not public. Only people of the team may get it."),
    )


def _without_the_written(figures: FirmFigures, written: Mapping[str, Firm]) -> FirmFigures:
    left = tuple(person for person in figures.people if person.address not in written)
    if left or figures.obstacle:
        return replace(figures, people=left or figures.people)
    firm = written[figures.people[0].address]
    return replace(
        figures,
        obstacle=_("The same person already gets the email of %(company)s.")
        % {"company": firm.name},
    )


def _largest_first(plants: Sequence[Plant], now: datetime) -> list[Plant]:
    today = departure.local(now).date()
    return sorted(plants, key=lambda plant: _size(plant, today), reverse=True)


def _size(plant: Plant, day: date) -> float:
    row = in_force(plant_capacity(plant)[1], day)
    return float(row.dc_capacity_mw) if row else 0


def seen_of(each: Sequence[FirmFigures]) -> str:
    """Names exactly the people, plants and figures on the page."""
    shown = [
        (
            figures.firm,
            [person.key for person in figures.people],
            figures.span.value,
            figures.compared.seen if figures.compared else "",
            bool(figures.obstacle),
        )
        for figures in each
    ]
    return hashlib.sha256(repr(shown).encode()).hexdigest()
