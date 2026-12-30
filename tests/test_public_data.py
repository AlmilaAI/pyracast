from io import BytesIO
from zipfile import ZipFile

import pytest

from pyracast.notifications.mail import build_message
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.serializers import projected
from tests.support.domain import NOW
from tests.support.method_email import TOMORROW, enroll_reminder, issue
from tests.support.method_email import fixed_stop_token as fixed_stop_token
from tests.support.notifications import SLOT, attached_sheet, configured, prepare_without_wait


def test_projection_applies_the_allowlist_to_each_tuple_item() -> None:
    assert projected(({"value": 1, "private": "hidden"}, {"value": 2}), {"value": None}) == [
        {"value": 1},
        {"value": 2},
    ]


def test_projection_keeps_a_stored_part_that_is_null() -> None:
    assert projected({"daylight": None}, {"daylight": {"status": None}}) == {"daylight": None}


@pytest.mark.django_db(transaction=True)
def test_saved_forecast_email_hides_the_provider_in_all_alternatives(
    fixed_stop_token: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    issue(enroll_reminder(system, monkeypatch), TOMORROW, NOW, 75)
    delivery = NotificationDelivery.objects.get(pk=enqueue_due(SLOT)[0])
    prepare_without_wait(delivery, delivery.scheduled_for)
    message = build_message(delivery)
    assert "solcast" not in message.body.casefold()
    assert "150.00 MWh" in message.body
    for alternative in message.alternatives:
        assert isinstance(alternative[0], str)
        assert "solcast" not in alternative[0].casefold()
    for attachment in message.attachments:
        assert isinstance(attachment, tuple)
        assert isinstance(attachment[1], bytes)
        with ZipFile(BytesIO(attachment[1])) as archive:
            for name in archive.namelist():
                raw = archive.read(name)
                if name.startswith("xl/media/"):
                    assert b"solcast" not in raw.lower()
                    continue
                content = raw.decode("utf-8").casefold()
                assert "solcast" not in content
    sheet = attached_sheet(message)
    assert sheet["A6"].value == "The forecast could not be updated. Last update: 9 Nov 2026, 16:00"
    assert sheet["C7"].value == "Forecast (MWh)"
    assert sheet["C8"].value == 150
