from collections.abc import Iterable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.candidates import RejectCandidate, review_candidate, take_back_refusal
from pyracast.incidents.models import OutageCandidate, StopDecision, StopVerdict
from pyracast.incidents.stop_decisions import settle_unseen_stop_questions
from pyracast.method_forecasts import stop_judgement_runtime
from pyracast.method_forecasts.assemble import HistoryThresholds
from pyracast.method_forecasts.forecast_update_observation import observe
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.inputs import (
    Prepared,
    WeatherSite,
    history_refusal,
    prepare,
    recorded_inputs_match,
    undated_plant_facts,
)
from pyracast.method_forecasts.latest_production import latest_usable_production_day
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import OtherGenerationSpec, StorageSpec, capacity_rows
from pyracast.plants.models import (
    ForecastUpdateState,
    MethodIssueVersion,
    Plant,
    PlantMethodFacts,
    SchemeKind,
)
from tests.support.domain import make_system
from tests.support.forecast_replay import (
    FIRST,
    ReplayPlant,
    fixed_history,
    history_hours,
    local_hour,
    prepare_recorded_issue,
    replay_plant,
    rewrite,
    without,
    without_reconcile_time_budget,
)
from tests.support.method_issues import LIVE_SLOT, capacity_of, enrol_capacity
from tests.support.outage_records import record_outage
from tests.support.production_changes import edit, write
from tests.support.stop_questions import DAY, LIT, RUNNING, StandingPlant, asked_stop

pytestmark = pytest.mark.django_db(transaction=True)

MONDAY, TUESDAY, WEDNESDAY = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)

STOOD, RETURNED = date(2026, 11, 26), date(2026, 11, 27)
BEFORE_SLOT = LIVE_SLOT - timedelta(hours=2)

type LocalHour = tuple[date, int]


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, settings: Any) -> StandingPlant:
    built = StandingPlant(monkeypatch, settings)
    enrol_capacity(
        built.plant,
        built.system.admin,
        timezone.now(),
        (replace(built.installed(), inverter_capacity_mw=100, inverter_station_count=20),),
    )
    built.clock(built.at(TUESDAY, 3))
    return built


def forecast_site(site: StandingPlant, plant: Plant | None = None) -> WeatherSite:
    plant = plant or site.plant
    region = plant.region
    facts, _ = PlantMethodFacts.objects.get_or_create(
        plant=plant,
        revision=1,
        defaults={
            "altitude_m": 1000,
            "latitude": region.latitude,
            "longitude": region.longitude,
            "history_from": MONDAY - DAY,
            "recorded_at": timezone.now(),
            "actor": site.system.admin,
            "reason": "First forecast",
        },
    )
    return WeatherSite(
        undated_plant_facts(region.latitude, region.longitude, site.zone, facts),
        facts,
        capacity_of(plant),
        timezone.now(),
        Mode.PAID,
        "net_export",
    )


def prepared_now(site: StandingPlant, plant: Plant | None = None) -> Prepared:
    return prepare(forecast_site(site, plant), timezone.now(), {})


def learnt_hours(prepared: Prepared, zone: str) -> set[LocalHour]:
    starts = (hour.start.astimezone(ZoneInfo(zone)) for hour in prepared.inputs.meter)
    return {(start.date(), start.hour) for start in starts}


def left_out(site: StandingPlant, *days: date, plant: Plant | None = None) -> list[LocalHour]:
    learnt = learnt_hours(prepared_now(site, plant), site.zone)
    return [(day, hour) for day in days for hour in range(24) if (day, hour) not in learnt]


def hours(day: date, *each: int) -> list[LocalHour]:
    return [(day, hour) for hour in each]


def next_day(site: StandingPlant, day: date, standing: Iterable[int] = (), **measured: Any) -> None:
    site.clock(site.at(day + DAY, 3))
    site.measure(day, standing, **measured)
    site.judge()


def test_the_zeros_of_a_stop_are_left_out_once_it_is_judged(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    assert left_out(site, MONDAY) == []
    site.judge()
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11, 12)
    assert prepared_now(site).manifest["stood_hours"] == [
        ["2026-11-02T07:00:00+00:00", "2026-11-02T10:00:00+00:00"]
    ]


