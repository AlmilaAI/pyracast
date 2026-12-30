"""The one figure beside the forecast of a day with an outage, on the page, in the mail and in the
file."""

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from django.core import mail
from django.core.mail import EmailMessage
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.incidents.capacity_timeline import PartialOutage
from pyracast.incidents.models import IncidentRevision, OutageEffect, PlantIncident
from pyracast.incidents.operations import _snapshot
from pyracast.local_time import local_day_bounds
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts import other_figure as module
from pyracast.method_forecasts.other_figure import Assumption, assumed_instead
from pyracast.method_forecasts.part_out import DayWithoutLosses
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.presentation import OtherDay
from pyracast.plants import api
from pyracast.plants.incident_forecasts import known_outages
from pyracast.plants.issued_forecasts import capacity_for_source
from pyracast.plants.method_outlook import issued_day, overlay_method_figure, result_to_act_on
from pyracast.plants.models import MethodIssue, Plant
from pyracast.shared_correction.part_out import GridHour, WholeHour, WholePlantDay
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
        effect="stations_out" if loss.grid_limit_mw is None else "grid_limit",
        grid_limit_mw=loss.grid_limit_mw,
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
    day = DayWithoutLosses(whole, losses, 1000.0)
    _, _, steps = issued_day(row, None, 60)
    for loss in losses:
        _record(row, loss)
    _, parts = module._trial_parts(row, capacity_for_source(row), day, losses, steps)
    left = whole.left_by(parts)
    for payload in row.payloads.values():
        per_hour = len(payload["intervals"]) // len(steps)
        for index, interval in enumerate(payload["intervals"]):
            hour, quarter = divmod(index, per_hour)
            part = parts[hour]
            energy = (
                part.quarters_mwh[quarter]
                if per_hour == 4 and isinstance(part, GridHour)
                else (left[hour] or 0) / per_hour
            )
            interval.update(energy_mwh=energy, mean_power_mw=energy * per_hour)
        total = sum(value or 0 for value in left)
        payload.update(energy_mwh=total)
        payload["daylight"].update(energy_mwh=total)
    for step, power in zip(row.steps, left, strict=True):
        step["power_mw"] = power
    stages = {"whole_plant": day.as_dict()}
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

    assert page["result"]["energy_mwh"] is None
    assert [item["energy_mwh"] for item in page["result"]["intervals"]] == [0] * 9 + [None] * 2 + [
        0
    ] * 13
    assert page["forecast_update"]["state"] == "updating"
    assert page["other_figure"] is None


@pytest.mark.django_db(transaction=True)
def test_forecast_under_outages_is_read_only_and_supports_mid_hour_return(morning: Morning) -> None:
    row = _publish(morning, OPEN)
    before = dict(row.payloads or {})
    trial_loss = out(MORNING, START + 9 * HOUR + timedelta(minutes=30))

    result = module.forecast_under_outages(
        row, None, losses=(trial_loss,), stops=(), resolution_minutes=60, now=SLOT
    )
    row.refresh_from_db()

    assert row.payloads == before
    assert PlantIncident.objects.count() == 1
    intervals = {
        datetime.fromisoformat(item["start"]): item["energy_mwh"] for item in result["intervals"]
    }
    assert intervals[START + 9 * HOUR] == pytest.approx(0.5 * 50 * FOUR + 0.5 * 50, rel=1e-12)
    assert intervals[START + 10 * HOUR] == pytest.approx(50.0, rel=1e-12)
    assert result["energy_mwh"] == pytest.approx(0.5 * 50 * FOUR + 0.5 * 50 + 50.0, rel=1e-12)


@pytest.mark.django_db(transaction=True)
def test_full_stop_and_unknown_outage_on_same_day_agree_across_page_mail_and_file(
    morning: Morning,
) -> None:
    morning.configure(SLOT - 3 * HOUR, language="en")
    _stop(morning, START + 10 * HOUR, START + 11 * HOUR)
    row = _publish(morning)
    configuration = row.configuration
    assert configuration is not None
    unknown = PlantIncident.objects.create(
        plant_id=row.plant_id,
        declared_configuration=configuration,
        kind="maintenance",
        effect="unknown",
        starts_at=START + 9 * HOUR,
        ends_at=START + 11 * HOUR,
        created_by=configuration.created_by,
        updated_by=configuration.created_by,
    )
    _revise(unknown)

    page = _page(morning)
    morning.sent()
    (message,) = mail.outbox

    expected = Shown((50.0, 100.0), ((50.0, 50.0), (0.0, 50.0)))
    assert page["outage_scenario"]["status"] == "planned"
    assert "unknown_outage_impact" in page["outage_scenario"]["result"]["quality_flags"]
    assert page["other_figure"]["assumption"] == Assumption.NO_OUTAGE
    assert _of_page(page) == expected
    assert _of_file(message, "Without an outage", "Hourly values") == expected
    assert "50.00 MWh" in str(message.body)
    assert "Without an outage: 100.00 MWh" in str(message.body)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_return_hour_states_handles_one_to_three_open_outages_and_drops_four(
    morning: Morning, count: int
) -> None:
    losses = tuple(out(MORNING, None, idx + 1) for idx in range(count))
    row = _publish(morning, *losses)
    from pyracast.plants.incident_forecasts import known_outages

    known = known_outages(row.plant_id, MORNING, END, SLOT)
    assert row.payloads is not None
    shown = row.payloads["60"]
    states = module.return_hour_states(row, None, shown, known, SLOT)

    if count > 3:
        assert states is None
        return

    assert states is not None
    assert len(states.outages) == count
    assert len(states.hourly_states) == 1 << count
    h9 = (START + 9 * HOUR).astimezone(UTC).isoformat()
    for mask in range(1 << count):
        active_stations = tuple(idx + 1 for idx in range(count) if (mask >> idx) & 1)
        expected = 50.0 * (28 - len(active_stations)) / 28
        assert states.hourly_states[mask][h9] == pytest.approx(expected, rel=1e-12)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("open_count", [0, 1, 3, 4])
