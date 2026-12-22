from collections.abc import Iterable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.incidents.candidates import RejectCandidate
from pyracast.incidents.models import StopDecision, StopVerdict
from pyracast.method_forecasts import stop_judgement_runtime
from pyracast.method_forecasts.assemble import HistoryThresholds
from pyracast.method_forecasts.inputs import (
    Prepared,
    WeatherSite,
    history_refusal,
    prepare,
    prepare_recorded_issue,
    recorded_inputs_match,
    undated_plant_facts,
)
from pyracast.method_forecasts.latest_production import latest_usable_production_day
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import OtherGenerationSpec, StorageSpec, capacity_rows
from pyracast.plants.models import Plant, PlantMethodFacts
from tests.support.domain import make_system
from tests.support.forecast_replay import (
    FIRST,
    ReplayPlant,
    fixed_history,
    history_hours,
    local_hour,
    replay_plant,
    rewrite,
    without,
)
from tests.support.method_issues import LIVE_SLOT, capacity_of, enrol_capacity
from tests.support.production_changes import edit, write
from tests.support.stop_questions import DAY, LIT, StandingPlant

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


@pytest.mark.parametrize("cause", ["price", "refused"])
def test_the_cause_of_a_stop_does_not_matter(site: StandingPlant, cause: str) -> None:
    if cause == "price":
        site.prices(MONDAY, range(10, 13))
    site.measure(MONDAY, range(10, 13))
    site.judge()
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
    seven_hours = HistoryThresholds(2, 3, 1, 7, 0, 2)
    assert history_refusal(site, (FIRST,), seven_hours, as_of=LIVE_SLOT) is None
    stood(issuing, STOOD, 9, 12)
    refusals = history_refusal(site, (FIRST,), seven_hours, as_of=LIVE_SLOT)
    assert refusals is not None
    assert refusals[FIRST].status == "short_meter_history"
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
