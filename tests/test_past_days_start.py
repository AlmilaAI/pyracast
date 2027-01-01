"""The first past day that is calculated: one setting for all plants, moved earlier and later."""

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import DatabaseError, transaction
from django.db.models import F
from django.utils import timezone

from pyracast.accounts.authorization import Member as Workspace
from pyracast.background.failures import ItemsFailedError
from pyracast.epias import TIMEZONE
from pyracast.errors import ForbiddenError
from pyracast.hosted_weather.models import WeatherExtensionSpan, WeatherPointSpend
from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM
from pyracast.incidents.operations import finish_incident
from pyracast.metering import scheduler, subscriptions
from pyracast.metering.collection_models import (
    MeterCollection,
    MeterRequirement,
    MeterSubscription,
)
from pyracast.metering.models import EpiasCollectionJob
from pyracast.metering.official_schedule_policy import first_plan_day
from pyracast.metering.requirements import planned_nights, seed_collection
from pyracast.metering.scheduler import enqueue_due_epias_jobs, follow_the_first_past_day
from pyracast.metering.subscriptions import read_from
from pyracast.method_forecasts import operator, retrospective, retrospective_runtime
from pyracast.method_forecasts.history_loading import history_loading
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import (
    computable_period,
    day_ahead_slot,
    missing_work,
    read_selection,
    start_retrospective,
)
from pyracast.method_forecasts.retrospective_reconcile import (
    failed_replacements,
    reconcile_retrospective,
)
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
from pyracast.method_forecasts.weather_feeds import (
    active_feeds,
    open_feeds_for_approval,
    point_fields,
)
from pyracast.method_forecasts.weather_history_eligibility import initial_history_start
from pyracast.openmeteo.series import Model
from pyracast.plants import past_start
from pyracast.plants.history import has_forecasts
from pyracast.plants.models import MethodIssue, PastDaysStart, Plant, PlantMethodFacts
from pyracast.plants.past_start import (
    earliest_learning_start,
    first_past_day,
    learning_start,
    oldest_first_day,
    record_first_day,
)
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.platform_admin.forecast_renewal import one_plant
from tests.support.centre_weather import keep_point_history_gaps
from tests.support.incidents import incident
from tests.support.job_states import background_meter_competing, fail_meter_requirement
from tests.support.kept_archive import boxes_arrive, cut_for, five_days_kept
from tests.support.meter_periods import Meter
from tests.support.metering import connect
from tests.support.method_facts import CELL_A, make_site, seed_run
from tests.support.method_issues import capacity_of, fake_version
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
from tests.support.retrospective import TIMES, held_issue, past_day_unit
from tests.support.weather_loads import WeatherKey, seed_held, weather_feed

pytestmark = pytest.mark.django_db(transaction=True)
JANUARY = date(2026, 1, 1)
APRIL = date(2026, 4, 4)
FIRST_DAYS = [JANUARY + offset * DAY for offset in range(3)]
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


def test_the_whole_archive_opens_the_days_from_january_and_moves_the_learning(
    settings: LazySettings,
) -> None:
    november, october = date(2025, 11, 1), date(2026, 10, 1)
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    assert (learning_start(), earliest_learning_start()) == (date(2026, 2, 1),) * 2
    assert first_past_day() == APRIL
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    assert first_past_day() == JANUARY
    assert (learning_start(), earliest_learning_start()) == (november, november)
    moved_to(october)
    assert (learning_start(), earliest_learning_start()) == (date(2026, 8, 1), november)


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


def weather_is_asked_for(site: Morning, days: int, ago: timedelta = timedelta()) -> None:
    feed = active_feeds().get()
    span = feed.entry_first_day - days * DAY, feed.entry_first_day
    assert admit_extension_spans(point_fields(feed), [span], site.now - ago)


def learning_begins_earlier(
    site: Morning, *, by: int = 1, ago: timedelta = timedelta(), plant: Plant | None = None
) -> None:
    last = PlantMethodFacts.objects.filter(plant=site.plant).latest("revision")
    last.pk, last.revision, last.plant = None, last.revision + 1, plant or last.plant
    last.history_from, last.recorded_at = last.history_from - by * DAY, site.now - ago
    last.save(force_insert=True)


