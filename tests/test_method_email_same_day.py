from datetime import date, timedelta
from typing import Literal

import httpx
import pytest
from django.core import mail

from pyracast.forecast_method.contract import MethodOutput
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue as method_issue
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail import message_id
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import (
    Plant,
    PlantMethodFacts,
)
from tests.support.domain import System
from tests.support.late_morning import SEND
from tests.support.method_email import MORNING, TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_issues import (
    fake_version,
    for_days,
)
from tests.support.morning import GFS, REFERENCE, TICK, WINDOW, Morning, is_gate, weather
from tests.support.morning import morning as morning
from tests.support.notifications import attached_sheet

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


@pytest.mark.parametrize("same_day", ["issued", "failed", "missing"])
def test_the_email_uses_the_newest_available_today_and_anchors_its_kind_to_tomorrow(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    same_day: Literal["issued", "failed", "missing"],
) -> None:
    system, _, send, facts = method_email
    slot = MORNING
    start, _ = local_day_bounds(TODAY, system.region.timezone)
    cutoff = start + 7 * HOUR
    issue(facts, TODAY, slot - DAY, 55, cutoff_at=cutoff)
    previous = issue(facts, TODAY, slot - HOUR, 60, cutoff_at=cutoff)
    if same_day == "issued":
        previous = issue(facts, TODAY, slot, 65, cutoff_at=cutoff)
    elif same_day == "failed":
        issue(facts, TODAY, slot, 65, status="method_error", cutoff_at=cutoff)
    tomorrow = issue(facts, TOMORROW, slot, 75)

    assert process_notification(send.pk, send.scheduled_for)

    send.refresh_from_db()
    assert (send.status, send.forecast_kind, send.method_issue_id) == (
        "sent",
        "current",
        tomorrow.pk,
    )
    assert send.prepared_message is not None
    rows = send.prepared_message["report_context"]["days"]
    assert [row["issue_id"] for row in rows] == [previous.pk, tomorrow.pk]
    (message,) = mail.outbox
    assert "The forecast could not be updated." not in message.body


@pytest.mark.parametrize("failure", ["provider", "calculation"])
def test_the_email_keeps_a_tomorrow_issued_in_the_morning_window(
    morning: Morning,
    failure: str,
) -> None:
    today = REFERENCE.date()
    previous = issue(morning.facts, today, REFERENCE - DAY, 55)
    early = WINDOW[1]
    fake_version(morning.monkeypatch)
    compute = method_issue.forecast

    def calculate(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        if failure == "calculation" and inputs.target_days == (REFERENCE.date(),):
            raise ValueError("Calculation failed")
        return compute(calculation, prepared, asked)

    def provider(request: httpx.Request) -> httpx.Response:
        if is_gate(request, GFS):
            if failure == "provider" and morning.now >= early:
                return httpx.Response(429)
            return weather(request, missing=9)
        return weather(request)

    morning.transport(provider)
    morning.monkeypatch.setattr(method_issue, "forecast", calculate)
    morning.cycle(REFERENCE + TICK)
    tomorrow = morning.rows().get(target_date=REFERENCE.date() + DAY)
    morning.cycle(early + TICK)
    if failure == "calculation":
        job = morning.job()
        job.attempts = 4
        job.save(update_fields=("attempts",))
    for at in WINDOW[2:]:
        morning.cycle(at + TICK)
    morning.cycle(SEND)
    send = NotificationDelivery.objects.get(scheduled_for=SEND)
    assert process_notification(send.pk, SEND)
    send.refresh_from_db()
    assert (send.status, send.forecast_kind, send.method_issue_id) == (
        "sent",
        "current",
        tomorrow.pk,
    )
    assert send.prepared_message is not None
    first, second = send.prepared_message["report_context"]["days"]
    assert second["issue_id"] == tomorrow.pk
    assert tomorrow.payloads is not None
    assert second["normal"] == tomorrow.payloads["60"]
    saved = morning.rows().get(target_date=today, slot_at=REFERENCE)
    if failure == "calculation":
        assert saved.status == "method_error"
        assert first["issue_id"] == previous.pk
    else:
        assert saved.status == "issued"
        assert GFS not in saved.inputs["target_runs"]
        assert first["issue_id"] == saved.pk
    (message,) = mail.outbox
    assert message.extra_headers["Message-ID"] == message_id(send)
    assert "The forecast could not be updated." not in message.body
    sheet = attached_sheet(message)
    if failure == "calculation":
        assert sheet["C8"].value == 110
    assert sheet["C7"].value == pytest.approx(tomorrow.payloads["60"]["daylight"]["energy_mwh"])
