from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from django.db import transaction
from django.utils import timezone, translation
from dramatiq.brokers.stub import StubBroker

from pyracast.hosted_weather.models import SatelliteLightDay, WeatherReceipt
from pyracast.incidents.candidate_retirement import withdraw_unbacked_candidates
from pyracast.incidents.candidates import (
    ConfirmCandidate,
    RejectCandidate,
    sync_signals,
)
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence, StopDecision
from pyracast.incidents.open_losses import open_loss_prompts_known_at
from pyracast.method_forecasts import stop_judgement_runtime, stop_light
from pyracast.method_forecasts.stop_judgement_runtime import (
    deliver_stop_judgement,
    dispatch_stop_judgements,
)
from pyracast.notifications.presentation import open_loss_prompts
from pyracast.notifications.rendering import ForecastMail, format_open_loss_prompt
from pyracast.notifications.report_data import serialize_open_loss_prompt
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.satellite import LIGHT_MODELS
from pyracast.orchestration.kinds import STOP_JUDGEMENT, register_actors
from pyracast.plants.capacity import (
    OtherGenerationSpec,
    StorageSpec,
    capacity_rows,
    current_capacity,
)
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.models import Plant
from pyracast.plants.outage_signals import OutageSignal
from pyracast.retention import RETENTION
from tests.support.domain import make_system
from tests.support.method_issues import enrol_capacity
from tests.support.stop_questions import DAY, HOUR, ISTANBUL, LIT, StandingPlant

pytestmark = pytest.mark.django_db(transaction=True)

MONDAY, TUESDAY, WEDNESDAY = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, settings: Any) -> StandingPlant:
    built = StandingPlant(monkeypatch, settings)
    built.clock(built.at(TUESDAY, 3))
    return built


def signal(start: datetime, end: datetime, kind: str = "short_stop") -> OutageSignal:
    evidence = {"comparison_intervals": [[start.isoformat(), end.isoformat()]]}
    return OutageSignal(kind, start, end, end, 1.0, 0.0, 30.0, "recovered", evidence, "test")  # type: ignore[arg-type]


def test_yesterdays_stop_opens_one_question_with_its_hours(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    since, due = site.marks()
    assert (since, due) == (site.at(MONDAY, 0), timezone.now())
    site.judge()

    [card] = site.questions()
    assert (card.starts_at, card.ends_at) == (site.at(MONDAY, 10), site.at(MONDAY, 13))
    assert (card.status, card.review_status, card.revision) == ("recovered", "pending", 1)
    assert card.actual_mwh == 0
    assert card.expected_mwh == pytest.approx(3 * 130 * 0.4)
    [decision] = StopDecision.objects.all()
    assert (decision.verdict, decision.candidate_id) == ("asked", card.pk)
    assert decision.engine_version == card.algorithm_version == "stops-1"
    assert decision.evidence["light_wm2"] == [[400.0] * 3] * 3
    assert site.marks() == (None, None)

    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert [row.revision for row in site.questions()] == [1]


def test_a_healthy_day_asks_nothing_and_missing_readings_are_no_stop(site: StandingPlant) -> None:
    site.measure(MONDAY, missing=range(10, 13))
    site.judge()
    assert site.verdicts() == []


def test_quarter_hours_are_judged_like_hours(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 12), minutes=15)
    site.judge()
    [card] = site.questions()
    assert (card.starts_at, card.ends_at) == (site.at(MONDAY, 10), site.at(MONDAY, 12))


def test_a_stop_until_dusk_goes_on_until_production_returns(site: StandingPlant) -> None:
    site.measure(MONDAY, range(14, 17))
    site.judge()
    [card] = site.questions()
    assert (card.status, card.ends_at) == ("ongoing", None)
    assert card.observed_through == site.at(MONDAY, 17)

    site.clock(site.at(WEDNESDAY, 3))
    site.measure(TUESDAY, range(8, 11))
    site.judge()
    [card] = site.questions()
    assert (card.starts_at, card.ends_at) == (site.at(MONDAY, 14), site.at(TUESDAY, 11))
    assert (card.status, card.revision) == ("recovered", 2)
    assert OutageCandidateEvidence.objects.filter(candidate=card).count() == 2