def planned_without_other_steps(site: Morning) -> list[date]:
    reconcile_retrospective(site.now)
    waiting = RetrospectiveUnit.objects.filter(request__plant=site.plant, status="pending")
    return list(waiting.order_by("-target_date").values_list("target_date", flat=True))


def renewal_waits_for(site: Morning) -> str:
    return one_plant(site.plant, read_selection(site.plant, site.now)).block


@pytest.mark.parametrize(
    ("in_after", "next_work_after"),
    [(timedelta(), None), (None, None), (None, 20 * DAY)],
    ids=["in", "stopped or at the limit of the place", "at the limit of the month"],
)
def test_days_wait_for_earlier_weather_until_it_is_in_or_given_up(
    site: Morning, in_after: timedelta | None, next_work_after: timedelta | None
) -> None:
    weather_arrives(site)
    production_arrives(site)
    learning_begins_earlier(site)
    weather_is_asked_for(site, 1)
    for _ in range(2):
        assert planned_without_other_steps(site) == []
    assert renewal_waits_for(site) == "weather_arriving"
    WeatherPointSpend.objects.update(
        extension_complete_at=None if in_after is None else site.now + in_after,
        extension_next_work_at=None if next_work_after is None else site.now + next_work_after,
    )
    assert renewal_waits_for(site) == ""
    assert planned_without_other_steps(site) == QUALIFYING


@pytest.mark.parametrize(
    ("asked_ago", "waits"), [(DAY - HOUR, True), (DAY, False), (29 * DAY, False)]
)
def test_days_wait_a_day_at_most_for_weather_that_is_still_asked_for(
    site: Morning, asked_ago: timedelta, waits: bool
) -> None:
    weather_arrives(site)
    production_arrives(site)
    learning_begins_earlier(site, ago=asked_ago)
    weather_is_asked_for(site, 1, asked_ago)
    # A neighbour asks further back for the same place, and other facts for nothing earlier.
    _, _, _, _, neighbour = make_site(label="neighbour", approved_at=site.now)
    learning_begins_earlier(site, by=5, plant=neighbour)
    weather_is_asked_for(site, 6)
    learning_begins_earlier(site, by=0)
    # A source without these days is asked again in a moment.
    WeatherPointSpend.objects.update(extension_next_work_at=site.now + HOUR / 2)
    assert renewal_waits_for(site) == ("weather_arriving" if waits else "")
    assert planned_without_other_steps(site) == ([] if waits else QUALIFYING)


def test_forecasts_are_renewed_once_the_weather_of_an_earlier_learning_is_in(
    site: Morning,
) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    deliver(site)
    site.now += HOUR
    learning_begins_earlier(site)
    weather_is_asked_for(site, 1)
    assert planned_without_other_steps(site) == []
    WeatherPointSpend.objects.update(extension_complete_at=site.now, extension_next_work_at=None)
    assert planned_without_other_steps(site) == QUALIFYING


def without_the_days_after(site: Morning, day: date, days: int) -> None:
    """As if somebody had deleted them."""
    request = RetrospectiveRequest.objects.create(
        plant=site.plant,
        facts=site.facts,
        capacity=capacity_of(site.plant),
        actor=site.system.admin,
        first_day=day + DAY,
        last_day=day + days * DAY,
        times=list(TIMES),
        created_at=site.now,
        status="finished",
        finished_at=site.now,
    )
    RetrospectiveUnit.objects.bulk_create(
        RetrospectiveUnit(
            request=request,
            target_date=slot.target_date,
            slot_at=slot.slot_at,
            available_at=site.now,
            status="done",
            finished_at=site.now,
            outcome="not_computed",
            reason="deleted",
        )
        for slot in (day_ahead_slot(day + after * DAY) for after in range(1, days + 1))
    )


