from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connections
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.hosted_weather.models import WeatherPointSpend
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import operator
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.models import RetrospectiveUnit
from pyracast.method_forecasts.operator import proposed_facts, store_facts
from pyracast.method_forecasts.readiness import plant_forecast_reasons
from pyracast.method_forecasts.retrospective import day_ahead_slot
from pyracast.method_forecasts.retrospective_reconcile import reconcile_retrospective
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import Correct, capacity_rows, history_start
from pyracast.plants.models import Plant, PlantMethodFacts, ProductionObservation
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.present_version import PRESENT_VERSION
from tests.support.centre_weather import keep_point_history_gaps
from tests.support.kept_archive import boxes_arrive, cut_for, five_days_kept
from tests.support.method_facts import CELL_A, make_site, seed_run
from tests.support.method_issues import capacity_of
from tests.support.past_days import QUALIFYING
from tests.support.retrospective import held_issue
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
TYPED = date(2026, 12, 5)
REAL = date(2019, 6, 1)


@pytest.fixture(autouse=True)
def paid_weather(settings: LazySettings) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"


def correct(member: User, plant: Plant, start: date = REAL) -> None:
    revise_plant(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        PlantParameters(name=plant.name, production_start=start),
    )
    correct_capacity(member, plant, start)


def correct_capacity(member: User, plant: Plant, start: date) -> None:
    capacity = capacity_of(plant)
    (row,) = capacity_rows(capacity)
    save_capacity(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        capacity.revision,
        Correct(replace(row, first_day=start)),
    )


def starts(plant: Plant) -> list[date]:
    facts = PlantMethodFacts.objects.filter(plant=plant).order_by("revision")
    return list(facts.values_list("history_from", flat=True))


@pytest.mark.parametrize("corrected_before_weather", [True, False])
def test_a_corrected_production_start_opens_the_uploaded_year(
    monkeypatch: pytest.MonkeyPatch, corrected_before_weather: bool
) -> None:
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    member, *_, plant = make_site(first_day=TYPED, approved_at=now)

    if corrected_before_weather:
        correct(member, plant)
    seed_run(*CELL_A, fetched_at=now)
    operator.reconcile_method_facts(now)
    if not corrected_before_weather:
        assert PlantMethodFacts.objects.get(plant=plant).history_from == TYPED
        now += HOUR
        correct(member, plant)
    now += DAY
    current = Plant.objects.get(pk=plant.pk)
    configuration = current.current_configuration
    assert configuration is not None
    noon = local_day_bounds(date(2026, 6, 1), "Europe/Istanbul")[0] + 9 * HOUR
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=current,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=noon + day * DAY + hour * HOUR,
            ends_at=noon + day * DAY + (hour + 1) * HOUR,
            energy_mwh=20,
            quality="valid",
            source="file",
            recorded_by=member,
        )
        for day in range(180)
        for hour in range(8)
    )
    now += HOUR
    operator.reconcile_method_facts(now)
    facts = PlantMethodFacts.objects.filter(plant=plant).latest("revision")
    learned_from = history_start(facts.history_from, capacity_of(plant))
    offered = proposed_facts(current, now.date(), as_of=now, mode=Mode.PAID).history_from
    codes = [reason.code.value for reason in plant_forecast_reasons(current, now=now)]
    assert (learned_from, "no_production_data" in codes) == (date(2025, 12, 8), False), (
        offered,
        codes,
    )


def test_a_start_is_recorded_once_and_never_by_the_passing_of_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    member, *_, corrected = make_site(first_day=TYPED, approved_at=now, label="corrected")
    *_, untouched = make_site(first_day=TYPED, approved_at=now, label="untouched")
    *_, old = make_site(first_day=REAL, approved_at=now, label="old")

    def week() -> None:
        nonlocal now
        for _ in range(7):
            now += DAY
            operator.reconcile_method_facts(now)

    week()
    correct(member, corrected, date(2026, 6, 1))
    week()
    assert starts(corrected) == [TYPED, date(2026, 6, 1)]
    correct_capacity(member, corrected, date(2026, 8, 1))
    week()
    correct(member, corrected)
    week()
    assert starts(corrected) == [TYPED, date(2026, 6, 1), date(2025, 12, 8)]
    assert (starts(untouched), starts(old)) == ([TYPED], [date(2025, 12, 8)])
    altitudes = PlantMethodFacts.objects.filter(plant=corrected).values_list(
        "altitude_m", "source_run_id"
    )
    assert len(set(altitudes)) == 1


def test_a_corrected_start_opens_no_day_before_the_year_that_is_learnt_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    first_learnt = date(2025, 12, 8)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    member, *_, plant = make_site(first_day=first_learnt, approved_at=now)
    operator.reconcile_method_facts(now)
    now += HOUR
    correct(member, plant)
    assert operator.reconcile_method_facts(now) == []
    assert starts(plant) == [first_learnt]


def test_a_corrected_start_does_not_wait_for_the_archive(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    member, *_, plant = make_site(first_day=TYPED, approved_at=now)
    operator.reconcile_method_facts(now)
    now += HOUR
    correct(member, plant)
    operator.reconcile_method_facts(now)
    assert starts(plant) == [TYPED, date(2025, 11, 1)]


def test_a_past_that_can_begin_no_earlier_is_renewed_for_the_closing(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    earliest = date(2025, 11, 1)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    kept = five_days_kept(monkeypatch, settings, now.date() - DAY, now)
    member, *_, plant = make_site(first_day=earliest, approved_at=now)
    weather_feed(plant)
    operator.reconcile_method_facts(now)
    correct(member, plant)
    plant.refresh_from_db()
    facts = PlantMethodFacts.objects.get(plant=plant)
    for day in QUALIFYING:
        slot = day_ahead_slot(day).slot_at
        held_issue(facts, day=day, slot=slot, issued_at=now, version=PRESENT_VERSION)
    keep_point_history_gaps(*CELL_A, now)
    boxes_arrive(now, *kept)
    cut_for(plant, now, *kept)

    now += HOUR
    operator.reconcile_method_facts(now)
    assert starts(plant) == [earliest]
    WeatherPointSpend.objects.update(extension_complete_at=now, extension_next_work_at=None)
    for _ in range(2):
        reconcile_retrospective(now)
    waiting = RetrospectiveUnit.objects.filter(status="pending", replaces_issue_id__isnull=False)
    assert set(waiting.values_list("target_date", flat=True)) >= set(QUALIFYING)


def test_a_start_that_a_person_set_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    member, admin, _, region, plant = make_site(first_day=TYPED, approved_at=now)
    operator.reconcile_method_facts(now)
    store_facts(
        admin, plant, 830, TYPED, "Survey", expected_revision=1, region_revision=region.revision
    )
    now += HOUR
    correct(member, plant)
    assert operator.reconcile_method_facts(now) == []
    assert starts(plant) == [TYPED, TYPED]


def test_two_reconciles_at_once_record_one_corrected_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    member, *_, plant = make_site(first_day=TYPED, approved_at=now)
    operator.reconcile_method_facts(now)
    now += HOUR
    correct(member, plant)
    both_found_it = Barrier(2, timeout=10)
    record = operator._record_candidate_facts

    def together(*candidate: Any) -> PlantMethodFacts | None:
        both_found_it.wait()
        return record(*candidate)

    monkeypatch.setattr(operator, "_record_candidate_facts", together)

    def reconcile(_: int) -> int:
        try:
            return len(operator.reconcile_method_facts(now))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(reconcile, range(2))) == 1
    assert starts(plant) == [TYPED, date(2025, 12, 8)]