def test_the_morning_mail_asks_only_while_the_plant_still_stands(site: StandingPlant) -> None:
    def lines(language: str = "en") -> list[str]:
        prompts = open_loss_prompts_known_at(site.plant.pk, timezone.now(), ISTANBUL)
        stored = [cast(Mapping[str, Any], serialize_open_loss_prompt(row)) for row in prompts]
        mail = cast(ForecastMail, SimpleNamespace(outages_url="https://app.test/outages/"))
        with translation.override(language):
            shown = format_open_loss_prompt(
                open_loss_prompts(stored), DisplayUnits.from_payload(None), mail
            )
        return cast(list[str], shown["text_loss_lines"])

    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert lines() == []

    site.measure(MONDAY, range(14, 17))
    site.judge()
    assert lines() == [
        "The plant produced nothing yesterday from 14:00 until the evening. Is it producing again?"
    ]
    assert lines("tr") == [
        "Santral dün 14:00 sonras\u0131nda akşama kadar üretmedi. "
        "Üretim yeniden başlad\u0131 m\u0131?"
    ]
    site.clock(site.at(WEDNESDAY, 3))
    assert lines() == []
    site.measure(TUESDAY, LIT)
    site.judge()
    assert lines() == [
        "The plant has produced nothing since 2 Nov 2026 14:00. Is it producing again?"
    ]
    site.review(site.questions()[0], RejectCandidate("cleaning"))
    assert lines() == []


