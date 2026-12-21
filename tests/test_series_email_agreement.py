import json
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.models import ForecastSeries, PublishedSeries
from tests.support.domain import NOW
from tests.support.method_email import prepared_message
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.notifications import member_set
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def hourly(rows: list[dict[str, Any]]) -> list[tuple[datetime, float]]:
    return [(datetime.fromisoformat(row["start"]), row["energy_mwh"]) for row in rows]


@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
@pytest.mark.parametrize(
    "starts_tomorrow", [False, True], ids=["no-record", "record-from-tomorrow"]
)
def test_both_morning_emails_and_customer_reads_agree_on_the_issued_day(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    stable_workbook: None,
    role: WorkspaceRole,
    starts_tomorrow: bool,
) -> None:
    system, plant = series_reads.system, series_reads.plant
    day = date(2026, 12, 2)
    offset = (day - local_day(0)).days
    zone = ZoneInfo(system.region.timezone)

    def clock(day_offset: int, hour: int, minute: int = 0) -> datetime:
        return datetime.combine(day + timedelta(days=day_offset), time(hour, minute), zone)

    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["operator@example.com"],
        times=["09:00", "10:00"],
        now=NOW,
    )
    series_reads.snapshot(offset)
    series_reads.snapshot(offset + 1)
    series_reads.meter(offset)
    series_reads.issue(offset, issued_at=clock(-1, 8, 50))
    today = series_reads.issue(offset, issued_at=clock(-1, 9, 50))
    tomorrow = [series_reads.issue(offset + 1, issued_at=clock(0, hour, 50)) for hour in (8, 9)]
    sends = (clock(0, 9), clock(0, 10))
    enqueue_due(sends[-1])
    if starts_tomorrow:
        PublishedSeries.objects.create(
            plant=plant,
            first_day=day + timedelta(days=1),
            series=ForecastSeries.OPEN_BLEND_V2,
            recorded_at=clock(-1, 15),
            actor=system.admin,
            reason="Select the published series",
        )
    actor = system.member
    if role == WorkspaceRole.VIEWER:
        actor = User.objects.create_user("viewer")
        Membership.objects.create(user=actor, tenant=system.tenant, role=role)

    assert today.payloads is not None
    issued_result = today.payloads["60"]
    expected = hourly(issued_result["intervals"])
    expected_total = issued_result["daylight"]["energy_mwh"]
    for send, next_issue in zip(sends, tomorrow, strict=True):
        delivery = NotificationDelivery.objects.get(schedule=schedule, scheduled_for=send)
        first, second = json.loads(prepared_message(delivery.pk, send))["report_context"]["days"]
        assert first["issue_id"] == today.pk
        assert hourly(first["normal"]["intervals"]) == expected
        assert first["normal"]["daylight"]["energy_mwh"] == expected_total
        assert second["issue_id"] == next_issue.pk
        assert next_issue.payloads is not None
        next_hours = hourly(next_issue.payloads["60"]["intervals"])
        assert hourly(second["normal"]["intervals"]) == next_hours

        with monkeypatch.context() as clock_at_send:
            clock_at_send.setattr(timezone, "now", lambda moment=send: moment)
            series_reads.client.force_login(actor)
            forecast = series_reads.forecast(offset)
            assert forecast["issue"] is not None, forecast
            assert datetime.fromisoformat(forecast["issue"]["slot_at"]) == today.slot_at
            assert hourly(forecast["result"]["intervals"]) == expected
            assert forecast["result"]["daylight"]["energy_mwh"] == expected_total
            saved = days_by_date(series_reads)[day.isoformat()]
            assert saved["issue"] == forecast["issue"]
            assert saved["total_mwh"] == expected_total
            assert [
                (datetime.fromisoformat(row["start"]), row["mwh"]) for row in saved["rows"]
            ] == expected
            next_forecast = series_reads.forecast(offset + 1)
            assert next_forecast["issue"] is not None, next_forecast
            assert datetime.fromisoformat(next_forecast["issue"]["slot_at"]) == next_issue.slot_at
            assert hourly(next_forecast["result"]["intervals"]) == next_hours

    monkeypatch.setattr(timezone, "now", lambda: clock(1, 10))
    (comparison,) = series_reads.compare(offset, offset)
    assert datetime.fromisoformat(comparison["forecast_slot_at"]) == today.slot_at
    assert comparison["reason"] is None
    assert comparison["compared_intervals"] == len(comparison["hours"]) > 0
    expected_by_start = dict(expected)
    for row in comparison["hours"]:
        assert row["forecast_energy_mwh"] == expected_by_start[datetime.fromisoformat(row["start"])]
    assert comparison["forecast_error_total_mwh"] == pytest.approx(
        sum(
            abs(row["forecast_energy_mwh"] - row["actual_energy_mwh"])
            for row in comparison["hours"]
        )
    )
