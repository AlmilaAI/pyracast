from datetime import date, datetime, timedelta
from typing import Any, cast

import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail import build_message
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import Plant, PlantMethodFacts
from tests.support.console_records import meter_and_calibration
from tests.support.domain import System
from tests.support.method_email import MORNING, TODAY, TOMORROW, UPDATE_LEAD, issue, morning_sends
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_issues import count_stations
from tests.support.notifications import (
    SLOT,
    attached_sheet,
    prepare_without_wait,
    reminder_schedule_payload,
)

pytestmark = pytest.mark.django_db(transaction=True)


def sheet_text(sheet: Any) -> str:
    return " ".join(str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value)


@pytest.mark.parametrize("effect", ["plant_stopped", "unknown", "stations_out"])
def test_method_email_uses_issued_figures_and_only_applies_known_outage_limits(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    effect: str,
) -> None:
    system, plant, delivery, facts = method_email
    _, calibration = meter_and_calibration(system, plant)
    assert calibration.factor == 0.5
    today = issue(facts, TODAY, SLOT - timedelta(hours=24), 80)
    tomorrow = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70)
    count_stations(plant, system.admin, SLOT - timedelta(minutes=6))
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=5))
    partial = effect == "stations_out"
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=local_day_bounds(TODAY, system.region.timezone)[0]
        if partial
        else SLOT - timedelta(hours=1),
        ends_at=None,
        effect=effect,
        stations_out=[3, 7] if partial else [],
        available_dc_mw=None,
    )

    with CaptureQueriesContext(connection) as queries:
        delivered = process_notification(delivery.pk, SLOT)
        assert delivered
    delivery.refresh_from_db()
    assert delivery.snapshot_id is None
    assert all('"plants_calibrationrun"' not in query["sql"] for query in queries)
    assert delivery.prepared_message is not None
    context = delivery.prepared_message["report_context"]
    for row, source in zip(context["days"], (today, tomorrow), strict=True):
        assert source.payloads is not None
        assert row["normal"] == source.payloads["60"]
        assert row["issue_id"] == source.pk
        assert "series" not in row
        assert "report_intervals" not in row["normal"]
    message = mail.outbox[0]
    assert "Forecast data: 10 Nov 2026, 09:00 (UTC+3)" in message.body
    sheet = attached_sheet(message)
    if effect == "plant_stopped":
        assert "Includes the recorded full outage. Without it: 140.00 MWh." in message.body
        workbook_text = sheet_text(sheet)
        assert "Without full outage (MWh)" in workbook_text
        assert sheet["C11"].value == 0
        assert sheet["D11"].value == 140
        return
    assert sheet["C11"].value == 140
    assert sheet["D11"].value is None
    workbook_text = sheet_text(sheet)
    assert "full outage" not in message.body + workbook_text
    assert ("The recorded outage is not included in this figure." in message.body) is (
        effect == "unknown"
    )
    assert "Enter the capacity still in service" not in message.body


@pytest.mark.parametrize("today_available", [True, False])
def test_failed_and_free_issues_leave_method_days_missing(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    today_available: bool,
) -> None:
    _, _, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=2), 60, status="too_few_members")
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70, mode="free")
    if today_available:
        issue(facts, TODAY, SLOT - timedelta(days=1), 80)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.forecast_kind == "unavailable"
    assert delivery.snapshot_id is None
    assert delivery.prepared_message is not None
    context = cast(dict[str, Any], delivery.prepared_message["report_context"])
    assert context["days"][1]["issue_id"] is None
    assert context["days"][1]["normal"] is None
    assert context["days"][1]["slot_at"] is None
    assert "no forecast for" in mail.outbox[0].subject
    if today_available:
        assert "No forecast data for this day." in mail.outbox[0].body
        sheet = attached_sheet(mail.outbox[0])
        assert sheet["C11"].value is None
        assert "Wed 11 Nov 2026: no forecast data." in [cell.value for cell in sheet["A"]]
    else:
        assert "This email contains no figures." in mail.outbox[0].body
        assert not mail.outbox[0].attachments


