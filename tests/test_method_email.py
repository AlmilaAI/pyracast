from datetime import date, datetime, timedelta
from typing import Any, cast

import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.models import OpenLossAnswer, PartialLossContradiction
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail import build_message
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import delivery_matches_live
from pyracast.notifications.reminder_notice import reminder_footer
from pyracast.plants.models import ForecastUpdateState, Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_email import (
    MORNING,
    TODAY,
    TOMORROW,
    UPDATE_LEAD,
    earlier_forecast,
    finished_morning,
    issue,
)
from tests.support.method_email import fixed_stop_token as fixed_stop_token
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import count_stations
from tests.support.notifications import (
    SLOT,
    attached_sheet,
    prepare_without_wait,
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
    count_stations(plant, system.admin, SLOT - timedelta(hours=2))
    today = issue(facts, TODAY, SLOT - timedelta(hours=24), 80)
    tomorrow = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70)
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
    # This test checks outage overlay handling at SLOT without waiting for a forecast update.
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    ForecastUpdateState.objects.filter(plant=plant).delete()

    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.prepared_message is not None
    context = delivery.prepared_message["report_context"]
    for row, source in zip(context["days"], (today, tomorrow), strict=True):
        assert source.payloads is not None
        if partial:
            assert row["normal"]["quality_flags"] == ["outage_update_pending"]
            assert row["normal"]["energy_mwh"] is None
            hours = [item["energy_mwh"] for item in row["normal"]["intervals"]]
            assert hours == [0] * 9 + [None] * 2 + [0] * 13
        else:
            assert row["normal"] == source.payloads["60"]
        assert row["issue_id"] == source.pk
        assert "series" not in row
        assert "report_intervals" not in row["normal"]
    message = mail.outbox[0]
    assert "Forecast data:" not in message.body
    sheet = attached_sheet(message)
    assert sheet["A10" if effect == "plant_stopped" else "A6"].value == (
        "Tomorrow\u2019s forecast could not be updated. Last update: 10 Nov 2026, 08:00"
    )
    if partial:
        assert "Data is missing for part of the day" in message.body
        assert "140.00 MWh" not in message.body
        assert sheet["C8"].value is None
        assert all(c.value not in (70, 80, 140, 160) for row_cells in sheet for c in row_cells)
        return
    if effect == "plant_stopped":
        assert "If the outage ends: 140.00 MWh" in message.body
        workbook_text = sheet_text(sheet)
        assert "If the outage ends (MWh)" in workbook_text
        # One open-ended outage adds the dated return-hour picker above Daily totals.
        assert sheet["C12"].value == 0
        assert sheet["D12"].value == 140
        return
    assert sheet["C8"].value == 140
    assert sheet["D8"].value is None
    workbook_text = sheet_text(sheet)
    assert "full outage" not in message.body + workbook_text
    assert ("An outage of unknown effect is not included." in message.body) is (effect == "unknown")
    assert "Enter the capacity still in service" not in message.body


@pytest.mark.parametrize("today_available", [True, False])
def test_failed_and_free_issues_leave_method_days_missing(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    today_available: bool,
) -> None:
    _, _, delivery, facts = method_email
    earlier_forecast(facts)
    issue(facts, TOMORROW, SLOT - timedelta(hours=2), 60, status="too_few_members")
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70, mode="free")
    if today_available:
        issue(facts, TODAY, SLOT - timedelta(days=1), 80)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.forecast_kind == "unavailable"
    assert delivery.prepared_message is not None
    context = cast(dict[str, Any], delivery.prepared_message["report_context"])
    assert context["days"][1]["issue_id"] is None
    assert context["days"][1]["normal"] is None
    assert context["days"][1]["slot_at"] is None
    assert "no forecast for" in mail.outbox[0].subject
    if today_available:
        assert "Today's forecast \u00b7 Tuesday 10 November 2026: 160.00 MWh" in mail.outbox[0].body
        assert (
            "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again "
            "by 15:25." in mail.outbox[0].body
        )
        assert not mail.outbox[0].attachments


