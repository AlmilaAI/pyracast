from datetime import UTC, date, datetime, timedelta

import pytest
from django.utils import timezone

from pyracast.method_forecasts.other_versions import other_version_days
from pyracast.method_forecasts.retrospective import day_ahead_slot
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, PlantMethodFacts
from tests.support.method_issues import VERSION
from tests.support.retrospective import held_issue, retrospective_plant

pytestmark = pytest.mark.django_db

STEP = timedelta(days=1)
TODAY = date(2026, 12, 20)
DAY = TODAY - 5 * STEP


@pytest.fixture
def facts(monkeypatch: pytest.MonkeyPatch) -> PlantMethodFacts:
    _, _, facts = retrospective_plant(monkeypatch)
    # Past midnight in Türkiye, still the day before in UTC.
    now = datetime.combine(TODAY - STEP, datetime.min.time(), UTC) + timedelta(hours=22)
    monkeypatch.setattr(timezone, "now", lambda: now)
    return facts


def stored(
    facts: PlantMethodFacts,
    day: date,
    version: str,
    *,
    origin: MethodIssueOrigin = MethodIssueOrigin.RETROSPECTIVE,
    days_ahead: int = 1,
    reserve: bool = False,
) -> MethodIssue:
    slot = day_ahead_slot(day).slot_at - (days_ahead - 1) * STEP
    past = origin == MethodIssueOrigin.RETROSPECTIVE
    return held_issue(
        facts,
        day=day,
        slot=slot,
        origin=origin,
        version=version,
        issued_at=slot + (5 * STEP if past else timedelta(minutes=5)),
        cutoff_at=day_ahead_slot(day).slot_at + timedelta(hours=12),
        diagnostics={"reserve_for": VERSION} if reserve else {},
    )


def test_a_past_day_calculated_by_another_version_is_left(facts: PlantMethodFacts) -> None:
    stored(facts, DAY, "open-blend-v6")
    stored(facts, TODAY - STEP, "open-blend-v6")
    assert other_version_days([facts.plant_id]) == {facts.plant_id: {DAY, TODAY - STEP}}


def test_a_day_issued_live_is_not_left(facts: PlantMethodFacts) -> None:
    stored(facts, DAY, "open-blend-v6", origin=MethodIssueOrigin.LIVE)
    stored(facts, DAY - STEP, VERSION, origin=MethodIssueOrigin.LIVE, reserve=True)
    assert other_version_days([facts.plant_id]) == {facts.plant_id: frozenset()}


def test_a_leftover_beside_the_present_version_is_left(facts: PlantMethodFacts) -> None:
    stored(facts, DAY, VERSION, origin=MethodIssueOrigin.LIVE)
    stored(facts, DAY, "open-blend-v6", days_ahead=2)
    assert other_version_days([facts.plant_id]) == {facts.plant_id: {DAY}}


def test_today_and_later_days_do_not_count(facts: PlantMethodFacts) -> None:
    for day in (TODAY, TODAY + STEP):
        stored(facts, day, "open-blend-v6", origin=MethodIssueOrigin.SHADOW)
    stored(facts, DAY - STEP, VERSION)
    assert other_version_days([facts.plant_id]) == {facts.plant_id: frozenset()}


def test_a_row_that_nobody_is_shown_is_left_too(facts: PlantMethodFacts) -> None:
    stored(facts, DAY, "open-blend-v6", origin=MethodIssueOrigin.SHADOW)
    stored(facts, DAY - STEP, VERSION, origin=MethodIssueOrigin.SHADOW)
    assert other_version_days([facts.plant_id]) == {facts.plant_id: {DAY}}


def test_only_the_plants_asked_for_are_read(facts: PlantMethodFacts) -> None:
    stored(facts, DAY, "open-blend-v6")
    assert other_version_days([]) == {}