@pytest.mark.parametrize("edition_index", [0, 1])
def test_email_shows_both_days_from_the_latest_update(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    edition_index: int,
) -> None:
    system, _, delivery, facts = method_email
    selected = morning_sends(system, delivery)[edition_index]
    update = MORNING
    today = issue(facts, TODAY, update - timedelta(days=1), 55)
    tomorrow = issue(facts, TOMORROW, update, 75, delay=timedelta(minutes=2))
    delivered = process_notification(selected.pk, selected.scheduled_for)
    assert delivered
    selected.refresh_from_db()
    assert selected.method_issue_id == tomorrow.pk
    assert selected.today_issue_id == today.pk
    assert selected.forecast_kind == "current"
    assert selected.prepared_message is not None
    rows = selected.prepared_message["report_context"]["days"]
    assert [row["issue_id"] for row in rows] == [today.pk, tomorrow.pk]
    (message,) = mail.outbox
    assert message.body.index("Tomorrow (") < message.body.index("Today (")
    assert "150.00 MWh" in message.body
    assert "110.00 MWh" in message.body
    assert "Forecast data: 10 Nov 2026, 08:40 (UTC+3)" in message.body
    assert "Newer forecast data was not available." not in message.body
    sheet = attached_sheet(message)
    assert (sheet["C10"].value, sheet["C11"].value) == (110, 150)


@pytest.mark.parametrize(
    ("reference", "composed", "kind"),
    [
        (MORNING - timedelta(days=1), MORNING - timedelta(microseconds=1), "current"),
        (MORNING, MORNING, "current"),
        (MORNING - timedelta(days=1), MORNING, "saved_complete"),
        (MORNING - timedelta(days=1), MORNING + timedelta(minutes=1), "saved_complete"),
    ],
    ids=[
        "yesterdays-issue-just-before-the-morning",
        "todays-issue-at-the-morning",
        "yesterdays-issue-at-the-morning",
        "yesterdays-issue-after-the-morning",
    ],
)
def test_email_and_history_mark_an_issue_current_only_in_its_own_morning(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    reference: datetime,
    composed: datetime,
    kind: str,
) -> None:
    _system, _, delivery, facts = method_email
    region = delivery.schedule.region
    region.approved_at = MORNING - timedelta(days=2)
    region.save(update_fields=("approved_at",))
    selected = issue(facts, TOMORROW, reference, 75)
    stale = kind == "saved_complete"

    prepare_without_wait(delivery, composed)
    delivery.refresh_from_db()
    assert delivery.method_issue_id == selected.pk
    assert delivery.forecast_kind == kind
    assert delivery.prepared_message is not None
    message = build_message(delivery)
    sentence = "Newer forecast data was not available."
    assert (sentence in message.body) is stale
    assert (sentence in delivery.prepared_message["html"]) is stale
    assert (
        any(value == sentence for row in attached_sheet(message).values for value in row) is stale
    )
    history = reminder_schedule_payload(delivery.schedule, composed)["deliveries"]
    assert isinstance(history, list)
    assert history[0]["stale"] is stale


@pytest.mark.parametrize("earlier", [timedelta(hours=1), timedelta(days=1)])
def test_email_marks_an_earlier_issue_as_saved(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    earlier: timedelta,
) -> None:
    system, _, delivery, facts = method_email
    morning_sends(system, delivery)
    selected = issue(facts, TOMORROW, SLOT - UPDATE_LEAD - earlier, 75)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.method_issue_id == selected.pk
    assert_stale_message(delivery)


def assert_stale_message(delivery: NotificationDelivery) -> None:
    (message,) = mail.outbox
    stale = "Newer forecast data was not available."
    assert stale in message.body
    assert delivery.prepared_message is not None
    assert stale in delivery.prepared_message["html"]
    assert stale in [cell.value for cell in attached_sheet(message)["A"]]
    assert delivery.forecast_kind == "saved_complete"
    assert "150.00 MWh" in message.body


def test_email_keeps_the_morning_current_when_provider_updates_are_disabled(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    _system, _, delivery, facts = method_email
    selected = issue(facts, TOMORROW, MORNING, 75)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.forecast_kind == "current"
    assert "Newer forecast data was not available." not in mail.outbox[0].body
    assert "150.00 MWh" in mail.outbox[0].body
    assert delivery.method_issue_id == selected.pk


@pytest.mark.parametrize("missing", [TODAY, TOMORROW], ids=["today", "tomorrow"])
def test_email_shows_the_figure_and_names_the_missing_day(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts], missing: date
) -> None:
    system, _, delivery, facts = method_email
    morning_sends(system, delivery)
    present = TOMORROW if missing == TODAY else TODAY
    update = MORNING - (timedelta(days=1) if present == TODAY else timedelta())
    selected = issue(facts, present, update, 75)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    (message,) = mail.outbox
    subject = "no forecast for" if missing == TOMORROW else ": forecast for"
    assert subject in message.subject
    assert message.body.count("No forecast data for this day.") == 1
    assert "150.00 MWh" in message.body
    sheet = attached_sheet(message)
    assert [sheet["C11"].value, sheet["C10"].value] == (
        [None, 150] if missing == TOMORROW else [150, None]
    )
    assert f"{('Wed 11' if missing == TOMORROW else 'Tue 10')} Nov 2026: no forecast data." in [
        cell.value for cell in sheet["A"]
    ]
    assert delivery.forecast_kind == ("unavailable" if missing == TOMORROW else "current")
    assert delivery.method_issue_id == (None if missing == TOMORROW else selected.pk)
    assert delivery.today_issue_id == (selected.pk if missing == TOMORROW else None)


