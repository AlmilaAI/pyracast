import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from io import BytesIO
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.core import mail
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.forecasts.models import CollectionJob, ForecastSnapshot, RequestAttempt
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail import build_unavailable_message
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import compose
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.trash import trash_region
from tests.support.domain import System
from tests.support.incident_calibration import incident
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW, issue, prepared_message
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.notification_groups import second_workspace
from tests.support.notifications import (
    SLOT,
    prepare_without_wait,
    queue_forecast_slot,
    save_forecast_schedule,
)
from tests.support.plant_operations import set_plant_inverter
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


def _assert_mail_names(message: bytes, *, plant: str, subject: str, forecast: bool = True) -> None:
    payload = json.loads(message)
    state = "forecast" if forecast else "no forecast"
    assert payload["subject"] == f"{subject}: {state} for Wed 11 Nov · Tenant"
    assert payload["body"].splitlines()[:2] == [
        f"{plant}: generation forecast",
        "Workspace: Tenant",
    ]
    assert f">{plant}</h1>" in payload["html"]
    assert ">Workspace: Tenant</p>" in payload["html"]
    if "(#" not in plant:
        assert all("(#" not in payload[key] for key in ("subject", "body", "html"))


def test_an_equal_name_in_another_workspace_leaves_the_entire_message_unchanged(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
) -> None:
    system, plant, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    alone = prepared_message(delivery.pk)
    other = second_workspace(system, name=system.tenant.name)
    Membership.objects.create(tenant=other.tenant, user=system.member)
    Plant.objects.create(region=other.region, name=plant.name)
    together = prepared_message(delivery.pk)
    assert together == alone
    _assert_mail_names(alone, plant="Electrical plant", subject="Electrical plant")


def test_the_record_behind_a_settled_forecast_leaves_the_entire_message_unchanged(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
) -> None:
    _system, _plant, delivery, facts = method_email
    row = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    before = prepared_message(delivery.pk)
    stored_again(row, version="open-blend-v5", diagnostics={"method": {"record_days": 20}})
    assert prepared_message(delivery.pk) == before
    assert json.loads(before)["attachment_base64"]


def test_a_binned_plant_cannot_make_an_active_name_ambiguous(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
) -> None:
    system, plant, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    other = sibling_plant(system)
    distinct = prepared_message(delivery.pk)
    Plant.objects.filter(pk=other.pk).update(name=plant.name)
    trash_region(Member(system.member), system.tenant.pk, other.region_id)
    after_deletion = prepared_message(delivery.pk)
    assert after_deletion == distinct
    _assert_mail_names(distinct, plant="Electrical plant", subject="Electrical plant")


@pytest.mark.parametrize(
    ("first", "second", "full_second", "shown_first", "shown_second"),
    [
        ("East Park", "EAST\u202e  PARK", "EAST PARK", "East Park", "EAST PARK"),
        (
            "A" * 27 + " North",
            "A" * 27 + " South",
            "A" * 27 + " South",
            "A" * 27 + "…",
            "A" * 27 + "…",
        ),
    ],
    ids=["cleaned", "truncated"],
)
def test_both_plants_with_the_same_subject_label_show_their_own_number(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    first: str,
    second: str,
    full_second: str,
    shown_first: str,
    shown_second: str,
) -> None:
    system, plant, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    other = sibling_plant(system)
    Plant.objects.filter(pk=plant.pk).update(name=first)
    Plant.objects.filter(pk=other.pk).update(name=second)
    schedule = save_forecast_schedule(replace(system, region=other.region), ["second@example.com"])
    other_delivery = queue_forecast_slot(schedule, 0)
    for item, full, short, forecast in (
        (delivery, first, shown_first, True),
        (other_delivery, full_second, shown_second, False),
    ):
        number = f" (#{item.schedule.region_id})"
        _assert_mail_names(
            prepared_message(item.pk),
            plant=full + number,
            subject=short + number,
            forecast=forecast,
        )
        plain, _ = build_unavailable_message(item, SLOT)
        assert plain.subject == f"{short}{number}: no forecast for Wed 11 Nov · Tenant"
        assert plain.body.splitlines()[:2] == [full + number, "Workspace: Tenant"]