def test_repeated_midday_zeros_leave_learning_only_after_a_strong_return(
    site: StandingPlant,
) -> None:
    stopped = [MONDAY + offset * DAY for offset in (6, 8, 12)]
    back = stopped[-1] + DAY
    site.clock(site.at(back, 18))
    for offset in range(6):
        site.measure(MONDAY + offset * DAY)
    for day in stopped:
        write(
            site.system,
            site.plant,
            [edit(site.at(day, h), power) for h, power in enumerate([10, 0, 0, 0, 0, 0.1], 9)],
        )
    write(site.system, site.plant, [edit(site.at(back, h), 50) for h in range(9, 15)])
    assert not prepared_now(site).unlearnt_hours
    site.clock(site.at(back + DAY, 10))
    current = prepared_now(site)
    assert current.unlearnt_hours == {site.at(day, h) for day in stopped for h in range(10, 14)}
    assert all((day, 14) in learnt_hours(current, site.zone) for day in stopped)
    assert not site.questions()
    original = forecast_site(site)
    elsewhere = replace(original, plant=replace(original.plant, timezone="Asia/Riyadh"))
    assert not prepare(elsewhere, original.slot, {}).unlearnt_hours
    site.clock(site.at(back + 2 * DAY, 10))
    site.measure(back + DAY, range(10, 15))
    assert not prepared_now(site).unlearnt_hours


def dim_after_noon(site: StandingPlant) -> None:
    def sky(model: str, start: datetime) -> float | None:
        bright = site.clear_sky(model, start)
        return 60.0 if bright and start >= site.at(MONDAY, 12) else bright

    site.sky(sky)


def test_dim_hours_beside_the_proof_are_left_out_too(site: StandingPlant) -> None:
    dim_after_noon(site)
    site.measure(MONDAY, range(10, 14))
    site.judge()
    [decision] = StopDecision.objects.all()
    assert len(decision.evidence["proven"]) == 2
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11, 12, 13)


def test_nothing_is_left_out_until_the_plant_produces_again(site: StandingPlant) -> None:
    site.measure(MONDAY, range(9, 11))
    site.judge()
    next_day(site, TUESDAY, range(14, 17))
    assert left_out(site, MONDAY, TUESDAY) == []
    assert prepared_now(site).manifest["stood_hours"] == []

    next_day(site, WEDNESDAY)
    assert left_out(site, MONDAY, TUESDAY, WEDNESDAY) == [
        *hours(MONDAY, 9, 10),
        *hours(TUESDAY, 14, 15, 16),
    ]


@pytest.mark.parametrize("later_stop", [True, False])
def test_retirement_keeps_forecast_inputs_and_learning_hours(
    site: StandingPlant, later_stop: bool
) -> None:
    site.measure(MONDAY, range(9, 11))
    site.judge()
    if later_stop:
        next_day(site, TUESDAY, range(14, 17))
    site.clock(site.at(MONDAY + 10 * DAY, 3))
    before = prepared_now(site)
    observed = observe(site.plant, timezone.now())
    assert bool(before.manifest["stood_hours"]) != later_stop
    assert len(site.questions()) == 1 + int(later_stop)
    settle_unseen_stop_questions(timezone.now())
    assert site.questions() == []
    after = prepared_now(site)
    assert after.manifest == before.manifest
    assert after.inputs == before.inputs
    assert observe(site.plant, timezone.now()) == observed


def test_silence_after_a_stop_is_no_return(site: StandingPlant) -> None:
    site.measure(MONDAY, range(11, 14), missing=range(14, 24))
    site.judge()
    assert left_out(site, MONDAY) == hours(MONDAY, *range(14, 24))
    site.clock(site.at(WEDNESDAY, 3))
    assert left_out(site, MONDAY) == hours(MONDAY, *range(14, 24))


