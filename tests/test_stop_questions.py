from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.contrib.auth.models import User
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.change_requests.operations import approve_request, submit_incident
from pyracast.change_requests.queries import request_detail
from pyracast.hosted_weather.models import SatelliteLightDay, WeatherReceipt, WeatherService
from pyracast.hosted_weather.points import rounded_point
from pyracast.hosted_weather.satellite_light import light_hours, store_light
from pyracast.incidents.candidates import (
    ConfirmCandidate,
    RejectCandidate,
    available_candidates,
)
from pyracast.incidents.evidence import proven_stops, select_incidents
from pyracast.incidents.models import (
    OutageCandidate,
    OutageCandidateEvidence,
    PlantIncident,
    StopDecision,
)
from pyracast.incidents.open_losses import open_loss_prompts_known_at
from pyracast.incidents.operations import (
    PastPriceStops,
    finish_incident,
    settle_past_price_calls,
    settle_price_calls,
)
from pyracast.incidents.price_calls import PriceCall
from pyracast.incidents.stop_decisions import (
    decide_stops,
    judged_from,
    plants_with_readings_missing,
    settle_unseen_stop_questions,
)
from pyracast.method_forecasts import stop_judgement_runtime, stop_light
from pyracast.method_forecasts.stop_judgement_runtime import (
    deliver_stop_judgement,
    dispatch_stop_judgements,
)
from pyracast.method_forecasts.weather_requests import fetch_outage_light
from pyracast.notifications.presentation import open_loss_prompts
from pyracast.notifications.rendering import ForecastMail, format_open_loss_prompt
from pyracast.notifications.report_data import serialize_open_loss_prompt
from pyracast.openmeteo.access import Access, Mode
from pyracast.openmeteo.client import Endpoint, OpenMeteoError, RequestRecord
from pyracast.openmeteo.satellite import LIGHT_MODELS, SatelliteLight, SatelliteRequest
from pyracast.orchestration.kinds import STOP_JUDGEMENT, register_actors
from pyracast.outage_engine.stops import DAYLIGHT_DEGREES
from pyracast.plants.capacity import (
    OtherGenerationSpec,
    StorageSpec,
)
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.models import LicenceKind, Plant, SchemeKind
from pyracast.plants.production_changes import ObservationInput
from pyracast.retention import RETENTION
from pyracast.solar import sun_degrees
from tests.support.api import verified_admin
from tests.support.concurrency import (
    behind_open_transaction,
    paused_in,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.customer_ranks import only_pyracast_looks
from tests.support.delivery_health import alarm_count
from tests.support.domain import make_system
from tests.support.method_issues import enrol_capacity
from tests.support.outage_cards import outage_card
from tests.support.outage_records import record_outage
from tests.support.production_files import import_file
from tests.support.stop_questions import ANATOLIA, DAY, HOUR, ISTANBUL, LIT, StandingPlant
from tests.support.workspace_screens import client_for

pytestmark = pytest.mark.django_db(transaction=True)

MONDAY, TUESDAY, WEDNESDAY = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, settings: Any) -> StandingPlant:
    built = StandingPlant(monkeypatch, settings)
    built.clock(built.at(TUESDAY, 3))
    return built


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


