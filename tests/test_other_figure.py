"""The one figure beside the forecast of a day with an outage, on the page, in the mail and in the
file."""

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.core import mail
from django.core.mail import EmailMessage
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.incidents.capacity_timeline import PartialOutage, capacity_timeline
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import _snapshot
from pyracast.local_time import local_day_bounds
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts import other_figure as module
from pyracast.method_forecasts.other_figure import Assumption, assumed_instead
from pyracast.method_forecasts.part_out import DayWithoutLosses, parts_in_service
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.presentation import OtherDay
from pyracast.plants import api
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import MethodIssue, Plant
from pyracast.shared_correction.part_out import WholeHour, WholePlantDay
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, attached_sheet
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.updated_forecast_mail import Morning
from tests.support.updated_forecast_mail import morning as morning

ZONE = "Europe/Istanbul"
HOUR = timedelta(hours=1)
START, END = local_day_bounds(TOMORROW, ZONE)
MORNING = local_day_bounds(TODAY, ZONE)[0]
CAP_MW, WHOLE_MW = 100.0, 50.0
FOUR = 24 / 28

NAMES = {
    Assumption.OUTAGE_OVER: ("If the outage ends", "Kesinti biterse"),
    Assumption.OUTAGE_GOES_ON: ("If the outage goes on", "Kesinti sürerse"),
    Assumption.NO_OUTAGE: ("Without an outage", "Kesintisiz"),
}


def out(starts_at: datetime, ends_at: datetime | None, *stations: int) -> PartialOutage:
    return PartialOutage(starts_at, ends_at, frozenset(stations or (1, 2, 3, 4)), None)


OPEN = out(MORNING, None)
ENDS_TONIGHT = out(MORNING, START)
ENDS_IN_THE_DAY = out(MORNING, START + 10 * HOUR)
ENDS_LATER = out(MORNING, END + HOUR)
PLANNED = out(START + 9 * HOUR, START + 10 * HOUR, 5)
OVER = out(MORNING, MORNING + HOUR)


@pytest.mark.parametrize(
    ("outages", "assumption", "left"),
    [
        ((OPEN,), Assumption.OUTAGE_OVER, ()),
        ((OPEN, ENDS_IN_THE_DAY, PLANNED), Assumption.OUTAGE_OVER, (ENDS_IN_THE_DAY, PLANNED)),
        ((ENDS_TONIGHT,), Assumption.OUTAGE_GOES_ON, (replace(ENDS_TONIGHT, ends_at=None),)),
        (
            (ENDS_IN_THE_DAY, PLANNED),
            Assumption.OUTAGE_GOES_ON,
            (replace(ENDS_IN_THE_DAY, ends_at=None), PLANNED),
        ),
        ((ENDS_LATER,), Assumption.NO_OUTAGE, ()),
        ((PLANNED, OVER), Assumption.NO_OUTAGE, ()),
        ((OVER,), None, ()),
        ((), None, ()),
    ],
)
def test_one_question_is_asked_about_a_day_to_come(
    outages: tuple[PartialOutage, ...], assumption: Assumption | None, left: tuple[Any, ...]
) -> None:
    expected = None if assumption is None else (assumption, left)
    assert next(assumed_instead(outages, START, END, SLOT), None) == expected


def test_a_day_that_has_passed_is_asked_only_what_it_was_without_its_outage() -> None:
    assert list(assumed_instead((OPEN,), START, END, END)) == [(Assumption.NO_OUTAGE, ())]


def _publish(m: Morning, *losses: PartialOutage, quarters: bool = False) -> MethodIssue:
    """As the morning job stores a day of 50 MW at 09:00 and 10:00 with these losses."""
    row = m.publish(SLOT - HOUR, WHOLE_MW, quarters=quarters)
    return _with_losses(row, *losses) if losses else row


def _record(row: MethodIssue, loss: PartialOutage) -> PlantIncident:
    """As a form that takes hours for a part of the plant will store it."""
    configuration = row.configuration
    assert configuration is not None
    incident = PlantIncident.objects.create(
        plant_id=row.plant_id,
        declared_configuration=configuration,
        kind="maintenance",
        effect="stations_out",
        starts_at=loss.starts_at,
        ends_at=loss.ends_at,
        stations_out=sorted(loss.stations),
        created_by=configuration.created_by,
        updated_by=configuration.created_by,
    )
    _revise(incident)
    return incident


def _revise(incident: PlantIncident) -> None:
    IncidentRevision.objects.create(
        incident=incident, revision=incident.revision, snapshot=_snapshot(incident)
    )


