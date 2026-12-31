"""The first past day that is calculated: one setting for all plants, moved earlier and later."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import DatabaseError, transaction
from django.utils import timezone

from pyracast.epias import TIMEZONE
from pyracast.errors import ForbiddenError
from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM
from pyracast.metering.collection_models import MeterRequirement, MeterSubscription
from pyracast.metering.models import EpiasCollectionJob
from pyracast.metering.official_schedule_policy import first_plan_day
from pyracast.metering.scheduler import follow_the_first_past_day
from pyracast.metering.subscriptions import read_from
from pyracast.method_forecasts import operator, retrospective_runtime
from pyracast.method_forecasts.history_loading import history_loading
from pyracast.method_forecasts.models import RetrospectiveUnit
from pyracast.method_forecasts.retrospective import read_selection, start_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.weather_history_eligibility import initial_history_start
from pyracast.plants import past_start
from pyracast.plants.history import has_forecasts
from pyracast.plants.models import PastDaysStart, Plant, PlantMethodFacts
from pyracast.plants.past_start import (
    earliest_learning_start,
    first_past_day,
    learning_start,
    oldest_first_day,
    record_first_day,
)
from tests.support.meter_periods import Meter
from tests.support.metering import connect
from tests.support.method_facts import CELL_A, make_site, seed_run
from tests.support.method_issues import capacity_of
from tests.support.morning import DAY, HOUR, Morning
from tests.support.past_days import (
    LAST,
    QUALIFYING,
    correct,
    deliver,
    estimated_days,
    planned_days,
    plans_nothing,
    production_arrives,
    weather_arrives,
)
from tests.support.past_days import site as site
from tests.support.past_start import administrator, moved_to
from tests.support.retrospective import TIMES
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)
JANUARY = date(2026, 1, 1)
APRIL = date(2026, 4, 4)
OLD_PLANT = date(2019, 6, 1)


@pytest.fixture
def weather_since_january(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the older weather brings: the setting alone then decides the first day."""
    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)


def test_without_a_change_the_days_begin_where_the_weather_does() -> None:
    assert SINGLE_RUNS_FROM.date() + 2 * DAY == APRIL
    assert (first_past_day(), learning_start()) == (APRIL, date(2026, 2, 1))
    moved_to(JANUARY)
    assert (first_past_day(), learning_start()) == (APRIL, date(2026, 2, 1))
    moved_to(date(2026, 10, 1))
    assert (first_past_day(), learning_start()) == (date(2026, 10, 1), date(2026, 8, 1))


def test_plans_are_collected_for_a_year_and_for_every_past_day(
    weather_since_january: None,
) -> None:
    assert first_plan_day(date(2027, 6, 1)) == JANUARY
    assert first_plan_day(date(2026, 6, 1)) == date(2025, 6, 1)


def test_with_older_weather_the_learning_begins_in_november(weather_since_january: None) -> None:
    assert (first_past_day(), learning_start()) == (JANUARY, date(2025, 11, 1))
    moved_to(date(2026, 10, 1))
    assert earliest_learning_start() == date(2025, 11, 1)
    assert oldest_first_day() == JANUARY


def test_every_change_keeps_who_made_it_and_when(monkeypatch: pytest.MonkeyPatch) -> None:
    at = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: at)
    moved_to(date(2026, 5, 1))
    first = PastDaysStart.objects.get()
    assert (first.first_day, first.recorded_by, first.recorded_at) == (
        date(2026, 5, 1),
        administrator(),
        at,
    )
    assert not record_first_day(administrator(), JANUARY, expected=0)
    assert record_first_day(administrator(), JANUARY, expected=first.pk)
    assert list(PastDaysStart.objects.order_by("pk").values_list("first_day", flat=True)) == [
        date(2026, 5, 1),
        JANUARY,
    ]
    for change in (
        lambda: PastDaysStart.objects.update(first_day=JANUARY),
        lambda: PastDaysStart.objects.filter(pk=first.pk).delete(),
    ):
        with pytest.raises(DatabaseError, match="append-only"), transaction.atomic():
            change()
    with pytest.raises(ForbiddenError):
        record_first_day(User.objects.create(username="member"), JANUARY, expected=first.pk + 1)


