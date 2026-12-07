from datetime import datetime, time, timedelta

import pytest
from django.core import mail

from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_email import TODAY, TOMORROW, UPDATE_LEAD, issue, morning_sends
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT, attached_sheet

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("language", "today_label", "tomorrow_label", "data_label", "hourly_label"),
    [
        ("en", "Today", "Tomorrow", "Forecast data", "Hourly values"),
        ("tr", "Bugün", "Yar\u0131n", "Tahmin verisi", "Saatlik değerler"),
    ],
)
@pytest.mark.parametrize("updates", ["different", "shared", "today-only"])
def test_email_and_workbook_name_each_forecast_by_its_update_time(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    language: str,
    today_label: str,
    tomorrow_label: str,
    data_label: str,
    hourly_label: str,
    updates: str,
) -> None:
    system, _, delivery, facts = method_email
    morning_sends(system, delivery)
    delivery.language = language
    delivery.save(update_fields=("language",))
    later = SLOT - UPDATE_LEAD
    earlier = later if updates == "shared" else later - timedelta(hours=1)
    issue(facts, TODAY, earlier, 50, delay=timedelta(minutes=3))
    if updates != "today-only":
        issue(facts, TOMORROW, later, 60, delay=timedelta(minutes=2))

    assert process_notification(delivery.pk, SLOT)

    (message,) = mail.outbox
    delivery.refresh_from_db()
    assert delivery.prepared_message is not None
    if updates == "different":
        assert f"09:50 (UTC+3)\n\n{today_label} (" in message.body
    else:
        assert f"\n{today_label} (" in message.body
        assert f"\n\n{today_label} (" not in message.body
    for body in (message.body, delivery.prepared_message["html"]):
        assert body.count(f"{data_label}:") == (2 if updates == "different" else 1)
        assert "09:52" not in body
        assert "08:53" not in body
        if updates == "different":
            tomorrow = body.index(tomorrow_label)
            today = body.index(today_label, tomorrow)
            assert "09:50 (UTC+3)" in body[tomorrow:today]
            assert "08:50 (UTC+3)" in body[today:]
        else:
            clock = "09:50" if updates == "shared" else "08:50"
            assert f"{clock} (UTC+3)" in body

    sheet = attached_sheet(message)
    hourly = next(cell.row for cell in sheet["A"] if cell.value == hourly_label)
    times = [
        (cell.row, cell.value)
        for cell in sheet["A"]
        if isinstance(cell.value, datetime) and f'"{data_label}: "' in cell.number_format
    ]
    actual = [(row > hourly, value.strftime("%H:%M")) for row, value in times]
    if updates == "different":
        assert actual == [(True, "08:50"), (True, "09:50")]
        dates = [
            cell.row
            for cell in sheet["A"]
            if cell.row > hourly
            and cell.value
            in (datetime.combine(TODAY, time.min), datetime.combine(TOMORROW, time.min))
        ]
        assert dates[0] < times[0][0] < dates[1] < times[1][0]
    elif updates == "shared":
        assert actual == [(False, "09:50")]
        assert times[0][0] == 4
    else:
        assert [clock for _, clock in actual] == ["08:50"]