def test_email_without_either_day_has_no_figures_or_workbook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.notification_report_data import report_delivery

    _, _, delivery = report_delivery(monkeypatch, with_snapshot=False)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    (message,) = mail.outbox
    assert "This email contains no figures." in message.body
    assert not message.attachments
    assert delivery.forecast_kind == "unavailable"


def test_email_without_figures_does_not_link_the_same_day_issue(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    _, _, delivery, facts = method_email
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 0, polar_night=True)

    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.method_issue_id is None
    assert delivery.forecast_kind == "unavailable"
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["report_context"]["days"][0]["issue_id"] == today.pk
    (message,) = mail.outbox
    assert "This email contains no figures." in message.body
    assert not message.attachments
    assert delivery.today_issue_id is None


def test_email_with_day_ahead_figures_keeps_the_same_day_issue_link(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    _, _, delivery, facts = method_email
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 0, polar_night=True)
    tomorrow = issue(facts, TOMORROW, MORNING, 75)

    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.method_issue_id == tomorrow.pk
    assert delivery.today_issue_id == today.pk
    assert delivery.forecast_kind == "current"
    (message,) = mail.outbox
    assert "No forecast data for this day." in message.body
    assert attached_sheet(message)["C11"].value == 150


def test_open_loss_mail_isolation_freeze_preview_damage_and_no_forecast(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from allauth.account.models import EmailAddress
    from django.core.management import call_command

    from pyracast.incidents.operations import finish_incident
    from pyracast.notifications.preparation import compose, freeze_outdated, prepare_delivery
    from pyracast.notifications.reminder_notice import unavailable_text
    from tests.support.invariants import stored_again
    from tests.support.plant_operations import make_plant

    system, plant, delivery, facts = method_email
    earlier = compose(delivery, SLOT).context
    assert earlier["open_losses"] == []
    assert all(row["assumed_state"] is None for row in cast(list[dict[str, Any]], earlier["days"]))
    other, another = make_plant(monkeypatch, label="elsewhere")
    assert (other.region.latitude, other.region.longitude) == (
        system.region.latitude,
        system.region.longitude,
    )
    start = local_day_bounds(TODAY - timedelta(days=2), system.region.timezone)[0]
    save_incident(
        Member(other.member),
        other.tenant.pk,
        other.region.pk,
        another.pk,
        kind="grid",
        title="Elsewhere",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50,
    )
    assert compose(delivery, SLOT).context["open_losses"] == []
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    count_stations(plant, system.admin, SLOT - timedelta(hours=2))
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=15))
    records = [
        save_incident(
            *scope,
            kind="grid",
            title="Private inverter",
            notes="Private note",
            starts_at=start,
            ends_at=None,
            effect="stations_out" if number else "reduced_capacity",
            stations_out=[number] if number else [],
            available_dc_mw=None if number else 80,
        )
        for number in (17, 18, 0)
    ]
    prepare_delivery(delivery, SLOT)
    delivery.refresh_from_db()
    frozen = delivery.prepared_message
    assert frozen
    assert frozen["report_context"]["open_losses"] == [
        "stations_out",
        "reduced_capacity",
    ]
    message = build_message(delivery)
    assert not message.attachments
    link = f"/app/w/{system.tenant.pk}/plants/{system.region.pk}/outages/"
    for text in (message.body, str(message.alternatives[0][0])):
        assert text.count("Inverter stations are recorded as out.") == 1
        assert text.count("A panel capacity loss is recorded as open.") == 1
        assert text.count(link) == 1
        assert not any(
            secret in text
            for secret in ("Private inverter", "Private note", "station 17", "Elsewhere", "token=")
        )
    assert link not in unavailable_text(delivery)[1]
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=1))
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=16))
    for record in records:
        finish_incident(
            *scope,
            incident_id=record.pk,
            expected_revision=1,
            ends_at=local_day_bounds(TODAY - timedelta(days=1), system.region.timezone)[0],
        )
    prepare_delivery(delivery, timezone.now())
    assert delivery.prepared_message == frozen
    assert not freeze_outdated(delivery, timezone.now())
    assert freeze_outdated(delivery, SLOT + timedelta(days=1))
    assert compose(delivery, timezone.now()).context["open_losses"] == []
    address = "operator@example.com"
    EmailAddress.objects.create(user=system.admin, email=address, primary=True, verified=True)
    call_command(
        "preview_forecast_email",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--to",
        address,
        "--at",
        SLOT.isoformat(),
    )
    assert link in mail.outbox[-1].body
    from pyracast.incidents.capacity_in_service import dated_facts_in_service
    from pyracast.method_forecasts.assemble import facts_digest
    from pyracast.plants.capacity import capacity_rows

    row = issue(facts, TOMORROW, MORNING, 70)
    assert row.configuration
    zone = system.region.timezone
    dated = dated_facts_in_service(
        capacity_rows(row.capacity), (), zone, row.configuration.measurement_basis
    )
    stored_again(
        row,
        inputs={
            "incident_revision_ids": [],
            "site": {"timezone": zone},
            "facts_sha256": facts_digest(dated),
        },
    )
    closed = records[0].revisions.get(revision=2)
    clean = closed.snapshot
    save_incident(
        *scope,
        kind="grid",
        title="Current",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=70,
    )
    damaged: Any
    for damaged in (
        [],
        {**clean, "cancelled_at": "bad"},
        {**clean, "ends_at": "bad"},
        {**clean, "title": []},
    ):
        stored_again(closed, snapshot=damaged)
        caplog.clear()
        delivery.prepared_message = None
        prepare_delivery(delivery, timezone.now())
        intact = build_message(delivery)
        assert "Assumes: whole plant in service" in intact.body
        assert intact.attachments
        assert "140.00 MWh" in intact.body
        if isinstance(damaged, dict) and damaged["title"] == []:
            assert link in intact.body
            assert "forecast_read_fault" not in caplog.text
        else:
            assert link not in intact.body
            assert "A panel capacity loss" not in intact.body
            assert caplog.text.count("forecast_read_fault") == 1
            assert "step=open_losses" in caplog.text


