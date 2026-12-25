from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Self

import pytest
from django.contrib.auth.models import User
from django.db.models import QuerySet

from pyracast.outreach import several_firms
from pyracast.outreach.comparisons import Compared
from pyracast.outreach.figures import Figures, Hour, PowerOut, compare
from pyracast.outreach.people import Firm
from pyracast.plants.models import Plant
from pyracast.platform_admin import outreach
from tests.support.figures import month
from tests.support.offers import plant_of
from tests.support.outreach import firm_with_team

FIRSTS = (date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1))


def figures(ours: str = "3") -> Figures:
    """Beside a plan that misses every hour by 4 MWh; with "3" we lead, with "4" nobody does."""
    return compare([month(first, ours) for first in FIRSTS])


def stopped_figures(hours: int) -> Figures:
    """We lead, but the whole plant stood in the first `hours` of the last month."""
    first = datetime(2026, 11, 1, 5, tzinfo=UTC)
    stopped = {first + timedelta(hours=index) for index in range(hours)}

    def stop(hour: Hour) -> Hour:
        return (
            replace(hour, power_out=PowerOut(share=Decimal(1))) if hour.start in stopped else hour
        )

    return compare([month(first, change=stop) for first in FIRSTS])


@dataclass
class ComparedFirms:
    """Companies whose plants' figures the test sets, in place of the stored hours."""

    by_plant: dict[int, Figures]
    private: set[int]
    sizes: dict[int, float]

    @classmethod
    def installed(cls, monkeypatch: pytest.MonkeyPatch) -> Self:
        firms = cls({}, set(), {})
        monkeypatch.setattr(several_firms, "comparable_plants", firms._plants)
        monkeypatch.setattr(outreach, "comparable_plants", firms._plants)
        monkeypatch.setattr(several_firms, "compare_plant", firms._compare)
        monkeypatch.setattr(several_firms, "_size", lambda plant, _day: firms.sizes[plant.pk])
        return firms

    def add(self, name: str, plants: Mapping[str, str] | None = None) -> tuple[Firm, User]:
        """A company with its plants, each with our error in MWh; the first one is the largest."""
        firm, member = firm_with_team(name)
        for index, (plant_name, ours) in enumerate((plants or {f"{name} GES": "3"}).items()):
            plant = plant_of(firm, plant_name, latitude=39 + index)
            self.by_plant[plant.pk], self.sizes[plant.pk] = figures(ours), 100 - index
        return firm, member

    def _plants(self, firm: Firm) -> QuerySet[Plant]:
        return Plant.objects.filter(region__tenant_id=firm.tenant_id or 0).order_by("name")

    def _compare(self, plant: Plant, now: datetime) -> Compared:
        return Compared(plant, now, self.by_plant[plant.pk], plant.pk not in self.private)