def test_a_correction_moves_or_withdraws_an_open_question(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    site.measure(MONDAY, range(11, 13))
    site.judge()
    [card] = site.questions()
    assert (card.starts_at, card.revision) == (site.at(MONDAY, 11), 2)

    site.measure(MONDAY)
    site.judge()
    assert site.questions() == []
    card.refresh_from_db()
    assert card.retired_at is not None
    assert StopDecision.objects.get().withdrawn_at == timezone.now()


@pytest.mark.parametrize("answer", ["confirm", "reject"])
def test_an_answered_question_stays_as_it_was_asked(site: StandingPlant, answer: str) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [card] = site.questions()
    values = {
        "kind": "other",
        "title": "Stop",
        "notes": "",
        "starts_at": card.starts_at,
        "ends_at": card.ends_at,
        "effect": "plant_stopped",
        "stations_out": [],
        "available_dc_mw": None,
    }
    site.review(card, ConfirmCandidate(values) if answer == "confirm" else RejectCandidate("no"))
    site.measure(MONDAY, range(10, 15))
    site.judge()
    # A record says nothing about the hours after it; "no outage" speaks for the whole event.
    further = [row.starts_at for row in site.questions() if row.pk != card.pk]
    assert further == ([site.at(MONDAY, 13)] if answer == "confirm" else [])
    site.measure(MONDAY)
    site.judge()
    [after] = site.questions()
    assert (after.pk, after.ends_at) == (card.pk, card.ends_at)
    assert site.verdicts() == ["asked"]


@pytest.mark.parametrize(
    ("record", "verdicts"),
    [
        ((10, 13, "plant_stopped"), ["recorded"]),
        ((9, 14, "unknown"), ["recorded"]),
        ((10, 11, "plant_stopped"), ["asked"]),
    ],
)
def test_a_record_leaves_only_the_proven_hours_beyond_it(
    site: StandingPlant, record: tuple[int, int, str], verdicts: list[str]
) -> None:
    first, last, effect = record
    site.record(site.at(MONDAY, first), site.at(MONDAY, last), effect)
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == verdicts
    assert [card.starts_at for card in site.questions()] == [
        site.at(MONDAY, last) for verdict in verdicts if verdict == "asked"
    ]


def test_recording_the_stop_by_hand_closes_its_question(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    site.record(site.at(MONDAY, 10), site.at(MONDAY, 13))
    assert site.marks()[0] == site.at(MONDAY, 10)
    site.judge()
    assert (site.questions(), site.verdicts()) == ([], ["recorded"])


@pytest.mark.parametrize(("free", "verdict"), [(range(10, 12), "price"), ([10], "asked")])
def test_worthless_hours_explain_a_stop(site: StandingPlant, free: list[int], verdict: str) -> None:
    site.prices(MONDAY, free)
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == [verdict]


def test_one_event_is_asked_about_once_by_either_rule(site: StandingPlant) -> None:
    def detect(first: int, last: int) -> None:
        span = site.at(MONDAY, first), site.at(MONDAY, last)
        sync_signals(
            site.plant.pk,
            signals=[signal(*span)],
            evaluated_at=timezone.now(),
            evidence_start=span[0],
            evidence_end=span[1],
        )

    site.measure(MONDAY, range(10, 13))
    site.judge()
    detect(10, 12)
    assert OutageCandidate.objects.count() == 1
    with transaction.atomic():
        withdraw_unbacked_candidates(
            site.plant.pk, built=frozenset(), evaluated=None, now=timezone.now()
        )
    assert len(site.questions()) == 1

    detect(14, 16)
    site.measure(MONDAY, [10, 11, 12, 14, 15])
    site.judge()
    assert site.verdicts() == ["asked", "open_question"]
    assert len(site.questions()) == 1


@pytest.mark.parametrize(
    "shared",
    [
        {"storage": StorageSpec(present=True)},
        {"other_generation": OtherGenerationSpec(present=True)},
    ],
)
def test_a_meter_with_a_second_source_proves_nothing(
    site: StandingPlant, shared: dict[str, Any]
) -> None:
    installed = capacity_rows(current_capacity(site.plant.pk))[0]
    enrol_capacity(site.plant, site.system.admin, timezone.now(), (replace(installed, **shared),))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert (site.questions(), site.verdicts()) == ([], ["shared_meter"])


def test_a_plant_without_ac_capacity_is_measured_by_its_panels(site: StandingPlant) -> None:
    installed = capacity_rows(current_capacity(site.plant.pk))[0]
    unknown = replace(installed, inverter_capacity_mw=None, inverter_station_count=None)
    enrol_capacity(site.plant, site.system.admin, timezone.now(), (unknown,))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["asked"]


def test_one_silent_satellite_leaves_two_witnesses(site: StandingPlant) -> None:
    site.sky(lambda model, at: None if model == LIGHT_MODELS[0] else site.clear_sky(model, at))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["asked"]
    assert site.marks() == (None, None)


def test_late_light_is_asked_for_again_for_three_days(site: StandingPlant) -> None:
    site.sky(lambda _model, _at: None)
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert (site.questions(), site.verdicts()) == ([], ["light_missing"])
    assert site.marks() == (site.at(MONDAY, 10), timezone.now() + 6 * HOUR)

    site.sky(site.clear_sky)
    site.clock(timezone.now() + 6 * HOUR)
    site.judge()
    assert site.verdicts() == ["asked"]
    assert site.marks() == (None, None)


def test_light_that_never_comes_ends_the_wait(site: StandingPlant) -> None:
    site.sky(lambda _model, _at: None)
    site.measure(MONDAY, range(10, 13))
    site.clock(site.at(MONDAY + 4 * DAY, 3))
    site.judge()
    assert (site.verdicts(), site.marks()) == (["light_missing"], (None, None))


def test_two_plants_on_one_weather_point_share_its_light(site: StandingPlant) -> None:
    other = make_system(approved=True, label="other")
    second = site.new_plant(other)
    site.measure(MONDAY, range(10, 13))
    site.judge()
    asked = len(site.requests)
    assert asked == 1
    site.measure(MONDAY, range(9, 12), plant=second, system=other)
    deliver_stop_judgement(second.pk)
    assert len(site.requests) == asked
    assert OutageCandidate.objects.filter(plant=second).count() == 1


def test_light_is_stored_with_its_source_and_paid_for_as_one_request(site: StandingPlant) -> None:
    site.sky(lambda model, at: 5000.0 if model == LIGHT_MODELS[1] else site.clear_sky(model, at))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [request] = site.requests
    assert request.url.params["models"] == ",".join(LIGHT_MODELS)
    row = SatelliteLightDay.objects.get(utc_date=MONDAY)
    assert set(row.ghi_wm2) == set(LIGHT_MODELS)
    # An impossible value is no value.
    assert row.ghi_wm2[LIGHT_MODELS[1]] == [None] * 24
    assert (row.request["path"], row.fetched_at) == ("/v1/archive", timezone.now())
    receipt = WeatherReceipt.objects.get()
    assert (receipt.status, receipt.purpose) == ("settled", "outage_scan")
    assert receipt.estimated_weight == 3


def test_a_file_over_many_months_asks_about_its_five_largest_older_stops(
    site: StandingPlant,
) -> None:
    now = site.at(TUESDAY, 12)
    site.clock(now)
    older = [date(2026, 8, 3) + 7 * index * DAY for index in range(7)]
    for index, day in enumerate(older):
        site.measure(day, range(9, 11 + index % 6))
    site.measure(date(2026, 4, 6), range(9, 16))
    site.measure(MONDAY, range(10, 13))
    site.judge()

    assert site.verdicts() == ["older", *["asked"] * 5, "older", "asked"]
    # The day in April lies before the light that is kept.
    assert min(card.starts_at for card in site.questions()).date() > date(2026, 4, 6)
    assert len(site.requests) == 13
    asked = len(site.questions())
    site.measure(older[0], range(9, 11))
    site.judge()
    assert len(site.questions()) == asked


def test_todays_readings_wait_until_the_day_is_over(site: StandingPlant) -> None:
    site.clock(site.at(TUESDAY, 13))
    site.measure(MONDAY)
    site.measure(TUESDAY, range(9, 12), missing=range(12, 24))
    site.judge()
    assert site.verdicts() == []
    assert site.marks() == (site.at(TUESDAY, 0), site.at(WEDNESDAY, 2))
    site.clock(site.at(WEDNESDAY, 2))
    site.judge()
    assert site.verdicts() == ["asked"]


def test_a_refused_weather_request_is_repeated_later(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_options: object) -> None:
        raise OpenMeteoError("rate_limited", retryable=True)

    monkeypatch.setattr(stop_light, "fetch_light", refuse)
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == []
    assert site.marks() == (site.at(MONDAY, 0), timezone.now() + HOUR)


def test_readings_that_arrive_during_a_judgement_are_judged_again(site: StandingPlant) -> None:
    def sky(model: str, start: datetime) -> float | None:
        if not Plant.objects.filter(stop_judgement_due_at=timezone.now()).exists():
            site.measure(MONDAY, range(10, 14))
        return site.clear_sky(model, start)

    site.measure(MONDAY, range(10, 13))
    site.sky(sky)
    site.judge()
    assert site.verdicts() == []
    assert site.marks() == (site.at(MONDAY, 0), timezone.now())
    site.sky(site.clear_sky)
    site.judge()
    [card] = site.questions()
    assert card.ends_at == site.at(MONDAY, 14)


@pytest.mark.parametrize("day", [date(2026, 3, 29), date(2026, 10, 25)])
def test_a_clock_change_day_keeps_its_true_hours(
    monkeypatch: pytest.MonkeyPatch, settings: Any, day: date
) -> None:
    site = StandingPlant(monkeypatch, settings, "Europe/Berlin")
    site.clock(site.at(day + DAY, 3))
    site.measure(day, range(10, 13), minutes=15)
    site.judge()
    [card] = site.questions()
    assert (card.starts_at, card.ends_at) == (site.at(day, 10), site.at(day, 13))


def test_the_dispatcher_reserves_due_plants(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = StubBroker()
    actor = register_actors(broker)[STOP_JUDGEMENT.actor]
    site.measure(MONDAY, range(10, 13))
    now = timezone.now()
    with monkeypatch.context() as busy:
        busy.setattr(stop_judgement_runtime, "morning_forecast_active", lambda *_args: True)
        assert dispatch_stop_judgements(actor, now=now) == 0
    assert dispatch_stop_judgements(actor, now=now) == 1
    assert dispatch_stop_judgements(actor, now=now) == 0
    assert broker.queues["outages"].qsize() == 1


def test_a_plant_outside_the_satellites_is_never_asked(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    monkeypatch.setattr(stop_light, "satellite_area_supported", lambda *_args: False)
    site = StandingPlant(monkeypatch, settings)
    site.clock(site.at(TUESDAY, 3))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert (site.requests, site.verdicts()) == ([], ["light_missing"])


def test_light_is_removed_after_its_kept_days(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [entry] = [row for row in RETENTION if row.rows == "satellite_light"]
    assert entry.run(timezone.now() + 148 * DAY) == 0
    assert entry.run(timezone.now() + 151 * DAY) == 2
    assert not SatelliteLightDay.objects.exists()