def test_rendered_mail_matrix_en_and_tr(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    from html import unescape

    from pyracast.notifications.mail import render_message
    from pyracast.notifications.preparation import compose
    from pyracast.plants.display_units import display_units_for

    system, _, delivery, facts = method_email
    empty = compose(delivery, SLOT).context
    issue(facts, TOMORROW, MORNING, 70)
    context = compose(delivery, SLOT).context
    link = f"/app/w/{system.tenant.pk}/plants/{system.region.pk}/outages/"
    cases: list[tuple[bool, int | None, int | None, float, str, str]] = [
        (
            True,
            28,
            28,
            130.48,
            "whole plant in service (28 inverter stations, 130.48 MWp of panel capacity)",
            "santralin tamam\u0131 devrede (28 inverter istasyonu, 130,48 MWp panel gücü)",
        ),
        (
            True,
            1,
            1,
            120.0,
            "whole plant in service (1 inverter station, 120 MWp of panel capacity)",
            "santralin tamam\u0131 devrede (1 inverter istasyonu, 120 MWp panel gücü)",
        ),
        (
            True,
            None,
            None,
            0.5,
            "whole plant in service (500 kWp of panel capacity)",
            "santralin tamam\u0131 devrede (500 kWp panel gücü)",
        ),
        (
            False,
            28,
            28,
            122,
            "28 of 28 inverter stations and 122 MWp of panel capacity in service",
            "28 inverter istasyonundan 28 tanesi ve 122 MWp panel gücü devrede",
        ),
        (
            False,
            27,
            28,
            130.48 * 27 / 28,
            "27 of 28 inverter stations and 125.82 MWp of panel capacity in service",
            "28 inverter istasyonundan 27 tanesi ve 125,82 MWp panel gücü devrede",
        ),
        (
            False,
            1,
            1,
            120.0,
            "1 of 1 inverter station and 120 MWp of panel capacity in service",
            "1 inverter istasyonundan 1 tanesi ve 120 MWp panel gücü devrede",
        ),
        (
            False,
            None,
            None,
            0.4505,
            "450.5 kWp of panel capacity in service",
            "450,5 kWp panel gücü devrede",
        ),
    ]
    for language, station, panels, label in (
        (
            "en",
            "Inverter stations are recorded as out. If they are back in service, record the "
            "return day in Pyracast.",
            "A panel capacity loss is recorded as open. If full capacity is back in service, "
            "record the return day in Pyracast.",
            "Update outages in Pyracast",
        ),
        (
            "tr",
            "Devre d\u0131ş\u0131 inverter istasyonlar\u0131 kay\u0131tl\u0131. Yeniden "
            "devreye girdilerse dönüş gününü Pyracast'te kaydedin.",
            "Aç\u0131k bir panel gücü kayb\u0131 kay\u0131tl\u0131. Tam güç yeniden devredeyse "
            "dönüş gününü Pyracast'te kaydedin.",
            "Kesintileri Pyracast'te güncelle",
        ),
    ):
        delivery.language = language
        english = language == "en"
        for whole, working, count, power, en, tr in cases:
            for since in (None, "2026-12-14"):
                for stopped in (False, True):
                    state = {
                        "stations_in_service": working,
                        "station_count": count,
                        "panels_mwp": power,
                        "whole_plant": whole,
                        "since": since,
                    }
                    units = (
                        display_units_for(0.5, "unlicensed")
                        if power < 1
                        else display_units_for(130.48, None)
                    )
                    today, tomorrow = cast(list[dict[str, Any]], context["days"])
                    if stopped:
                        tomorrow = {
                            **tomorrow,
                            "outage": tomorrow["normal"],
                            "outage_status": "estimated",
                        }
                    payload = {
                        **context,
                        "days": [today, {**tomorrow, "assumed_state": state}],
                        "display_units": units.as_dict(),
                    }
                    message = render_message(delivery, payload, prepared_at=SLOT, stale=False)
                    prefix = "Assumes: " if english else "Varsay\u0131m: "
                    detail = en if english else tr
                    if stopped:
                        if whole:
                            detail = {
                                28: (
                                    "28 of 28 inverter stations and 130.48 MWp of panel "
                                    "capacity in service",
                                    "28 inverter istasyonundan 28 tanesi ve 130,48 MWp panel "
                                    "gücü devrede",
                                ),
                                1: (
                                    "1 of 1 inverter station and 120 MWp of panel capacity in "
                                    "service",
                                    "1 inverter istasyonundan 1 tanesi ve 120 MWp panel gücü "
                                    "devrede",
                                ),
                                None: (
                                    "500 kWp of panel capacity in service",
                                    "500 kWp panel gücü devrede",
                                ),
                            }[count][0 if english else 1]
                        prefix = (
                            "Apart from the recorded full outage: "
                            if english
                            else "Kay\u0131tl\u0131 tam kesinti d\u0131ş\u0131nda: "
                        )
                        assert "whole plant in service" not in message.body
                        assert "santralin tamam\u0131 devrede" not in message.body
                    day = "14 Dec 2026" if english else "14 Aral\u0131k 2026"
                    if since:
                        detail = (
                            f"{detail} since {day}"
                            if english
                            else f"{day} tarihinden beri {detail}"
                        )
                    expected = prefix + detail
                    assert expected in message.body.splitlines()
                    html = unescape(str(message.alternatives[0][0]))
                    formatted = expected.replace(" MWp", "\xa0MWp").replace(" kWp", "\xa0kWp")
                    formatted = formatted.replace(day, day.replace(" ", "\xa0"))
                    assert f">{formatted}<" in html
        for base in (empty, context):
            for effects in (
                [],
                ["stations_out"],
                ["reduced_capacity"],
                ["stations_out", "reduced_capacity"],
            ):
                message = render_message(
                    delivery,
                    {**base, "open_losses": effects},
                    prepared_at=SLOT,
                    stale=False,
                )
                for text in (message.body, unescape(str(message.alternatives[0][0]))):
                    assert "Assumes:" not in text
                    assert "Varsay\u0131m:" not in text
                    assert text.count(station) == int("stations_out" in effects)
                    assert text.count(panels) == int("reduced_capacity" in effects)
                    assert text.count(link) == text.count(label) == int(bool(effects))
                    if len(effects) == 2:
                        assert text.index(station) < text.index(panels) < text.index(label)