def test_a_stop_without_proof_neither_leaves_out_nor_holds_back(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    site.sky(lambda _model, start: 400.0 if start < site.at(TUESDAY, 0) else None)
    next_day(site, TUESDAY, range(14, 17))
    assert site.verdicts() == ["asked", "light_missing"]
    assert left_out(site, MONDAY, TUESDAY) == hours(MONDAY, 10, 11, 12)


def test_an_unproven_stop_beside_a_record_stays_in_the_history(site: StandingPlant) -> None:
    site.sky(lambda _model, _start: None)
    site.record(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.measure(MONDAY, range(10, 14))
    site.judge()
    assert site.verdicts() == ["recorded"]
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11)


def test_a_recorded_open_stop_no_longer_holds_the_older_zeros_back(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    next_day(site, TUESDAY, range(14, 17))
    assert left_out(site, MONDAY, TUESDAY) == []
    site.record(site.at(TUESDAY, 14), site.at(TUESDAY, 17))
    assert left_out(site, MONDAY, TUESDAY) == [
        *hours(MONDAY, 10, 11, 12),
        *hours(TUESDAY, 14, 15, 16),
    ]


def test_the_night_between_two_recorded_days_does_not_hold_the_older_zeros_back(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, (9, 10, 14, 15, 16))
    site.judge()
    next_day(site, TUESDAY, LIT)
    assert left_out(site, MONDAY, TUESDAY) == []
    site.record(site.at(MONDAY, 14), site.at(MONDAY, 17))
    site.record(site.at(TUESDAY, 8), site.at(TUESDAY, 17))
    assert set(hours(MONDAY, 9, 10)) <= set(left_out(site, MONDAY))


def test_a_doubted_clock_beside_a_record_proves_nothing(site: StandingPlant) -> None:
    site.record(site.at(MONDAY, 10), site.at(MONDAY, 11))
    site.measure(MONDAY, range(10, 13))
    night = [site.at(MONDAY, hour) for hour in (1, 2)]
    held = dict(
        site.plant.productionobservation_set.filter(starts_at__in=night).values_list(
            "starts_at", "pk"
        )
    )
    write(site.system, site.plant, [edit(at, 30, revision_id=held[at]) for at in night])
    site.judge()
    assert site.verdicts() == ["recorded"]
    assert left_out(site, MONDAY) == hours(MONDAY, 10)


@pytest.mark.parametrize("cause", ["price", "refused", "older"])
def test_the_cause_of_a_stop_does_not_matter(site: StandingPlant, cause: str) -> None:
    if cause == "older":
        site.clock(site.at(MONDAY + 8 * DAY, 3))
    if cause == "price":
        site.pay(SchemeKind.MARKET)
        site.prices(MONDAY, range(10, 13))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["asked" if cause == "refused" else cause]
    if cause == "refused":
        site.review(site.questions()[0], RejectCandidate("no"))
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11, 12)


def test_a_corrected_reading_brings_the_hours_back(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    before = prepared_now(site)
    known = forecast_site(site)
    site.clock(site.at(TUESDAY, 5))
    site.measure(MONDAY)
    site.judge()
    assert left_out(site, MONDAY) == []
    assert prepare(known, known.slot, {}).inputs.meter == before.inputs.meter


@pytest.mark.parametrize(
    ("standing", "kept_out"), [((), ()), ((10, 11, 14), (10, 11, 14)), ((13, 14), (13, 14))]
)
def test_a_corrected_reading_is_learnt_although_its_question_was_refused(
    site: StandingPlant, standing: tuple[int, ...], kept_out: tuple[int, ...]
) -> None:
    site.measure(MONDAY, range(10, 15))
    site.judge()
    site.review(site.questions()[0], RejectCandidate("wrong readings"))
    site.measure(MONDAY, standing)
    site.judge()
    assert left_out(site, MONDAY) == hours(MONDAY, *kept_out)


def unlearnt(site: StandingPlant, *days: date) -> list[LocalHour]:
    return [hour for hour in left_out(site, *days) if hour[1] in LIT]


def test_the_zeros_of_a_running_plant_teach_nothing_until_it_is_measured_again(
    site: StandingPlant,
) -> None:
    thursday = WEDNESDAY + DAY
    site.measure(MONDAY, LIT)
    site.judge()
    assert unlearnt(site, MONDAY) == []
    site.clock(site.at(TUESDAY, 12))
    site.measure(TUESDAY, LIT, missing=range(12, 24))
    [card] = site.questions()
    site.review(card, RUNNING)
    assert unlearnt(site, MONDAY, TUESDAY) == [*hours(MONDAY, *LIT), *hours(TUESDAY, *LIT)]

    next_day(site, TUESDAY, LIT)
    next_day(site, WEDNESDAY, LIT)
    next_day(site, thursday)
    assert unlearnt(site, MONDAY, TUESDAY, WEDNESDAY, thursday) == [
        (day, hour) for day in (MONDAY, TUESDAY, WEDNESDAY) for hour in LIT
    ]
    assert [row.pk for row in site.questions()] == [card.pk]


def test_the_rest_of_a_plant_with_a_loss_shows_that_it_is_measured_again(
    site: StandingPlant,
) -> None:
    # 0.7 MW of a plant of 100 MW with a tenth of its panels in service.
    record_outage(
        site.system, site.plant, site.at(MONDAY, 0), None, "reduced_capacity", panels_mw=13
    )
    site.measure(MONDAY, LIT)
    site.judge()
    [card] = site.questions()
    site.review(card, RUNNING)
    site.clock(site.at(WEDNESDAY, 3))
    # The hours that nobody has judged yet show it as well.
    write(site.system, site.plant, [edit(site.at(TUESDAY, hour), 0.7) for hour in LIT])
    assert unlearnt(site, MONDAY, TUESDAY) == hours(MONDAY, *LIT)


def test_an_answer_taken_back_asks_again_and_the_zeros_count(site: StandingPlant) -> None:
    site.measure(MONDAY, LIT)
    site.judge()
    [card] = site.questions()
    site.review(card, RUNNING)
    next_day(site, TUESDAY, LIT)
    assert len(unlearnt(site, MONDAY, TUESDAY)) == 2 * len(LIT)
    assert site.take_back(card).review_status == "pending"
    assert unlearnt(site, MONDAY, TUESDAY) == []
    site.judge()
    [again] = site.questions()
    assert (again.pk, again.observed_through) == (card.pk, site.at(TUESDAY, 17))


def test_true_readings_that_arrive_late_are_learnt(site: StandingPlant) -> None:
    site.measure(MONDAY, LIT)
    site.judge()
    site.review(site.questions()[0], RUNNING)
    next_day(site, TUESDAY, LIT)
    site.measure(MONDAY)
    site.judge()
    assert unlearnt(site, MONDAY, TUESDAY) == hours(TUESDAY, *LIT)
    site.measure(TUESDAY)
    site.judge()
    assert unlearnt(site, MONDAY, TUESDAY) == []


@pytest.mark.parametrize("answered_late", [False, True])
def test_dim_zeros_of_the_run_stay_out_once_the_plant_produces(
    site: StandingPlant, answered_late: bool
) -> None:
    site.sky(
        lambda model, start: (
            20.0
            if site.at(TUESDAY, 8) <= start < site.at(TUESDAY, 17)
            else site.clear_sky(model, start)
        )
    )
    site.measure(MONDAY, LIT)
    site.judge()
    [card] = site.questions()
    if not answered_late:
        site.review(card, RUNNING)
    next_day(site, TUESDAY, LIT)
    next_day(site, WEDNESDAY)
    if answered_late:
        site.review(card, RUNNING)
    zeros = [*hours(MONDAY, *LIT), *hours(TUESDAY, *LIT)]
    assert unlearnt(site, MONDAY, TUESDAY, WEDNESDAY) == zeros
    site.judge()
    assert unlearnt(site, MONDAY, TUESDAY, WEDNESDAY) == zeros


def test_a_stop_after_late_readings_of_production_is_asked_about(site: StandingPlant) -> None:
    site.measure(MONDAY, LIT)
    site.judge()
    site.review(site.questions()[0], RUNNING)
    site.measure(MONDAY)
    next_day(site, TUESDAY, LIT)
    assert [row.review_status for row in site.questions()] == ["rejected", "pending"]
    assert unlearnt(site, MONDAY, TUESDAY) == []


def test_a_stop_after_a_day_of_production_is_not_covered_by_the_answer(
    site: StandingPlant,
) -> None:
    thursday = WEDNESDAY + DAY
    site.measure(MONDAY, LIT)
    site.judge()
    site.review(site.questions()[0], RUNNING)
    next_day(site, TUESDAY)
    next_day(site, WEDNESDAY, LIT)
    assert [row.review_status for row in site.questions()] == ["rejected", "pending"]
    assert unlearnt(site, MONDAY, TUESDAY, WEDNESDAY) == hours(MONDAY, *LIT)
    next_day(site, thursday)
    assert unlearnt(site, WEDNESDAY, thursday) == hours(WEDNESDAY, *LIT)


def test_false_zeros_no_longer_hold_the_zeros_of_an_older_stop(site: StandingPlant) -> None:
    site.measure(MONDAY, range(9, 11))
    site.judge()
    next_day(site, TUESDAY, LIT)
    assert unlearnt(site, MONDAY, TUESDAY) == []
    site.review(site.questions()[1], RUNNING)
    assert unlearnt(site, MONDAY, TUESDAY) == [*hours(MONDAY, 9, 10), *hours(TUESDAY, *LIT)]


def test_an_open_stop_judged_again_after_the_cutoff_still_holds_the_older_zeros(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, (9, 10, 14, 15, 16))
    site.judge()
    known = forecast_site(site)
    next_day(site, TUESDAY, range(8, 11))
    assert prepare(known, known.slot, {}).manifest["stood_hours"] == []
    assert set(hours(MONDAY, 9, 10, 14, 15, 16)) <= set(left_out(site, MONDAY))


def test_a_judgement_after_the_cutoff_is_not_known_yet(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    known = forecast_site(site)
    site.clock(site.at(TUESDAY, 4))
    site.judge()
    assert prepare(known, known.slot, {}).manifest["stood_hours"] == []
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11, 12)


def test_one_standing_quarter_takes_its_hour_out(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 12), minutes=15)
    quarter = site.at(MONDAY, 12)
    reading = site.plant.productionobservation_set.get(starts_at=quarter)
    write(site.system, site.plant, [edit(quarter, 0, minutes=15, revision_id=reading.pk)])
    site.judge()
    [decision] = StopDecision.objects.all()
    assert decision.ends_at == quarter + timedelta(minutes=15)
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11, 12)


