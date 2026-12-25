from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Membership
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.operations import submit_incident
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecast_method.contract import Member
from pyracast.incidents.models import OpenLossAnswer, PlantIncident
from pyracast.incidents.open_losses import open_loss_prompts_known_at
from pyracast.incidents.operations import finish_incident, return_stations
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.models import ForecastUpdateState
from tests.support.change_request_boundaries import RequestCase, approve
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.forecast_replay import (
    HOUR,
    hourly_method,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_issues import LIVE_SLOT, VERSION, count_stations
from tests.support.pinned_losses import pinned
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.station_losses import (
    DAY,
    ELEVEN,
    STATIONS,
    TODAY,
    ZONE,
    mail_line,
    midnight,
    out,
    resolve,
    scope,
    stations_out,
)
from tests.support.station_losses import plant_day_fixture as plant_day_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def tomorrow_as_forecast(read: SeriesReads, *records: PlantIncident) -> tuple[dict[str, Any], str]:
    """The state tomorrow's forecast counted on, and its line in the mail."""
    offset = (TODAY + DAY - NOW.date()).days
    pinned(read.issue(offset, issued_at=ELEVEN), *records)
    return read.forecast(offset)["assumed_state"], mail_line(read, ELEVEN)


def test_a_station_back_on_its_first_day_is_out_today_and_counted_tomorrow(
    plant_day: SeriesReads,
) -> None:
    row = out(plant_day, TODAY, 4)
    assert stations_out(plant_day, TODAY + DAY) == {4}

    answered = resolve(plant_day, row, TODAY + DAY)

    assert answered.status_code == 200, answered.json()
    assert stations_out(plant_day, TODAY) == {4}
    assert stations_out(plant_day, TODAY + DAY) == set()
    [listed] = plant_day.read("outages")["results"]
    assert (listed["status"], listed["open_loss_question"]) == ("active", None)
    row.refresh_from_db()
    state, line = tomorrow_as_forecast(plant_day, row)
    assert (state["stations_in_service"], state["whole_plant"]) == (28, True)
    assert line == (
        "1 inverter istasyonu yar\u0131ndan itibaren yeniden devrede say\u0131l\u0131yor. "
        "Kesinti uzayacaksa bitişini güncelleyin."
    )


@pytest.mark.parametrize("write", ["resolve", "resolve some", "edit", "create"])
def test_a_partial_return_is_stated_for_tomorrow_at_the_latest(
    plant_day: SeriesReads, write: str
) -> None:
    after_tomorrow = TODAY + 2 * DAY
    if write == "create":
        with pytest.raises(DomainError) as refused:
            out(plant_day, TODAY - DAY, 4, ends_at=midnight(after_tomorrow))
        assert refused.value.code == ErrorCode.INCIDENT_ENDS_IN_FUTURE
        assert out(plant_day, TODAY, 4, ends_at=midnight(TODAY + DAY)).ends_at
        return
    row = out(plant_day, TODAY, 4, 5)
    if write.startswith("resolve"):
        some = {"stations_back": [4]} if write == "resolve some" else {}
        answered = resolve(plant_day, row, after_tomorrow, **some)
    else:
        answered = plant_day.client.put(
            plant_day.path(f"outages/{row.pk}"),
            {
                "kind": "inverter",
                "title": "",
                "starts_at": midnight(TODAY).isoformat(),
                "ends_at": midnight(after_tomorrow).isoformat(),
                "effect": "stations_out",
                "stations_out": [4, 5],
                "expected_revision": 1,
            },
            content_type="application/json",
        )
    assert answered.status_code == 400
    assert answered.json()["code"] == "incident_ends_in_future"
    assert answered.json()["fields"] == {"ends_at": "Choose tomorrow or an earlier day."}


@pytest.mark.parametrize("back_on", [TODAY, TODAY + DAY, TODAY - 2 * DAY])
def test_two_of_five_stations_return_and_the_past_days_keep_all_five(
    plant_day: SeriesReads, back_on: date
) -> None:
    first = TODAY - 7 * DAY
    row = out(plant_day, first, 3, 4, 9, 10, 17, expected_return_on=TODAY + 4 * DAY)

    answered = resolve(plant_day, row, back_on, stations_back=[4, 3])

    assert answered.status_code == 200, answered.json()
    for day in (first, back_on - DAY):
        assert stations_out(plant_day, day) == {3, 4, 9, 10, 17}
    for day in (back_on, TODAY + DAY):
        assert stations_out(plant_day, day) >= {9, 10, 17}
        assert not stations_out(plant_day, day) & {3, 4}
    row.refresh_from_db()
    back = PlantIncident.objects.exclude(pk=row.pk).get()
    assert (row.stations_out, row.starts_at, row.ends_at) == ([9, 10, 17], midnight(first), None)
    assert row.expected_return_on == TODAY + 4 * DAY
    assert (back.stations_out, back.starts_at, back.ends_at) == (
        [3, 4],
        midnight(first),
        midnight(back_on),
    )
    assert (back.kind, back.notes) == (row.kind, row.notes)
    [still_open] = plant_day.read("outages", scope="open_loss")["results"]
    assert (still_open["id"], still_open["open_loss_question"]) == (row.pk, None)
    state, line = tomorrow_as_forecast(plant_day, row, back)
    assert state["stations_in_service"] == 25
    assert "25/28" in line


def test_a_return_reported_after_the_morning_forecast_reaches_tomorrows_figure_and_mail(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    replay = replay_plant(monkeypatch, settings)
    today, tomorrow = LIVE_SLOT.date(), LIVE_SLOT.date() + DAY
    count_stations(replay.plant, replay.system.admin, LIVE_SLOT - 5 * DAY, count=STATIONS)
    replay.issue_with(hourly_method(VERSION, None))
    for day in (today, tomorrow):
        replay.named_runs(day, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    row = replay.outage(
        midnight(today),
        None,
        recorded_at=LIVE_SLOT - HOUR,
        effect="stations_out",
        stations_out=[3, 4, 9],
    )
    replay.morning(LIVE_SLOT)
    read = SeriesReads(replay.system, replay.plant, replay.facts, Client())
    read.client.force_login(replay.system.member)

    def told(at: datetime) -> tuple[int, str]:
        replay.at(at)
        state = read.read("forecast", date=tomorrow.isoformat(), resolution_minutes=60)
        return state["assumed_state"]["stations_in_service"], mail_line(read, at)

    in_service, line = told(LIVE_SLOT + HOUR)
    assert in_service == 25
    assert "25/28" in line

    reported = LIVE_SLOT + 2 * HOUR
    replay.at(reported)
    assert resolve(read, row, tomorrow, stations_back=[3]).status_code == 200
    with without_reconcile_time_budget():
        reconcile_forecast_updates(reported)
    for update in ForecastUpdateState.objects.filter(plant=replay.plant):
        deliver_forecast_update(update.pk, bypass_admission=True)

    in_service, line = told(reported + HOUR)
    assert in_service == 26
    assert "26/28" in line


def test_the_day_a_return_was_expected_is_answered_by_a_partial_return(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN - 2 * DAY)
    row = out(plant_day, TODAY - 2 * DAY, 3, 4, expected_return_on=TODAY)
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN)
    assert resolve(plant_day, row, TODAY, stations_back=[3]).status_code == 200
    row.refresh_from_db()
    assert row.expected_return_on is None


@pytest.mark.parametrize(
    ("expected", "asked_on", "question"),
    [
        (TODAY + 4 * DAY, TODAY + 4 * DAY, "expected_return"),
        (TODAY + 20 * DAY, TODAY + 7 * DAY, "still_so"),
        (TODAY, TODAY + 7 * DAY, "still_so"),
        (None, TODAY + 7 * DAY, "still_so"),
    ],
    ids=["soon", "far", "today", "not given"],
)
def test_the_stations_still_out_keep_their_recorder_and_rest_their_question(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    django_user_model: type[User],
    expected: date | None,
    asked_on: date,
    question: str,
) -> None:
    system = plant_day.system
    User.objects.filter(pk=system.member.pk).update(first_name="Ay\u015fe", last_name="Kaya")
    successor = django_user_model.objects.create_user("successor", first_name="Can")

    def shown(at: datetime) -> dict[str, Any]:
        monkeypatch.setattr(timezone, "now", lambda: at)
        [row] = plant_day.read("outages", scope="open_loss")["results"]
        mailed = [
            prompt.question for prompt in open_loss_prompts_known_at(plant_day.plant.pk, at, ZONE)
        ]
        assert mailed == [row["open_loss_question"]] * (row["open_loss_question"] is not None)
        return dict(row)

    monkeypatch.setattr(timezone, "now", lambda: ELEVEN - 9 * DAY)
    row = out(plant_day, TODAY - 9 * DAY, 3, 4, 9, expected_return_on=expected)
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN)
    Membership.objects.filter(user=system.member).update(user=successor)
    plant_day.client.force_login(successor)
    assert resolve(plant_day, row, TODAY + DAY, stations_back=[3]).status_code == 200

    rested = shown(ELEVEN)
    assert rested["open_loss_recorded_by"] == "Ay\u015fe Kaya"
    assert datetime.fromisoformat(rested["created_at"]) == row.created_at
    assert rested["open_loss_confirmed_on"] == TODAY.isoformat()
    assert (rested["open_loss_question"], rested["open_loss_next_ask_on"]) == (
        None,
        asked_on.isoformat(),
    )
    assert shown(midnight(asked_on) - timedelta(minutes=1))["open_loss_question"] is None
    assert shown(midnight(asked_on))["open_loss_question"] == question


@pytest.mark.parametrize("stations_back", [[3, 4], [5], [3, 5]])
def test_a_partial_return_names_some_of_the_stations_that_are_out(
    plant_day: SeriesReads, stations_back: list[int]
) -> None:
    row = out(plant_day, TODAY - DAY, 3, 4)
    answered = resolve(plant_day, row, TODAY, stations_back=stations_back)
    assert (answered.status_code, set(answered.json()["fields"])) == (400, {"stations_back"})
    assert PlantIncident.objects.get().revision == 1


def test_an_empty_list_of_returned_stations_ends_nothing(plant_day: SeriesReads) -> None:
    row = out(plant_day, TODAY - DAY, 3, 4)
    answered = resolve(plant_day, row, TODAY, stations_back=[])
    assert (answered.status_code, set(answered.json()["fields"])) == (400, {"stations_back"})
    row.refresh_from_db()
    assert (row.revision, row.ends_at) == (1, None)


@pytest.mark.parametrize("some", [{"stations_back": [3]}, {}], ids=["some", "all"])
def test_a_stated_return_is_not_stated_again(
    plant_day: SeriesReads, some: dict[str, list[int]]
) -> None:
    row = out(plant_day, TODAY - DAY, 3, 4, ends_at=midnight(TODAY + DAY))
    answered = resolve(plant_day, row, TODAY, **some)
    assert (answered.status_code, answered.json()["code"]) == (400, "incident_closed")
    row.refresh_from_db()
    assert row.ends_at == midnight(TODAY + DAY)


def test_the_same_partial_return_sent_twice_is_recorded_once(plant_day: SeriesReads) -> None:
    row = out(plant_day, TODAY - DAY, 3, 4, 9)
    first, second = (resolve(plant_day, row, TODAY, stations_back=[3]) for _ in range(2))
    assert (first.status_code, second.status_code) == (200, 409)
    assert second.json()["current"]["stations_out"] == [4, 9]
    assert PlantIncident.objects.count() == 2
    assert OpenLossAnswer.objects.count() == 1


def test_of_two_people_reporting_a_return_at_once_the_second_sees_the_first(
    plant_day: SeriesReads,
) -> None:
    row = out(plant_day, TODAY - DAY, 3, 4, 9)

    def some_back() -> PlantIncident:
        return return_stations(
            *scope(plant_day),
            incident_id=row.pk,
            expected_revision=1,
            ends_at=midnight(TODAY),
            stations_back=[3],
        )

    def all_back() -> str:
        with pytest.raises(ConflictError) as refused:
            finish_incident(
                *scope(plant_day),
                incident_id=row.pk,
                expected_revision=1,
                ends_at=midnight(TODAY),
            )
        return refused.value.code

    _, refusal = behind_open_transaction(some_back, all_back, expect_waiter="blocks")
    assert refusal == ErrorCode.INCIDENT_REVISION_CHANGED
    assert stations_out(plant_day, TODAY) == {4, 9}


def test_a_refused_second_record_leaves_the_first_unwritten(plant_day: SeriesReads) -> None:
    row = out(plant_day, TODAY - DAY, 3, 4)

    def refuse(*_: object) -> None:
        raise ConflictError(ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED)

    with pytest.raises(ConflictError):
        return_stations(
            *scope(plant_day),
            incident_id=row.pk,
            expected_revision=1,
            ends_at=midnight(TODAY),
            stations_back=[3],
            check_impact=refuse,
        )
    assert PlantIncident.objects.get().stations_out == [3, 4]


@pytest.mark.parametrize("approved_after", [timedelta(hours=1), DAY])
def test_a_members_return_from_tomorrow_is_approved_the_same_day_or_later(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    django_user_model: type[User],
    approved_after: timedelta,
) -> None:
    member = django_user_model.objects.create_user("shift-engineer")
    Membership.objects.create(user=member, tenant=plant_day.system.tenant)
    row = out(plant_day, TODAY, 4)

    def propose(back_on: date) -> ChangeRequest:
        return submit_incident(
            *scope(plant_day, member),
            action="resolve",
            idempotency_key=uuid4(),
            incident_id=row.pk,
            expected_revision=1,
            ends_at=midnight(back_on),
        )

    with pytest.raises(DomainError) as refused:
        propose(TODAY + 2 * DAY)
    assert refused.value.code == ErrorCode.INCIDENT_ENDS_IN_FUTURE
    request = propose(TODAY + DAY)
    assert stations_out(plant_day, TODAY + DAY) == {4}
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN + approved_after)
    approve(RequestCase(plant_day.system, plant_day.plant, member), request)
    assert stations_out(plant_day, TODAY) == {4}
    assert stations_out(plant_day, TODAY + DAY) == set()
# Run once beside this change.
