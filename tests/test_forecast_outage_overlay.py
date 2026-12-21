from base64 import b64decode
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from typing import Any

import pytest
from django.apps import apps
from django.conf import LazySettings
from openpyxl import load_workbook
from rest_framework.test import APIClient

from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.irradiance import local_day_bounds
from pyracast.notifications.mail import message_payload, render_message
from pyracast.notifications.models import (
    NotificationDelivery,
    PreparedMessageKind,
    ReminderSchedule,
)
from pyracast.notifications.preparation import compose
from pyracast.plants.models import MethodIssue
from tests.support.forecast_replay import HOUR, ReplayPlant
from tests.support.meter_periods import meter_source
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import (
    FACTS,
    VERSION,
    enroll,
    neutral_plant,
    recorded_access,
    sample_stages,
    weather_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)


def _june_daylight_method(inputs: MethodInput) -> MethodOutput:
    """Outputs positive MW across June Istanbul daylight (local hours 6..18, 03:00..15:00 UTC)."""
    days = []
    for day in inputs.target_days:
        used = tuple(
            member
            for member in Member
            if any(run.member == member and run.day == day for run in inputs.runs)
        )
        start, end = local_day_bounds(day, inputs.plant.timezone)
        count = (end - start) // HOUR
        issued = tuple(
            HourForecast(start + idx * HOUR, 50.0 if 6 <= idx < 18 else 0.0, "blend")
            for idx in range(count)
        )
        days.append(
            DayForecast(
                day,
                "issued",
                used,
                issued,
                DayDiagnostics(dict.fromkeys(used, 1.0), dict.fromkeys(used), 420, 400, 30),
                stages=sample_stages(len(issued)),
            )
        )
    return MethodOutput(VERSION, tuple(days))


def _setup_june_day(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    record_timely: bool,
    label: str,
    seed_weather: bool = False,
) -> tuple[ReplayPlant, date, datetime, datetime]:
    # 2027-06-15 Istanbul sunrise is ~02:31 UTC, so 03:00-04:30 UTC (06:00-07:30 local) is daylight.
    target = date(2027, 6, 15)
    slot = datetime(2027, 6, 15, 5, 40, tzinfo=UTC)
    stop_start = datetime(2027, 6, 15, 3, 0, tzinfo=UTC)
    stop_end = datetime(2027, 6, 15, 4, 30, tzinfo=UTC)

    system, plant = neutral_plant(monkeypatch, label=label)
    facts = enroll(system, plant, monkeypatch, rows=FACTS)
    configuration = plant.current_configuration
    assert configuration is not None
    connection = meter_source(plant, system.member, name=f"Meter {label}")
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    rp = ReplayPlant(system, plant, facts, configuration, connection, monkeypatch)
    rp.issue_with(_june_daylight_method)
    prev_slot = slot - timedelta(days=1)
    for offset in range(1, 5):
        day = target - timedelta(days=offset)
        rp.meters(
            day, kind="realtime_generation", value="20", collected_at=prev_slot - timedelta(hours=1)
        )
    if seed_weather:
        rp.named_runs(target, (Member.ICON_GLOBAL, Member.GFS), prev_slot - timedelta(hours=1))
        rp.named_runs(
            target + timedelta(days=1), (Member.ICON_GLOBAL, Member.GFS), slot - timedelta(hours=1)
        )

    rp.morning(prev_slot)
    if record_timely:
        rp.outage(stop_start, stop_end, recorded_at=datetime(2027, 6, 15, 5, 20, tzinfo=UTC))

    rp.morning(slot)
    rp.meters(
        target,
        kind="settlement_injection",
        value="15",
        collected_at=datetime(2027, 6, 16, 8, 0, tzinfo=UTC),
    )
    return rp, target, stop_start, stop_end


def _read_forecast(rp: ReplayPlant, day: date, at: datetime, **extra: str) -> dict[str, Any]:
    rp.at(at)
    client = APIClient()
    client.force_authenticate(user=rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/"
    )
    resp = client.get(url, {"date": day.isoformat(), **extra})
    assert resp.status_code == 200, resp.content
    return dict(resp.json())


def _read_comparison(rp: ReplayPlant, day: date, at: datetime) -> dict[str, Any]:
    rp.at(at)
    client = APIClient()
    client.force_authenticate(user=rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/performance/"
    )
    resp = client.get(url, {"start_date": day.isoformat(), "end_date": day.isoformat()})
    assert resp.status_code == 200, resp.content
    return dict(resp.json())