def test_a_stop_over_midnight_is_left_out_from_its_first_to_its_last_hour(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, range(14, 17))
    site.judge()
    next_day(site, TUESDAY, range(8, 11))
    daylight = [hour for hour in left_out(site, MONDAY, TUESDAY) if hour[1] in LIT]
    assert daylight == [*hours(MONDAY, 14, 15, 16), *hours(TUESDAY, 8, 9, 10)]


@pytest.mark.parametrize(
    "installed",
    [
        {"storage": StorageSpec(present=True)},
        {"other_generation": OtherGenerationSpec(present=True)},
    ],
    ids=["battery", "second source"],
)
def test_a_meter_that_cannot_show_a_stop_leaves_nothing_out(
    site: StandingPlant, installed: dict[str, Any]
) -> None:
    changed = replace(site.installed(), **installed)
    enrol_capacity(site.plant, site.system.admin, timezone.now(), (changed,))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["shared_meter"]
    assert left_out(site, MONDAY) == []


def test_a_plant_known_by_its_panels_and_export_limit_alone_is_served_too(
    site: StandingPlant,
) -> None:
    unknown = replace(
        site.installed(), inverter_capacity_mw=None, inverter_station_count=None, stations=()
    )
    enrol_capacity(site.plant, site.system.admin, timezone.now(), (unknown,))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11, 12)