def test_the_next_healthy_day_leaves_an_open_question_as_it_was(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [asked] = site.questions()
    site.clock(site.at(WEDNESDAY, 3))
    site.measure(TUESDAY)
    assert site.marks()[0] is not None
    site.judge()
    assert site.marks() == (None, None)
    [card] = site.questions()
    assert (card.pk, card.revision, card.evaluated_at) == (asked.pk, 1, asked.evaluated_at)


def test_a_healthy_day_asks_nothing_and_missing_readings_are_no_stop(site: StandingPlant) -> None:
    site.measure(MONDAY, missing=range(10, 13))
    site.judge()
    assert site.verdicts() == []


def test_impossible_readings_count_neither_as_standing_nor_as_production(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, range(10, 13), impossible=range(10, 13))
    site.judge()
    assert site.verdicts() == []
    site.measure(MONDAY, range(14, 16), impossible=[16])
    site.judge()
    [card] = site.questions()
    assert (card.starts_at, card.observed_through) == (site.at(MONDAY, 14), site.at(MONDAY, 16))
    assert (card.status, card.ends_at) == ("ongoing", None)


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


def mail_lines(site: StandingPlant, language: str = "en") -> list[str]:
    prompts = open_loss_prompts_known_at(site.plant.pk, timezone.now(), ISTANBUL)
    stored = [cast(Mapping[str, Any], serialize_open_loss_prompt(row)) for row in prompts]
    mail = cast(ForecastMail, SimpleNamespace(outages_url="https://app.test/outages/"))
    with translation.override(language):
        shown = format_open_loss_prompt(
            open_loss_prompts(stored), DisplayUnits.from_payload(None), mail
        )
    return cast(list[str], shown["text_loss_lines"])


def test_the_morning_mail_asks_only_while_the_plant_still_stands(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert mail_lines(site) == []

    site.measure(MONDAY, range(14, 17))
    site.judge()
    assert mail_lines(site) == [
        "The plant produced nothing yesterday from 14:00 until the evening. Is it producing again?"
    ]
    assert mail_lines(site, "tr") == [
        "Santral dün 14:00 sonras\u0131nda akşama kadar üretmedi. "
        "Üretim yeniden başlad\u0131 m\u0131?"
    ]
    site.clock(site.at(WEDNESDAY, 3))
    assert mail_lines(site) == []
    site.measure(TUESDAY, LIT)
    site.judge()
    assert mail_lines(site) == [
        "The plant has produced nothing since 2 Nov 2026 14:00. Is it producing again?"
    ]
    site.review(site.questions()[0], RejectCandidate("cleaning"))
    assert mail_lines(site) == []


def test_the_question_of_an_ended_stop_closes_only_while_nobody_outside_sees_the_plant(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [card] = site.questions()
    settle_unseen_stop_questions(timezone.now())
    assert site.questions() == [card]

    address = site.system.member.email
    only_pyracast_looks(site.system)
    settle_unseen_stop_questions(timezone.now())
    settle_unseen_stop_questions(timezone.now())
    assert site.questions() == []

    User.objects.filter(pk=site.system.member.pk).update(email=address)
    settle_unseen_stop_questions(timezone.now())
    assert site.questions() == [card]


def test_a_plant_that_a_judgement_holds_keeps_its_question_until_the_next_cycle(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    only_pyracast_looks(site.system)

    with row_locked_elsewhere(Plant, site.plant.pk):
        settle_unseen_stop_questions(timezone.now())

    assert len(site.questions()) == 1


def test_the_question_of_a_standing_plant_that_nobody_outside_sees_stays(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, range(10, 17))
    site.judge()
    only_pyracast_looks(site.system)
    settle_unseen_stop_questions(timezone.now())
    assert len(site.questions()) == 1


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


def test_a_planned_stop_is_not_asked_about(site: StandingPlant) -> None:
    site.clock(site.at(MONDAY - DAY, 12))
    assert site.record(site.at(MONDAY, 13), site.at(MONDAY, 17)).planned
    site.clock(site.at(TUESDAY, 3))
    site.measure(MONDAY, range(13, 17))
    site.judge()
    assert (site.questions(), site.verdicts()) == ([], ["recorded"])
    assert open_loss_prompts_known_at(site.plant.pk, timezone.now(), ISTANBUL) == ()


@pytest.mark.parametrize(("dearest", "verdict"), [(500, "recorded"), (501, "asked")])
def test_a_stop_outlasts_the_hours_called_for_the_price_only_while_the_price_is_low(
    site: StandingPlant, dearest: int, verdict: str
) -> None:
    site.pay(SchemeKind.MARKET)
    site.prices(MONDAY, [10], other=dearest)
    call = PriceCall("rule", Decimal(0), {}, ((site.at(MONDAY, 10), Decimal(0)),))
    with transaction.atomic():
        plant = Plant.objects.select_for_update().get(pk=site.plant.pk)
        day = site.at(MONDAY, 0), site.at(TUESDAY, 0)
        assert settle_price_calls(plant, day, call, stated_at=site.at(MONDAY, 0))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == [verdict]
    assert open_loss_prompts_known_at(site.plant.pk, timezone.now(), ISTANBUL) == ()


def test_a_stop_that_only_the_learning_reads_changes_no_question(site: StandingPlant) -> None:
    hours = tuple((site.at(MONDAY, hour), Decimal(60)) for hour in LIT)
    seen = PastPriceStops((), [PriceCall("rule", Decimal(60), {}, hours)], (), lambda _: None)
    with transaction.atomic():
        plant = Plant.objects.select_for_update().get(pk=site.plant.pk)
        settle_past_price_calls(plant, (site.at(MONDAY, 0), site.at(TUESDAY, 0)), seen)
    site.measure(MONDAY, LIT)
    site.judge()
    [card] = site.questions()
    site.review(card, RejectCandidate(""))
    assert list(plants_with_readings_missing()) == [site.plant.pk]


def test_recording_the_stop_by_hand_closes_its_question(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    site.record(site.at(MONDAY, 10), site.at(MONDAY, 13))
    assert site.marks()[0] == site.at(MONDAY, 10)
    site.judge()
    assert (site.questions(), site.verdicts()) == ([], ["recorded"])


def test_an_approved_report_of_a_member_closes_the_question(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [card] = site.questions()
    member = User.objects.create_user(username="technician")
    Membership.objects.create(user=member, tenant=site.system.tenant)
    scope = (site.system.tenant.pk, site.system.region.pk, site.plant.pk)
    report = submit_incident(
        Member(member),
        *scope,
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "other",
            "title": "",
            "notes": "",
            "starts_at": card.starts_at,
            "ends_at": card.ends_at,
            "effect": "plant_stopped",
            "stations_out": [],
            "available_dc_mw": None,
        },
    )
    site.judge()
    assert [row.pk for row in site.questions()] == [card.pk]

    administrator = Member(site.system.member)
    fingerprint = request_detail(administrator, scope[0], report.pk)["review_fingerprint"]
    approve_request(administrator, scope[0], report.pk, review_fingerprint=fingerprint)
    record = PlantIncident.objects.get(plant=site.plant)
    assert (record.starts_at, record.ends_at) == (card.starts_at, card.ends_at)
    assert (record.kind, record.title, record.planned) == ("other", "", False)
    site.judge()
    assert site.questions() == []


@pytest.mark.parametrize(("free", "verdict"), [(range(10, 12), "price"), ([10], "asked")])
def test_worthless_hours_explain_a_stop(site: StandingPlant, free: list[int], verdict: str) -> None:
    site.pay(SchemeKind.MARKET)
    site.prices(MONDAY, free)
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == [verdict]
    site.measure(MONDAY)
    site.judge()
    assert (site.questions(), site.verdicts()) == ([], [])


def test_a_price_of_zero_in_half_of_the_hours_explains_nothing(site: StandingPlant) -> None:
    site.pay(SchemeKind.MARKET)
    site.prices(MONDAY, [10, 11])
    site.measure(MONDAY, range(10, 14))
    site.judge()
    assert site.verdicts() == ["asked"]


@pytest.mark.parametrize("scheme", [SchemeKind.YEKDEM, SchemeKind.YEKA])
def test_a_plant_at_a_fixed_price_is_asked_about_worthless_hours(
    site: StandingPlant, scheme: SchemeKind
) -> None:
    site.pay(scheme)
    site.prices(MONDAY, range(24))
    site.measure(MONDAY, range(14, 17))
    site.judge()
    [card] = site.questions()
    assert (card.starts_at, card.observed_through) == (site.at(MONDAY, 14), site.at(MONDAY, 17))
    assert [row.pk for row in available_candidates(site.plant)] == [card.pk]
    assert mail_lines(site) == [
        "The plant produced nothing yesterday from 14:00 until the evening. Is it producing again?"
    ]


def pay_not_recorded(_site: StandingPlant) -> None:
    pass


def scheme_not_recorded(site: StandingPlant) -> None:
    site.pay(None)


def other_scheme(site: StandingPlant) -> None:
    site.pay(SchemeKind.OTHER)


def unlicensed(site: StandingPlant) -> None:
    site.pay(SchemeKind.UNLICENSED_PURCHASE, licence=LicenceKind.UNLICENSED)


def fixed_price_through_the_day(site: StandingPlant) -> None:
    site.pay(SchemeKind.YEKDEM, until=MONDAY)


@pytest.mark.parametrize(
    "paid",
    [
        pay_not_recorded,
        scheme_not_recorded,
        other_scheme,
        unlicensed,
        fixed_price_through_the_day,
    ],
)
def test_the_price_explains_no_stop_of_a_plant_not_known_to_be_paid_it(
    site: StandingPlant, paid: Callable[[StandingPlant], None]
) -> None:
    paid(site)
    site.prices(MONDAY, range(24))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["asked"]


def test_the_price_explains_a_stop_after_the_fixed_price_has_ended(site: StandingPlant) -> None:
    site.pay(SchemeKind.YEKDEM, until=MONDAY - DAY)
    site.prices(MONDAY, range(24))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["price"]


@pytest.mark.parametrize(
    ("monday", "tuesday", "verdict"),
    [
        (SchemeKind.MARKET, SchemeKind.MARKET, "price"),
        (SchemeKind.MARKET, SchemeKind.YEKA, "asked"),
        (SchemeKind.YEKDEM, SchemeKind.MARKET, "asked"),
    ],
)
def test_the_price_explains_a_stop_only_if_every_day_is_paid_it(
    site: StandingPlant, monday: SchemeKind, tuesday: SchemeKind, verdict: str
) -> None:
    site.pay(monday)
    site.pay(tuesday, since=TUESDAY)
    site.clock(site.at(WEDNESDAY, 3))
    for day, standing in ((MONDAY, range(10, 17)), (TUESDAY, range(8, 10))):
        site.prices(day, range(24))
        site.measure(day, standing)
    site.judge()
    assert site.verdicts() == [verdict]
    assert len(site.questions()) == (verdict == "asked")


def test_a_dim_day_at_a_fixed_price_keeps_the_price_from_explaining_the_stop(
    site: StandingPlant,
) -> None:
    def sky(model: str, start: datetime) -> float | None:
        local = start.astimezone(ZoneInfo(ISTANBUL))
        if local.date() == TUESDAY and local.hour in LIT:
            return 150.0 if local.hour == 8 else 80.0
        return site.clear_sky(model, start)

    site.sky(sky)
    site.pay(SchemeKind.MARKET)
    site.pay(SchemeKind.YEKA, since=TUESDAY)
    site.clock(site.at(WEDNESDAY, 3))
    for day, standing in ((MONDAY, range(10, 17)), (TUESDAY, range(8, 12))):
        site.prices(day, range(24))
        site.measure(day, standing)
    site.judge()
    assert site.verdicts() == ["asked"]
    [card] = site.questions()
    assert (card.starts_at, card.ends_at) == (site.at(MONDAY, 10), site.at(TUESDAY, 12))


def test_yesterdays_stop_is_asked_about_once_its_fixed_price_is_recorded(
    site: StandingPlant,
) -> None:
    site.pay(SchemeKind.MARKET)
    site.prices(MONDAY, range(24))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["price"]
    site.pay(SchemeKind.YEKA, since=MONDAY)
    site.clock(site.at(WEDNESDAY, 3))
    site.measure(TUESDAY)
    site.judge()
    assert (len(site.questions()), site.verdicts()) == (1, ["asked"])


def test_a_question_waits_while_its_readings_are_judged_again(site: StandingPlant) -> None:
    site.measure(MONDAY, range(14, 17))
    site.judge()
    [card] = site.questions()

    def asked() -> tuple[int, int]:
        mailed = open_loss_prompts_known_at(site.plant.pk, timezone.now(), ISTANBUL)
        return available_candidates(site.plant).count(), len(mailed)

    assert asked() == (1, 1)
    site.measure(MONDAY)
    assert asked() == (0, 0)
    with pytest.raises(OutageCandidate.DoesNotExist):
        site.review(card, RejectCandidate("no"))
    site.judge()
    assert (asked(), site.questions()) == ((0, 0), [])

    site.measure(MONDAY, range(14, 17))
    site.judge()
    assert asked() == (1, 1)
    # Readings of the day after say nothing about the hours of the question.
    site.clock(site.at(TUESDAY + DAY, 3))
    site.measure(TUESDAY)
    assert available_candidates(site.plant).count() == 1


def test_a_battery_recorded_later_takes_the_question_back(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    with_battery = replace(site.installed(), storage=StorageSpec(present=True))
    site.correct_capacity(with_battery)
    assert not available_candidates(site.plant).exists()
    site.judge()
    assert (site.questions(), site.verdicts()) == ([], ["shared_meter"])
    site.correct_capacity(replace(with_battery, storage=StorageSpec(present=True, energy_mwh=10)))
    assert site.marks() == (None, None)


def test_a_capacity_saved_during_a_judgement_is_not_overlooked(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    def save_first(*arguments: Any) -> bool:
        site.correct_capacity(replace(site.installed(), storage=StorageSpec(present=True)))
        return stop_light.fetch_missing_light(*arguments)

    site.measure(MONDAY, range(10, 13))
    monkeypatch.setattr(stop_judgement_runtime, "fetch_missing_light", save_first)
    site.judge()
    assert site.verdicts() == ["shared_meter"]


def test_a_refusal_holds_over_dim_and_silent_days(site: StandingPlant) -> None:
    dim, silent, bright = TUESDAY, WEDNESDAY, WEDNESDAY + DAY
    site.sky(
        lambda model, start: (
            20.0 if site.at(dim, 8) <= start < site.at(dim, 17) else site.clear_sky(model, start)
        )
    )
    site.measure(MONDAY, range(11, 17))
    site.judge()
    [card] = site.questions()
    site.review(card, RejectCandidate(""))
    for day in (dim, silent, bright):
        site.clock(site.at(day + DAY, 3))
        if day != silent:
            site.measure(day, LIT)
        site.judge()
    assert [row.pk for row in site.questions()] == [card.pk]
    assert list(plants_with_readings_missing()) == [site.plant.pk]

    site.clock(site.at(bright + 2 * DAY, 3))
    site.measure(bright + DAY)
    site.judge()
    assert list(plants_with_readings_missing()) == []


def test_production_before_the_refused_stop_does_not_end_the_answer(site: StandingPlant) -> None:
    site.measure(MONDAY, range(9, 11))
    site.judge()
    site.clock(site.at(WEDNESDAY, 3))
    site.measure(TUESDAY, LIT)
    site.judge()
    site.review(site.questions()[1], RejectCandidate(""))
    site.measure(MONDAY, range(9, 12))
    site.measure(TUESDAY, LIT, impossible=LIT)
    site.judge()
    assert list(plants_with_readings_missing()) == [site.plant.pk]


def test_a_stop_recorded_later_outweighs_the_answer(site: StandingPlant) -> None:
    site.measure(MONDAY, LIT)
    site.judge()
    site.review(site.questions()[0], RejectCandidate(""))
    assert list(plants_with_readings_missing()) == [site.plant.pk]
    record = site.record(site.at(MONDAY, 8), None)
    assert list(plants_with_readings_missing()) == []
    [now_known] = select_incidents(
        site.plant.pk, site.at(TUESDAY, 0), site.at(WEDNESDAY, 0), timezone.now()
    )
    assert (now_known.incident_id, now_known.ends_at) == (record.pk, None)


def test_a_short_outage_does_not_hide_readings_that_are_still_missing(site: StandingPlant) -> None:
    site.measure(MONDAY, LIT)
    site.judge()
    site.review(site.questions()[0], RejectCandidate(""))
    site.record(site.at(MONDAY, 9), site.at(MONDAY, 11))
    assert list(plants_with_readings_missing()) == [site.plant.pk]
    site.record(site.at(MONDAY, 11), site.at(MONDAY, 17))
    assert list(plants_with_readings_missing()) == []


def test_only_the_current_answer_about_a_stop_is_taken_back(site: StandingPlant) -> None:
    partial_loss = outage_card(
        site.plant,
        (site.at(MONDAY, 8), site.at(MONDAY, 9)),
        kind="persistent_derating",
        review_status="rejected",
        reviewed_at=timezone.now(),
        reviewed_by=site.system.member,
    )
    site.measure(MONDAY, range(12, 15))
    site.judge()
    [card] = site.questions()
    client = client_for(site.system.member)

    def take_back(candidate: OutageCandidate, revision: int) -> tuple[int, Any]:
        answer = client.post(
            f"/api/tenants/{site.system.tenant.pk}/regions/{site.system.region.pk}/plants/"
            f"{site.plant.pk}/outage-candidates/{candidate.pk}/take-back/",
            {"expected_revision": revision},
            content_type="application/json",
        )
        return answer.status_code, answer.json()

    assert take_back(card, card.revision)[0] == 409
    site.review(card, RejectCandidate("the meter was silent"))
    status, refusal = take_back(card, card.revision)
    assert (status, refusal["current"]["revision"]) == (409, card.revision + 1)
    assert take_back(partial_loss, partial_loss.revision)[0] == 404
    status, body = take_back(card, card.revision + 1)
    assert (status, body["review_status"], body["decision_reason"]) == (200, "pending", "")
    assert body["reviewed_at"] is None


def test_a_refusal_holds_until_production_returns(site: StandingPlant) -> None:
    site.measure(MONDAY, range(14, 17))
    site.judge()
    [card] = site.questions()
    site.review(card, RejectCandidate("no"))
    for day in (TUESDAY, WEDNESDAY):
        site.clock(site.at(day + DAY, 3))
        site.measure(day, LIT)
        site.judge()
    assert [row.pk for row in site.questions()] == [card.pk]
    [decision] = StopDecision.objects.all()
    assert (decision.ends_at, decision.still_standing) == (site.at(WEDNESDAY, 17), True)

    thursday = WEDNESDAY + DAY
    site.clock(site.at(thursday + DAY, 3))
    site.measure(thursday, range(12, 15))
    site.judge()
    assert [row.starts_at for row in site.questions()] == [card.starts_at, site.at(thursday, 12)]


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
    installed = site.installed()
    enrol_capacity(site.plant, site.system.admin, timezone.now(), (replace(installed, **shared),))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert (site.questions(), site.verdicts()) == ([], ["shared_meter"])


def test_a_plant_without_ac_capacity_is_measured_by_its_panels(site: StandingPlant) -> None:
    installed = site.installed()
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


@pytest.mark.parametrize(
    ("zone", "place", "judged_at", "last_label"),
    [
        (ISTANBUL, ANATOLIA, (2, 0), "2026-11-02T23:00"),
        (ISTANBUL, ANATOLIA, (3, 30), "2026-11-03T00:00"),
        ("Atlantic/Canary", (28.3, -16.5), (2, 0), "2026-11-03T00:00"),
    ],
    ids=["23:00 UTC", "00:30 UTC", "west of Greenwich"],
)
def test_the_night_after_a_stop_asks_for_no_hour_that_has_not_passed(
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    zone: str,
    place: tuple[float, float],
    judged_at: tuple[int, int],
    last_label: str,
) -> None:
    site = StandingPlant(monkeypatch, settings, zone, place)
    site.clock(site.at(TUESDAY, *judged_at))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["asked"]
    assert site.requests[-1].url.params["end_hour"] == last_label
    asked = len(site.requests)

    # Nothing but night is missing from the day, so it is not asked for again.
    site.clock(site.at(TUESDAY, 12))
    site.measure(MONDAY, range(10, 14))
    site.judge()
    assert len(site.requests) == asked


def test_a_day_without_a_passed_hour_is_not_asked_for(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site = StandingPlant(monkeypatch, settings, "Atlantic/Reykjavik", (64.9, -18.0))
    midsummer = date(2026, 6, 20)
    site.clock(site.at(midsummer + DAY, 23))
    site.measure(midsummer, range(10, 13))
    site.judge()
    asked = len(site.requests)

    # The sun was up until midnight, and the next UTC day is half an hour old.
    site.clock(site.at(midsummer + 2 * DAY, 0, 30))
    site.measure(midsummer + DAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["asked", "asked"]
    assert len(site.requests) == asked


def test_hours_that_every_satellite_still_owes_are_asked_for_again(site: StandingPlant) -> None:
    site.sky(lambda model, at: None if at >= site.at(MONDAY, 10) else site.clear_sky(model, at))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["light_missing"]

    site.sky(site.clear_sky)
    site.clock(timezone.now() + 6 * HOUR)
    site.judge()
    assert site.verdicts() == ["asked"]


def test_light_that_never_comes_ends_the_wait(site: StandingPlant) -> None:
    site.sky(lambda _model, _at: None)
    site.measure(MONDAY, range(10, 13))
    site.clock(site.at(MONDAY + 4 * DAY, 3))
    site.judge()
    assert (site.verdicts(), site.marks()) == (["light_missing"], (None, None))


def _silent_monday(site: StandingPlant, model: str, at: datetime) -> float | None:
    return None if at < site.at(TUESDAY, 0) else site.clear_sky(model, at)


@pytest.fixture
def monday_without_light(site: StandingPlant) -> StandingPlant:
    """Judged for good four days after its stop."""
    site.sky(partial(_silent_monday, site))
    site.measure(MONDAY, range(10, 13))
    site.clock(site.at(MONDAY + 4 * DAY, 3))
    site.judge()
    assert (site.verdicts(), site.marks()) == (["light_missing"], (None, None))
    return site


def _judge_day_after(site: StandingPlant, days: int) -> int:
    """The daily judgement so many days after Monday; how often Monday's light was asked for."""
    asked = len(site.requests)
    site.clock(site.at(MONDAY + days * DAY, 3))
    site.measure(MONDAY + (days - 1) * DAY)
    site.judge()
    assert site.marks() == (None, None)
    return sum(
        request.url.params["start_hour"] < TUESDAY.isoformat() for request in site.requests[asked:]
    )


def _store_monday(site: StandingPlant, seen: Mapping[int, float]) -> None:
    """As an answer to another plant at the point: every satellite saw these hours, no other."""
    configuration = site.plant.current_configuration
    assert configuration is not None
    point = rounded_point(configuration.latitude, configuration.longitude)
    lit = {site.at(MONDAY, hour): value for hour, value in seen.items()}
    start = datetime(MONDAY.year, MONDAY.month, MONDAY.day, tzinfo=UTC)
    now = timezone.now()
    store_light(
        point,
        SatelliteLight(
            start,
            dict.fromkeys(LIGHT_MODELS, tuple(lit.get(start + n * HOUR) for n in range(24))),
            point.latitude,
            point.longitude,
            RequestRecord(
                Mode.PAID, Endpoint.SATELLITE, "satellite.test", "/v1/archive", (), now, now, 1.0
            ),
        ),
        [MONDAY],
    )


def _proven_in_training(site: StandingPlant) -> int:
    now = timezone.now()
    return len(proven_stops(site.plant.pk, site.at(MONDAY, 0), now, now))


def test_a_stop_without_light_is_proven_by_light_that_comes_weeks_later(
    monday_without_light: StandingPlant,
) -> None:
    site = monday_without_light
    asked = {day: _judge_day_after(site, day) for day in (5, 7, 8, 9, 15, 16, 17)}
    assert {day for day, times in asked.items() if times} == {8, 16}
    assert site.verdicts() == ["light_missing"]
    assert not alarm_count("full_stops_not_checked", timezone.now())

    site.sky(site.clear_sky)
    assert _judge_day_after(site, 31) == 0
    assert site.verdicts() == ["light_missing"]
    assert _judge_day_after(site, 32) == 1
    assert (site.verdicts(), _proven_in_training(site)) == (["older"], 1)
    assert _judge_day_after(site, 64) == 0


def test_an_old_stop_that_no_light_proves_is_not_judged_again(
    monday_without_light: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = monday_without_light
    judged = MagicMock(wraps=decide_stops)
    monkeypatch.setattr(stop_judgement_runtime, "decide_stops", judged)

    assert _judge_day_after(site, 8) == 1

    judged.assert_called_once()


def test_old_light_is_only_asked_for_where_it_can_still_prove_a_stop(site: StandingPlant) -> None:
    def disputed_monday(model: str, at: datetime) -> float | None:
        dim = at < site.at(TUESDAY, 0) and model != LIGHT_MODELS[0]
        return min(site.clear_sky(model, at) or 0.0, 50.0 if dim else 400.0)

    site.sky(disputed_monday)
    site.measure(MONDAY, range(10, 13))
    site.clock(site.at(MONDAY + 4 * DAY, 3))
    site.judge()
    assert site.verdicts() == ["light_disputed"]
    assert _judge_day_after(site, 8) == 0

    SatelliteLightDay.objects.filter(utc_date=MONDAY).delete()
    assert _judge_day_after(site, 149) == 1
    SatelliteLightDay.objects.filter(utc_date=MONDAY).delete()
    assert _judge_day_after(site, 150) == 0


def test_no_light_is_asked_for_a_stop_that_was_corrected_away(
    monday_without_light: StandingPlant,
) -> None:
    site = monday_without_light
    site.measure(MONDAY)
    site.judge()
    assert site.verdicts() == []
    assert _judge_day_after(site, 8) == 0


def test_old_stops_wait_while_the_new_day_is_not_stored(
    monday_without_light: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = monday_without_light
    site.sky(site.clear_sky)
    new_day = MONDAY + 7 * DAY
    site.clock(site.at(new_day + DAY, 3))
    site.measure(new_day)

    def corrected_meanwhile(*args: Any) -> bool:
        site.measure(new_day, range(10, 13))
        return stop_light.fetch_missing_light(*args)

    with monkeypatch.context() as asking:
        asking.setattr(stop_judgement_runtime, "fetch_missing_light", corrected_meanwhile)
        site.judge()
    assert site.verdicts() == ["light_missing"]

    site.judge()
    assert site.verdicts() == ["older", "asked"]


def test_an_old_stop_is_judged_by_the_same_rule_as_a_new_one(
    monday_without_light: StandingPlant,
) -> None:
    site = monday_without_light
    site.sky(
        lambda model, at: None if at == site.at(MONDAY, 12) else site.clear_sky(model, at),
    )

    assert _judge_day_after(site, 8) == 1

    assert site.verdicts() == ["older"]
    [stop] = StopDecision.objects.filter(withdrawn_at__isnull=True)
    assert len(stop.evidence["proven"]) == 2


@pytest.mark.parametrize("before", ["light_missing", "light_disputed"])
def test_light_that_came_without_a_judgement_is_used_at_the_next_turn(
    site: StandingPlant, before: str
) -> None:
    def sky(model: str, at: datetime) -> float | None:
        if at >= site.at(TUESDAY, 0) or at.astimezone(ZoneInfo(ISTANBUL)).hour not in LIT:
            return site.clear_sky(model, at)
        if before == "light_missing":
            return None
        return 400.0 if model == LIGHT_MODELS[0] else 50.0

    site.sky(sky)
    site.measure(MONDAY, range(10, 13))
    site.clock(site.at(MONDAY + 4 * DAY, 3))
    site.judge()
    assert site.verdicts() == [before]
    _store_monday(site, dict.fromkeys(LIT, 400.0))

    assert _judge_day_after(site, 5) == 0

    assert (site.verdicts(), _proven_in_training(site)) == (["asked"], 1)


def test_the_new_day_is_stored_before_old_stops_are_looked_at(
    monday_without_light: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = monday_without_light
    site.clock(site.at(MONDAY + 16 * DAY, 3))
    site.measure(MONDAY + 15 * DAY, range(10, 13))

    def fail(*_args: object) -> None:
        raise RuntimeError("the old stop failed")

    monkeypatch.setattr(stop_judgement_runtime, "ask_for_late_light", fail)
    with pytest.raises(RuntimeError, match="the old stop failed"):
        site.judge()

    assert (site.verdicts(), site.marks()) == (["light_missing", "asked"], (None, None))


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize(
    ("refusal", "code", "asked"),
    [
        (httpx.Response(503), "provider_request_failed", ["monday", "later"]),
        (None, "provider_refused", ["monday", "later"]),
        (httpx.Response(200, json={}), "invalid_provider_schema", ["monday", "later"]),
        (None, "live_priority", ["monday"] * 3),
    ],
)
def test_a_refusal_ends_the_turn_and_holds_its_days_back_until_their_age_doubled(
    monday_without_light: StandingPlant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    refusal: httpx.Response | None,
    code: str,
    asked: list[str],
    held: bool,
) -> None:
    site = monday_without_light
    later = MONDAY + 15 * DAY
    site.sky(lambda _model, _at: None)
    site.clock(site.at(later + 4 * DAY, 3))
    site.measure(later, range(10, 13))
    site.judge()
    if not held:
        SatelliteLightDay.objects.filter(utc_date=MONDAY).delete()
    light = SatelliteLightDay.objects.filter(utc_date=MONDAY).values("ghi_wm2", "fetched_at")
    before = list(light)
    site.sky(site.clear_sky)
    fetch = stop_light.fetch_light
    refused: list[str] = []

    def answer(request: SatelliteRequest, access: Access, **options: Any) -> SatelliteLight:
        if request.start >= site.at(later + DAY, 0):
            return fetch(request, access, **options)
        refused.append("monday" if request.start < site.at(TUESDAY, 0) else "later")
        if refusal is None:
            raise OpenMeteoError(code, retryable=True)
        transport = httpx.MockTransport(lambda _request: refusal)
        return fetch_outage_light(request, access, transport=transport, **options)

    with monkeypatch.context() as refusing:
        refusing.setattr(stop_light, "fetch_light", answer)
        for turn, day in enumerate((40, 41, 42), start=1):
            _judge_day_after(site, day)
            assert refused == asked[:turn]
    assert site.verdicts() == ["light_missing", "light_missing"]
    assert [
        record.msg["code"]
        for record in caplog.records
        if isinstance(record.msg, dict) and record.msg.get("event") == "late_light_unavailable"
    ] == [code] * len(asked)
    assert not held or list(light.all()) == before

    waits = "later" in asked
    assert _judge_day_after(site, 79) == (0 if waits else 1)
    assert site.verdicts() == ["light_missing" if waits else "older", "older"]
    assert _judge_day_after(site, 80) == (1 if waits else 0)
    assert site.verdicts() == ["older", "older"]


@pytest.mark.parametrize(("held", "verdict"), [(True, "light_missing"), (False, "older")])
def test_a_refusal_keeps_a_later_import_from_asking_only_where_an_answer_is_held(
    monday_without_light: StandingPlant,
    monkeypatch: pytest.MonkeyPatch,
    held: bool,
    verdict: str,
) -> None:
    site = monday_without_light
    if not held:
        SatelliteLightDay.objects.filter(utc_date=MONDAY).delete()

    def refuse(*_args: object, **_options: object) -> None:
        raise OpenMeteoError("provider_refused", retryable=False)

    configuration = site.plant.current_configuration
    assert configuration is not None
    point = rounded_point(configuration.latitude, configuration.longitude)
    site.clock(site.at(MONDAY + 9 * DAY, 3))
    monkeypatch.setattr(stop_light, "fetch_light", refuse)
    with pytest.raises(OpenMeteoError):
        stop_light.ask_for_late_light(point, [MONDAY], Clock(timezone.now()))
    site.sky(site.clear_sky)

    site.measure(MONDAY, range(10, 14))
    site.judge()

    assert site.verdicts() == [verdict]


def test_an_hour_that_was_seen_once_stays_seen_whoever_stores_last(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    def seen() -> dict[int, float]:
        [row] = SatelliteLightDay.objects.all()
        return {
            hour.astimezone(ZoneInfo(ISTANBUL)).hour: values[0]
            for hour, values in light_hours(row).items()
            if values[0] is not None
        }

    _store_monday(site, {})
    paused_in(
        monkeypatch,
        SatelliteLightDay.objects,
        "bulk_update",
        lambda: _store_monday(site, {10: 500.0, 11: 500.0}),
        lambda: _store_monday(site, {11: 300.0, 12: 300.0}),
        require_blocking=True,
    )
    assert seen() == {10: 500.0, 11: 300.0, 12: 300.0}

    _store_monday(site, {})
    assert seen() == {10: 500.0, 11: 300.0, 12: 300.0}


@pytest.mark.parametrize("road", ["daily", "late"])
def test_nothing_changes_between_the_reading_and_the_decision(
    monday_without_light: StandingPlant, monkeypatch: pytest.MonkeyPatch, road: str
) -> None:
    site = monday_without_light
    _store_monday(site, dict.fromkeys(LIT, 400.0))
    site.clock(site.at(MONDAY + 5 * DAY, 3))
    # Either is the first judgement of the turn that reads Monday.
    site.measure(MONDAY if road == "daily" else MONDAY + 4 * DAY, range(10, 14))
    waiting = 0 if road == "daily" else 1
    gate = SimpleNamespace(decide=decide_stops)
    judged: list[int] = []

    def decide(*args: Any) -> None:
        judged.append(len(judged))
        (gate.decide if judged[-1] == waiting else decide_stops)(*args)

    monkeypatch.setattr(stop_judgement_runtime, "decide_stops", decide)
    paused_in(
        monkeypatch,
        gate,
        "decide",
        site.judge,
        lambda: site.measure(MONDAY),
        require_blocking=True,
    )

    assert judged[-1] == waiting
    assert site.verdicts()[0] == "asked"
    site.judge()
    assert site.verdicts() == ([] if road == "daily" else ["asked"])


@pytest.mark.parametrize(
    ("change", "verdicts"),
    [("corrected_and_judged", []), ("moved", ["light_missing"]), ("nothing", ["asked"])],
)
def test_what_changed_while_old_light_was_asked_for_counts(
    monday_without_light: StandingPlant,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    verdicts: list[str],
) -> None:
    site = monday_without_light
    site.clock(site.at(MONDAY + 6 * DAY, 3))
    site.measure(MONDAY + 5 * DAY)
    site.sky(site.clear_sky)
    SatelliteLightDay.objects.filter(utc_date=MONDAY).delete()

    def meanwhile(*args: Any) -> None:
        asking.undo()
        stop_light.ask_for_late_light(*args)
        if change == "corrected_and_judged":
            site.measure(MONDAY)
            site.judge()
            assert (site.verdicts(), site.marks()) == ([], (None, None))
        elif change == "moved":
            configuration = site.plant.current_configuration
            assert configuration is not None
            configuration.pk = None
            configuration.revision += 1
            configuration.save()
            Plant.objects.filter(pk=site.plant.pk).update(current_configuration=configuration)

    with pytest.MonkeyPatch.context() as asking:
        asking.setattr(stop_judgement_runtime, "ask_for_late_light", meanwhile)
        site.judge()

    assert site.verdicts() == verdicts


def _lose_light(site: StandingPlant) -> None:
    SatelliteLightDay.objects.all().delete()
    site.sky(lambda _model, _at: None)


@pytest.mark.parametrize("lost", [False, True])
def test_a_proven_stop_keeps_its_proof_without_light_while_another_begins(
    site: StandingPlant, lost: bool
) -> None:
    # The sun stands below the height from which a reading without light counts as daylight.
    assert sun_degrees(*ANATOLIA, site.at(MONDAY, 8, 30)) < DAYLIGHT_DEGREES
    site.measure(MONDAY, [8, 9])
    site.judge()
    [card] = site.questions()
    decided = StopDecision.objects.values().get()
    if lost:
        _lose_light(site)

    site.measure(MONDAY, [8, 9, 13])
    site.judge()

    assert site.verdicts() == ["asked", "light_missing" if lost else "asked"]
    assert StopDecision.objects.values().get(pk=decided["id"]) == decided
    assert site.questions()[0] == card


@pytest.mark.parametrize("lost", [False, True])
def test_a_proven_stop_ends_with_the_meter_although_its_light_is_lost(
    site: StandingPlant, lost: bool
) -> None:
    site.measure(MONDAY, range(14, 17))
    site.judge()
    [card] = site.questions()
    assert (card.status, StopDecision.objects.get().still_standing) == ("ongoing", True)
    if lost:
        _lose_light(site)

    site.clock(site.at(WEDNESDAY, 3))
    site.measure(TUESDAY)
    site.judge()

    [card] = site.questions()
    assert (card.status, card.ends_at) == ("recovered", site.at(MONDAY, 17))
    assert (site.verdicts(), StopDecision.objects.get().still_standing) == (["asked"], False)
    site.measure(MONDAY, [15, 16])
    site.judge()
    assert (site.questions()[0].starts_at, _proven_in_training(site)) == (site.at(MONDAY, 15), 1)
    site.measure(MONDAY)
    site.judge()
    assert (site.verdicts(), site.questions(), _proven_in_training(site)) == ([], [], 0)
    site.measure(MONDAY, [15, 16])
    site.judge()
    assert site.verdicts() == ["light_missing" if lost else "asked"]


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize(("planned", "verdict"), [(False, "recorded"), (True, "asked")])
def test_a_recorded_stop_follows_its_record_although_its_light_is_lost(
    site: StandingPlant, planned: bool, verdict: str, lost: bool
) -> None:
    if planned:
        site.clock(site.at(MONDAY - DAY, 12))
    incident = site.record(site.at(MONDAY, 10), site.at(MONDAY, 13))
    site.clock(site.at(TUESDAY, 3))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert (site.verdicts(), _proven_in_training(site)) == (["recorded"], 1)
    if lost:
        _lose_light(site)

    finish_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        cancel=True,
    )
    site.judge()

    assert (site.verdicts(), _proven_in_training(site)) == ([verdict], 1)
    assert len(site.questions()) == planned


def test_old_stops_are_judged_by_the_light_that_proved_their_neighbours(
    site: StandingPlant,
) -> None:
    dark = site.at(MONDAY, 10), site.at(MONDAY, 12)
    site.sky(lambda model, at: None if dark[0] <= at < dark[1] else site.clear_sky(model, at))
    site.clock(site.at(MONDAY + 4 * DAY, 3))
    site.measure(MONDAY, [10, 11, 13, 14])
    site.judge()
    assert site.verdicts() == ["light_missing", "asked"]
    [card] = site.questions()
    _lose_light(site)
    _store_monday(site, {10: 400.0, 11: 400.0})

    assert _judge_day_after(site, 5) == 0

    assert site.verdicts() == ["asked", "asked"]
    assert site.questions()[1] == card
    assert _proven_in_training(site) == 2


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


def test_a_day_already_held_is_not_replaced_by_the_answer_for_its_neighbours(
    site: StandingPlant,
) -> None:
    configuration = site.plant.current_configuration
    assert configuration is not None
    point = rounded_point(configuration.latitude, configuration.longitude)
    held = MONDAY - 7 * DAY
    for hour, days in ((3, [held]), (4, [held - DAY, held, held + DAY])):
        site.clock(site.at(TUESDAY, hour))
        assert stop_light.fetch_missing_light(point, days, Clock(timezone.now()))
    assert len(site.requests) == 2
    rows = SatelliteLightDay.objects.order_by("utc_date")
    assert [row.fetched_at.hour for row in rows] == [1, 0, 1]


def test_a_file_over_many_months_asks_only_about_recent_stops(
    site: StandingPlant,
) -> None:
    now = site.at(TUESDAY, 12)
    site.clock(now)
    older = [date(2026, 8, 3) + 7 * index * DAY for index in range(7)]
    stops = {day: range(9, 11 + index % 6) for index, day in enumerate(older)}
    stops[date(2026, 4, 6)] = range(9, 16)
    stops[MONDAY] = range(10, 13)
    readings = [
        ObservationInput(
            site.at(day, hour),
            site.at(day, hour) + HOUR,
            Decimal("0.09") if hour in stops[day] else Decimal(30),
        )
        for day in sorted(stops)
        for hour in LIT
    ]
    import_file(site.system, site.plant, readings)
    site.judge()

    assert site.verdicts() == [*["older"] * 7, "asked"]
    # The day in April lies before the light that is kept.
    assert min(card.starts_at for card in site.questions()).date() > date(2026, 4, 6)
    assert len(site.requests) == 13
    assert len(site.questions()) == 1
    site.correct_capacity(replace(site.installed(), dc_capacity_mw=135))
    site.judge()
    assert len(site.questions()) == 1
    corrected = StopDecision.objects.get(starts_at=site.at(older[0], 9))
    assert (corrected.evidence["actual_mwh"], corrected.evidence["expected_mwh"]) == (0.18, 108)
    import_file(site.system, site.plant, readings)
    site.judge()
    assert OutageCandidate.objects.count() == 1
    assert (
        StopDecision.objects.filter(
            verdict="older", candidate=None, evidence__expected_mwh__gt=0
        ).count()
        == 7
    )


@pytest.mark.parametrize("last", [13, 17])
def test_pending_stop_expires_even_while_the_plant_is_busy(site: StandingPlant, last: int) -> None:
    site.measure(MONDAY, range(10, last))
    site.judge()
    [card] = site.questions()
    before = StopDecision.objects.values().get()
    expiry = card.observed_through + 7 * DAY
    site.clock(expiry - timedelta(microseconds=1))
    assert available_candidates(site.plant).get() == card
    site.clock(expiry)
    client = client_for(site.system.member)
    root = (
        f"/api/tenants/{site.system.tenant.pk}/regions/{site.system.region.pk}/plants/"
        f"{site.plant.pk}/outage-candidates/"
    )
    assert client.get(root).json()["results"] == []
    stale = client.post(
        f"{root}{card.pk}/reject/",
        {"expected_revision": card.revision, "reason": ""},
        content_type="application/json",
    )
    assert stale.status_code == 404
    with row_locked_elsewhere(Plant, site.plant.pk):
        settle_unseen_stop_questions(expiry)
    assert site.questions() == [card]
    with CaptureQueriesContext(connection) as changed:
        settle_unseen_stop_questions(expiry)
    assert len(changed) <= 6
    assert site.questions() == []
    card.refresh_from_db()
    assert (card.retired_at, card.revision) == (expiry, 1)
    assert StopDecision.objects.values().get() == before
    with CaptureQueriesContext(connection) as idle:
        settle_unseen_stop_questions(expiry + DAY)
    assert len(idle) == 1
    assert site.questions() == []


def test_a_review_holding_the_plant_at_expiry_keeps_its_answer(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [card] = site.questions()
    expiry = card.observed_through + 7 * DAY
    site.clock(expiry - timedelta(microseconds=1))
    behind_open_transaction(
        lambda: site.review(card, RejectCandidate("")),
        lambda: settle_unseen_stop_questions(expiry),
        expect_waiter="returns",
    )
    site.clock(expiry)
    settle_unseen_stop_questions(expiry)
    answer = available_candidates(site.plant).get()
    assert (answer.pk, answer.review_status, answer.revision) == (card.pk, "rejected", 2)


def test_settlement_updates_many_questions_together_and_the_console_shows_retirement(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, [8, 9, 12, 13, 15, 16])
    site.judge()
    assert len(site.questions()) == 3
    site.clock(site.at(MONDAY + 8 * DAY, 3))
    client, _ = verified_admin()
    path = reverse("admin:incidents_stopdecision_changelist")
    assert b"Pending" in client.get(path).content
    with CaptureQueriesContext(connection) as changed:
        settle_unseen_stop_questions(timezone.now())
    assert len(changed) <= 6
    assert site.questions() == []
    assert client.get(path).content.count(b"Retired") == 3


@pytest.mark.parametrize(("delay", "verdict"), [(-1, "asked"), (0, "older"), (1, "older")])
def test_a_partial_record_does_not_explain_a_late_full_stop(
    site: StandingPlant, delay: int, verdict: str
) -> None:
    start, end = site.at(MONDAY, 10), site.at(MONDAY, 13)
    site.clock(end + 7 * DAY + timedelta(microseconds=delay))
    record_outage(site.system, site.plant, start, end, "reduced_capacity", panels_mw=80)
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == [verdict]
    assert len(site.questions()) == int(verdict == "asked")


@pytest.mark.parametrize("hidden", [False, True])
def test_visibility_and_replay_cannot_reopen_an_expired_question(
    site: StandingPlant, hidden: bool
) -> None:
    site.measure(MONDAY, range(10, 13), missing=[15])
    site.judge()
    [card] = site.questions()
    before = StopDecision.objects.values().get()
    replay_at = card.observed_through + 8 * DAY
    retired_at = timezone.now() if hidden else replay_at
    address = site.system.member.email
    if hidden:
        only_pyracast_looks(site.system)
        settle_unseen_stop_questions(timezone.now())
        assert site.questions() == []
    site.clock(replay_at)
    if hidden:
        User.objects.filter(pk=site.system.member.pk).update(email=address)
    # A late reading after production resumed triggers a replay without changing the stop.
    site.measure(MONDAY, range(10, 13))
    assert site.marks()[0] == site.at(MONDAY, 15)
    site.judge()
    assert site.marks() == (None, None)
    card.refresh_from_db()
    assert (card.retired_at, card.revision) == (retired_at, 1)
    assert StopDecision.objects.values().get() == before
    settle_unseen_stop_questions(timezone.now())
    assert site.questions() == []
    assert StopDecision.objects.values().get() == before


def test_correcting_the_last_hour_moves_a_stop_out_of_the_period(site: StandingPlant) -> None:
    site.measure(MONDAY, range(10, 15))
    site.judge()
    [card] = site.questions()
    site.clock(site.at(MONDAY + 7 * DAY, 13))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    decision = StopDecision.objects.get()
    assert (decision.verdict, decision.candidate_id) == ("older", None)
    assert decision.evidence["expected_mwh"] == 156
    card.refresh_from_db()
    assert (card.retired_at, card.revision) == (timezone.now(), 1)
    site.measure(MONDAY)
    site.judge()
    decision.refresh_from_db()
    assert decision.withdrawn_at == timezone.now()


def test_a_long_stop_needs_new_standing_readings_to_be_asked_again(site: StandingPlant) -> None:
    site.measure(MONDAY, LIT)
    site.judge()
    [card] = site.questions()
    site.clock(site.at(MONDAY + 9 * DAY, 3))
    settle_unseen_stop_questions(timezone.now())
    assert site.questions() == []
    for index in range(1, 9):
        site.measure(MONDAY + index * DAY, LIT)
    site.judge()
    [extended] = site.questions()
    assert (extended.pk, extended.starts_at, extended.revision) == (card.pk, card.starts_at, 2)
    assert extended.observed_through == site.at(MONDAY + 8 * DAY, 17)


def test_taking_back_a_day_six_answer_on_day_eight_retires_the_question(
    site: StandingPlant,
) -> None:
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [card] = site.questions()
    site.clock(card.observed_through + 6 * DAY)
    site.review(card, RejectCandidate(""))
    site.clock(card.observed_through + 8 * DAY)
    settle_unseen_stop_questions(timezone.now())
    assert available_candidates(site.plant).get().review_status == "rejected"
    undone = site.take_back(card)
    assert (undone.review_status, undone.retired_at, undone.revision) == (
        "pending",
        timezone.now(),
        3,
    )
    assert site.questions() == []
    site.judge()
    assert site.questions() == []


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


def test_the_log_says_why_the_light_was_refused(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    refusal = httpx.Response(400, json={"error": True, "reason": "Parameter 'models' is unknown"})
    monkeypatch.setattr(
        stop_light,
        "fetch_light",
        partial(fetch_outage_light, transport=httpx.MockTransport(lambda _: refusal)),
    )
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert any(
        isinstance(r.msg, dict)
        and r.msg.get("event") == "stop_light_unavailable"
        and r.msg.get("plant_id") == site.plant.pk
        and r.msg.get("code") == "provider_refused"
        and r.msg.get("status") == 400
        and r.msg.get("reason") == "Parameter 'models' is unknown"
        for r in caplog.records
    )


@pytest.mark.parametrize("contention", ["lock", "queue"])
def test_stop_judgement_retries_local_contention_without_a_provider_error(
    site: StandingPlant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    retry_jitter: Callable[[int], None],
    contention: str,
) -> None:
    def busy(*_args: object, **_options: object) -> None:
        raise OpenMeteoError("processing_busy", retryable=True)

    service = WeatherService.objects.get(mode="paid")
    site.measure(MONDAY, range(10, 13))
    now = timezone.now()
    retry_jitter(7)
    if contention == "lock":
        with row_locked_elsewhere(WeatherService, service.pk), short_lock_timeout():
            site.judge()
    else:
        with monkeypatch.context() as saturated:
            saturated.setattr(stop_light, "fetch_light", busy)
            site.judge()

    assert "stop_light_unavailable" not in caplog.text
    retry_at = now + timedelta(seconds=37)
    assert site.marks() == (site.at(MONDAY, 0), retry_at)
    assert not site.requests
    alarm_at = now + 2 * DAY
    assert alarm_count("full_stops_not_checked", alarm_at) == 1
    broker = StubBroker()
    actor = register_actors(broker)[STOP_JUDGEMENT.actor]
    assert dispatch_stop_judgements(actor, now=now) == 0
    site.clock(retry_at)
    assert dispatch_stop_judgements(actor, now=retry_at) == 1
    site.judge()
    assert site.verdicts() == ["asked"]
    assert alarm_count("full_stops_not_checked", alarm_at) == 0


def test_stop_judgement_propagates_other_database_errors(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = OperationalError("database unavailable")

    def fail(*_args: object, **_options: object) -> None:
        raise failure

    monkeypatch.setattr(stop_light, "fetch_light", fail)
    site.measure(MONDAY, range(10, 13))
    with pytest.raises(OperationalError) as raised:
        site.judge()
    assert raised.value is failure


def test_a_job_out_of_time_leaves_the_light_to_the_next_one(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.measure(MONDAY, range(10, 13))
    with monkeypatch.context() as late:
        late.setattr(Clock, "elapsed", lambda _clock: LAST_REQUEST_START.total_seconds())
        entered = timezone.now()
        site.judge()
    assert (site.requests, site.verdicts()) == ([], [])
    assert site.marks() == (site.at(MONDAY, 0), entered + LAST_REQUEST_START)
    site.judge()
    assert site.verdicts() == ["asked"]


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
    assert entry.period == stop_light.LIGHT_KEPT
    assert entry.run(timezone.now() + 148 * DAY) == 0
    assert entry.run(timezone.now() + 151 * DAY) == 2
    assert not SatelliteLightDay.objects.exists()


@pytest.mark.parametrize(("morning_wm2", "proven"), [((400.0, 400.0), 7), ((60.0, 150.0), 5)])
def test_a_first_stop_keeps_its_hours_while_a_second_one_goes_on(
    site: StandingPlant, morning_wm2: tuple[float, float], proven: int
) -> None:
    """The repair of the first stop holds for a few hours, then the plant stands for days."""

    def sky(model: str, start: datetime) -> float | None:
        hour = start.astimezone(ZoneInfo(ISTANBUL)).hour
        return morning_wm2[hour - 8] if hour in (8, 9) else site.clear_sky(model, start)

    site.sky(sky)
    thursday = WEDNESDAY + DAY
    stood = {
        MONDAY: range(12, 17),
        TUESDAY: [8, 9, 13, 14, 15, 16],
        WEDNESDAY: LIT,
        thursday: LIT,
    }
    first = (site.at(MONDAY, 12), site.at(TUESDAY, 10))
    kept = {}
    for day, hours in stood.items():
        site.clock(site.at(day + DAY, 3))
        site.measure(day, hours)
        site.judge()
        asked = [(card.starts_at, card.ends_at) for card in site.questions()]
        learned = proven_stops(site.plant.pk, *first, timezone.now())
        kept[day] = (first in asked, [len(stop.proven) for stop in learned])
    del kept[MONDAY]
    assert kept == dict.fromkeys([TUESDAY, WEDNESDAY, thursday], (True, [proven]))


def test_the_look_back_follows_ten_stops_and_ends_at_the_first_quiet_day(
    site: StandingPlant,
) -> None:
    def decided(day: date, withdrawn_at: datetime | None = None) -> None:
        StopDecision.objects.create(
            plant=site.plant,
            starts_at=site.at(day, 12),
            ends_at=site.at(day + DAY, 10),
            still_standing=False,
            verdict="older",
            evidence={"proven": []},
            engine_version="stops-1",
            decided_at=timezone.now(),
            withdrawn_at=withdrawn_at,
        )

    for index in range(10):
        decided(MONDAY + index * DAY)
    decided(MONDAY - DAY, withdrawn_at=timezone.now())
    decided(MONDAY - 3 * DAY)
    midnight = site.at(MONDAY + 10 * DAY, 0)
    assert judged_from(site.plant.pk, midnight) == site.at(MONDAY, 12)
    assert judged_from(site.plant.pk, midnight + 5 * DAY) == midnight + 4 * DAY