def test_page_forecast_export_matches_mail_for_zero_to_four_open_outages(
    morning: Morning, language: str, open_count: int
) -> None:
    from io import BytesIO
    from zipfile import ZipFile

    from openpyxl import load_workbook

    morning.configure(SLOT - 3 * HOUR, language=language)
    losses = tuple(out(MORNING, None, idx + 1) for idx in range(open_count))
    row = _publish(morning, *losses)
    for idx, incident in enumerate(PlantIncident.objects.order_by("pk")):
        incident.title = (
            f"=SUM(A1:A2) {'Long outage ' * 10}{idx + 1}"
            if idx == 0
            else f"Station {idx + 1} fault"
        )
        incident.revision += 1
        incident.save(update_fields=["title", "revision"])
        _revise(incident)

    morning.at(SLOT)
    client = Client()
    client.force_login(morning.system.member)
    scope = f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
    export = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": TOMORROW.isoformat()},
        headers={"Accept-Language": language},
    )
    assert export.status_code == 200
    assert (
        export.headers["Content-Type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert export.headers["Cache-Control"] == "private, no-store"
    morning.sent()
    (message,) = mail.outbox

    page_book = load_workbook(BytesIO(export.content), data_only=True)
    mail_sheet = attached_sheet(message)
    page_sheet = page_book.active
    assert page_sheet is not None

    # Compare tomorrow's figures between page workbook and mailed workbook.
    page_rows: list[tuple[Any, ...]] = [tuple(r) for r in page_sheet.iter_rows(values_only=True)]
    mail_rows: list[tuple[Any, ...]] = [tuple(r) for r in mail_sheet.iter_rows(values_only=True)]
    if open_count == 0:
        assert len(page_book.sheetnames) == 1
        assert all(not str(v).startswith("=") for r in page_rows for v in r if v is not None)
        assert _page(morning)["result"]["energy_mwh"] == 100.0
        assert any(100 in r for r in page_rows)
        assert any(100 in r for r in mail_rows)
        return

    name = NAMES[Assumption.OUTAGE_OVER][language == "tr"]
    heading = "Hourly values" if language == "en" else "Saatlik değerler"
    mail_shown = _of_file(message, name, heading)
    table_idx = next(i for i, r in enumerate(page_rows) if r[-1] == f"{name} (MWh)")
    first_h = next(i for i, r in enumerate(page_rows) if r[0] == heading)
    header_h = next(
        i for i in range(first_h, len(page_rows)) if page_rows[i][-1] == f"{name} (MWh)"
    )
    page_shown = Shown(
        (
            cast(float, page_rows[table_idx + 1][-2]),
            cast(float | None, page_rows[table_idx + 1][-1]),
        ),
        tuple(
            (cast(float, r[-2]), cast(float | None, r[-1]))
            for r in page_rows[header_h + 1 : header_h + 3]
        ),
    )
    assert page_shown == mail_shown

    with (
        ZipFile(BytesIO(export.content)) as page_zip,
        ZipFile(BytesIO(message.attachments[0][1])) as mail_zip,
    ):
        page_wb_xml = page_zip.read("xl/workbook.xml").decode()
        mail_wb_xml = mail_zip.read("xl/workbook.xml").decode()
        if 1 <= open_count <= 3:
            assert 'state="veryHidden"' in page_wb_xml
            assert 'state="veryHidden"' in mail_wb_xml
            assert len(page_book.sheetnames) == 2
            # Private outage titles never reach the workbook; dated controls use equipment labels.
            raw_book = load_workbook(BytesIO(export.content), data_only=False)
            raw_sheet = raw_book.active
            assert raw_sheet is not None
            expected_label = (
                "Inverter station 1" if language == "en" else "1 numaralı inverter istasyonu"  # noqa: RUF001
            )
            assert raw_sheet["A6"].value == expected_label
            assert raw_sheet["A6"].data_type == "s"
            assert raw_sheet["A6"].number_format == "@"
            assert "2026" in str(raw_sheet["A5"].value)
            for book_bytes in (export.content, message.attachments[0][1]):
                with ZipFile(BytesIO(book_bytes)) as archive:
                    shared = archive.read("xl/sharedStrings.xml").decode()
                    assert "=SUM(A1:A2)" not in shared
        else:
            # 4th open outage falls back to fixed two columns without dropdowns or hidden sheet.
            assert 'state="veryHidden"' not in page_wb_xml
            assert 'state="veryHidden"' not in mail_wb_xml
            assert len(page_book.sheetnames) == 1


@pytest.mark.django_db(transaction=True)
def test_quarter_hour_page_export_and_mail_include_interactive_quarters_and_missing_returns_404(
    morning: Morning,
) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    morning.configure(SLOT - 3 * HOUR, language="tr")
    row = _publish(morning, OPEN, quarters=True)
    morning.at(SLOT)
    client = Client()
    client.force_login(morning.system.member)
    scope = f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"

    missing = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": (TOMORROW + timedelta(days=1)).isoformat()},
    )
    assert missing.status_code == 404

    export = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": TOMORROW.isoformat(), "resolution_minutes": "15"},
        headers={"Accept-Language": "tr"},
    )
    assert export.status_code == 200
    raw = load_workbook(BytesIO(export.content), data_only=False)
    cached = load_workbook(BytesIO(export.content), data_only=True)
    assert raw.sheetnames == ["Tahmin", "Tablo"]
    raw_sheet = raw["Tahmin"]
    cached_sheet = cached["Tahmin"]
    values = [tuple(r) for r in cached_sheet.iter_rows(values_only=True)]
    formulas = [tuple(r) for r in raw_sheet.iter_rows(values_only=True)]
    q_section = next(i for i, r in enumerate(values) if r[0] == "15 dakikalık değerler")  # noqa: RUF001
    q_header = next(
        i for i in range(q_section, len(values)) if values[i][-1] == "Kesinti biterse (MWh)"
    )
    # 8 sunlit quarters across 09:00 and 10:00, each with a ROUND formula referencing Tablo.
    quarter_values: list[float] = []
    for offset in range(1, 9):
        assert str(formulas[q_header + offset][-1]).startswith("=ROUND('Tablo'!")
        quarter_values.append(cast(float, values[q_header + offset][-1]))
    assert sum(quarter_values[:4]) == pytest.approx(50.0, abs=0.005)
    assert sum(quarter_values[4:]) == pytest.approx(50.0, abs=0.005)


@pytest.mark.django_db(transaction=True)
def test_page_forecast_export_rejects_stale_stamp_after_new_issue_or_outage(
    morning: Morning,
) -> None:
    morning.configure(SLOT - 3 * HOUR, language="en")
    row = _publish(morning)
    morning.at(SLOT)
    client = Client()
    client.force_login(morning.system.member)
    scope = f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"

    first_page = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert first_page.status_code == 200
    first_stamp = first_page.json()["figure_stamp"]
    assert isinstance(first_stamp, str)
    assert len(first_stamp) == 16

    ok_export = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": TOMORROW.isoformat(), "expected_stamp": first_stamp},
    )
    assert ok_export.status_code == 200

    # Publishing a newer forecast issue makes the previous stamp stale (409).
    later_slot = SLOT + 2 * HOUR
    morning.at(later_slot)
    morning.publish(later_slot - HOUR, 40.0)
    stale_after_issue = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": TOMORROW.isoformat(), "expected_stamp": first_stamp},
    )
    assert stale_after_issue.status_code == 409

    # Recording a new full stop also invalidates the refreshed stamp (409).
    second_page = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    second_stamp = second_page.json()["figure_stamp"]
    assert second_stamp != first_stamp
    morning.at(later_slot + timedelta(minutes=15))
    morning.outage(SLOT)
    stale_after_outage = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": TOMORROW.isoformat(), "expected_stamp": second_stamp},
    )
    assert stale_after_outage.status_code == 409

    fresh_stamp = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/",
        {"date": TOMORROW.isoformat()},
    ).json()["figure_stamp"]
    assert fresh_stamp != second_stamp
    fresh_export = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": TOMORROW.isoformat(), "expected_stamp": fresh_stamp},
    )
    assert fresh_export.status_code == 200


@pytest.mark.django_db(transaction=True)
def test_mid_hour_concurrent_partial_and_full_stop_and_quarters(morning: Morning) -> None:
    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import IncidentKind
    from pyracast.method_forecasts.other_figure import forecast_under_outages

    morning.configure(SLOT - 3 * HOUR, language="en")
    row = _publish(morning, quarters=True)
    steps = row.steps
    assert steps is not None
    # Give the fixture issue a stored whole_plant stage so trial partial losses apply.
    whole_day = WholePlantDay(
        CAP_MW,
        tuple(WholeHour(step["power_mw"], ()) for step in steps),
    )
    row = stored_again(
        row,
        stages={"whole_plant": DayWithoutLosses(whole_day, (), 0.0).as_dict()},
    )
    assert row.configuration_id is not None
    day_start = local_day_bounds(TOMORROW, morning.system.region.timezone)[0]
    nine = day_start + 9 * HOUR
    nine_thirty = nine + timedelta(minutes=30)

    # Concurrent 50% partial loss (14/28 stations) + full stop both ending at 09:30 on a 50 MW hour:
    # 09:00..09:30 is stopped (0 MW), 09:30..10:00 is full plant (50 MW) -> 25.0 MWh (not 18.75).
    half_loss = PartialOutage(nine, nine_thirty, frozenset(range(1, 15)), None)
    half_stop = IncidentEvidence(
        incident_id=99,
        revision_id=99,
        revision=1,
        kind=IncidentKind.MAINTENANCE,
        title="",
        notes="",
        starts_at=nine,
        ends_at=nine_thirty,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=(),
        available_dc_mw=None,
        declared_configuration_id=row.configuration_id,
        cancelled_at=None,
        recorded_at=SLOT,
    )
    hourly_concurrent = forecast_under_outages(
        row, None, losses=(half_loss,), stops=(half_stop,), resolution_minutes=60, now=SLOT
    )
    assert hourly_concurrent["intervals"][9]["energy_mwh"] == pytest.approx(25.0, abs=1e-9)

    zero = PartialOutage(nine, nine + timedelta(minutes=20), frozenset(), None, grid_limit_mw=0)
    before_stop = forecast_under_outages(
        row, None, losses=(zero,), stops=(), resolution_minutes=15, now=SLOT
    )
    remaining = [piece["energy_mwh"] for piece in before_stop["intervals"][38:40]]
    for minutes in (15, 60):
        limited = forecast_under_outages(
            row, None, losses=(zero,), stops=(half_stop,), resolution_minutes=minutes, now=SLOT
        )
        per_hour = 60 // minutes
        pieces = limited["intervals"][9 * per_hour : 10 * per_hour]
        assert sum(piece["energy_mwh"] for piece in pieces) == pytest.approx(sum(remaining))
        if minutes == 15:
            assert [piece["energy_mwh"] for piece in pieces] == pytest.approx([0, 0, *remaining])

    # Half stations returning at 09:30 on a 50 MW hour: first two quarters stay under the 50 MW
    # cap and concurrent full stop 09:00..09:30 zeroes Q1/Q2 without altering Q3/Q4.
    quarter_partial = forecast_under_outages(
        row, None, losses=(half_loss,), stops=(), resolution_minutes=15, now=SLOT
    )
    q9_partial = [quarter_partial["intervals"][9 * 4 + q]["energy_mwh"] for q in range(4)]
    assert sum(q9_partial) == pytest.approx(37.5, abs=1e-9)
    assert all(q <= 50.0 / 4.0 + 1e-9 for q in q9_partial[:2])

    quarter_concurrent = forecast_under_outages(
        row, None, losses=(half_loss,), stops=(half_stop,), resolution_minutes=15, now=SLOT
    )
    q9_concurrent = [quarter_concurrent["intervals"][9 * 4 + q]["energy_mwh"] for q in range(4)]
    assert q9_concurrent[:2] == pytest.approx([0.0, 0.0], abs=1e-9)
    assert q9_concurrent[2:] == pytest.approx(q9_partial[2:], abs=1e-9)

    # At full export cap (100 MW), half stations returning at 09:30 give [50, 50, 100, 100] MW
    # ([12.5, 12.5, 25.0, 25.0] MWh), never exceeding 50 MW in Q1/Q2.
    capped_whole = WholePlantDay(
        CAP_MW,
        tuple(WholeHour(CAP_MW if step["power_mw"] else 0.0, ()) for step in steps),
    )
    capped_row = stored_again(
        row,
        stages={"whole_plant": DayWithoutLosses(capped_whole, (), 0.0).as_dict()},
    )
    capped_partial = forecast_under_outages(
        capped_row, None, losses=(half_loss,), stops=(), resolution_minutes=15, now=SLOT
    )
    assert [
        capped_partial["intervals"][9 * 4 + q]["energy_mwh"] for q in range(4)
    ] == pytest.approx([12.5, 12.5, 25.0, 25.0], abs=1e-9)
    capped_concurrent = forecast_under_outages(
        capped_row, None, losses=(half_loss,), stops=(half_stop,), resolution_minutes=15, now=SLOT
    )
    assert [
        capped_concurrent["intervals"][9 * 4 + q]["energy_mwh"] for q in range(4)
    ] == pytest.approx([0.0, 0.0, 25.0, 25.0], abs=1e-9)