def test_email_shows_both_days_from_the_latest_update(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    _, _, selected, facts = method_email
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
    assert message.body.index("Tomorrow \u00b7") < message.body.index("Today's forecast")
    assert "150.00 MWh" in message.body
    assert "110.00 MWh" in message.body
    assert "Forecast data:" not in message.body
    assert "The forecast could not be updated." not in message.body
    sheet = attached_sheet(message)
    assert (sheet["C7"].value, sheet["C8"].value) == (150, 110)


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
def test_email_marks_an_issue_current_only_in_its_own_morning(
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
    sentence = "The forecast could not be updated."
    assert (sentence in message.body) is stale
    assert (sentence in delivery.prepared_message["html"]) is stale
    assert (
        any(
            isinstance(value, str) and value.startswith(sentence)
            for row in attached_sheet(message).values
            for value in row
        )
        is stale
    )


@pytest.mark.parametrize("earlier", [timedelta(hours=1), timedelta(days=1)])
def test_email_marks_an_earlier_issue_as_saved(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    earlier: timedelta,
) -> None:
    _, _, delivery, facts = method_email
    selected = issue(facts, TOMORROW, SLOT - UPDATE_LEAD - earlier, 75)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.method_issue_id == selected.pk
    assert_stale_message(delivery)


def assert_stale_message(delivery: NotificationDelivery) -> None:
    (message,) = mail.outbox
    stale = "The forecast could not be updated."
    assert stale in message.body
    assert delivery.prepared_message is not None
    assert stale in delivery.prepared_message["html"]
    assert any(
        isinstance(cell.value, str) and cell.value.startswith(stale)
        for cell in attached_sheet(message)["A"]
    )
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
    assert "The forecast could not be updated." not in mail.outbox[0].body
    assert "150.00 MWh" in mail.outbox[0].body
    assert delivery.method_issue_id == selected.pk


@pytest.mark.parametrize("missing", [TODAY, TOMORROW], ids=["today", "tomorrow"])
def test_email_shows_the_figure_and_names_the_missing_day(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts], missing: date
) -> None:
    _, plant, delivery, facts = method_email
    present = TOMORROW if missing == TODAY else TODAY
    update = MORNING - (timedelta(days=1) if present == TODAY else timedelta())
    selected = issue(facts, present, update, 75)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    (message,) = mail.outbox
    subject = "no forecast for" if missing == TOMORROW else ": forecast for"
    assert subject in message.subject
    assert "150.00 MWh" in message.body
    if missing == TOMORROW:
        assert "Tomorrow's forecast is not ready yet." in message.body
        assert not message.attachments
    else:
        assert message.body.count("No forecast data for this day.") == 1
        sheet = attached_sheet(message)
        assert [sheet["C7"].value, sheet["C8"].value] == [150, None]
        assert "Tue 10 Nov 2026: no forecast data." in [cell.value for cell in sheet["A"]]
    assert delivery.forecast_kind == ("unavailable" if missing == TOMORROW else "current")
    assert delivery.method_issue_id == (None if missing == TOMORROW else selected.pk)
    assert delivery.today_issue_id == (selected.pk if missing == TOMORROW else None)
    assert delivery_matches_live(delivery, plant, SLOT)


def test_email_without_either_day_has_no_figures_or_workbook(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    _, _, delivery, facts = method_email
    earlier_forecast(facts)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    (message,) = mail.outbox
    assert (
        "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again by "
        "15:25." in message.body
    )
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
    assert (
        "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again by "
        "15:25." in message.body
    )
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
    assert attached_sheet(message)["C7"].value == 150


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
    count_stations(plant, system.admin, SLOT - timedelta(hours=17))
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=16))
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
        {
            "effect": "stations_out",
            "since": "2026-11-08",
            "question": "still_so",
            "panels_mwp": None,
            "stations_out_count": 1,
            "stations_out": [17],
        },
        {
            "effect": "stations_out",
            "since": "2026-11-08",
            "question": "still_so",
            "panels_mwp": None,
            "stations_out_count": 1,
            "stations_out": [18],
        },
        {
            "effect": "reduced_capacity",
            "since": "2026-11-08",
            "question": "still_so",
            "panels_mwp": 80.0,
            "stations_out_count": None,
        },
    ]
    message = build_message(delivery)
    assert not message.attachments
    link = f"/app/w/{system.tenant.pk}/plants/{system.region.pk}/outages/"
    for text in (message.body, str(message.alternatives[0][0]).replace("\xa0", " ")):
        assert text.count("Inverter station 17 out since 8 Nov 2026. Still out?") == 1
        assert text.count("Inverter station 18 out since 8 Nov 2026. Still out?") == 1
        assert (
            text.count("Only 80 MWp of panel capacity in service since 8 Nov 2026. Still so?") == 1
        )
        assert text.count(link) == 1
        assert not any(
            secret in text for secret in ("Private inverter", "Private note", "Elsewhere")
        )
    assert link not in unavailable_text(delivery, SLOT)[1]
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=10))
    for record in records:
        finish_incident(
            *scope,
            incident_id=record.pk,
            expected_revision=1,
            ends_at=local_day_bounds(TODAY - timedelta(days=1), system.region.timezone)[0],
        )
    prepare_delivery(delivery, timezone.now())
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["subject"] == frozen["subject"]
    assert delivery.prepared_message["report_context"]["days"] == frozen["report_context"]["days"]
    assert delivery.prepared_message["report_context"]["open_losses"] == []
    assert link not in delivery.prepared_message["body"]
    assert link not in delivery.prepared_message["html"]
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
        (SLOT - timedelta(minutes=12)).isoformat(),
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
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=16))
    active_panel = save_incident(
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
    active_station = save_incident(
        *scope,
        kind="grid",
        title="Current station",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=16))
    # Zero capacity lookup when loading open-loss prompts.
    from pyracast.incidents.open_losses import open_loss_prompts_known_at

    with CaptureQueriesContext(connection) as prompt_queries:
        loaded_prompts = open_loss_prompts_known_at(plant.pk, timezone.now(), zone)
    assert len(loaded_prompts) == 2
    assert all('"plants_plantcapacity"' not in query["sql"] for query in prompt_queries)

    damaged: Any
    for target_rev, original_snap, damaged in (
        (closed, clean, []),
        (closed, clean, {**clean, "cancelled_at": "bad"}),
        (closed, clean, {**clean, "ends_at": "bad"}),
        (closed, clean, {**clean, "title": []}),
        (
            active_station.revisions.get(revision=1),
            active_station.revisions.get(revision=1).snapshot,
            {**active_station.revisions.get(revision=1).snapshot, "stations_out": []},
        ),
        (
            active_panel.revisions.get(revision=1),
            active_panel.revisions.get(revision=1).snapshot,
            {**active_panel.revisions.get(revision=1).snapshot, "available_dc_mw": None},
        ),
    ):
        stored_again(target_rev, snapshot=damaged)
        caplog.clear()
        delivery.prepared_message = None
        prepare_delivery(delivery, timezone.now())
        intact = build_message(delivery)
        assert "Assumes:" not in intact.body
        assert intact.attachments
        assert "140.00 MWh" not in intact.body
        assert "Data is missing for part of the day" in intact.body
        if isinstance(damaged, dict) and damaged.get("title") == []:
            assert link in intact.body
            assert "forecast_read_fault" not in caplog.text
        else:
            assert link not in intact.body
            assert "in service counted." not in intact.body
            assert caplog.text.count("forecast_read_fault") == 1
            assert "step=open_losses" in caplog.text
        stored_again(target_rev, snapshot=original_snap)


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
    station_prompt = {
        "effect": "stations_out",
        "since": "2026-12-01",
        "question": "still_so",
        "panels_mwp": None,
        "stations_out_count": 2,
    }
    panel_prompt = {
        "effect": "reduced_capacity",
        "since": "2026-12-07",
        "question": "still_so",
        "panels_mwp": 122.0,
        "stations_out_count": None,
    }
    for language, station, panels, label in (
        (
            "en",
            "2 inverter stations out since 1 Dec 2026. Still out?",
            "Only 122 MWp of panel capacity in service since 7 Dec 2026. Still so?",
            "Update outages",
        ),
        (
            "tr",
            (
                "1 Aral\u0131k 2026 tarihinden beri 2 inverter istasyonu devre d\u0131\u015f\u0131."
                " H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?"
            ),
            (
                "7 Aral\u0131k 2026 tarihinden beri yaln\u0131zca 122 MWp panel g\u00fcc\u00fc "
                "devrede."
                " H\u00e2l\u00e2 b\u00f6yle mi?"
            ),
            "Kesintileri g\u00fcncelle",
        ),
    ):
        delivery.language = language
        for whole, working, count, power, _en, _tr in cases:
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
                    for text in (message.body, unescape(str(message.alternatives[0][0]))):
                        assert "Assumes:" not in text
                        assert "Varsay\u0131m:" not in text
                        assert "Apart from the recorded full outage:" not in text
                        assert "Kay\u0131tl\u0131 tam kesinti d\u0131\u015f\u0131nda:" not in text
                        assert "whole plant in service" not in text
                        assert "santralin tamam\u0131 devrede" not in text
        for base in (empty, context):
            for prompts in (
                [],
                [station_prompt],
                [panel_prompt],
                [station_prompt, panel_prompt],
            ):
                message = render_message(
                    delivery,
                    {**base, "open_losses": prompts},
                    prepared_at=SLOT,
                    stale=False,
                )
                for text in (
                    message.body,
                    unescape(str(message.alternatives[0][0])).replace("\xa0", " "),
                ):
                    assert "Assumes:" not in text
                    assert "Varsay\u0131m:" not in text
                    assert text.count(station) == int(station_prompt in prompts)
                    assert text.count(panels) == int(panel_prompt in prompts)
                    assert text.count(link) == text.count(label) == int(bool(prompts))
                    if len(prompts) == 2:
                        assert text.index(station) < text.index(panels) < text.index(label)
        for invalid in (
            {**station_prompt, "stations_out_count": None},
            {**panel_prompt, "panels_mwp": None},
        ):
            with pytest.raises(ValueError, match=r"Invalid .*open-loss prompt"):
                render_message(
                    delivery,
                    {**context, "open_losses": [invalid]},
                    prepared_at=SLOT,
                    stale=False,
                )