@pytest.mark.parametrize(
    ("reason", "renewed"),
    [("too_few_members", False), ("short_meter_history", True), ("missing_hours", False)],
)
def test_a_refused_day_is_tried_again_the_later_the_more_often_it_was_refused(
    site: Morning,
    reason: Literal["too_few_members", "short_meter_history", "missing_hours"],
    renewed: bool,
) -> None:
    weather_arrives(site)
    production_arrives(site)
    if renewed:
        planned_days(site)
        deliver(site)
        site.now += HOUR
        learning_begins_earlier(site)
    before = set(MethodIssue.objects.filter(origin="retrospective").values_list("pk", flat=True))
    without_the_days_after(site, LAST, 92)
    fake_version(site.monkeypatch, status=reason)
    first, tried = site.now, []
    for after in (0, 1, 2, 3, 6, 7, 14, 15, 30, 31, 60, 61, 90, 91):
        site.now = first + after * DAY
        reconcile_retrospective(site.now)
        if deliver(site) == [(day, "not_computed", reason) for day in QUALIFYING]:
            tried.append(after)
        assert failed_replacements(site.plant, site.now, before) == before
    assert tried == [0, 1, 3, 7, 15, 31, 61, 91]
    site.now += 30 * DAY
    assert failed_replacements(site.plant, site.now, before) == set()