def test_a_battery_keeps_the_hours_beside_a_record_in_the_history(site: StandingPlant) -> None:
    dim_after_noon(site)
    changed = replace(site.installed(), storage=StorageSpec(present=True))
    enrol_capacity(site.plant, site.system.admin, timezone.now(), (changed,))
    site.record(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["recorded"]
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11)


def test_a_battery_on_one_day_of_a_longer_stop_keeps_its_hours_in_the_history(
    site: StandingPlant,
) -> None:
    panels = site.installed()
    battery = StorageSpec(present=True)
    enrol_capacity(
        site.plant,
        site.system.admin,
        timezone.now(),
        (
            panels,
            replace(panels, entry=2, first_day=TUESDAY, storage=battery),
            replace(panels, entry=3, first_day=WEDNESDAY),
        ),
    )

    def bright_on_tuesday_alone(model: str, start: datetime) -> float | None:
        bright = site.clear_sky(model, start)
        return bright if site.at(TUESDAY, 0) <= start < site.at(WEDNESDAY, 0) else bright and 150.0

    site.sky(bright_on_tuesday_alone)
    site.record(site.at(TUESDAY, 8), site.at(TUESDAY, 17))
    site.measure(MONDAY, [16])
    next_day(site, TUESDAY, LIT)
    next_day(site, WEDNESDAY, [8])
    assert site.verdicts() == ["recorded"]
    assert left_out(site, MONDAY, WEDNESDAY) == []


def test_two_plants_on_one_weather_point_leave_out_their_own_hours(site: StandingPlant) -> None:
    other = make_system(approved=True, label="other")
    neighbour = site.new_plant(other)
    enrol_capacity(
        neighbour, site.system.admin, timezone.now(), capacity_rows(capacity_of(site.plant))
    )
    site.measure(MONDAY, range(10, 13))
    site.measure(MONDAY, range(13, 15), plant=neighbour, system=other)
    site.judge()
    stop_judgement_runtime.deliver_stop_judgement(neighbour.pk)
    assert left_out(site, MONDAY) == hours(MONDAY, 10, 11, 12)
    assert left_out(site, MONDAY, plant=neighbour) == hours(MONDAY, 13, 14)