def test_no_day_before_a_later_first_day_is_planned(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    moved_to(LAST - DAY)
    assert planned_days(site) == QUALIFYING[:2]
    deliver(site)
    plans_nothing(site)
    moved_to(LAST - 2 * DAY)
    assert planned_days(site) == QUALIFYING[2:]


def test_waiting_days_before_a_later_first_day_are_dropped_until_it_returns(
    site: Morning,
) -> None:
    weather_arrives(site)
    production_arrives(site)
    assert planned_days(site) == QUALIFYING
    moved_to(LAST)
    dropped = ("not_computed", "superseded_inputs")
    assert deliver(site) == [
        (LAST, "computed", ""),
        *((day, *dropped) for day in QUALIFYING[1:]),
    ]
    plans_nothing(site)
    moved_to(JANUARY)
    assert planned_days(site) == QUALIFYING[1:]


def test_a_day_being_calculated_is_finished(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    calculate = retrospective_runtime.compute_unit

    def moved_meanwhile(*args: object, **kwargs: object) -> object:
        moved_to(LAST)
        return calculate(*args, **kwargs)  # type: ignore[arg-type]

    site.monkeypatch.setattr(retrospective_runtime, "compute_unit", moved_meanwhile)
    unit = RetrospectiveUnit.objects.get(target_date=QUALIFYING[-1])
    deliver_retrospective_unit(unit.pk)
    assert estimated_days(site) == [QUALIFYING[-1]]


def test_a_later_first_day_keeps_and_renews_what_is_there(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    deliver(site)
    moved_to(LAST)
    selection = read_selection(site.plant, site.now)
    assert selection is not None
    assert selection.period is not None
    assert selection.period.first == QUALIFYING[-1]
    site.now += HOUR
    correct(site, QUALIFYING[-1] - 10 * DAY, 3)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    assert estimated_days(site) == QUALIFYING


def test_a_person_asking_for_the_whole_span_gets_no_day_before_the_first(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    unit = RetrospectiveUnit.objects.get(target_date=QUALIFYING[-1])
    deliver_retrospective_unit(unit.pk)
    moved_to(LAST)
    deliver(site)
    site.now += HOUR
    start_retrospective(
        site.system.admin,
        site.system.region.pk,
        QUALIFYING[-1],
        LAST,
        TIMES,
        expected_facts=site.facts.pk,
        expected_capacity=capacity_of(site.plant).pk,
        now=site.now,
    )
    deliver(site)
    assert estimated_days(site) == [LAST, QUALIFYING[-1]]


def test_the_days_still_to_come_are_counted_from_the_first_day(site: Morning) -> None:
    weather_feed(site.plant)
    loading = history_loading(site.now)
    assert loading is not None
    assert loading.plants == 1
    moved_to(LAST + DAY)
    assert history_loading(site.now) is None


def test_an_earlier_first_day_asks_every_meter_for_the_months_before(
    site: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(site.plant, site.system.admin, Meter(settlement=77))
    settled = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
    months = set(settled.values_list("target_date", flat=True))
    assert min(months) == date(2025, 12, 1)
    follow_the_first_past_day(site.now)
    assert settled.count() == len(months)

    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)
    for _ in range(2):
        follow_the_first_past_day(site.now)
    assert set(settled.values_list("target_date", flat=True)) == months | {date(2025, 11, 1)}
    floors = MeterSubscription.objects.filter(source_kind="settlement_injection")
    floor = floors.get()
    assert floor.entry_floor_day == date(2025, 11, 1)
    # Another worker that saw the feed before it was extended finds nothing left to ask for.
    asked = MeterRequirement.objects.count()
    read_from(date(2025, 11, 1), floor.collection_id, site.now)
    assert MeterRequirement.objects.count() == asked


@pytest.fixture
def december(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> datetime:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    return now


def starts(plant: Plant) -> list[date]:
    facts = PlantMethodFacts.objects.filter(plant=plant).order_by("revision")
    return list(facts.values_list("history_from", flat=True))


def test_an_earlier_first_day_lets_every_plant_learn_from_before_it(
    december: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    *_, old = make_site(first_day=OLD_PLANT, approved_at=december, label="old")
    *_, new = make_site(first_day=date(2026, 6, 1), approved_at=december, label="new")
    _, admin, *_, metered = make_site(first_day=OLD_PLANT, approved_at=december, label="metered")
    connect(metered, admin, Meter(settlement=77))
    operator.reconcile_method_facts(december)
    year = date(2025, 12, 8)
    assert [starts(plant) for plant in (old, new, metered)] == [
        [year],
        [date(2026, 6, 1)],
        [year],
    ]

    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)
    november = date(2025, 11, 1)
    later = december + timedelta(hours=1)
    operator.reconcile_method_facts(later)
    assert [starts(plant) for plant in (old, new, metered)] == [
        [year, november],
        [date(2026, 6, 1)],
        [year],
    ]
    follow_the_first_past_day(later)
    for _ in range(2):
        operator.reconcile_method_facts(later)
    assert (starts(metered), starts(old)) == ([year, november], [year, november])
    old.region.refresh_from_db()
    assert initial_history_start(old, later, TIMEZONE) == november


def test_a_later_first_day_shortens_no_learning(december: datetime) -> None:
    moved_to(date(2026, 12, 1))
    *_, plant = make_site(first_day=OLD_PLANT, approved_at=december)
    operator.reconcile_method_facts(december)
    assert starts(plant) == [date(2025, 12, 8)]


def test_forecasts_are_read_a_year_back_and_from_the_first_of_2026() -> None:
    assert has_forecasts(date(2025, 5, 31), date(2026, 6, 1))
    assert not has_forecasts(date(2025, 5, 30), date(2026, 6, 1))
    moved_to(date(2026, 10, 1))
    assert has_forecasts(JANUARY, date(2027, 6, 1))
    assert not has_forecasts(JANUARY - DAY, date(2027, 6, 1))
    assert not has_forecasts(date(2027, 6, 4), date(2027, 6, 1))
    bounds = Path("web/src/features/forecast/date-bounds.ts").read_text(encoding="utf-8")
    assert f'OLDEST_DAY = "{past_start.INITIAL_FIRST_DAY}"' in bounds