def test_an_outage_that_changes_lets_the_refused_days_after_it_be_tried_at_once(
    site: Morning,
) -> None:
    weather_arrives(site)
    production_arrives(site)
    fake_version(site.monkeypatch, status="short_meter_history")
    planned_days(site)
    deliver(site)
    site.now += HOUR
    noon = datetime.combine(LAST, time(9), UTC)
    incident(site.system, site.plant, noon, noon + HOUR)
    plans_nothing(site)
    before = noon - 10 * DAY
    stopped = incident(site.system, site.plant, before, before + HOUR)
    assert planned_days(site) == QUALIFYING
    deliver(site)
    plans_nothing(site)
    site.now += HOUR
    finish_incident(
        Workspace(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        incident_id=stopped.pk,
        expected_revision=stopped.revision,
        cancel=True,
    )
    assert planned_days(site) == QUALIFYING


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


def test_a_failed_month_stops_neither_the_months_before_it_nor_the_daily_readings(
    site: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(site.plant, site.system.admin, Meter(settlement=77))
    settled = MeterRequirement.objects.filter(
        period__collection__source_kind="settlement_injection"
    )
    months = settled.count()
    failed = settled.filter(period__period_start=date(2026, 5, 1))
    month = failed.get()
    competing, following = background_meter_competing(site.now, after=(month,))
    fail_meter_requirement(month, now=site.now, competing=competing, expect_next=following)
    before = failed.values().get()

    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)
    follow_the_first_past_day(site.now)
    assert settled.count() == months + 1
    assert settled.filter(period__period_start=date(2025, 11, 1), status="pending").exists()
    assert failed.values().get() == before


def test_a_setting_moved_during_the_sweep_leaves_no_month_out(
    site: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(site.plant, site.system.admin, Meter(settlement=77))
    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)

    def moved_meanwhile(first: date, feed_id: int, now: datetime) -> None:
        moved_to(date(2026, 10, 1))
        read_from(first, feed_id, now)

    monkeypatch.setattr(scheduler, "read_from", moved_meanwhile)
    follow_the_first_past_day(site.now)
    settled = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
    assert settled.filter(target_date=date(2025, 11, 1)).exists()


def test_a_setting_moved_while_a_plant_connects_leaves_no_month_out(
    site: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)
    moved_to(date(2026, 10, 1))

    def moved_meanwhile(feed: MeterCollection, now: datetime, **asked: Any) -> None:
        seed_collection(feed, now, **asked)
        if feed.source_kind == "settlement_injection":
            moved_to(JANUARY)

    with monkeypatch.context() as connecting:
        connecting.setattr(subscriptions, "seed_collection", moved_meanwhile)
        connect(site.plant, site.system.admin, Meter(settlement=77))
    follow_the_first_past_day(site.now)
    settled = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
    assert settled.filter(target_date=date(2025, 11, 1)).exists()


def test_an_extension_that_fails_leaves_the_daily_readings_alone(
    site: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(site.plant, site.system.admin, Meter(settlement=77))
    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)

    def broken(*_: object) -> None:
        raise ValueError("The months cannot be asked for.")

    monkeypatch.setattr(scheduler, "read_from", broken)
    with pytest.raises(ItemsFailedError):
        follow_the_first_past_day(site.now)
    asked: list[int] = []

    def recorded(feeds: list[int], now: datetime) -> object:
        asked.extend(feeds)
        return planned_nights(feeds, now)

    monkeypatch.setattr(scheduler, "planned_nights", recorded)
    enqueue_due_epias_jobs(now=site.now)
    read = MeterSubscription.objects.filter(active=True).values_list("collection_id", flat=True)
    assert sorted(asked) == sorted(read)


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
    weather_feed(old)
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
    assert WeatherExtensionSpan.objects.get().first_day == november
    follow_the_first_past_day(later)
    for _ in range(2):
        operator.reconcile_method_facts(later)
    assert (starts(metered), starts(old)) == ([year, november], [year, november])
    old.region.refresh_from_db()
    assert initial_history_start(old, later, TIMEZONE) == november


def test_the_past_is_renewed_once_for_the_closing_and_for_the_earlier_learning(
    december: datetime, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    kept = five_days_kept(monkeypatch, settings, december.date() - DAY, december)
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    *_, old = make_site(first_day=OLD_PLANT, approved_at=december, label="old")
    weather_feed(old)
    operator.reconcile_method_facts(december)
    year, november = date(2025, 12, 8), date(2025, 11, 1)
    assert starts(old) == [year]
    facts = PlantMethodFacts.objects.get(plant=old)
    for day in QUALIFYING:
        slot = day_ahead_slot(day).slot_at
        held_issue(facts, day=day, slot=slot, issued_at=december, version=PRESENT_VERSION)
    keep_point_history_gaps(*CELL_A, december)
    boxes_arrive(december, *kept)
    last, *others = kept
    cut_for(old, december, *others)

    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    later = december + HOUR
    monkeypatch.setattr(timezone, "now", lambda: later)
    *_, new = make_site(first_day=OLD_PLANT, approved_at=december, label="new")
    operator.reconcile_method_facts(later)
    # Only a plant without a past begins before the archive is cut.
    assert (starts(old), starts(new)) == ([year], [november])
    cut_for(old, later, last)
    for _ in range(2):
        reconcile_retrospective(later)
    assert not RetrospectiveUnit.objects.exists()
    operator.reconcile_method_facts(later)
    assert starts(old) == [year, november]
    for _ in range(2):
        reconcile_retrospective(later)
    assert not RetrospectiveUnit.objects.exists()
    WeatherPointSpend.objects.update(extension_complete_at=later, extension_next_work_at=None)
    for _ in range(2):
        reconcile_retrospective(later)
    waiting = RetrospectiveUnit.objects.filter(status="pending", request__plant=old)
    assert set(waiting.values_list("target_date", flat=True)) == set(QUALIFYING)


def test_the_earliest_days_are_calculated_once_all_their_weather_is_in(
    site: Morning, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    november = site.facts.history_from
    assert november == date(2025, 11, 1)
    kept = five_days_kept(monkeypatch, settings, LAST - DAY, site.now)
    monkeypatch.setattr(retrospective, "MAX_UNITS", 400)
    production_arrives(site, november, date(2026, 1, 1))
    weather_arrives(site)
    spend = WeatherPointSpend.objects.all()
    spans = WeatherExtensionSpan.objects.all()
    admit_extension_spans(point_fields(active_feeds().get()), [(november, LAST)], site.now)
    assert spans.get().until_day == APRIL

    def oldest() -> tuple[date, date]:
        """Of the days that can be calculated, and of those that are planned now."""
        period = computable_period(site.plant, site.now)
        work = missing_work(site.plant, site.now)
        assert period is not None
        assert work is not None
        return period.first, work.assessments[-1].slot.target_date

    # Named runs of all models begin in April.
    assert oldest() == (APRIL, APRIL)
    spend.update(extension_complete_at=site.now)
    # So an earlier release calls a point that lacks the runs of our copy.
    assert oldest() == (APRIL, APRIL)
    seed_held(site.plant, [WeatherKey(Model.ECMWF_IFS025, datetime(2026, 1, 1, tzinfo=UTC))])
    assert oldest() == (APRIL, APRIL)
    spend.update(extension_whole_at=site.now)
    # Calculated before the archive is cut, they would be renewed for the closing.
    assert oldest() == (JANUARY, APRIL)
    request = past_day_unit(site.plant, site.facts, day=JANUARY)
    deliver_retrospective_unit(request.pk)
    request.refresh_from_db()
    assert (request.outcome, request.reason) == ("not_computed", "too_few_members")
    boxes_arrive(site.now, *kept)
    cut_for(site.plant, site.now, *kept)
    site.now += timedelta(days=2)
    assert oldest() == (JANUARY, JANUARY)

    # What a plant learnt from before the span is not in.
    spans.update(first_day=november + DAY)
    assert oldest() == (APRIL, APRIL)
    spans.update(first_day=november)
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    assert oldest() == (APRIL, APRIL)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), UTC)


@pytest.fixture
def calculated_without(
    site: Morning, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> WeatherKey:
    """The run that our copy could not get when the first days of January were calculated."""
    kept = five_days_kept(monkeypatch, settings, LAST - DAY, site.now)
    november = site.facts.history_from
    production_arrives(site, november, date(2026, 1, 4))
    weather_arrives(site)
    admit_extension_spans(point_fields(active_feeds().get()), [(november, LAST)], site.now)
    WeatherPointSpend.objects.update(extension_complete_at=site.now, extension_whole_at=site.now)
    boxes_arrive(site.now, *kept)
    cut_for(site.plant, site.now, *kept)
    lacking = WeatherKey(Model.ECMWF_IFS025, _midnight(JANUARY))
    leads = [
        WeatherKey(model, _midnight(day), "fixed_48h")
        for day in FIRST_DAYS
        for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL)
    ]
    runs = [
        WeatherKey(model, _midnight(JANUARY) + offset * DAY)
        for offset in range(-2, 2)
        for model in (Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE)
    ]
    held = [*leads, *(run for run in runs if run != lacking)]
    seed_held(site.plant, held, fetched_at=site.now)
    for day in FIRST_DAYS:
        unit = past_day_unit(site.plant, site.facts, day=day)
        RetrospectiveRequest.objects.filter(pk=unit.request_id).update(created_at=site.now)
        deliver_retrospective_unit(unit.pk)
    assert sorted(estimated_days(site)) == FIRST_DAYS
    # All others are left out.
    moved_to(LAST + 30 * DAY)
    site.now += DAY
    return lacking


def _reads(day: date) -> str:
    row = MethodIssue.objects.get(target_date=day)
    initialised: str = row.inputs["target_runs"][Model.ECMWF_IFS025]["initialised_at"]
    return initialised


def test_a_run_that_our_copy_gets_after_all_renews_the_day_that_lacked_it_once(
    site: Morning, calculated_without: WeatherKey
) -> None:
    def renewed() -> list[tuple[date, str, str]]:
        reconcile_retrospective(site.now)
        return deliver(site)

    second, run = JANUARY + DAY, calculated_without.first_hour
    assert _reads(second) == (run - DAY).isoformat()
    assert renewed() == []

    seed_held(site.plant, [calculated_without], fetched_at=site.now)
    spends = WeatherPointSpend.objects.all()
    # While more is on its way to the point, the day would be calculated twice.
    spends.update(extension_complete_at=None)
    assert renewed() == []
    spends.update(extension_complete_at=F("extension_whole_at"))
    site.now += HOUR
    # The sale for the day before closed first, and the day after has newer runs.
    assert renewed() == [(second, "replaced", "")]
    assert _reads(second) == run.isoformat()
    site.now += HOUR
    assert renewed() == []


def test_a_new_place_begins_with_a_year_of_weather_and_asks_for_the_rest_after_it(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"
    now = datetime(2027, 6, 1, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    *_, region, plant = make_site(first_day=OLD_PLANT, approved_at=now)
    open_feeds_for_approval(region, (plant,), now)
    year = date(2026, 6, 1)
    assert active_feeds().get().entry_first_day == year
    spans = WeatherExtensionSpan.objects.values_list("first_day", "until_day")
    assert spans.get() == (learning_start(), year)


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