@pytest.fixture
def issuing(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> ReplayPlant:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(date(2026, 11, 23), 5)
    return rp


def measured(rp: ReplayPlant, day: date, each: Iterable[int], energy_mwh: float) -> None:
    rp.at(BEFORE_SLOT)
    write(rp.system, rp.plant, [edit(local_hour(day, hour), energy_mwh) for hour in each])


def stood(rp: ReplayPlant, day: date, first: int, end: int) -> StopDecision:
    return StopDecision.objects.create(
        plant=rp.plant,
        starts_at=local_hour(day, first),
        ends_at=local_hour(day, end),
        still_standing=False,
        verdict=StopVerdict.PRICE,
        evidence={"proven": [local_hour(day, first).isoformat()]},
        engine_version="stops-1",
        decided_at=BEFORE_SLOT,
    )


def test_an_issue_is_replayed_with_the_stops_it_left_out(issuing: ReplayPlant) -> None:
    measured(issuing, STOOD, range(9, 12), 0)
    measured(issuing, STOOD, range(12, 16), 15)
    decision = stood(issuing, STOOD, 9, 12)
    issuing.morning()
    issue = issuing.issue_on(FIRST)
    spans = [[local_hour(STOOD, 9).isoformat(), local_hour(STOOD, 12).isoformat()]]
    assert issue.inputs["stood_hours"] == spans

    StopDecision.objects.filter(pk=decision.pk).update(withdrawn_at=BEFORE_SLOT)
    replayed = prepare_recorded_issue(issue)
    assert recorded_inputs_match(issue, replayed)
    assert replayed.manifest["stood_hours"] == spans
    assert history_hours(replayed.inputs, STOOD) == {
        local_hour(STOOD, hour) for hour in range(12, 16)
    }


def test_an_issue_made_before_stops_were_left_out_keeps_every_hour(issuing: ReplayPlant) -> None:
    measured(issuing, STOOD, range(9, 12), 0)
    measured(issuing, STOOD, range(12, 16), 15)
    issuing.morning()
    issue = issuing.issue_on(FIRST)
    older = rewrite(issue, inputs=without(issue.inputs, "stood_hours"))
    stood(issuing, STOOD, 9, 12)
    replayed = prepare_recorded_issue(older)
    assert recorded_inputs_match(older, replayed)
    assert replayed.inputs in issuing.issued_calls


def test_enough_history_is_counted_without_the_stops(issuing: ReplayPlant) -> None:
    measured(issuing, STOOD, range(9, 12), 0)
    measured(issuing, STOOD, range(12, 16), 15)
    issuing.at(LIVE_SLOT)
    issuing.facts.plant = issuing.plant
    region = issuing.plant.region
    site = WeatherSite(
        undated_plant_facts(39.0, 35.0, region.timezone, issuing.facts),
        issuing.facts,
        capacity_of(issuing.plant),
        LIVE_SLOT,
        Mode.PAID,
        issuing.configuration.measurement_basis,
    )
    seven_hours = HistoryThresholds(2, 3, 1, 7, 2)
    assert history_refusal(site, (FIRST,), seven_hours, as_of=LIVE_SLOT) is None
    stood(issuing, STOOD, 9, 12)
    refusals = history_refusal(site, (FIRST,), seven_hours, as_of=LIVE_SLOT)
    assert refusals is not None
    assert set(refusals[FIRST].member_meter_counts) == {(1, 4)}


def test_a_day_that_stood_is_not_the_last_production_day(issuing: ReplayPlant) -> None:
    measured(issuing, STOOD - DAY, range(9, 14), 15)
    measured(issuing, STOOD, range(9, 14), 0)
    measured(issuing, RETURNED, range(9, 11), 15)
    stood(issuing, STOOD, 9, 14)
    issuing.morning()
    issue = issuing.issue_on(FIRST)
    rows = capacity_rows(issue.capacity)
    assert latest_usable_production_day(issue, rows=rows) == STOOD - DAY
    older = rewrite(issue, inputs=without(issue.inputs, "stood_hours"))
    assert latest_usable_production_day(older, rows=rows) == STOOD


def recompute(rp: ReplayPlant, now: datetime) -> None:
    rp.at(now)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(now)
    for state in ForecastUpdateState.objects.order_by("pk"):
        deliver_forecast_update(state.pk, bypass_admission=True)


def newest_hours(rp: ReplayPlant, day: date) -> set[datetime]:
    """The hours of the day that the newest calculation of tomorrow's forecast learnt from."""
    version = MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).latest("version_number")
    assert version.committed_at == timezone.now()
    return history_hours(rp.issued_calls[-1], day)


