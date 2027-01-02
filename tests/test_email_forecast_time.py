from datetime import datetime, time, timedelta

import pytest
from django.core import mail

from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_email import MORNING, TODAY, TOMORROW, UPDATE_LEAD, issue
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
def test_email_and_workbook_put_tomorrow_first_and_label_only_the_saved_slot(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    language: str,
    today_label: str,
    tomorrow_label: str,
    data_label: str,
    hourly_label: str,
    updates: str,
) -> None:
    _, _, delivery, facts = method_email
    delivery.language = language
    delivery.save(update_fields=("language",))
    later = SLOT - UPDATE_LEAD
    earlier = later if updates == "shared" else later - timedelta(hours=1)
    issue(facts, TODAY, earlier, 50, delay=timedelta(minutes=3))
    if updates != "today-only":
        saved = MORNING - timedelta(days=1)
        issue(facts, TOMORROW, later, 60, delay=timedelta(minutes=2), reference=saved)

    assert process_notification(delivery.pk, SLOT)

    (message,) = mail.outbox
    delivery.refresh_from_db()
    assert delivery.prepared_message is not None
    for body in (message.body, delivery.prepared_message["html"]):
        assert data_label not in body
        assert "08:52" not in body
        assert "07:53" not in body
        if updates != "today-only":
            expected_stale = (
                "Showing the previous forecast."
                if language == "en"
                else "Önceki tahmin gösteriliyor."
            )
            if updates == "different":
                expected_stale = (
                    "Showing the previous forecast for tomorrow."
                    if language == "en"
                    else "Yar\u0131n için önceki tahmin gösteriliyor."
                )
            assert expected_stale in body
            assert "08:50" in body
        else:
            assert "07:50" not in body
        tomorrow = body.index(tomorrow_label)
        today = body.index(today_label, tomorrow)
        assert tomorrow < today

    if updates == "today-only":
        assert not message.attachments
        return
    sheet = attached_sheet(message)
    hourly = next(cell.row for cell in sheet["A"] if cell.value == hourly_label)
    times = [
        cell.value
        for cell in sheet["A"]
        if isinstance(cell.value, datetime) and f'"{data_label}: "' in cell.number_format
    ]
    assert times == []
    dates = [
        cell.value
        for cell in sheet["A"]
        if cell.row > hourly
        and cell.offset(column=1).value is None
        and cell.value in (datetime.combine(TODAY, time.min), datetime.combine(TOMORROW, time.min))
    ]
    assert dates == [datetime.combine(TOMORROW, time.min), datetime.combine(TODAY, time.min)]