def _with_losses(row: MethodIssue, *losses: PartialOutage) -> MethodIssue:
    assert row.payloads
    assert row.steps
    whole = WholePlantDay(CAP_MW, tuple(WholeHour(step["power_mw"], ()) for step in row.steps))
    hours = [datetime.fromisoformat(step["start"]) for step in row.steps]
    for loss in losses:
        _record(row, loss)
    timeline = capacity_timeline(capacity_rows(row.capacity), losses, ZONE)
    left = whole.left_by(parts_in_service(timeline, hours, CAP_MW))
    for payload in row.payloads.values():
        per_hour = len(payload["intervals"]) // len(hours)
        for index, interval in enumerate(payload["intervals"]):
            energy = (left[index // per_hour] or 0) / per_hour
            interval.update(energy_mwh=energy)
        total = sum(value or 0 for value in left)
        payload.update(energy_mwh=total)
        payload["daylight"].update(energy_mwh=total)
    for step, power in zip(row.steps, left, strict=True):
        step["power_mw"] = power
    stages = {"whole_plant": DayWithoutLosses(whole, losses, 1000.0).as_dict()}
    return stored_again(row, stages=stages)


def _stop(m: Morning, since: datetime, until: datetime | None) -> None:
    m.outage(SLOT - 2 * HOUR, since=since, until=until)
    Plant.objects.filter(pk=m.facts.plant_id).update(forecast_updates_dirty_since=None)


def _page(m: Morning, **query: str) -> dict[str, Any]:
    m.at(SLOT)
    client = Client()
    client.force_login(m.system.member)
    scope = f"/api/tenants/{m.system.tenant.pk}/regions/{m.system.region.pk}"
    answer = client.get(
        f"{scope}/plants/{m.facts.plant_id}/forecast/",
        {"date": TOMORROW.isoformat(), **query},
    )
    assert answer.status_code == 200
    return dict(answer.json())


@dataclass(frozen=True)
class Shown:
    """Tomorrow's two totals and, for 09:00 and 10:00, its two figures."""

    totals: tuple[float, float | None]
    hours: tuple[tuple[float, float | None], ...]


def _of_page(answer: dict[str, Any]) -> Shown:
    scenario, other = answer["outage_scenario"], answer["other_figure"]
    results = [(scenario or answer)["result"], other and other["result"]]

    def total(result: dict[str, Any] | None) -> Any:
        return result and round(result["energy_mwh"], 2)

    def hour(result: dict[str, Any] | None, index: int) -> Any:
        if result is None:
            return None
        rows = result["intervals"]
        size = len(rows) // 24
        part = rows[(9 + index) * size : (10 + index) * size]
        return round(sum(row["energy_mwh"] for row in part), 3)

    return Shown(
        (total(results[0]), total(results[1])),
        tuple((hour(results[0], index), hour(results[1], index)) for index in range(2)),
    )


def _of_file(message: EmailMessage, name: str, heading: str) -> Shown:
    sheet = attached_sheet(message)
    rows: list[tuple[Any, ...]] = [tuple(row) for row in sheet.iter_rows(values_only=True)]
    table = next(index for index, row in enumerate(rows) if row[-1] == f"{name} (MWh)")
    totals = rows[table + 1]
    first = next(index for index, row in enumerate(rows) if row[0] == heading)
    header = next(index for index in range(first, len(rows)) if rows[index][-1] == f"{name} (MWh)")
    return Shown(
        (totals[-2], totals[-1]), tuple((row[-2], row[-1]) for row in rows[header + 1 : header + 3])
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize(
    ("losses", "stop", "assumption", "shown"),
    [
        pytest.param(
            (OPEN,),
            None,
            Assumption.OUTAGE_OVER,
            Shown((85.71, 100), ((42.857, 50), (42.857, 50))),
            id="stations out without an end",
        ),
        pytest.param(
            (ENDS_IN_THE_DAY,),
            None,
            Assumption.OUTAGE_GOES_ON,
            Shown((92.86, 85.71), ((42.857, 42.857), (50, 42.857))),
            id="stations expected at ten",
        ),
        pytest.param(
            (ENDS_TONIGHT, out(START, END)),
            None,
            Assumption.NO_OUTAGE,
            Shown((85.71, 100), ((42.857, 50), (42.857, 50))),
            id="stations expected back tonight and planned out again",
        ),
        pytest.param(
            (PLANNED,),
            None,
            Assumption.NO_OUTAGE,
            Shown((98.21, 100), ((48.214, 50), (50, 50))),
            id="one station planned",
        ),
        pytest.param(
            (OPEN,),
            (START + 10 * HOUR, START + 11 * HOUR),
            Assumption.OUTAGE_OVER,
            Shown((42.86, 50), ((42.857, 50), (0, 0))),
            id="a planned stop stays in both",
        ),
        pytest.param(
            (),
            (MORNING, START - HOUR),
            Assumption.OUTAGE_GOES_ON,
            Shown((100, 0), ((50, 0), (50, 0))),
            id="the plant expected back tonight",
        ),
        pytest.param(
            (PLANNED,),
            (MORNING, None),
            Assumption.OUTAGE_OVER,
            Shown((0, 98.21), ((0, 48.214), (0, 50))),
            id="the plant stopped and one station planned",
        ),
    ],
)
def test_page_mail_and_file_say_the_same(
    morning: Morning,
    language: str,
    losses: tuple[PartialOutage, ...],
    stop: tuple[datetime, datetime | None] | None,
    assumption: Assumption,
    shown: Shown,
) -> None:
    m = morning
    m.configure(SLOT - 3 * HOUR, language=language)
    if stop:
        _stop(m, *stop)
    _publish(m, *losses)

    page = _page(m)
    m.sent()

    assert page["other_figure"]["assumption"] == assumption
    assert _of_page(page) == shown
    (message,) = mail.outbox
    name = NAMES[assumption][language == "tr"]
    assert _of_file(message, name, "Hourly values" if language == "en" else "Saatlik değerler") == (
        shown
    )
    total, other = (f"{value:.2f}" for value in shown.totals)
    if language == "tr":
        total, other = total.replace(".", ","), other.replace(".", ",")
    body = str(message.body)
    assert re.search(rf": {total} MWh\n(.+\n)?{name}: {other} MWh\n", body)


@pytest.mark.django_db(transaction=True)
def test_the_quarters_of_a_loss_add_up_to_its_hours(morning: Morning) -> None:
    _publish(morning, OPEN, quarters=True)

    page = _page(morning, resolution_minutes="15")

    assert page["other_figure"]["result"]["resolution_minutes"] == 15
    assert _of_page(page) == Shown((85.71, 100), ((42.857, 50), (42.857, 50)))


@pytest.mark.django_db(transaction=True)
def test_the_figure_costs_no_query(morning: Morning, monkeypatch: pytest.MonkeyPatch) -> None:
    row = _publish(morning)
    assert _page(morning)["other_figure"] is None
    _with_losses(row, OPEN)
    with CaptureQueriesContext(connection) as with_the_figure:
        assert _page(morning)["other_figure"] is not None
    monkeypatch.setattr(api, "safe_other_figure", lambda *_: None)
    with CaptureQueriesContext(connection) as without:
        assert _page(morning)["other_figure"] is None
    assert len(with_the_figure) == len(without)


@pytest.mark.django_db(transaction=True)
def test_an_end_stated_after_the_forecast_changes_the_question(morning: Morning) -> None:
    _publish(morning, OPEN)
    assert _page(morning)["other_figure"]["assumption"] == "outage_over"

    incident = PlantIncident.objects.get()
    incident.ends_at, incident.revision = END + HOUR, incident.revision + 1
    incident.save()
    _revise(incident)

    assert _page(morning)["other_figure"]["assumption"] == "no_outage"
    morning.sent()
    assert "Without an outage: 100.00 MWh" in str(mail.outbox[0].body)


@pytest.mark.django_db(transaction=True)
def test_an_end_stated_while_the_mail_waits_changes_the_question(morning: Morning) -> None:
    _publish(morning, OPEN)
    row = morning.regular()

    def refuse(_: EmailMessage) -> None:
        raise NotSentError

    with replying(refuse):
        assert not process_notification(row.pk, SLOT)
    row.refresh_from_db()
    assert "If the outage ends: 100.00 MWh" in (row.prepared_message or {})["body"]

    _at(morning, SLOT + timedelta(seconds=1))
    incident = PlantIncident.objects.get()
    incident.ends_at, incident.revision = END + HOUR, incident.revision + 1
    incident.save()
    _revise(incident)

    assert process_notification(row.pk, _at(morning, row.available_at))
    assert "Without an outage: 100.00 MWh" in str(mail.outbox[0].body)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("application_role")
@pytest.mark.parametrize("fault", [revoked, locked])
def test_the_mail_has_both_figures_while_the_outages_cannot_be_read(
    morning: Morning, fault: Callable[[str], AbstractContextManager[None]]
) -> None:
    stored_again(_publish(morning, OPEN), outage_scenarios={"60": None})
    row = morning.regular()

    with fault("incidents_"):
        left = [
            minute
            for minute in range(20)
            if process_notification(row.pk, _at(morning, SLOT + minute * timedelta(minutes=1)))
        ]

    assert left
    assert "If the outage ends: 100.00 MWh" in str(mail.outbox[0].body)


def _at(m: Morning, moment: datetime) -> datetime:
    m.at(moment)
    return moment


@pytest.mark.django_db(transaction=True)
def test_a_figure_that_fails_costs_page_and_mail_only_itself(
    morning: Morning, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(module, "assumed_instead", broken)
    _publish(morning, OPEN)

    page = _page(morning)
    morning.sent()

    assert page["other_figure"] is None
    assert round(page["result"]["energy_mwh"], 2) == 85.71
    assert ": 85.71 MWh" in str(mail.outbox[0].body)
    assert "If the outage ends" not in str(mail.outbox[0].body)
    assert "other_figure_failed" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_a_figure_that_cannot_be_written_leaves_the_mail_with_its_forecast(
    morning: Morning, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object) -> None:
        raise KeyError

    monkeypatch.setattr(OtherDay, "energy", broken)
    _publish(morning, OPEN)

    morning.sent()

    (message,) = mail.outbox
    assert ": 85.71 MWh" in str(message.body)
    assert "If the outage ends" not in str(message.body)
    assert attached_sheet(message)["D7"].value is None
    assert "notification_other_figure_failed" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_a_loss_that_the_forecast_does_not_hold_yet_gives_no_figure(morning: Morning) -> None:
    _record(_publish(morning), OPEN)

    page = _page(morning)

    assert page["result"]["energy_mwh"] == 100
    assert page["other_figure"] is None