def test_report_uses_the_pinned_issue_and_outage_without_external_work(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    outage = incident(system, plant, SLOT - timedelta(hours=2), None)
    sources = (RequestAttempt, CollectionJob, ForecastSnapshot)
    counts = [model.objects.count() for model in sources]

    context = compose(delivery, SLOT).context
    tomorrow = cast(list[dict[str, Any]], context["days"])[1]

    assert context["plant_id"] == plant.pk
    assert "configuration_id" not in context
    assert tomorrow["issue_id"] == selected.pk
    assert tomorrow["normal"]["energy_mwh"] == 100
    assert tomorrow["outage"]["energy_mwh"] == 0
    assert tomorrow["outage_status"] == "estimated"
    assert tomorrow["incident_revision_ids"] == [outage.revisions.get().pk]
    assert len(tomorrow["normal"]["intervals"]) == 24
    assert [model.objects.count() for model in sources] == counts


def test_report_holds_incidents_recorded_by_its_composition_moment(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    composed = SLOT + timedelta(minutes=2)
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=1))
    known = incident(system, plant, SLOT - timedelta(minutes=15), None)
    monkeypatch.setattr(timezone, "now", lambda: composed + timedelta(minutes=1))
    incident(system, plant, SLOT - timedelta(hours=1), SLOT - timedelta(minutes=30))
    issue(facts, TODAY, SLOT - timedelta(hours=24), 80)
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)

    context = compose(delivery, composed).context
    today, tomorrow = cast(list[dict[str, Any]], context["days"])

    assert tomorrow["issue_id"] == selected.pk
    assert tomorrow["normal"]["energy_mwh"] == 100
    assert tomorrow["outage"] is not None
    known_revision = [known.revisions.get().pk]
    assert tomorrow["incident_revision_ids"] == known_revision
    assert today["incident_revision_ids"] == known_revision


def test_a_calculation_defect_is_not_left_out_as_an_unavailable_day(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)

    def defect(*args: object, **kwargs: object) -> None:
        raise KeyError("energy_mwh")

    monkeypatch.setattr("pyracast.plants.method_outlook.incident_scenario", defect)
    with pytest.raises(KeyError, match="energy_mwh"):
        compose(delivery, SLOT)


