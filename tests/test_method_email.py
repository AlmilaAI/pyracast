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
        assert process_notification(delivery.pk, SLOT)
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
        assert "Without full outage (MWh)" in sheet_text(sheet)
        assert sheet["C11"].value == 0
        assert sheet["D11"].value == 140
        return
    assert sheet["C11"].value == 140
    assert sheet["D11"].value is None
    assert "full outage" not in message.body + sheet_text(sheet)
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
    assert process_notification(delivery.pk, SLOT)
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
    assert process_notification(selected.pk, selected.scheduled_for)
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
    assert process_notification(delivery.pk, SLOT)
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
    assert process_notification(delivery.pk, SLOT)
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
    assert process_notification(delivery.pk, SLOT)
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
    assert process_notification(delivery.pk, SLOT)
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

    assert process_notification(delivery.pk, SLOT)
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

    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.method_issue_id == tomorrow.pk
    assert delivery.today_issue_id == today.pk
    assert delivery.forecast_kind == "current"
    (message,) = mail.outbox
    assert "No forecast data for this day." in message.body
    assert attached_sheet(message)["C11"].value == 150