@pytest.mark.django_db(transaction=True)
def test_today_open_outage_is_not_interactive_on_page_or_mail(morning: Morning) -> None:
    from io import BytesIO
    from zipfile import ZipFile

    morning.configure(SLOT - 3 * HOUR, language="en")
    morning.at(SLOT - 2 * HOUR)
    morning.outage(SLOT - 2 * HOUR)
    row = _publish(morning)
    # Once the day has started (now >= start), neither page download nor mail builds return pickers.
    day_start = local_day_bounds(TOMORROW, ZONE)[0]
    morning.at(day_start + HOUR)
    client = Client()
    client.force_login(morning.system.member)
    scope = f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
    today_export = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": TOMORROW.isoformat()},
    )
    assert today_export.status_code == 200
    with ZipFile(BytesIO(today_export.content)) as archive:
        assert 'state="veryHidden"' not in archive.read("xl/workbook.xml").decode()


@pytest.mark.django_db(transaction=True)
def test_return_hour_states_reuses_existing_results_and_precomputed_states(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import other_figure as mod

    morning.configure(SLOT - 3 * HOUR, language="en")
    morning.at(SLOT - 2 * HOUR)
    row = _publish(
        morning, PartialOutage(SLOT - 2 * HOUR, None, frozenset({1}), None), quarters=True
    )
    morning.at(SLOT)
    known = known_outages(
        row.plant_id, *local_day_bounds(TOMORROW, morning.system.region.timezone), SLOT
    )
    normal, _, scenario = overlay_method_figure(row.plant, row, 15, SLOT, known.stops)
    shown = result_to_act_on(normal, scenario)
    other = mod.other_figure(row, None, shown, known, SLOT)
    assert other is not None

    calls = 0
    real_fn = mod.forecast_under_outages

    def counted(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return real_fn(*args, **kwargs)

    monkeypatch.setattr(mod, "forecast_under_outages", counted)
    # 1 open outage reuses both over_result (mask=0) and shown (mask=1): 0 trial calls.
    one = mod.return_hour_states(row, None, shown, known, SLOT, over_result=other.result)
    assert one is not None
    assert calls == 0

    # 3 open outages: precompute outside lock, then reuse inside lock with 0 trial calls.
    monkeypatch.setattr(mod, "forecast_under_outages", real_fn)
    IncidentRevision.objects.filter(incident__plant_id=row.plant_id).delete()
    PlantIncident.objects.filter(plant_id=row.plant_id).delete()
    morning.at(SLOT - HOUR)
    base3 = morning.publish(SLOT - 2 * HOUR, WHOLE_MW, quarters=True)
    row3 = _with_losses(
        base3,
        PartialOutage(SLOT - 2 * HOUR, None, frozenset({1}), None),
        PartialOutage(SLOT - HOUR, None, frozenset({2}), None),
        PartialOutage(SLOT - HOUR, None, frozenset({3}), None),
    )
    morning.at(SLOT)
    known3 = known_outages(
        row3.plant_id, *local_day_bounds(TOMORROW, morning.system.region.timezone), SLOT
    )
    precomputed = mod.prepare_return_hour_states(row3, None, known3, 15, SLOT)
    assert precomputed is not None
    normal3, _, scenario3 = overlay_method_figure(row3.plant, row3, 15, SLOT, known3.stops)
    shown3 = result_to_act_on(normal3, scenario3)
    other3 = mod.other_figure(row3, None, shown3, known3, SLOT)
    assert other3 is not None

    calls = 0
    monkeypatch.setattr(mod, "forecast_under_outages", counted)
    reused = mod.return_hour_states(
        row3, None, shown3, known3, SLOT, over_result=other3.result, precomputed=precomputed
    )
    assert reused == precomputed.states
    assert calls == 0

    # Changing an outage invalidates precomputed states instead of reusing stale numbers.
    stale_precomputed = replace(precomputed, open_outages=())
    rebuilt = mod.return_hour_states(
        row3, None, shown3, known3, SLOT, over_result=other3.result, precomputed=stale_precomputed
    )
    assert rebuilt == precomputed.states
    assert calls == 6  # Only the 6 intermediate masks; masks 0 and 7 still reused.


def test_rounded_zero_sunlit_hour_remains_in_return_hour_choices() -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    from pyracast.method_forecasts.other_figure import OpenOutageItem, ReturnHourStates
    from pyracast.notifications.presentation import OtherDay
    from pyracast.notifications.workbook import build_workbook
    from tests.support.forecast_report import (
        TODAY as R_TODAY,
    )
    from tests.support.forecast_report import (
        TOMORROW as R_TOMORROW,
    )
    from tests.support.forecast_report import (
        forecast_report,
        report_day,
        report_interval,
    )

    # First sunlit hour has 0.0004 MWh (rounds to 0 at 2-decimal MWh), second has 12.0 MWh.
    h_first = report_interval(8, 0.0004)
    h_second = report_interval(9, 12.0)
    k1 = h_first.start.astimezone(UTC).isoformat()
    k2 = h_second.start.astimezone(UTC).isoformat()
    other_day = OtherDay(
        Assumption.OUTAGE_OVER,
        report_day(
            R_TOMORROW,
            total=12.0004,
            intervals=(report_interval(8, 0.0004), report_interval(9, 12.0)),
        ),
    )
    states = ReturnHourStates(
        outages=(
            OpenOutageItem(effect="stations_out", stations_out=(1,)),
            OpenOutageItem(effect="stations_out", stations_out=(1,)),
        ),
        hourly_states=(
            {k1: 0.0004, k2: 12.0},
            {k1: 0.0002, k2: 10.0},
            {k1: 0.0002, k2: 10.0},
            {k1: 0.0, k2: 8.0},
        ),
    )
    day = replace(
        report_day(
            R_TOMORROW, total=8.0, intervals=(report_interval(8, 0.0), report_interval(9, 8.0))
        ),
        other=other_day,
        return_hours=states,
    )
    raw = build_workbook(forecast_report(report_day(R_TODAY), day))
    wb = load_workbook(BytesIO(raw), data_only=False)
    table = wb["Table"]
    choices = [table[f"A{r}"].value for r in range(2, 5)]
    assert choices == ["Start of day", "09:00", "10:00"]
    # Identical equipment labels are disambiguated with (1) and (2).
    sheet = wb["Forecast"]
    assert sheet["A6"].value == "Inverter station 1 (1)"
    assert sheet["A7"].value == "Inverter station 1 (2)"


@pytest.mark.django_db(transaction=True)
def test_return_hour_states_defensive_branches_and_subhour_helpers(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.errors import ConflictError
    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import IncidentKind
    from pyracast.method_forecasts import other_figure as of
    from pyracast.method_forecasts.other_figure import (
        PrecomputedReturnHours,
        ReturnHourStates,
        forecast_under_outages,
        prepare_return_hour_states,
        return_hour_states,
        safe_return_hour_states,
    )
    from pyracast.plants.history import _closed_day
    from pyracast.plants.incident_forecasts import KnownOutages
    from pyracast.plants.method_outlook import issued_day

    # result_to_act_on keeps complete forecast over an incomplete scenario.
    complete = {"daylight": {"energy_mwh": 10.0}}
    incomplete_scenario = {"status": "estimated", "result": {"daylight": {"energy_mwh": None}}}
    assert result_to_act_on(complete, incomplete_scenario) is complete

    # _hourly_energy_map rejects incomplete 60-min, incomplete 15-min, and short 15-min hour.
    day_start = START
    assert of._hourly_energy_map(
        {"resolution_minutes": 60, "intervals": [{"complete": False, "energy_mwh": 1.0}]},
        day_start,
    ) == (None, None)
    assert of._hourly_energy_map(
        {"resolution_minutes": 15, "intervals": [{"complete": False, "energy_mwh": 0.25}]},
        day_start,
    ) == (None, None)
    assert of._hourly_energy_map(
        {
            "resolution_minutes": 15,
            "intervals": [
                {"start": day_start.isoformat(), "complete": True, "energy_mwh": 0.25},
                {
                    "start": (day_start + timedelta(minutes=15)).isoformat(),
                    "complete": True,
                    "energy_mwh": 0.25,
                },
            ],
        },
        day_start,
    ) == (None, None)

    # _has_subhour_edge detects mid-hour start/end inside the day.
    mid = PartialOutage(day_start + timedelta(hours=8, minutes=30), None, frozenset({1}), None)
    assert of._has_subhour_edge((mid,), day_start, END) is True

    # Real issued plant with partial loss & full stop for remaining other_figure branches.
    issue = _publish(morning, OPEN, quarters=True)
    day = issue.target_date
    now = SLOT
    stop = IncidentEvidence(
        incident_id=99,
        revision_id=99,
        revision=1,
        recorded_at=now,
        kind=IncidentKind.INVERTER,
        title="",
        notes="",
        starts_at=START + timedelta(hours=9),
        ends_at=START + timedelta(hours=11),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=(),
        available_dc_mw=None,
        declared_configuration_id=1,
        cancelled_at=None,
    )
    base_result, _, _ = issued_day(issue, None, 60)

    # forecast_under_outages when losses == counted (parts is None) + day_stops (constant parts).
    counted = DayWithoutLosses.recorded(issue.stages)
    assert counted is not None
    with_stop = forecast_under_outages(
        issue,
        None,
        losses=counted.losses,
        stops=(stop,),
        resolution_minutes=60,
        now=now,
        day=counted,
    )
    assert with_stop["energy_mwh"] < base_result["energy_mwh"]

    # _closed_day raises ConflictError when expected_stamp is supplied.
    with pytest.raises(ConflictError):
        _closed_day(morning.facts.plant, day, now, expected_stamp="1111111111111111")

    # _day_open_outages returns None when whole_plant stage is absent with partial loss.
    loss_ev = IncidentEvidence(
        incident_id=100,
        revision_id=100,
        revision=1,
        recorded_at=now,
        kind=IncidentKind.INVERTER,
        title="",
        notes="",
        starts_at=OPEN.starts_at,
        ends_at=None,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=tuple(sorted(OPEN.stations)),
        available_dc_mw=None,
        declared_configuration_id=1,
        cancelled_at=None,
    )
    original_stages = issue.stages
    issue.stages = {}
    assert of._day_open_outages(issue, None, KnownOutages(losses=(loss_ev,)), now) is None
    issue.stages = original_stages

    # _matching_precomputed mismatch branches: hourly, quarter, and over_result same as shown.
    known_open = KnownOutages(losses=(loss_ev,))
    pre = prepare_return_hour_states(issue, None, known_open, 60, now)
    assert pre is not None
    identity = (issue.pk, None, 60, pre.all_outages, pre.open_outages)
    wrong_hourly = PrecomputedReturnHours(
        *identity,
        ReturnHourStates(pre.states.outages, ({}, {})),
    )
    assert (
        of._matching_precomputed(
            wrong_hourly, identity=identity, shown=base_result, over_result=None, start=START
        )
        is None
    )
    base_q, _, _ = issued_day(issue, None, 15)
    pre_q = prepare_return_hour_states(issue, None, known_open, 15, now)
    assert pre_q is not None
    id_q = (issue.pk, None, 15, pre_q.all_outages, pre_q.open_outages)
    wrong_q = PrecomputedReturnHours(
        *id_q,
        ReturnHourStates(pre_q.states.outages, pre_q.states.hourly_states, ()),
    )
    assert (
        of._matching_precomputed(
            wrong_q, identity=id_q, shown=base_q, over_result=None, start=START
        )
        is None
    )
    assert (
        of._matching_precomputed(
            pre, identity=identity, shown=base_result, over_result=base_result, start=START
        )
        is None
    )

    # return_hour_states returns None when an interval is incomplete, mask 0 == shown,
    # daylight is incomplete/empty, or a mask result lacks complete hourly energy.
    bad_shown = {
        **base_result,
        "intervals": [
            {**base_result["intervals"][0], "complete": False},
            *base_result["intervals"][1:],
        ],
    }
    assert return_hour_states(issue, None, bad_shown, known_open, now) is None
    assert (
        return_hour_states(issue, None, base_result, known_open, now, over_result=base_result)
        is None
    )
    assert (
        return_hour_states(issue, None, base_result, known_open, now, over_result=bad_shown) is None
    )
    incomplete_dl = {**base_result, "daylight": {"complete": False, "windows": []}}
    assert of.daylight_hour_starts(incomplete_dl, ()) == ()
    assert (
        of.return_hours_available(
            issue,
            None,
            incomplete_dl,
            known_open,
            {"assumption": Assumption.OUTAGE_OVER, "result": base_result},
            now,
        )
        is False
    )
    assert (
        of.return_hours_available(
            issue,
            None,
            base_result,
            known_open,
            {"assumption": Assumption.OUTAGE_OVER, "result": base_result},
            now,
        )
        is False
    )
    # _can_reuse_shown is False when an uncounted partial loss differs from the counted ones.
    other_loss = replace(loss_ev, stations_out=(5,))
    assert (
        of.return_hours_available(
            issue,
            None,
            with_stop,
            KnownOutages(losses=(other_loss,), stops=(stop,)),
            {"assumption": Assumption.OUTAGE_OVER, "result": base_result},
            now,
        )
        is True
    )
    assert (
        of.return_hours_available(
            issue,
            None,
            base_result,
            KnownOutages(),
            {"assumption": Assumption.OUTAGE_OVER, "result": base_result},
            now,
        )
        is False
    )
    # _sunlit_base returns None when base_result has no sunlit windows.
    from unittest.mock import patch

    empty_base = {**base_result, "daylight": {"complete": True, "windows": []}}
    with patch.object(of, "issued_day", return_value=(empty_base, None, ())):
        assert return_hour_states(issue, None, base_result, known_open, now) is None

    # prepare_return_hour_states returns None when return_hour_states yields None.
    monkeypatch.setattr(of, "return_hour_states", lambda *_a, **_kw: None)
    assert prepare_return_hour_states(issue, None, known_open, 60, now) is None

    # safe_return_hour_states logs and returns None on unexpected error.
    def boom(*_a: object, **_kw: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(of, "return_hour_states", boom)
    assert safe_return_hour_states(issue, None, base_result, known_open, now) is None


@pytest.mark.django_db(transaction=True)
def test_stop_reopened_after_stated_end_passes_without_production_gets_return_hour_choice(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    from pyracast.accounts.authorization import Member
    from pyracast.incidents.models import IncidentKind
    from pyracast.incidents.operations import save_incident
    from pyracast.method_forecasts.open_stop_runtime import check_open_stops
    from tests.support.production_changes import edit, write

    _publish(morning)
    plant = morning.facts.plant
    today_start, _ = local_day_bounds(TODAY, ZONE)
    stated_start = today_start + 9 * HOUR
    stated_end = today_start + 11 * HOUR
    before_end = today_start + 8 * HOUR
    after_end = today_start + 14 * HOUR + timedelta(minutes=30)

    monkeypatch.setattr("django.utils.timezone.now", lambda: before_end)
    row = save_incident(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Planned inverter job",
        notes="",
        starts_at=stated_start,
        ends_at=stated_end,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert row.ends_at == stated_end

    # Stated end passes with zero daylight readings; meter reopens the stop as continuing.
    monkeypatch.setattr("django.utils.timezone.now", lambda: after_end)
    write(
        morning.system,
        plant,
        [edit(today_start + h * HOUR, 0.0, minutes=60) for h in range(9, 14)],
    )
    Plant.objects.filter(pk=plant.pk).update(next_stop_check_at=after_end)
    check_open_stops(after_end)
    reopened = PlantIncident.objects.get(pk=row.pk)
    assert reopened.ends_at is None
    assert reopened.planned is False

    # Tomorrow's Forecast export offers the reopened stop as a return-hour choice.
    client = Client()
    client.force_login(morning.system.member)
    response = client.get(
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{plant.pk}/forecast/export/?date={TOMORROW.isoformat()}",
        HTTP_ACCEPT_LANGUAGE="en",
    )
    assert response.status_code == 200
    wb = load_workbook(BytesIO(response.content), data_only=False)
    assert "Table" in wb.sheetnames
    sheet = wb["Forecast"]
    assert sheet["A6"].value == "Full outage"
    assert sheet["D6"].value == "Start of day"
    assert sheet["C11"].value == 0
    assert str(sheet["D11"].value).startswith("=ROUND(SUM('Table'!")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("grid", [False, True])
def test_return_hours_endpoint_matches_excel_for_every_choice_and_leaves_state_unchanged(
    morning: Morning,
    grid: bool,
) -> None:
    from io import BytesIO
    from math import fsum

    from django.contrib.auth.models import User
    from openpyxl import load_workbook

    from pyracast.accounts.models import Membership, WorkspaceRole
    from pyracast.notifications.models import NotificationDelivery
    from pyracast.plants.display_units import plant_display_units

    morning.configure(SLOT - 3 * HOUR, language="tr")
    morning.at(SLOT)
    row = (
        _publish(morning, PartialOutage(MORNING, None, frozenset(), None, grid_limit_mw=25))
        if grid
        else _publish(morning)
    )
    configuration = row.configuration
    assert configuration is not None
    stop = (
        PlantIncident.objects.get(plant_id=row.plant_id)
        if grid
        else PlantIncident.objects.create(
            plant_id=row.plant_id,
            declared_configuration=configuration,
            kind="fault",
            effect=OutageEffect.PLANT_STOPPED,
            starts_at=MORNING,
            ends_at=None,
            created_by=configuration.created_by,
            updated_by=configuration.created_by,
        )
    )
    if not grid:
        _revise(stop)

    other_user = User.objects.create_user(username="colleague-viewer")
    Membership.objects.create(
        user=other_user, tenant=morning.system.tenant, role=WorkspaceRole.VIEWER
    )
    client_a = Client()
    client_a.force_login(morning.system.member)
    client_b = Client()
    client_b.force_login(other_user)

    scope = f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
    forecast_url = f"{scope}/plants/{row.plant_id}/forecast/?date={TOMORROW.isoformat()}"
    return_url = f"{scope}/plants/{row.plant_id}/forecast/return-hours/?date={TOMORROW.isoformat()}"
    export_url = f"{scope}/plants/{row.plant_id}/forecast/export/?date={TOMORROW.isoformat()}"

    b_before = client_b.get(forecast_url).json()
    revisions_before = IncidentRevision.objects.count()
    deliveries_before = NotificationDelivery.objects.count()
    mail.outbox.clear()

    a_forecast = client_a.get(forecast_url).json()
    assert a_forecast["return_hours_available"] is True
    assert a_forecast["day_outages"] == [
        {
            "effect": "grid_limit" if grid else "plant_stopped",
            **({"grid_limit_mw": 25} if grid else {}),
            "starts_at": MORNING.astimezone(UTC).isoformat(),
            "ends_at": None,
            "stations_out": [],
            "available_dc_mw": None,
        }
    ]

    rh_resp = client_a.get(
        f"{return_url}&expected_stamp={a_forecast['figure_stamp']}",
        HTTP_ACCEPT_LANGUAGE="tr",
    )
    assert rh_resp.status_code == 200
    trial = rh_resp.json()["trial"]
    assert trial is not None
    assert len(trial["outages"]) == 1
    assert len(trial["choices"]) > 1
    assert trial["outages"][0]["choice"] == "0"

    # Compare every server-evaluated choice against the workbook's Table sheet to the digit.
    xlsx_resp = client_a.get(export_url, HTTP_ACCEPT_LANGUAGE="tr")
    assert xlsx_resp.status_code == 200
    wb = load_workbook(BytesIO(xlsx_resp.content), data_only=False)
    table = wb["Tablo"]
    units = plant_display_units(morning.facts.plant, today=TODAY)
    scale = float(units.scale)

    def _cell_float(row_num: int, col_num: int) -> float:
        raw = table.cell(row=row_num, column=col_num).value
        assert isinstance(raw, int | float)
        return float(raw)

    lit_count = len(trial["choices"]) - 1
    excel_hours_s0 = [_cell_float(idx + 2, 4) for idx in range(lit_count)]
    excel_hours_s1 = [_cell_float(idx + 2, 5) for idx in range(lit_count)]
    daylight_windows = trial["result"]["daylight"]["windows"]
    lit_starts = [
        row["start"]
        for row in trial["result"]["intervals"]
        if any(
            datetime.fromisoformat(row["start"]) < datetime.fromisoformat(w["end"])
            and datetime.fromisoformat(row["end"]) > datetime.fromisoformat(w["start"])
            for w in daylight_windows
        )
    ]
    assert len(lit_starts) == lit_count

    for choice_idx in range(len(trial["choices"])):
        choice_resp = client_a.get(
            f"{return_url}&expected_stamp={a_forecast['figure_stamp']}&return_at={choice_idx}",
            HTTP_ACCEPT_LANGUAGE="tr",
        )
        assert choice_resp.status_code == 200
        chosen = choice_resp.json()["trial"]
        assert chosen["outages"][0]["choice"] == str(choice_idx)
        by_start = {row["start"]: row["energy_mwh"] for row in chosen["result"]["intervals"]}
        threshold = 0 if choice_idx == 0 else choice_idx - 1
        page_hours = [by_start[start] * scale for start in lit_starts]
        excel_hours = [
            excel_hours_s1[h_idx] if threshold > h_idx else excel_hours_s0[h_idx]
            for h_idx in range(lit_count)
        ]
        assert [units.round_hourly(v / scale) for v in page_hours] == [
            units.round_hourly(v / scale) for v in excel_hours
        ]
        assert units.round_summary(
            chosen["result"]["daylight"]["energy_mwh"]
        ) == units.round_summary(fsum(excel_hours) / scale)
        plan_lines = chosen["plan_column"].splitlines()
        assert len(plan_lines) == 24
        assert all("," in line for line in plan_lines)

    # Invalid return_at index returns 400.
    bad_resp = client_a.get(f"{return_url}&return_at=99")
    assert bad_resp.status_code == 400

    # Record, mail and another user's page remain completely unchanged.
    assert IncidentRevision.objects.count() == revisions_before
    assert NotificationDelivery.objects.count() == deliveries_before
    assert mail.outbox == []
    b_after = client_b.get(forecast_url).json()
    assert b_after["result"] == b_before["result"]
    assert b_after["other_figure"] == b_before["other_figure"]
    assert b_after["figure_stamp"] == b_before["figure_stamp"]

    # Stale stamp after outage changes returns 409 Conflict.
    stop.ends_at = START + 11 * HOUR
    stop.revision += 1
    stop.save(update_fields=["ends_at", "revision"])
    _revise(stop)
    stale_resp = client_a.get(f"{return_url}&expected_stamp={a_forecast['figure_stamp']}")
    assert stale_resp.status_code == 409

    if grid:
        return

    # Once ended with a stated end, return hours are no longer offered.
    after_forecast = client_a.get(forecast_url).json()
    assert after_forecast["return_hours_available"] is False
    assert client_a.get(return_url).json()["trial"] is None


@pytest.mark.django_db(transaction=True)
def test_without_outage_forecast_offers_no_trial_and_day_outages_filters_accurately(
    morning: Morning,
) -> None:
    morning.configure(SLOT - 3 * HOUR, language="tr")
    morning.at(SLOT)
    row = _publish(morning)
    client = Client()
    client.force_login(morning.system.member)
    scope = f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
    url = f"{scope}/plants/{row.plant_id}/forecast/?date={TOMORROW.isoformat()}"

    plain = client.get(url).json()
    assert plain["return_hours_available"] is False
    assert plain["day_outages"] == []
    assert (
        client.get(
            f"{scope}/plants/{row.plant_id}/forecast/return-hours/?date={TOMORROW.isoformat()}"
        ).json()["trial"]
        is None
    )

    # Add: stop that ended today (must NOT appear on tomorrow), unknown-effect outage (must NOT
    # appear in day_outages), planned stop tomorrow 10-13, and partial loss returning at 11:00.
    configuration = row.configuration
    assert configuration is not None
    ended_today = PlantIncident.objects.create(
        plant_id=row.plant_id,
        declared_configuration=configuration,
        kind="fault",
        effect=OutageEffect.PLANT_STOPPED,
        starts_at=MORNING,
        ends_at=MORNING + 2 * HOUR,
        created_by=configuration.created_by,
        updated_by=configuration.created_by,
    )
    _revise(ended_today)
    unknown = PlantIncident.objects.create(
        plant_id=row.plant_id,
        declared_configuration=configuration,
        kind="other",
        effect=OutageEffect.UNKNOWN,
        starts_at=START + 6 * HOUR,
        ends_at=START + 8 * HOUR,
        created_by=configuration.created_by,
        updated_by=configuration.created_by,
    )
    _revise(unknown)
    planned_stop = PlantIncident.objects.create(
        plant_id=row.plant_id,
        declared_configuration=configuration,
        kind="maintenance",
        effect=OutageEffect.PLANT_STOPPED,
        starts_at=START + 10 * HOUR,
        ends_at=START + 13 * HOUR,
        planned=True,
        created_by=configuration.created_by,
        updated_by=configuration.created_by,
    )
    _revise(planned_stop)
    _with_losses(row, PartialOutage(MORNING, START + 11 * HOUR, frozenset((1, 2, 3, 4)), None))

    body = client.get(url).json()
    assert body["return_hours_available"] is False
    assert [(o["effect"], o["stations_out"]) for o in body["day_outages"]] == [
        ("stations_out", [1, 2, 3, 4]),
        ("plant_stopped", []),
    ]


@pytest.mark.django_db(transaction=True)
def test_return_hours_available_and_day_outages_error_fallbacks(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.other_figure import (
        safe_day_outages,
        safe_return_hours_available,
    )

    morning.configure(SLOT - 3 * HOUR, language="en")
    morning.at(SLOT)
    row = _publish(morning, PartialOutage(MORNING, None, frozenset((1, 2)), None))
    known = known_outages(row.plant_id, SLOT, END, SLOT)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(module, "return_hours_available", boom)
    assert (
        safe_return_hours_available(row, None, {}, known, {"assumption": "outage_over"}, SLOT)
        is False
    )
    monkeypatch.setattr(module, "day_outages", boom)
    assert safe_day_outages(row, None, known, START, END, scenario=None) == []


@pytest.mark.django_db(transaction=True)
def test_hourly_fallback_stamp_matches_return_hours_and_export(morning: Morning) -> None:
    morning.configure(SLOT - 3 * HOUR, language="tr")
    morning.at(SLOT)
    row = _publish(morning)
    Plant.objects.filter(pk=row.plant_id).update(forecast_interval_minutes=15)
    configuration = row.plant.current_configuration
    assert configuration is not None
    stop = PlantIncident.objects.create(
        plant_id=row.plant_id,
        declared_configuration=configuration,
        kind="fault",
        effect=OutageEffect.PLANT_STOPPED,
        starts_at=MORNING,
        ends_at=None,
        created_by=configuration.created_by,
        updated_by=configuration.created_by,
    )
    _revise(stop)

    client = Client()
    client.force_login(morning.system.member)
    base = (
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{row.plant_id}/forecast"
    )
    # Plant defaults to 15-minute reads, but this day only has hourly data -> falls back to 60 min.
    fc_resp = client.get(f"{base}/?date={TOMORROW.isoformat()}")
    assert fc_resp.status_code == 200
    fc = fc_resp.json()
    assert fc["result"]["resolution_minutes"] == 60
    assert fc["return_hours_available"] is True
    stamp = fc["figure_stamp"]
    assert stamp

    # Both 60-minute and 15-minute requests against the unchanged fallback day accept the stamp.
    rh_60 = client.get(
        f"{base}/return-hours/?date={TOMORROW.isoformat()}&resolution_minutes=60"
        f"&expected_stamp={stamp}"
    )
    assert rh_60.status_code == 200, rh_60.content
    assert rh_60.json()["trial"] is not None

    rh_15 = client.get(
        f"{base}/return-hours/?date={TOMORROW.isoformat()}&resolution_minutes=15"
        f"&expected_stamp={stamp}"
    )
    assert rh_15.status_code == 200, rh_15.content

    export_60 = client.get(
        f"{base}/export/?date={TOMORROW.isoformat()}&resolution_minutes=60&expected_stamp={stamp}"
    )
    assert export_60.status_code == 200, export_60.content


def test_return_hour_trial_uses_fsum_on_half_up_rounding_boundary() -> None:
    from pyracast.notifications.forecast_export import forecast_return_hour_trial
    from pyracast.plants.display_units import display_units_for

    units = display_units_for(20.0, "licensed")
    hours = [f"2026-04-20T0{h}:00:00+00:00" for h in range(3, 10)]
    state0 = dict.fromkeys(hours, 10.035)
    state1 = dict.fromkeys(hours, 0.0)
    outlook = {
        "date": "2026-04-20",
        "timezone": "Europe/Istanbul",
        "result": {
            "resolution_minutes": 60,
            "intervals": [
                {"start": h, "end": f"2026-04-20T{int(h[11:13]) + 1:02d}:00:00+00:00"}
                for h in hours
            ],
            "daylight": {"status": "normal", "windows": []},
        },
        "return_hours": {
            "outages": [{"effect": "plant_stopped", "stations_out": [], "available_dc_mw": None}],
            "hours": hours,
            "hourly_states": [state0, state1],
            "quarter_states": [],
        },
        "export_meta": {"display_units": units.as_dict()},
    }
    trial = forecast_return_hour_trial(outlook, return_at=(0,), language="tr")
    assert trial is not None
    # Naive float addition of 7 * 10.035 yields 70.24499999999999 (-> 70.24); fsum yields 70.25.
    assert units.round_summary(trial["result"]["energy_mwh"]) == 70.25  # type: ignore[index]

    # Empty hours in return_hours returns None cleanly.
    empty_outlook = {**outlook, "return_hours": {**outlook["return_hours"], "hours": []}}  # type: ignore[dict-item]
    assert forecast_return_hour_trial(empty_outlook, return_at=None, language="tr") is None


@pytest.mark.django_db(transaction=True)
def test_grid_limit_agrees_on_page_mail_and_file(morning: Morning) -> None:
    morning.configure(SLOT - 3 * HOUR, language="en")
    limit = PartialOutage(MORNING, None, frozenset(), None, grid_limit_mw=25)
    _publish(morning, limit, quarters=True)
    page = _page(morning)
    assert page["day_outages"][0]["grid_limit_mw"] == 25
    assert _of_page(page) == Shown((50, 100), ((25, 50), (25, 50)))
    morning.sent()
    (message,) = mail.outbox
    assert "Grid limit 25" in str(message.body)
    assert _of_file(message, NAMES[Assumption.OUTAGE_OVER][0], "Hourly values") == _of_page(page)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("open_first", [True, False])
@pytest.mark.parametrize("resolution", [15, 60])
def test_lifting_one_of_two_simultaneous_limits_keeps_the_other_until_thirteen(
    morning: Morning, open_first: bool, resolution: int
) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    start = SLOT - timedelta(minutes=70)
    running = PartialOutage(start, None, frozenset(), None, grid_limit_mw=1)
    fixed = replace(running, ends_at=START + 13 * HOUR, grid_limit_mw=0.5)
    limits = (running, fixed) if open_first else (fixed, running)
    row = _with_losses(morning.publish(SLOT - HOUR, quarters=True, first_hour=12), *limits)
    page = _page(morning, resolution_minutes=str(resolution))
    assert page["return_hours_available"] is True
    assert sorted(item["grid_limit_mw"] for item in page["day_outages"]) == [0.5, 1]
    assert page["result"]["energy_mwh"] == 1.5

    client = Client()
    client.force_login(morning.system.member)
    scope = f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
    base = f"{scope}/plants/{row.plant_id}/forecast"
    query = {
        "date": TOMORROW.isoformat(),
        "resolution_minutes": str(resolution),
        "expected_stamp": page["figure_stamp"],
    }
    response = client.get(f"{base}/return-hours/", {**query, "return_at": "0"})
    assert response.status_code == 200
    trial = response.json()["trial"]
    assert trial is not None
    assert len(trial["outages"]) == 1
    assert trial["result"]["resolution_minutes"] == resolution
    assert trial["result"]["energy_mwh"] == 50.5
    per_hour = 60 // resolution
    intervals = trial["result"]["intervals"]
    assert [item["energy_mwh"] for item in intervals[12 * per_hour : 13 * per_hour]] == [
        0.5 / per_hour
    ] * per_hour

    known = known_outages(row.plant_id, MORNING, END, SLOT)
    prepared = module.prepare_return_hour_states(row, None, known, resolution, SLOT)
    assert prepared is not None
    assert [item.grid_limit_mw for item in prepared.states.outages] == [1]
    export = client.get(f"{base}/export/", query, HTTP_ACCEPT_LANGUAGE="tr")
    assert export.status_code == 200
    table = load_workbook(BytesIO(export.content), data_only=True)["Tablo"]
    assert list(table.iter_rows(min_row=2, max_row=3, min_col=4, max_col=5, values_only=True)) == [
        (0.5, 0.5),
        (50, 1),
    ]


@pytest.mark.django_db(transaction=True)
def test_return_trials_keep_scheduled_limits_and_independent_losses(morning: Morning) -> None:
    from pyracast.plants.incident_forecasts import known_outages

    limits = tuple(
        PartialOutage(MORNING, None, frozenset(), None, grid_limit_mw=mw) for mw in (0, 25)
    )
    scheduled = PartialOutage(
        START + 10 * HOUR, START + 11 * HOUR, frozenset(), None, grid_limit_mw=10
    )
    row = _publish(morning, out(MORNING, None, 1), *limits, scheduled)
    known = known_outages(row.plant_id, MORNING, END, SLOT)
    assert row.payloads
    states = module.return_hour_states(row, None, row.payloads["60"], known, SLOT)
    assert states is not None
    assert len(states.hourly_states) == 8
    recorded = module.prepare_return_hour_states(row, None, replace(known, losses=None), 60, SLOT)
    assert recorded is not None
    assert recorded.states == states
    for mask, state in enumerate(states.hourly_states):
        active = [item for index, item in enumerate(states.outages) if (mask >> index) & 1]
        power = 50 * (27 if any(item.stations_out for item in active) else 28) / 28
        left = min(
            [power, *(item.grid_limit_mw for item in active if item.grid_limit_mw is not None)]
        )
        for hour, expected in [(9, left), (10, min(10, left))]:
            assert state[(START + hour * HOUR).astimezone(UTC).isoformat()] == pytest.approx(
                expected
            )


@pytest.mark.django_db(transaction=True)
def test_the_workbook_names_a_grid_period_across_two_days_once(morning: Morning) -> None:
    from pyracast.update_clock import morning_of
    from tests.support.method_email import issue

    morning.configure(SLOT - 3 * HOUR, language="en")
    start = SLOT - HOUR
    limit = PartialOutage(MORNING, None, frozenset(), None, grid_limit_mw=25)
    _publish(morning, limit)
    today = issue(morning.facts, TODAY, start, 50, reference=morning_of(start))
    _with_losses(today, limit)
    morning.sent()
    (message,) = mail.outbox
    periods = [
        str(row[0])
        for row in attached_sheet(message).iter_rows(values_only=True)
        if "Grid limit 25 MW AC ·" in str(row[0])
    ]
    assert len(periods) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("equipment", [False, True])
def test_an_old_export_limit_leaves_gross_return_choices_alone(
    morning: Morning, equipment: bool
) -> None:
    row = _publish(morning, *((OPEN,) if equipment else ()))
    _record(row, PartialOutage(MORNING, None, frozenset(), None, grid_limit_mw=0))
    _stop(morning, MORNING, None)
    assert row.configuration is not None
    row.configuration.measurement_basis = "ac_generation"
    known = known_outages(row.plant_id, MORNING, END, SLOT)
    states = module._day_open_outages(row, None, known, SLOT)
    assert states is not None
    assert len(states.open_outages) == 1 + int(equipment)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("small", [True, False])
def test_grid_instructions_retain_their_precision_in_mail_and_both_files(
    monkeypatch: pytest.MonkeyPatch, language: str, small: bool
) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    from tests.support.updated_forecast_mail import mail_plant

    m = mail_plant(monkeypatch, small=small)
    m.configure(SLOT - 3 * HOUR, language=language)
    limits = tuple(
        PartialOutage(
            START + (9 + i) * HOUR, START + (10 + i) * HOUR, frozenset(), None, grid_limit_mw=limit
        )
        for i, limit in enumerate((24.999, 0.004, 0))
    )
    row = _publish(m, *limits)
    m.at(SLOT)
    client = Client()
    client.force_login(m.system.member)
    scope = f"/api/tenants/{m.system.tenant.pk}/regions/{m.system.region.pk}"
    export = client.get(
        f"{scope}/plants/{row.plant_id}/forecast/export/",
        {"date": TOMORROW.isoformat()},
        headers={"Accept-Language": language},
    )
    assert export.status_code == 200
    m.sent()
    (message,) = mail.outbox
    page = load_workbook(BytesIO(export.content), data_only=True).active
    assert page is not None
    label = "Grid limit" if language == "en" else "Şebeke sınırı"  # noqa: RUF001
    zero = "No export" if language == "en" else "Veriş yok"
    first = "24.999" if small == (language == "tr") else "24,999"
    second = "4" if small else ("0.004" if language == "en" else "0,004")
    unit = "kW AC" if small else "MW AC"
    texts = [
        str(message.body),
        *(str(list(sheet.values)) for sheet in (page, attached_sheet(message))),
    ]
    for text in texts:
        clean = text.replace("\\xa0", " ").replace("\xa0", " ")
        assert f"{label} {first} {unit}" in clean
        assert f"{label} {second} {unit}" in clean
        assert zero in clean


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("minutes", [15, 60])
def test_a_changed_limit_replays_from_whole_power_until_renewed(
    morning: Morning, minutes: int
) -> None:
    limit = PartialOutage(MORNING, None, frozenset(), None, grid_limit_mw=25)
    issue = _publish(morning, limit, quarters=True)
    stored = issue.payloads

    def shown() -> list[float]:
        answer = _page(morning, resolution_minutes=str(minutes))
        return [item["energy_mwh"] for item in answer["result"]["intervals"]][
            540 // minutes : 660 // minutes
        ]

    assert sum(shown()) == 50
    incident = PlantIncident.objects.get()
    for start, end, cap, expected in (
        (9, 10, 0, 50),
        (9.5, 10.5, 20, None),
        (9, 11, 20, 40),
        (10, 11, 20, 70),
    ):
        incident.starts_at = START + start * HOUR
        incident.ends_at = START + end * HOUR
        incident.grid_limit_mw = cap
        incident.revision += 1
        incident.save()
        _revise(incident)
        if expected is not None:
            assert sum(shown()) == pytest.approx(expected)
        else:
            # The solar profile divides the hour unevenly around the half-hour boundary.
            moved = replace(
                limit, starts_at=incident.starts_at, ends_at=incident.ends_at, grid_limit_mw=cap
            )
            trial = module.forecast_under_outages(
                issue, None, losses=(moved,), stops=(), resolution_minutes=minutes, now=SLOT
            )
            assert shown() == pytest.approx(
                [row["energy_mwh"] for row in trial["intervals"][540 // minutes : 660 // minutes]]
            )
    incident.cancelled_at = SLOT
    incident.revision += 1
    incident.save()
    _revise(incident)
    assert sum(shown()) == 100
    issue.refresh_from_db()
    assert issue.payloads == stored


@pytest.mark.django_db(transaction=True)
def test_cancelled_station_loss_does_not_describe_tomorrows_mail(morning: Morning) -> None:
    from pyracast.method_forecasts.assumed_state import AssumedState
    from pyracast.notifications.preparation import ProductionDays, compose

    morning.configure(SLOT - 3 * HOUR)
    row = _publish(morning, OPEN)
    loss = PlantIncident.objects.get()
    loss.cancelled_at = SLOT
    loss.revision += 1
    loss.save()
    _revise(loss)
    prepared = compose(
        morning.regular(),
        SLOT,
        production=ProductionDays(
            {(row.pk, None): None}, assumed_state=AssumedState(24, 28, 90, False)
        ),
    )
    days = cast(list[dict[str, Any]], prepared.context["days"])
    assert days[1]["normal"]["energy_mwh"] == 100
    assert "assumed_state" not in prepared.context


@pytest.mark.django_db(transaction=True)
def test_a_stop_cannot_offer_cancelled_reduced_power_as_whole(morning: Morning) -> None:
    morning.configure(SLOT - 3 * HOUR)
    row = _publish(morning, PLANNED)
    loss = PlantIncident.objects.get()
    revision = IncidentRevision.objects.get(incident=loss).pk
    stored_again(row, inputs={**row.inputs, "incident_revision_ids": [revision]}, stages={})
    loss.cancelled_at = SLOT - 2 * HOUR
    loss.revision += 1
    loss.save()
    _revise(loss)
    _stop(morning, START + 9 * HOUR, START + 11 * HOUR)
    page = _page(morning)
    assert page["outage_scenario"]["result"]["energy_mwh"] == 0
    assert page["other_figure"] is None


@pytest.mark.django_db(transaction=True)
def test_export_stamp_follows_capacity_used_for_replay(morning: Morning) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    from tests.support.plant_operations import set_plant_inverter

    morning.configure(SLOT - 3 * HOUR)
    row = _publish(morning, PLANNED)
    loss = PlantIncident.objects.get()
    loss.cancelled_at = SLOT
    loss.revision += 1
    loss.save()
    _revise(loss)
    before = _page(morning)
    assert before["result"]["energy_mwh"] == 100
    set_plant_inverter(row.plant, 91)
    after = _page(morning)
    assert after["result"]["intervals"][9]["energy_mwh"] is None
    client = Client()
    client.force_login(morning.system.member)
    scope = f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
    url = f"{scope}/plants/{row.plant_id}/forecast/export/"
    query = {"date": TOMORROW.isoformat(), "expected_stamp": before["figure_stamp"]}
    assert client.get(url, query).status_code == 409
    download = client.get(url, {**query, "expected_stamp": after["figure_stamp"]})
    assert download.status_code == 200
    book = load_workbook(BytesIO(download.content), data_only=True)
    assert book.active is not None
    rows = list(book.active.values)
    assert [r[-1] for r in rows if isinstance(r[1], datetime)] == [
        hour["energy_mwh"] for hour in after["result"]["intervals"][9:11]
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("minutes", [15, 60])
def test_night_limit_keeps_daylight_and_mail_attachment(morning: Morning, minutes: int) -> None:
    morning.configure(SLOT - 3 * HOUR)
    row = _publish(morning, quarters=True)
    before = _page(morning, resolution_minutes=str(minutes))
    _record(row, PartialOutage(START + HOUR, START + 3 * HOUR, frozenset(), None, grid_limit_mw=5))
    after = _page(morning, resolution_minutes=str(minutes))
    assert after["result"] == before["result"]
    morning.sent()
    assert len(mail.outbox[0].attachments) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("inset", [0, 1])
def test_zero_limit_must_cover_the_lit_part_of_each_quarter(morning: Morning, inset: int) -> None:
    row = _publish(morning, quarters=True)
    sunrise = START + 9 * HOUR + timedelta(minutes=20)
    sunset = START + 10 * HOUR + timedelta(minutes=40)
    assert row.payloads
    for payload in row.payloads.values():
        payload["daylight"].update(
            sunrise=sunrise.isoformat(),
            sunset=sunset.isoformat(),
            windows=[{"start": sunrise.isoformat(), "end": sunset.isoformat()}],
        )
    stored_again(row, payloads=row.payloads)
    margin = timedelta(minutes=inset)
    _record(
        row, PartialOutage(sunrise + margin, sunset - margin, frozenset(), None, grid_limit_mw=0)
    )
    quarter = _page(morning, resolution_minutes="15")["result"]
    hour = _page(morning)["result"]
    edge = None if inset else 0
    assert [r["energy_mwh"] for r in quarter["intervals"][36:44]] == [
        12.5,
        edge,
        0,
        0,
        0,
        0,
        edge,
        12.5,
    ]
    assert [r["energy_mwh"] for r in hour["intervals"][9:11]] == [None if inset else 12.5] * 2
    for result in (hour, quarter):
        assert result["daylight"]["energy_mwh"] == (None if inset else 25)
        assert result["energy_mwh"] == (None if inset else 25)


@pytest.mark.django_db(transaction=True)
def test_zero_limit_does_not_supply_an_absent_forecast(morning: Morning) -> None:
    row = morning.publish(SLOT - HOUR, partial=True)
    _record(
        row, PartialOutage(START + 9 * HOUR, START + 11 * HOUR, frozenset(), None, grid_limit_mw=0)
    )
    result = _page(morning)["result"]
    assert [r["energy_mwh"] for r in result["intervals"][9:11]] == [0, None]
    assert result["energy_mwh"] is None


@pytest.mark.django_db(transaction=True)
def test_a_legacy_day_without_daylight_metadata_cannot_ignore_a_changed_limit(
    morning: Morning,
) -> None:
    row = morning.publish(SLOT - HOUR)
    assert row.payloads
    normal, _, steps = issued_day(row, None, 60)
    del normal["daylight"]
    _record(
        row, PartialOutage(START + 9 * HOUR, START + 10 * HOUR, frozenset(), None, grid_limit_mw=5)
    )
    known = known_outages(row.plant_id, START, END, SLOT)
    shown, scenario = module.current_outage_figure(row.plant, row, None, normal, steps, known, SLOT)
    assert scenario is None
    assert [item["energy_mwh"] for item in shown["intervals"][9:11]] == [None, 50]
    assert shown["energy_mwh"] is None
    assert "outage_update_pending" in shown["quality_flags"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("minutes", [15, 60])
def test_station_out_at_night_keeps_the_forecast_and_tomorrows_mail(
    morning: Morning, minutes: int
) -> None:
    morning.configure(SLOT - 3 * HOUR)
    issue = _publish(morning, quarters=True)
    before = _page(morning, resolution_minutes=str(minutes))["result"]
    _record(issue, out(START + HOUR, START + 3 * HOUR, 1))
    shown = _page(morning, resolution_minutes=str(minutes))["result"]
    assert shown["intervals"] == before["intervals"]
    assert shown["daylight"] == before["daylight"]
    assert shown["energy_mwh"] == 100
    morning.sent()
    message = mail.outbox[0]
    assert "100.00 MWh" in message.body
    sheet = attached_sheet(message)
    assert sheet["A6"].value == (
        "The forecast could not be updated. Last update: 10 Nov 2026, 08:00"
    )
    assert sheet["C7"].value == "Forecast (MWh)"
    assert sheet["C8"].value == 100


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("minutes", [15, 60])
def test_a_cancelled_loss_cannot_restore_an_unknown_night_hour(
    morning: Morning, minutes: int
) -> None:
    issue = _publish(morning, quarters=True)
    loss = _record(issue, out(START + HOUR, START + 2 * HOUR, 1))
    revision = loss.revisions.get().pk
    stored_again(issue, inputs={**issue.inputs, "incident_revision_ids": [revision]})
    loss.cancelled_at = SLOT
    loss.revision += 1
    loss.save()
    _revise(loss)
    result = _page(morning, resolution_minutes=str(minutes))["result"]
    count = 60 // minutes
    assert [item["energy_mwh"] for item in result["intervals"][count : 2 * count]] == [None] * count
    assert result["energy_mwh"] is None
    assert result["daylight"]["energy_mwh"] == 100
    assert result["daylight"]["complete"]

    _record(
        issue,
        PartialOutage(START + 9 * HOUR, START + 10 * HOUR, frozenset(), None, grid_limit_mw=0),
    )
    capped = _page(morning, resolution_minutes=str(minutes))["result"]
    assert capped["energy_mwh"] is None
    assert capped["daylight"]["energy_mwh"] == 50
    assert capped["daylight"]["complete"]


@pytest.mark.django_db(transaction=True)
def test_equipment_affects_a_dark_quarter_with_energy_in_a_partly_lit_hour(
    morning: Morning,
) -> None:
    issue = _publish(morning, quarters=True)
    assert issue.payloads
    sunrise = START + 9 * HOUR + timedelta(minutes=20)
    for payload in issue.payloads.values():
        payload["daylight"]["windows"][0]["start"] = sunrise.isoformat()
        payload["daylight"]["sunrise"] = sunrise.isoformat()
    stored_again(issue)
    _record(issue, out(START + 9 * HOUR, START + 9 * HOUR + timedelta(minutes=15), 1))
    result = _page(morning, resolution_minutes="15")["result"]
    assert [item["energy_mwh"] for item in result["intervals"][36:40]] == [None, 12.5, 12.5, 12.5]
    assert result["daylight"]["energy_mwh"] is None