def test_an_answer_and_its_withdrawal_recompute_tomorrow(issuing: ReplayPlant) -> None:
    measured(issuing, STOOD, range(9, 12), 15)
    measured(issuing, STOOD, range(12, 16), 0)
    measured(issuing, RETURNED, range(9, 16), 0)
    card = asked_stop(issuing.plant, local_hour(STOOD, 12), local_hour(STOOD, 16))
    issuing.morning()
    zeros = {local_hour(STOOD, hour) for hour in range(12, 16)}
    zeros_later = {local_hour(RETURNED, hour) for hour in range(9, 16)}
    assert zeros <= history_hours(issuing.issued_calls[-1], STOOD)
    recompute(issuing, LIVE_SLOT + timedelta(hours=1))
    assert not MethodIssueVersion.objects.exists()

    scope = (
        Member(issuing.system.member),
        issuing.system.tenant.pk,
        issuing.system.region.pk,
        issuing.plant.pk,
    )
    issuing.at(LIVE_SLOT + timedelta(hours=2))
    review_candidate(*scope, candidate_id=card.pk, expected_revision=1, decision=RUNNING)
    recompute(issuing, LIVE_SLOT + timedelta(hours=2, minutes=1))
    assert newest_hours(issuing, STOOD) == {local_hour(STOOD, hour) for hour in range(9, 12)}
    assert not newest_hours(issuing, RETURNED) & zeros_later
    written = MethodIssueVersion.objects.count()
    recompute(issuing, LIVE_SLOT + timedelta(hours=2, minutes=2))
    assert MethodIssueVersion.objects.count() == written

    issuing.at(LIVE_SLOT + timedelta(hours=3))
    take_back_refusal(*scope, candidate_id=card.pk, expected_revision=2)
    recompute(issuing, LIVE_SLOT + timedelta(hours=3, minutes=1))
    assert zeros <= newest_hours(issuing, STOOD)
    assert zeros_later <= newest_hours(issuing, RETURNED)


def test_an_answer_given_while_the_plant_is_scanned_is_not_overlooked(
    issuing: ReplayPlant,
) -> None:
    issuing.at(BEFORE_SLOT)
    card = asked_stop(issuing.plant, local_hour(STOOD, 12), local_hour(STOOD, 16))
    plant = issuing.plant
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=BEFORE_SLOT)
    plant.refresh_from_db()
    seen = observe(plant, LIVE_SLOT)
    review_candidate(
        Member(issuing.system.member),
        issuing.system.tenant.pk,
        issuing.system.region.pk,
        plant.pk,
        candidate_id=card.pk,
        expected_revision=1,
        decision=RUNNING,
    )
    plant.refresh_from_db()
    assert plant.forecast_updates_dirty_since == BEFORE_SLOT
    assert observe(plant, LIVE_SLOT).identity != seen.identity


def test_an_issue_is_replayed_with_the_false_zeros_it_left_out(issuing: ReplayPlant) -> None:
    measured(issuing, STOOD, range(9, 12), 15)
    measured(issuing, STOOD, range(12, 16), 0)
    card = asked_stop(issuing.plant, local_hour(STOOD, 12), local_hour(STOOD, 16))
    OutageCandidate.objects.filter(pk=card.pk).update(
        review_status="rejected", reviewed_at=BEFORE_SLOT, reviewed_by=issuing.system.member
    )
    issuing.morning()
    issue = issuing.issue_on(FIRST)
    OutageCandidate.objects.filter(pk=card.pk).update(
        review_status="pending", reviewed_at=None, reviewed_by=None
    )
    replayed = prepare_recorded_issue(issue)
    assert recorded_inputs_match(issue, replayed)
    assert replayed.manifest["false_zeros"] == issue.inputs["false_zeros"]
    assert history_hours(replayed.inputs, STOOD) == {
        local_hour(STOOD, hour) for hour in range(9, 12)
    }