def _compose_mail_figures(
    rp: ReplayPlant, mail_time: datetime
) -> tuple[list[dict[str, Any]], list[list[object]]]:
    rp.at(mail_time)
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=rp.system.region,
        defaults={
            "enabled": True,
            "language": "en",
            "times": ["10:00"],
            "effective_from": mail_time - timedelta(days=1),
        },
    )
    delivery = NotificationDelivery.objects.create(
        region_revision=rp.system.binding.region_revision,
        schedule=schedule,
        language="en",
        scheduled_for=mail_time,
        available_at=mail_time,
        preparation_deadline=mail_time + timedelta(minutes=15),
    )
    prepared = compose(delivery, mail_time, plant=rp.plant)
    message = render_message(
        delivery,
        prepared.context,
        prepared_at=mail_time,
        stale=prepared.kind == PreparedMessageKind.SAVED_COMPLETE,
    )
    payload = message_payload(message)
    assert "attachment_base64" in payload
    wb = load_workbook(BytesIO(b64decode(payload["attachment_base64"])), data_only=True)
    sheet = wb.active
    assert sheet is not None
    rows: list[list[object]] = [[cell for cell in row] for row in sheet.iter_rows(values_only=True)]
    days_raw = prepared.context["days"]
    assert isinstance(days_raw, list)
    days_summary = [
        {
            "date": day["date"],
            "energy_mwh": day["normal"]["energy_mwh"] if day.get("normal") else None,
            "outage": day.get("outage"),
            "outage_status": day.get("outage_status"),
        }
        for day in days_raw
    ]
    return days_summary, rows


@pytest.mark.usefixtures("stable_workbook")
def test_timely_elapsed_full_stop_matches_late_full_stop_with_daylight_overlay_and_identical_mail(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    timely, target, stop_start, stop_end = _setup_june_day(
        monkeypatch, settings, record_timely=True, label="timely-overlay", seed_weather=True
    )
    late, _, _, _ = _setup_june_day(
        monkeypatch, settings, record_timely=False, label="late-overlay"
    )

    mail_time = datetime(2027, 6, 15, 5, 50, tzinfo=UTC)
    same_day_read = datetime(2027, 6, 15, 10, 0, tzinfo=UTC)
    next_day_read = datetime(2027, 6, 16, 10, 0, tzinfo=UTC)

    # Morning email for timely at 05:50 UTC must already apply the elapsed 03:00-04:30 UTC full
    # stop and match the same-day Forecast page, while late (no stop recorded yet) has no overlay.
    timely_days, timely_rows = _compose_mail_figures(timely, mail_time)
    late_days, late_rows = _compose_mail_figures(late, mail_time)
    assert timely_days[0]["energy_mwh"] == late_days[0]["energy_mwh"]
    assert timely_days[0]["outage"] is not None
    assert timely_days[0]["outage_status"] == "estimated"
    assert timely_days[0]["outage"]["energy_mwh"] < timely_days[0]["energy_mwh"]
    assert late_days[0]["outage"] is None
    assert late_days[0]["outage_status"] is None
    assert timely_rows[2:] != late_rows[2:]

    # Stored MethodIssue.outage_scenarios stays frozen None for the elapsed 03:00-04:30 stop.
    timely_issue = MethodIssue.objects.get(
        plant=timely.plant,
        target_date=target,
        slot_at=datetime(2027, 6, 15, 5, 40, tzinfo=UTC),
    )
    assert timely_issue.outage_scenarios is not None
    assert timely_issue.outage_scenarios["60"] is None

    # Record the late full outage the next morning.
    late.outage(stop_start, stop_end, recorded_at=datetime(2027, 6, 16, 9, 0, tzinfo=UTC))

    # Same-day read on timely fixture must match the morning mail's elapsed-stop overlay.
    same_day_timely = _read_forecast(timely, target, same_day_read)
    assert same_day_timely["outage_scenario"] is not None
    assert same_day_timely["outage_scenario"]["status"] == "estimated"
    assert (
        same_day_timely["outage_scenario"]["result"]["energy_mwh"]
        == timely_days[0]["outage"]["energy_mwh"]
        < same_day_timely["result"]["energy_mwh"]
    )

    # Next-day Forecast reads on timely and late must agree and show no as-issued link.
    next_timely = _read_forecast(timely, target, next_day_read)
    next_late = _read_forecast(late, target, next_day_read)
    for answer in (next_timely, next_late):
        assert answer["outage_scenario"] is not None
        assert answer["outage_scenario"]["status"] == "estimated"
        assert answer["outage_scenario"]["result"]["energy_mwh"] < answer["result"]["energy_mwh"]
        assert answer["forecast_update"]["as_issued_available"] is False
    assert (
        next_timely["outage_scenario"]["result"]["energy_mwh"]
        == next_late["outage_scenario"]["result"]["energy_mwh"]
    )

    # Next-day Comparison reads on both must exclude overlapped 03:00-04:30 UTC hours from scoring.
    comp_timely = _read_comparison(timely, target, next_day_read)
    comp_late = _read_comparison(late, target, next_day_read)
    for comp in (comp_timely, comp_late):
        [day] = comp["days"]
        stopped_hours = [
            h
            for h in day["hours"]
            if datetime.fromisoformat(h["start"]) < stop_end
            and datetime.fromisoformat(h["end"]) > stop_start
        ]
        assert stopped_hours
        for h in stopped_hours:
            assert h["outage"] is True
            assert h["scored"] is False
            assert h["forecast_error_mwh"] is None
        assert day["compared_intervals"] == len(day["hours"]) - len(stopped_hours)
    assert (
        comp_timely["days"][0]["forecast_error_average_mwh"]
        == comp_late["days"][0]["forecast_error_average_mwh"]
    )

    # No version written for full-stop overlay-only outages.
    try:
        version_model = apps.get_model("plants", "MethodIssueVersion")
    except LookupError:
        pass
    else:
        assert version_model.objects.count() == 0