def test_unknown_reported_outage_keeps_normal_estimate_and_missing_scenario(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    incident(system, plant, SLOT - timedelta(hours=1), None, effect="unknown")
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    tomorrow = compose(delivery, SLOT).context["days"]
    tomorrow = cast(list[dict[str, Any]], tomorrow)[1]
    assert tomorrow["normal"]["energy_mwh"] == 100
    assert tomorrow["outage_status"] == "unknown_impact"
    assert tomorrow["outage"]["daylight"]["energy_mwh"] is None
    assert all(row["energy_mwh"] is None for row in tomorrow["outage"]["intervals"])


def test_frozen_report_survives_later_input_changes_and_retry(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, plant, delivery, facts = method_email
    first = issue(facts, TOMORROW, SLOT - timedelta(hours=2), 50)
    prepare_without_wait(delivery, SLOT)
    assert delivery.prepared_message is not None
    original = delivery.prepared_message["report_context"]
    Plant.objects.filter(pk=plant.pk).update(name="Later name")
    assert plant.current_configuration_id is not None
    set_plant_inverter(plant, 260)
    prepared = delivery.prepared_message
    prepare_without_wait(delivery, SLOT + timedelta(minutes=3))
    assert delivery.prepared_message == prepared
    assert delivery.method_issue_id == first.pk
    assert cast(dict[str, Any], original)["plant_name"] == "Electrical plant"
    assert system.region.revision == delivery.region_revision

    # A newer live MethodIssue replaces an unsent freeze with the current figure.
    newer = issue(facts, TOMORROW, SLOT, 75)
    prepare_without_wait(delivery, SLOT + timedelta(minutes=4))
    assert delivery.method_issue_id == newer.pk
    assert delivery.prepared_message is not None
    rebuilt_days = cast(list[dict[str, Any]], delivery.prepared_message["report_context"]["days"])
    assert rebuilt_days[1]["normal"]["energy_mwh"] == 150.0


def empty(values: list[Any]) -> bool:
    return all(value is None for value in values)


def test_the_sent_workbook_lists_all_of_tomorrow_and_todays_daylight_under_the_totals(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, _, delivery, facts = method_email
    issue(facts, TODAY, SLOT - timedelta(days=1), 55)
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 75)
    prepare_without_wait(delivery, SLOT)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    (message,) = mail.outbox
    book = load_workbook(BytesIO(cast(bytes, message.attachments[0][1])))
    (sheet,) = book.worksheets
    cells = [[cell.value for cell in row] for row in sheet.iter_rows()]
    heading = next(row for row, values in enumerate(cells) if values[0] == "Hourly values")
    zone = ZoneInfo(system.binding.timezone)
    today = SLOT.astimezone(zone).date()
    tomorrow = today + timedelta(days=1)
    totals = {row[0].date(): row[2] for row in cells[:heading] if isinstance(row[0], datetime)}
    hours: dict[date, list[tuple[datetime, datetime, float]]] = {today: [], tomorrow: []}
    header = ["From", "To", "Forecast (MWh)"]
    day = None
    for row_number, row in enumerate(cells[heading + 1 :], start=heading + 2):
        start, end, value, *_ = row
        number_format = sheet.cell(row_number, 1).number_format
        if empty(row) or row == header or '"Forecast data: "' in number_format:
            continue
        if isinstance(start, datetime) and start.time() == time() and empty(row[1:]):
            day = start.date()
            continue
        assert isinstance(start, datetime), row
        assert isinstance(end, datetime), row
        assert isinstance(value, int | float), row
        assert day is not None
        hours[day].append((start, end, value))
    assert hours[today]
    assert hours[tomorrow]
    assert sum(value for *_, value in hours[tomorrow]) == pytest.approx(totals[tomorrow], abs=0.005)
    for day, rows in hours.items():
        sunrise = datetime.combine(day, time(9))
        sunset = datetime.combine(day, time(11))
        assert rows == sorted(rows)
        if day == tomorrow:
            assert len(rows) == 24
            assert all(value == 0 for start, _, value in rows if not sunrise <= start < sunset)
            continue
        for start, end, _ in rows:
            assert start < end
            assert start < sunset
            assert end > sunrise


def test_mail_composition_falls_back_from_15_to_60_and_freezes_interval(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    stable_workbook: None,
) -> None:
    from pyracast.notifications.mail import render_message
    from pyracast.notifications.models import PreparedMessageKind
    from pyracast.notifications.presentation import present_report
    from pyracast.notifications.reminder_slot import published_days
    from pyracast.notifications.report_data import report_context
    from tests.support.invariants import stored_again

    system, plant, delivery, facts = method_email
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    assert selected.payloads is not None
    selected.payloads["60"]["resolution_minutes"] = 60
    stored_again(selected, payloads={"60": selected.payloads["60"]})
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    incident(system, plant, SLOT - timedelta(hours=2), None)
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    plant.refresh_from_db()

    prepared_60 = compose(delivery, SLOT, resolution_minutes=60)
    prepared_15 = compose(delivery, SLOT, resolution_minutes=15)
    assert prepared_60.context["resolution_minutes"] == 60
    assert prepared_15.context["resolution_minutes"] == 15
    tomorrow_15 = cast(list[dict[str, Any]], prepared_15.context["days"])[1]
    assert tomorrow_15["normal"]["resolution_minutes"] == 60
    assert tomorrow_15["outage"]["resolution_minutes"] == 60
    assert len(tomorrow_15["normal"]["intervals"]) == 24
    assert len(tomorrow_15["outage"]["intervals"]) == 24

    days = published_days(delivery, plant.pk, SLOT)
    ctx_15 = report_context(delivery, days, plant=plant, known_at=SLOT, resolution_minutes=15)
    assert ctx_15 == prepared_15.context

    report = present_report(prepared_15.context, prepared_at=SLOT, stale=False)
    assert report.resolution_minutes == 15
    assert report.days[1].resolution_minutes == 60

    msg_60 = render_message(
        delivery,
        prepared_60.context,
        prepared_at=SLOT,
        stale=prepared_60.kind == PreparedMessageKind.SAVED_COMPLETE,
    )
    msg_15 = render_message(
        delivery,
        prepared_15.context,
        prepared_at=SLOT,
        stale=prepared_15.kind == PreparedMessageKind.SAVED_COMPLETE,
    )
    assert msg_15.subject == msg_60.subject
    assert msg_15.body == msg_60.body
    assert msg_15.alternatives == msg_60.alternatives
    assert msg_15.attachments == msg_60.attachments


def test_mail_report_serves_quarter_intervals_and_decodes_legacy_context(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    from copy import deepcopy

    from pyracast.irradiance import local_day_bounds
    from pyracast.notifications.presentation import present_report
    from pyracast.notifications.reminder_slot import published_days
    from pyracast.notifications.report_data import report_context
    from pyracast.notifications.workbook import build_workbook
    from tests.support.invariants import stored_again

    _, plant, delivery, facts = method_email
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    assert selected.payloads is not None
    hourly = deepcopy(selected.payloads["60"])
    hourly["resolution_minutes"] = 60
    start, end = local_day_bounds(TOMORROW, "Europe/Istanbul")
    daylight_start = start + timedelta(hours=9)
    daylight_end = daylight_start + timedelta(hours=2)
    step = timedelta(minutes=15)
    quarter_rows = []
    cursor = start
    while cursor < end:
        stop = cursor + step
        energy = 12.5 if daylight_start <= cursor < daylight_end else 0.0
        quarter_rows.append(
            {
                "start": cursor.isoformat(),
                "end": stop.isoformat(),
                "energy_mwh": energy,
                "complete": True,
            }
        )
        cursor = stop
    quarter_payload = deepcopy(hourly)
    quarter_payload["start"] = start.isoformat()
    quarter_payload["end"] = end.isoformat()
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = quarter_rows
    stored_again(selected, payloads={"15": quarter_payload, "60": hourly})

    days = published_days(delivery, plant.pk, SLOT)
    ctx_15 = report_context(delivery, days, plant=plant, known_at=SLOT, resolution_minutes=15)
    report = present_report(ctx_15, prepared_at=SLOT, stale=False)
    assert report.resolution_minutes == 15
    assert report.days[1].resolution_minutes == 15
    assert len(report.days[1].intervals) == 2
    assert len(report.days[1].quarter_intervals) == 8

    book = load_workbook(BytesIO(build_workbook(report)))
    (sheet,) = book.worksheets
    cells = [[cell.value for cell in row] for row in sheet.iter_rows()]
    heading = next(row for row, values in enumerate(cells) if values[0] == "15-minute values")
    quarter_data_rows = [
        row
        for row in cells[heading + 1 :]
        if isinstance(row[0], datetime) and isinstance(row[1], datetime) and row[1] - row[0] == step
    ]
    assert len(quarter_data_rows) == 8

    for invalid in (30, True):
        with pytest.raises(ValueError, match="15 or 60"):
            compose(delivery, SLOT, plant=plant, resolution_minutes=invalid)
        with pytest.raises(ValueError, match="15 or 60"):
            report_context(delivery, days, plant=plant, known_at=SLOT, resolution_minutes=invalid)


def test_report_context_15m_outage_uses_asymmetric_quarter_powers(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from copy import deepcopy

    from pyracast.irradiance import local_day_bounds
    from pyracast.notifications.reminder_slot import published_days
    from pyracast.notifications.report_data import report_context
    from tests.support.invariants import stored_again

    system, plant, delivery, facts = method_email
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 8.0)
    assert selected.payloads is not None
    hourly = deepcopy(selected.payloads["60"])
    start, end = local_day_bounds(TOMORROW, "Europe/Istanbul")
    asymmetric_mw = (2.0, 6.0, 10.0, 14.0)
    step = timedelta(minutes=15)
    quarter_rows = []
    cursor = start
    while cursor < end:
        stop = cursor + step
        hour_offset = int((cursor - start).total_seconds() // 3600)
        q_idx = int(((cursor - start).total_seconds() % 3600) // 900)
        power = asymmetric_mw[q_idx] if hour_offset in (9, 10) else 0.0
        energy = power * 0.25
        quarter_rows.append(
            {
                "start": cursor.isoformat(),
                "end": stop.isoformat(),
                "mean_power_mw": power,
                "energy_mwh": energy,
                "partial_energy_mwh": energy,
                "coverage_fraction": 1.0,
                "complete": True,
            }
        )
        cursor = stop
    quarter_payload = deepcopy(hourly)
    quarter_payload["start"] = start.isoformat()
    quarter_payload["end"] = end.isoformat()
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = quarter_rows
    stored_again(selected, payloads={"15": quarter_payload, "60": hourly})

    # Full stop covering [09:00, 09:35) local -> +5 min into Q3 of hour 9.
    stop_start = start + timedelta(hours=9)
    stop_end = start + timedelta(hours=9, minutes=35)
    known_at = end
    monkeypatch.setattr(timezone, "now", lambda: known_at - timedelta(minutes=1))
    incident(system, plant, stop_start, stop_end)

    days = published_days(delivery, plant.pk, known_at)
    ctx_15 = report_context(delivery, days, plant=plant, known_at=known_at, resolution_minutes=15)
    tomorrow = cast(list[dict[str, Any]], ctx_15["days"])[1]
    outage = tomorrow["outage"]
    assert outage is not None
    assert outage["resolution_minutes"] == 15
    q3 = outage["intervals"][4 * 9 + 2]
    q4 = outage["intervals"][4 * 9 + 3]
    assert q3["energy_mwh"] == pytest.approx((10.0 / 15.0) * (10.0 * 0.25), rel=0, abs=1e-12)
    assert q4["energy_mwh"] == pytest.approx(14.0 * 0.25, rel=0, abs=1e-12)
    assert "uniform_mean_proration" not in outage["quality_flags"]


@pytest.mark.parametrize(
    ("effect", "start_min", "end_min", "expected_complete", "expected_daylight_mwh"),
    [
        ("plant_stopped", 20, None, True, 0.0),
        ("unknown", 0, 20, True, 8.0),
    ],
    ids=["pre_sunrise_mid_hour_stop", "pre_sunrise_unknown_effect"],
)
def test_report_context_60m_preserves_twilight_mid_hour_incident_daylight_windows(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    effect: str,
    start_min: int,
    end_min: int | None,
    expected_complete: bool,
    expected_daylight_mwh: float,
) -> None:
    from copy import deepcopy

    from pyracast.irradiance import local_day_bounds
    from pyracast.notifications.reminder_slot import published_days
    from pyracast.notifications.report_data import report_context
    from pyracast.plants.numerics import PowerInterval, forecast
    from pyracast.solar import Daylight
    from tests.support.invariants import stored_again

    system, plant, delivery, facts = method_email
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 12.0)
    assert selected.payloads is not None
    start, end = local_day_bounds(TOMORROW, "Europe/Istanbul")

    # Sunrise falls mid-hour inside hour 7 at 07:35 local, with hour 7 carrying 12.0 MW.
    sunrise = start + timedelta(hours=7, minutes=35)
    sunset = start + timedelta(hours=17, minutes=35)
    daylight = Daylight(((sunrise, sunset),), sunrise, sunset, "normal")
    hourly_steps = tuple(
        PowerInterval(
            start + timedelta(hours=h),
            start + timedelta(hours=h + 1),
            12.0 if h == 7 else 0.0,
        )
        for h in range(24)
    )
    normal_60 = forecast(
        hourly_steps,
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=100.0,
        daylight=daylight,
    )
    normal_60["provenance"] = deepcopy(selected.payloads["60"]["provenance"])
    normal_60["configuration"] = deepcopy(selected.payloads["60"]["configuration"])
    normal_60["quality_flags"] = []
    stored_again(
        selected,
        payloads={"60": normal_60},
        steps=[
            {
                "start": item.start.isoformat(),
                "end": item.end.isoformat(),
                "power_mw": item.power_mw,
                "source": "blend",
            }
            for item in hourly_steps
        ],
    )

    inc_start = start + timedelta(hours=7, minutes=start_min)
    inc_end = start + timedelta(hours=7, minutes=end_min) if end_min is not None else None
    known_at = inc_start + timedelta(minutes=5) if inc_end is None else end
    monkeypatch.setattr(timezone, "now", lambda: known_at - timedelta(minutes=1))
    incident(system, plant, inc_start, inc_end, effect=effect)

    days = published_days(delivery, plant.pk, known_at)
    ctx_60 = report_context(delivery, days, plant=plant, known_at=known_at, resolution_minutes=60)
    tomorrow = cast(list[dict[str, Any]], ctx_60["days"])[1]
    assert tomorrow["outage"] is not None
    assert tomorrow["outage"]["daylight"]["complete"] is expected_complete
    assert tomorrow["outage"]["daylight"]["energy_mwh"] == pytest.approx(
        expected_daylight_mwh, rel=0, abs=1e-12
    )