def _pin_issue_with_losses(row: Any, zone: str, *records: Any, keep_inputs: bool = False) -> Any:
    from pyracast.incidents.capacity_in_service import dated_facts_in_service
    from pyracast.incidents.evidence import partial_outages, pinned_incidents
    from pyracast.method_forecasts.assemble import facts_digest
    from pyracast.plants.capacity import capacity_rows
    from tests.support.invariants import stored_again

    ids = [record.revisions.get(revision=record.revision).pk for record in records]
    partial = partial_outages(pinned_incidents(row.plant_id, ids))
    assert row.configuration is not None
    facts = dated_facts_in_service(
        capacity_rows(row.capacity), partial, zone, row.configuration.measurement_basis
    )
    if keep_inputs:
        existing_inputs = dict(row.inputs) if isinstance(row.inputs, dict) else {}
        existing_site = (
            dict(existing_inputs["site"]) if isinstance(existing_inputs.get("site"), dict) else {}
        )
        existing_site["timezone"] = zone
        inputs = {
            **existing_inputs,
            "site": existing_site,
            "incident_revision_ids": ids,
            "facts_sha256": facts_digest(facts),
        }
    else:
        inputs = {
            "site": {"timezone": zone},
            "incident_revision_ids": ids,
            "facts_sha256": facts_digest(facts),
        }
    return stored_again(row, inputs=inputs)


@pytest.mark.django_db(transaction=True, reset_sequences=True)
@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("with_loss", [False, True], ids=["no_open_loss", "resting_open_loss"])
def test_mail_without_asked_open_losses_matches_base_golden_bytes(
    fixed_stop_token: None,
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    with_loss: bool,
) -> None:
    import base64
    import hashlib
    import json
    from pathlib import Path

    from django.core.mail import EmailMultiAlternatives
    from django.test import Client

    from pyracast.plants.capacity import Row
    from tests.support.method_issues import HISTORY_FROM, enrol_capacity

    golden_path = (
        Path(__file__).parent / "fixtures" / "method_issues" / "open_loss_mail_controls.json"
    )
    expected = json.loads(golden_path.read_text(encoding="utf-8"))[
        f"{'resting_open_loss' if with_loss else 'no_open_loss'}_{language}"
    ]
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    delivery.language = language
    delivery.save(update_fields=("language",))
    earliest_issue_at = MORNING - timedelta(days=1)
    enrol_capacity(
        plant,
        system.admin,
        earliest_issue_at - timedelta(hours=2),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    records = []
    if with_loss:
        monkeypatch.setattr(timezone, "now", lambda: earliest_issue_at - timedelta(hours=1))
        record = save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            kind="inverter",
            title="Private panel fault",
            notes="Private technician note",
            starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=122.0,
        )
        records.append(record)
    _pin_issue_with_losses(issue(facts, TODAY, earliest_issue_at, 55), zone, *records)
    _pin_issue_with_losses(issue(facts, TOMORROW, MORNING, 70), zone, *records)
    # Loss was recorded before the morning issue, so the plant has no pending forecast update.
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    if with_loss:
        monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=5))
        client = Client()
        client.force_login(system.member)
        response = client.post(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
            f"/plants/{plant.pk}/outages/{records[0].pk}/still-open/",
            {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
            content_type="application/json",
        )
        assert response.status_code == 200

    assert process_notification(delivery.pk, SLOT)
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    ((html, mimetype),) = message.alternatives
    assert mimetype == "text/html"
    assert isinstance(html, str)
    ((filename, content, _mime),) = message.attachments
    assert isinstance(filename, str)
    assert isinstance(content, bytes)
    assert str(message.subject) == expected["subject"]
    assert str(message.body) == expected["body"]
    assert html == expected["html"]
    assert filename == expected["attachment_name"]
    assert hashlib.sha256(content).hexdigest() == expected["xlsx_sha256"]
    assert content == base64.b64decode(expected["attachment_base64"])
    assert "/outages/" not in str(message.body)
    assert "/outages/" not in html


def _extract_single_inserted_lines(control: str, asked: str) -> list[str]:
    control_lines = control.splitlines(keepends=True)
    asked_lines = asked.splitlines(keepends=True)
    prefix = 0
    limit = min(len(control_lines), len(asked_lines))
    while prefix < limit and control_lines[prefix] == asked_lines[prefix]:
        prefix += 1
    suffix = 0
    remaining = limit - prefix
    while (
        suffix < remaining
        and control_lines[len(control_lines) - 1 - suffix]
        == asked_lines[len(asked_lines) - 1 - suffix]
    ):
        suffix += 1
    assert prefix + suffix == len(control_lines)
    assert "".join([*asked_lines[:prefix], *asked_lines[len(asked_lines) - suffix :]]) == control
    return asked_lines[prefix : len(asked_lines) - suffix]


def _parse_html_question_block(fragment: str) -> tuple[list[str], list[tuple[str, str]]]:
    from html.parser import HTMLParser

    class _BlockParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.in_p = False
            self.in_a = False
            self.current_p: list[str] = []
            self.current_href = ""
            self.current_a: list[str] = []
            self.paragraphs: list[str] = []
            self.links: list[tuple[str, str]] = []
            self.outside_text: list[str] = []
            self.unexpected_tags: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "p":
                self.in_p = True
                self.current_p = []
            elif tag == "a":
                self.in_a = True
                self.current_a = []
                self.current_href = dict(attrs).get("href") or ""
            else:
                self.unexpected_tags.append(tag)

        def handle_endtag(self, tag: str) -> None:
            if tag == "p":
                self.in_p = False
                self.paragraphs.append("".join(self.current_p))
            elif tag == "a":
                self.in_a = False
                self.links.append((self.current_href, "".join(self.current_a)))

        def handle_data(self, data: str) -> None:
            if self.in_a:
                self.current_a.append(data)
            if self.in_p:
                self.current_p.append(data)
            elif data.strip():
                self.outside_text.append(data)

    parser = _BlockParser()
    parser.feed(fragment)
    parser.close()
    assert parser.unexpected_tags == []
    assert parser.outside_text == []
    return parser.paragraphs, parser.links


def _comparable_mime_headers(message: Any) -> list[tuple[str, str]]:
    mime = message.message()
    return [
        (name.lower(), mime.get_content_type() if name.lower() == "content-type" else value)
        for name, value in mime.items()
        if name.lower() not in {"message-id", "date"}
    ]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_mail_names_one_and_three_open_losses_truthfully_for_all_recipients(
    fixed_stop_token: None,
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
    monkeypatch: pytest.MonkeyPatch,
    language: str,
) -> None:
    from html import unescape

    from allauth.account.models import EmailAddress
    from django.conf import settings
    from django.contrib.auth.models import User
    from django.core.mail import EmailMultiAlternatives

    from pyracast.accounts.models import Membership
    from pyracast.incidents.open_losses import OpenLossQuestionKind
    from pyracast.incidents.operations import record_open_loss_answer
    from pyracast.notifications.mail import render_message
    from pyracast.notifications.models import RecipientRole
    from pyracast.notifications.operations import AddressChoice, MemberChoice
    from pyracast.plants.capacity import Row
    from pyracast.plants.display_units import display_units_for
    from tests.support.method_issues import HISTORY_FROM, enrol_capacity
    from tests.support.notifications import queue_forecast_slot, save_forecast_schedule

    system, plant, _delivery, facts = method_email
    zone = system.region.timezone
    colleague = User.objects.create_user(username="viewer-mail", email="viewer-mail@example.com")
    EmailAddress.objects.create(
        user=colleague, email="viewer-mail@example.com", primary=True, verified=True
    )
    colleague_membership = Membership.objects.create(
        tenant=system.tenant, user=colleague, role="viewer"
    )
    schedule = save_forecast_schedule(
        system,
        ["external-to@example.com", "external-cc@example.com", "external-bcc@example.com"],
        include=True,
        hidden=False,
        address_roles=(
            AddressChoice("external-to@example.com", RecipientRole.TO, frozenset()),
            AddressChoice("external-cc@example.com", RecipientRole.CC, frozenset()),
            AddressChoice("external-bcc@example.com", RecipientRole.BCC, frozenset()),
        ),
        member_roles=(
            MemberChoice(
                frozenset({colleague_membership.pk}),
                "viewer-mail@example.com",
                RecipientRole.CC,
            ),
        ),
    )
    schedule.language = language
    schedule.save(update_fields=("language",))
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    dec_1 = date(2026, 12, 1)
    dec_5 = date(2026, 12, 5)
    dec_7 = date(2026, 12, 7)
    dec_14 = date(2026, 12, 14)
    send_at = local_day_bounds(dec_14, zone)[0] + timedelta(hours=10)
    earliest_issue_at = send_at - timedelta(hours=25)
    enrol_capacity(
        plant,
        system.admin,
        earliest_issue_at - timedelta(hours=2),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    monkeypatch.setattr(timezone, "now", lambda: earliest_issue_at - timedelta(hours=1))

    # Three open partial losses: 1 station since 1 Dec, 2 since 5 Dec, 122 MWp since 7 Dec.
    # Insert out of chronological order to verify deterministic (starts_at, incident_id) sorting.
    cap_loss = save_incident(
        *scope,
        kind="inverter",
        title="Secret panel ceiling title",
        notes="Secret panel technician note",
        starts_at=local_day_bounds(dec_7, zone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
    )
    two_stations = save_incident(
        *scope,
        kind="inverter",
        title="Secret pair title",
        notes="Secret pair note",
        starts_at=local_day_bounds(dec_5, zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[24, 27],
        available_dc_mw=None,
    )
    one_station = save_incident(
        *scope,
        kind="inverter",
        title="Secret single title",
        notes="Secret single note",
        starts_at=local_day_bounds(dec_1, zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[23],
        available_dc_mw=None,
    )
    tomorrow_day = dec_14 + timedelta(days=1)
    _pin_issue_with_losses(
        issue(facts, dec_14, earliest_issue_at, 55),
        zone,
        one_station,
        two_stations,
        cap_loss,
    )
    _pin_issue_with_losses(
        issue(facts, tomorrow_day, send_at - timedelta(hours=1), 70),
        zone,
        one_station,
        two_stations,
        cap_loss,
    )

    # Deliver via real queue to mixed To/Cc/Bcc external + internal recipients: one body, one send.
    day_offset = (dec_14 - TODAY).days
    finished_morning(plant, send_at)
    asked_delivery = queue_forecast_slot(schedule, day_offset)
    assert process_notification(asked_delivery.pk, send_at)
    assert len(mail.outbox) == 1
    asked_sent = mail.outbox[0]
    assert isinstance(asked_sent, EmailMultiAlternatives)
    assert "external-to@example.com" in asked_sent.to
    assert "external-cc@example.com" in asked_sent.cc
    assert "external-bcc@example.com" in asked_sent.bcc
    assert "viewer-mail@example.com" in asked_sent.cc
    asked_delivery.refresh_from_db()
    assert asked_delivery.prepared_message is not None
    asked_context = cast(dict[str, Any], asked_delivery.prepared_message["report_context"])
    stored_losses = cast(list[dict[str, Any]], asked_context["open_losses"])
    assert stored_losses == [
        {
            "effect": "stations_out",
            "since": "2026-12-01",
            "question": "still_so",
            "panels_mwp": None,
            "stations_out_count": 1,
            "stations_out": [23],
        },
        {
            "effect": "stations_out",
            "since": "2026-12-05",
            "question": "still_so",
            "panels_mwp": None,
            "stations_out_count": 2,
            "stations_out": [24, 27],
        },
        {
            "effect": "reduced_capacity",
            "since": "2026-12-07",
            "question": "still_so",
            "panels_mwp": 122.0,
            "stations_out_count": None,
        },
    ]
    for prompt_row in stored_losses:
        expected_keys = {
            "effect",
            "since",
            "question",
            "panels_mwp",
            "stations_out_count",
        }
        if prompt_row["effect"] == "stations_out":
            expected_keys.add("stations_out")
        assert set(prompt_row) == expected_keys

    # Control: the exact same delivery with all three losses answered (resting) just before mail.
    NotificationDelivery.objects.filter(pk=asked_delivery.pk).delete()
    monkeypatch.setattr(timezone, "now", lambda: send_at - timedelta(minutes=5))
    for record in (one_station, two_stations, cap_loss):
        record_open_loss_answer(
            *scope,
            incident_id=record.pk,
            expected_revision=1,
            question=OpenLossQuestionKind.STILL_SO,
            previous_answer_id=None,
        )
    mail.outbox.clear()
    control_delivery = queue_forecast_slot(schedule, day_offset)
    assert process_notification(control_delivery.pk, send_at)
    assert len(mail.outbox) == 1
    control_sent = mail.outbox[0]
    assert isinstance(control_sent, EmailMultiAlternatives)
    control_delivery.refresh_from_db()
    assert control_delivery.prepared_message is not None
    assert control_delivery.prepared_message["report_context"]["open_losses"] == []

    # Privacy by difference: equal subject, headers (apart from Message-ID/Date/boundary),
    # recipient lists, and workbook; text and HTML differ ONLY by the question block + Outages link.
    assert str(asked_sent.subject) == str(control_sent.subject)
    assert asked_sent.from_email == control_sent.from_email
    assert asked_sent.to == control_sent.to
    assert asked_sent.cc == control_sent.cc
    assert asked_sent.bcc == control_sent.bcc
    assert _comparable_mime_headers(asked_sent) == _comparable_mime_headers(control_sent)
    assert len(asked_sent.attachments) == 1
    assert asked_sent.attachments == control_sent.attachments

    link = (
        f"{settings.PYRACAST_PUBLIC_ORIGIN}"
        f"/app/w/{system.tenant.pk}/plants/{system.region.pk}/outages/"
    )
    expected_by_language: dict[str, tuple[list[str], str]] = {
        "en": (
            [
                "Inverter station 23 out since 1 Dec 2026, counted as out for tomorrow. Still out?",
                (
                    "Inverter stations 24, 27 out since 5 Dec 2026, counted as out for tomorrow. "
                    "Still out?"
                ),
                "Only 122 MWp of panel capacity in service since 7 Dec 2026. Still so?",
            ],
            "Update outages",
        ),
        "tr": (
            [
                (
                    "23 numaral\u0131 inverter istasyonu 1 Aral\u0131k 2026 tarihinden beri "
                    "devre d\u0131\u015f\u0131; yar\u0131n\u0131n tahmininde de devre "
                    "d\u0131\u015f\u0131 say\u0131l\u0131yor. H\u00e2l\u00e2 devre "
                    "d\u0131\u015f\u0131 m\u0131?"
                ),
                (
                    "24, 27 numaral\u0131 inverter istasyonlar\u0131 5 Aral\u0131k 2026 "
                    "tarihinden beri devre d\u0131\u015f\u0131; yar\u0131n\u0131n "
                    "tahmininde de devre d\u0131\u015f\u0131 say\u0131l\u0131yor. "
                    "H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?"
                ),
                (
                    "7 Aral\u0131k 2026 tarihinden beri yaln\u0131zca 122 MWp panel "
                    "g\u00fcc\u00fc devrede."
                    " H\u00e2l\u00e2 b\u00f6yle mi?"
                ),
            ],
            "Kesintileri g\u00fcncelle",
        ),
    }
    expected_lines, outages_label = expected_by_language[language]
    expected_html_lines = [
        line.replace("1 Dec 2026", "1\xa0Dec\xa02026")
        .replace("5 Dec 2026", "5\xa0Dec\xa02026")
        .replace("7 Dec 2026", "7\xa0Dec\xa02026")
        .replace("1 Aral\u0131k 2026", "1\xa0Aral\u0131k\xa02026")
        .replace("5 Aral\u0131k 2026", "5\xa0Aral\u0131k\xa02026")
        .replace("7 Aral\u0131k 2026", "7\xa0Aral\u0131k\xa02026")
        .replace("122 MWp", "122\xa0MWp")
        for line in expected_lines
    ]

    asked_body = str(asked_sent.body)
    asked_html = str(asked_sent.alternatives[0][0])
    # Without questions the assumed plant state stands in their place, a note under the total.
    label = "In service: " if language == "en" else "Devrede: "
    assert label not in asked_body
    assert label not in asked_html
    control_body, control_html = (
        "".join(row for row in text.splitlines(keepends=True) if label not in row)
        for text in (str(control_sent.body), str(control_sent.alternatives[0][0]))
    )
    assert "\xa0" not in asked_body
    assert "Assumes:" not in asked_body
    assert "Varsay\u0131m:" not in asked_body
    assert "/outages/" not in control_body
    assert "/outages/" not in control_html
    assert asked_body.count(link) == 1
    assert asked_html.count(link) == 1

    inserted_text = [
        row.removesuffix("\n") for row in _extract_single_inserted_lines(control_body, asked_body)
    ]
    assert inserted_text == [*expected_lines, f"{outages_label}:", link, ""]

    inserted_html = "".join(_extract_single_inserted_lines(control_html, asked_html))
    html_paragraphs, html_links = _parse_html_question_block(inserted_html)
    assert html_paragraphs == [*expected_html_lines, outages_label]
    assert html_links == [(link, outages_label)]

    # Private incident metadata never appears in subject, headers, text, HTML, or workbook.
    header_text = "\n".join(
        f"{name}: {value}" for name, value in _comparable_mime_headers(asked_sent)
    )
    workbook_cells = sheet_text(attached_sheet(asked_sent))
    private_values = (
        "Secret panel ceiling title",
        "Secret panel technician note",
        "Secret pair title",
        "Secret pair note",
        "Secret single title",
        "Secret single note",
        system.member.username,
        system.member.email,
        f"outages/{one_station.pk}",
        f"outages/{two_stations.pk}",
        f"outages/{cap_loss.pk}",
    )
    for surface in (str(asked_sent.subject), header_text, asked_body, asked_html, workbook_cells):
        for secret in private_values:
            assert secret not in surface

    # Verify single-loss wording (both kinds) in normal forecast, no-forecast, and kWp units.
    single_station_prompt = [
        {
            "effect": "stations_out",
            "since": "2026-12-01",
            "question": "still_so",
            "panels_mwp": None,
            "stations_out_count": 1,
        }
    ]
    single_panel_prompt = [
        {
            "effect": "reduced_capacity",
            "since": "2026-12-07",
            "question": "still_so",
            "panels_mwp": 0.4505,
            "stations_out_count": None,
        }
    ]
    no_forecast_context = {
        **asked_context,
        "days": [
            {**row, "normal": None, "outage": None}
            for row in cast(list[dict[str, Any]], asked_context["days"])
        ],
    }
    kwp_units = display_units_for(0.5, "unlicensed").as_dict()
    station_line_forecast, station_line_no_forecast, kwp_line = {
        "en": (
            "1 inverter station out since 1 Dec 2026. Still out?",
            "1 inverter station out since 1 Dec 2026. Still out?",
            "Only 450.5 kWp of panel capacity in service since 7 Dec 2026. Still so?",
        ),
        "tr": (
            (
                "1 Aral\u0131k 2026 tarihinden beri 1 inverter istasyonu devre d\u0131\u015f\u0131."
                " H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?"
            ),
            (
                "1 Aral\u0131k 2026 tarihinden beri 1 inverter istasyonu devre d\u0131\u015f\u0131."
                " H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?"
            ),
            (
                "7 Aral\u0131k 2026 tarihinden beri yaln\u0131zca 450,5 kWp panel "
                "g\u00fcc\u00fc devrede."
                " H\u00e2l\u00e2 b\u00f6yle mi?"
            ),
        ),
    }[language]
    for base_ctx, expected_station_line in (
        (asked_context, station_line_forecast),
        (no_forecast_context, station_line_no_forecast),
    ):
        msg_st = render_message(
            control_delivery,
            {**base_ctx, "open_losses": single_station_prompt},
            prepared_at=send_at,
            stale=False,
        )
        assert expected_station_line in str(msg_st.body)
        msg_kw = render_message(
            control_delivery,
            {**base_ctx, "open_losses": single_panel_prompt, "display_units": kwp_units},
            prepared_at=send_at,
            stale=False,
        )
        assert kwp_line in str(msg_kw.body)
        assert f"450{'.' if language == 'en' else ','}5\xa0kWp" in unescape(
            str(msg_kw.alternatives[0][0])
        )


def test_loss_recorded_after_morning_issue_follows_decision_while_assumes_follows_issue(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.open_losses import OpenLossQuestionKind, open_loss_states_for_incidents
    from pyracast.incidents.operations import record_open_loss_answer
    from pyracast.plants.capacity import Row
    from tests.support.method_issues import HISTORY_FROM, enrol_capacity
    from tests.support.notifications import queue_forecast_slot

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    earliest_issue_at = MORNING - timedelta(days=1)
    enrol_capacity(
        plant,
        system.admin,
        earliest_issue_at - timedelta(hours=2),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    # Neither issue knows the loss, so both assume the whole plant.
    _pin_issue_with_losses(issue(facts, TODAY, earliest_issue_at, 55), zone, keep_inputs=True)
    _pin_issue_with_losses(issue(facts, TOMORROW, MORNING, 70), zone, keep_inputs=True)

    # The loss is recorded the evening before; the stored morning issue does not know it.
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=16))
    late_loss = save_incident(
        *scope,
        kind="inverter",
        title="Late panel loss",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
    )

    decision_before = open_loss_states_for_incidents(plant, [late_loss], SLOT)[late_loss.pk]
    assert decision_before.kind == OpenLossQuestionKind.STILL_SO
    # Send at the preparation deadline once the late-loss update wait window closes.
    assert process_notification(delivery.pk, delivery.preparation_deadline)
    (asked_msg,) = mail.outbox
    expected_question = "Only 122 MWp of panel capacity in service since 8 Nov 2026. Still so?"
    assert "Assumes:" not in str(asked_msg.body)
    assert expected_question in str(asked_msg.body)
    assert "/outages/" in str(asked_msg.body)

    # Answering the late-recorded loss right before the mail rests the question.
    NotificationDelivery.objects.filter(pk=delivery.pk).delete()
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=5))
    record_open_loss_answer(
        *scope,
        incident_id=late_loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    decision_after = open_loss_states_for_incidents(plant, [late_loss], SLOT)[late_loss.pk]
    assert decision_after.kind is None
    mail.outbox.clear()
    resting_delivery = queue_forecast_slot(delivery.schedule, 0)
    assert process_notification(resting_delivery.pk, resting_delivery.preparation_deadline)
    (resting_msg,) = mail.outbox
    assert "Assumes:" not in str(resting_msg.body)
    assert expected_question not in str(resting_msg.body)
    assert "/outages/" not in str(resting_msg.body)


def test_mail_omits_answered_open_loss_through_day_seven_and_restores_on_day_eight(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from allauth.account.models import EmailAddress
    from django.core.management import call_command

    from pyracast.incidents.open_losses import OpenLossQuestionKind
    from pyracast.incidents.operations import record_open_loss_answer
    from pyracast.notifications.preparation import compose
    from pyracast.plants.capacity import Row
    from tests.support.method_issues import HISTORY_FROM, enrol_capacity

    system, plant, delivery, _facts = method_email
    zone = system.region.timezone
    enrol_capacity(
        plant,
        system.admin,
        SLOT - timedelta(hours=2),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    day_d = date(2026, 12, 14)
    before_answer = local_day_bounds(day_d, zone)[0] + timedelta(hours=8, minutes=58)
    answered_at = local_day_bounds(day_d, zone)[0] + timedelta(hours=8, minutes=59)
    composed_at = local_day_bounds(day_d, zone)[0] + timedelta(hours=9, minutes=0)
    monkeypatch.setattr(timezone, "now", lambda: before_answer - timedelta(days=1))
    kept_loss = save_incident(
        *scope,
        kind="inverter",
        title="Station loss",
        notes="",
        starts_at=local_day_bounds(date(2026, 12, 1), zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    answered_loss = save_incident(
        *scope,
        kind="inverter",
        title="Panel loss",
        notes="",
        starts_at=local_day_bounds(date(2026, 12, 7), zone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
    )

    # Answer at 08:59 -> 09:00 omits answered_loss while 08:58 still includes both.
    monkeypatch.setattr(timezone, "now", lambda: answered_at)
    record_open_loss_answer(
        *scope,
        incident_id=answered_loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    assert len(cast(list[Any], compose(delivery, before_answer).context["open_losses"])) == 2
    after_answer = cast(list[dict[str, Any]], compose(delivery, composed_at).context["open_losses"])
    assert len(after_answer) == 1
    assert after_answer[0]["effect"] == "stations_out"

    # Metadata-only edit keeps the hold through D+6; day 8 (D+7 00:00 plant time) restores it.
    monkeypatch.setattr(timezone, "now", lambda: composed_at + timedelta(hours=1))
    save_incident(
        *scope,
        incident_id=answered_loss.pk,
        expected_revision=1,
        kind="inverter",
        title="Panel loss",
        notes="Edited note only",
        starts_at=local_day_bounds(date(2026, 12, 7), zone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
    )
    day_7_end = local_day_bounds(day_d + timedelta(days=6), zone)[1] - timedelta(minutes=1)
    day_8_start = local_day_bounds(day_d + timedelta(days=7), zone)[0]
    assert len(cast(list[Any], compose(delivery, day_7_end).context["open_losses"])) == 1
    assert len(cast(list[Any], compose(delivery, day_8_start).context["open_losses"])) == 2

    # Historical preview_forecast_email --at reflects as-of state before vs after answered_at.
    address = "operator-preview@example.com"
    EmailAddress.objects.create(user=system.admin, email=address, primary=True, verified=True)
    monkeypatch.setattr(timezone, "now", lambda: composed_at + timedelta(hours=2))
    call_command(
        "preview_forecast_email",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--to",
        address,
        "--at",
        (before_answer - timedelta(minutes=32)).isoformat(),
    )
    before_body = str(mail.outbox[-1].body)
    assert "Only 122 MWp of panel capacity in service since 7 Dec 2026. Still so?" in before_body
    call_command(
        "preview_forecast_email",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--to",
        address,
        "--at",
        composed_at.isoformat(),
    )
    after_body = str(mail.outbox[-1].body)
    assert "Inverter station 4 out since 1 Dec 2026. Still out?" in after_body
    assert "122 MWp" not in after_body

    # A loss-state edit ends the hold: the email asks again from the next day.
    monkeypatch.setattr(timezone, "now", lambda: composed_at + timedelta(hours=3))
    save_incident(
        *scope,
        incident_id=answered_loss.pk,
        expected_revision=2,
        kind="inverter",
        title="Panel loss",
        notes="Edited note only",
        starts_at=local_day_bounds(date(2026, 12, 7), zone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=118.0,
    )
    reopened = cast(
        list[dict[str, Any]],
        compose(delivery, composed_at + timedelta(days=1)).context["open_losses"],
    )
    assert len(reopened) == 2
    assert kept_loss.pk != answered_loss.pk


def test_frozen_delivery_drops_only_answered_or_closed_open_losses_without_drift(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.mail import EmailMessage, EmailMultiAlternatives

    from pyracast.incidents.open_losses import OpenLossQuestionKind
    from pyracast.incidents.operations import finish_incident, record_open_loss_answer
    from pyracast.mail.errors import NotSentError
    from pyracast.notifications.preparation import prepare_delivery
    from pyracast.plants.capacity import Row
    from tests.support.method_issues import HISTORY_FROM, enrol_capacity
    from tests.support.notification_transmission import replying
    from tests.support.notifications import queue_forecast_slot

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(
        plant,
        system.admin,
        SLOT - timedelta(hours=17),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    start_day = TODAY - timedelta(days=2)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=16))
    # Two station losses with identical count (1) and identical start day to prove multiset removal.
    first_station = save_incident(
        *scope,
        kind="inverter",
        title="Station 17",
        notes="",
        starts_at=local_day_bounds(start_day, zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[17],
        available_dc_mw=None,
    )
    second_station = save_incident(
        *scope,
        kind="inverter",
        title="Station 18",
        notes="",
        starts_at=local_day_bounds(start_day, zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[18],
        available_dc_mw=None,
    )
    deferred_loss = save_incident(
        *scope,
        kind="inverter",
        title="Panels",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=1), zone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=110.0,
    )
    OpenLossAnswer.objects.create(
        revision=deferred_loss.revisions.get(),
        actor=system.member,
        answered_at=timezone.now(),
        answered_on=TODAY - timedelta(days=6),
    )
    _pin_issue_with_losses(
        issue(facts, TODAY, MORNING - timedelta(days=1), 55),
        zone,
        first_station,
        second_station,
        deferred_loss,
        keep_inputs=True,
    )
    _pin_issue_with_losses(
        issue(facts, TOMORROW, MORNING, 70),
        zone,
        first_station,
        second_station,
        deferred_loss,
        keep_inputs=True,
    )
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)

    # Attempt 1 fails transiently after freezing at SLOT; Attempt 2 fails transiently after
    # reaching the addition-only refresh through a real retry claim that clears transmit_started_at.
    seen: list[EmailMessage] = []

    def fail_first_two(message: EmailMessage) -> None:
        seen.append(message)
        if len(seen) <= 2:
            raise NotSentError

    with replying(fail_first_two):
        assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.transmit_started_at is not None
    frozen = delivery.prepared_message
    assert frozen is not None
    frozen_subject = frozen["subject"]
    frozen_body = frozen["body"]
    frozen_html = frozen["html"]
    frozen_attachment_name = frozen["attachment_name"]
    frozen_attachment_base64 = frozen["attachment_base64"]
    frozen_days = frozen["report_context"]["days"]
    frozen_resolution = frozen["report_context"]["resolution_minutes"]
    frozen_prepared_at = delivery.prepared_at
    frozen_method_issue_id = delivery.method_issue_id
    frozen_today_issue_id = delivery.today_issue_id
    station_17_line = (
        "Inverter station 17 out since 8 Nov 2026, counted as out for tomorrow. Still out?"
    )
    station_18_line = (
        "Inverter station 18 out since 8 Nov 2026, counted as out for tomorrow. Still out?"
    )
    assert frozen_body.count(station_17_line) == 1
    assert frozen_body.count(station_18_line) == 1

    # Variant D (removal-only): making an already-pinned loss newly askable after freeze
    # (without altering effective plant capacity or overlay) reaches _refresh_open_losses
    # through a real retry claim and leaves transmitted bodies and payload byte-identical.
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=2))
    noon = local_day_bounds(TODAY - timedelta(days=1), zone)[0] + timedelta(hours=12)
    PartialLossContradiction.objects.create(
        plant=plant,
        incident=deferred_loss,
        revision=deferred_loss.revisions.get(),
        detected_at=timezone.now(),
        starts_at=noon,
        ends_at=noon + timedelta(hours=2),
        peak_mw=120.0,
        remaining_cap_mw=99.0,
    )
    retry_add_at = max(delivery.available_at, SLOT + timedelta(minutes=3))
    with (
        CaptureQueriesContext(connection) as refresh_queries,
        replying(fail_first_two),
    ):
        assert not process_notification(delivery.pk, retry_add_at)
    assert any('"incidents_incidentrevision"' in query["sql"] for query in refresh_queries)
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.prepared_message == frozen
    assert len(seen) == 2
    addition_attempt = seen[1]
    assert isinstance(addition_attempt, EmailMultiAlternatives)
    assert str(addition_attempt.subject) == frozen_subject
    assert str(addition_attempt.body) == frozen_body
    assert str(addition_attempt.alternatives[0][0]) == frozen_html
    assert addition_attempt.attachments == seen[0].attachments
    assert "110 MWp of panels in service" not in str(addition_attempt.body)

    # Variant C + Variant D + E1: answer ONE of the two identical station losses, ALSO rename the
    # workspace, and move preparation_deadline past scheduled_for + PREPARATION_GRACE (would make
    # live due_line non-empty).
    monkeypatch.setattr(timezone, "now", lambda: retry_add_at + timedelta(minutes=1))
    record_open_loss_answer(
        *scope,
        incident_id=first_station.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    system.tenant.name = "Renamed Workspace After Freeze"
    system.tenant.save(update_fields=("name",))
    delivery.preparation_deadline = SLOT + timedelta(minutes=30)
    delivery.save(update_fields=("preparation_deadline",))

    retry_at = max(delivery.available_at, retry_add_at + timedelta(minutes=2))
    with replying(lambda msg: seen.append(msg)):
        assert process_notification(delivery.pk, retry_at)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    sent = seen[-1]
    assert isinstance(sent, EmailMultiAlternatives)
    sent_html = str(sent.alternatives[0][0])
    assert sent.subject == frozen_subject
    assert f"<title>{frozen_subject}</title>" in sent_html
    assert "Renamed Workspace After Freeze" not in sent.body
    assert "Renamed Workspace After Freeze" not in sent_html
    assert reminder_footer() in sent.body
    assert "Sent late (due at" not in sent.body
    assert "Sent late (due at" not in sent_html
    assert sent.body == frozen_body.replace(f"{station_17_line}\n", "", 1)
    assert sent.body.count(station_17_line) == 0
    assert sent.body.count(station_18_line) == 1
    assert "110 MWp of panels in service" not in sent.body
    assert "/outages/" in sent.body
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["attachment_name"] == frozen_attachment_name
    assert delivery.prepared_message["attachment_base64"] == frozen_attachment_base64
    assert delivery.prepared_message["report_context"]["days"] == frozen_days
    assert delivery.prepared_message["report_context"]["resolution_minutes"] == frozen_resolution
    assert delivery.prepared_at == frozen_prepared_at
    assert delivery.method_issue_id == frozen_method_issue_id
    assert delivery.today_issue_id == frozen_today_issue_id

    # Sent delivery stays untouched if prepare_delivery runs again after closing all losses.
    sent_payload = delivery.prepared_message
    monkeypatch.setattr(timezone, "now", lambda: retry_at + timedelta(minutes=1))
    finish_incident(
        *scope,
        incident_id=second_station.pk,
        expected_revision=1,
        ends_at=local_day_bounds(TODAY, zone)[0],
    )
    prepare_delivery(delivery, retry_at + timedelta(minutes=2))
    delivery.refresh_from_db()
    assert delivery.prepared_message == sent_payload

    # Variant B + late-at-freeze E1 + normal no-forecast: freeze a late no-forecast delivery with
    # added_after_freeze open, then close it; retry drops the prompt and Outages link while
    # preserving the frozen due_line and frozen subject.
    next_delivery = queue_forecast_slot(delivery.schedule, 2)
    next_slot = next_delivery.scheduled_for
    next_delivery.preparation_deadline = next_slot + timedelta(minutes=30)
    next_delivery.save(update_fields=("preparation_deadline",))
    prepare_delivery(next_delivery, next_slot + timedelta(minutes=1))
    next_delivery.refresh_from_db()
    assert next_delivery.prepared_message is not None
    assert "110 MWp" in next_delivery.prepared_message["body"]
    assert "Sent late (due at 09:00)." in next_delivery.prepared_message["body"]
    assert "attachment_base64" not in next_delivery.prepared_message
    monkeypatch.setattr(timezone, "now", lambda: next_slot + timedelta(minutes=2))
    finish_incident(
        *scope,
        incident_id=deferred_loss.pk,
        expected_revision=1,
        ends_at=local_day_bounds(TODAY, zone)[0],
    )
    assert process_notification(next_delivery.pk, next_slot + timedelta(minutes=3))
    (late_msg,) = mail.outbox
    assert isinstance(late_msg, EmailMultiAlternatives)
    assert "110 MWp" not in str(late_msg.body)
    assert "/outages/" not in str(late_msg.body)
    assert "Sent late (due at 09:00)." in str(late_msg.body)
    assert "Sent late (due at 09:00)." in str(late_msg.alternatives[0][0])
    assert (
        "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again by "
        "15:25." in str(late_msg.body)
    )


def test_delivery_loaded_before_rename_keeps_agreeing_footer_across_preparation_and_refresh(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from html import unescape

    from pyracast.accounts.models import Tenant
    from pyracast.incidents.open_losses import OpenLossQuestionKind
    from pyracast.incidents.operations import record_open_loss_answer
    from pyracast.notifications.preparation import prepare_delivery
    from pyracast.plants.capacity import Row
    from tests.support.method_issues import HISTORY_FROM, enrol_capacity

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    earliest_issue_at = MORNING - timedelta(days=1)
    enrol_capacity(
        plant,
        system.admin,
        earliest_issue_at - timedelta(hours=2),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    monkeypatch.setattr(timezone, "now", lambda: earliest_issue_at - timedelta(hours=1))
    loss = save_incident(
        *scope,
        kind="inverter",
        title="Station outage",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    _pin_issue_with_losses(issue(facts, TODAY, earliest_issue_at, 55), zone, loss)
    _pin_issue_with_losses(issue(facts, TOMORROW, MORNING, 70), zone, loss)

    # Load delivery before the rename so delivery.schedule.region.tenant holds the pre-rename name.
    loaded = NotificationDelivery.objects.select_related("schedule__region__tenant").get(
        pk=delivery.pk
    )
    assert loaded.schedule.region.tenant.name == "Tenant"

    # Rename workspace and plant after loading delivery, before preparing it.
    Tenant.objects.filter(pk=system.tenant.pk).update(name="Renamed Workspace")
    Plant.objects.filter(pk=plant.pk).update(name="Renamed Plant")

    prepare_delivery(loaded, SLOT)
    loaded.refresh_from_db()
    frozen = loaded.prepared_message
    assert frozen is not None
    assert frozen["report_context"]["workspace_name"] == "Renamed Workspace"
    assert frozen["report_context"]["plant_name"] == "Renamed Plant"
    expected_footer = (
        "The workspace administrators choose the send time, the updates and the recipients."
    )
    frozen_text_footer = frozen["body"].split("\n--\n", 1)[1]
    assert frozen_text_footer.splitlines()[0] == expected_footer
    assert f">{expected_footer}<" in unescape(frozen["html"])
    assert "Renamed Workspace" in frozen["body"]
    assert "Renamed Plant" in frozen["body"]
    assert "Tenant" not in frozen["body"]
    assert "Tenant" not in unescape(frozen["html"])
    assert len(frozen["report_context"]["open_losses"]) == 1

    # Answer the loss and rename again; retry refresh drops the question and keeps the exact footer.
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=1))
    record_open_loss_answer(
        *scope,
        incident_id=loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    Tenant.objects.filter(pk=system.tenant.pk).update(name="Third Workspace")

    prepare_delivery(loaded, SLOT + timedelta(minutes=2))
    loaded.refresh_from_db()
    refreshed = loaded.prepared_message
    assert refreshed is not None
    assert refreshed["report_context"]["open_losses"] == []

    assert process_notification(loaded.pk, SLOT + timedelta(minutes=3))
    loaded.refresh_from_db()
    sent = loaded.prepared_message
    assert sent is not None
    prepare_delivery(loaded, SLOT + timedelta(minutes=4))
    loaded.refresh_from_db()
    assert loaded.prepared_message == sent
    assert refreshed["body"].split("\n--\n", 1)[1] == frozen_text_footer
    assert (
        refreshed["html"].rsplit('<p class="mail-muted mail-rule"', 1)[1]
        == (frozen["html"].rsplit('<p class="mail-muted mail-rule"', 1)[1])
    )
