import base64
import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest
from django.utils import translation

from pyracast.notifications.rendering import ForecastMail, render_forecast
from pyracast.plants.display_units import display_units_for

BASELINE = Path(__file__).parent / "fixtures" / "method_issues" / "live_mail_bytes.json"
FIXED = dt.datetime(2026, 12, 5, 9, 0, tzinfo=dt.UTC)
START = dt.datetime(2026, 12, 5, 5, 0, tzinfo=dt.UTC)
PLANT_URL = "https://testserver/app/w/1/plants/1/forecast/"


def _payload(total: float, hours: list[float]) -> dict[str, object]:
    return {
        "intervals": [
            {
                "start": (START + dt.timedelta(hours=index)).isoformat(),
                "end": (START + dt.timedelta(hours=index + 1)).isoformat(),
                "energy_mwh": value,
                "partial_energy_mwh": value,
                "coverage_fraction": 1.0,
                "complete": True,
            }
            for index, value in enumerate(hours)
        ],
        "daylight": {
            "energy_mwh": total,
            "partial_energy_mwh": total,
            "coverage_fraction": 1.0,
            "windows": [
                {
                    "start": START.isoformat(),
                    "end": (START + dt.timedelta(hours=len(hours))).isoformat(),
                }
            ],
        },
    }


def _live_context(*, with_outage: bool) -> dict[str, object]:
    normal_today = _payload(412.345, [50.1234, 80.5678, 95.4321, 90.0, 60.2217, 36.0])
    normal_tomorrow = _payload(524.678, [61.2345, 92.3456, 100.0, 99.8765, 91.2214, 80.0])
    outage_tomorrow = (
        _payload(262.339, [0.0, 0.0, 100.0, 99.8765, 62.4625, 0.0]) if with_outage else None
    )
    return {
        "plant_id": 1,
        "tenant_id": 1,
        "region_id": 1,
        "workspace_name": "Delta",
        "show_plant_id": False,
        "plant_name": "Karapinar 100 MW",
        "timezone": "Europe/Istanbul",
        "days": [
            {
                "date": "2026-12-05",
                "slot_at": FIXED.isoformat(),
                "normal": normal_today,
                "outage": None,
                "outage_status": None,
            },
            {
                "date": "2026-12-06",
                "slot_at": FIXED.isoformat(),
                "normal": normal_tomorrow,
                "outage": outage_tomorrow,
                "outage_status": "estimated" if with_outage else None,
                "other": {"assumption": "no_outage", "result": normal_tomorrow}
                if with_outage
                else None,
            },
        ],
    }


@pytest.mark.parametrize("with_outage", [False, True], ids=["normal", "outage"])
@pytest.mark.parametrize("language", ["en", "tr"])
def test_live_plant_mail_and_xlsx_archive_bytes_match_baseline(
    with_outage: bool, language: str
) -> None:
    expected = json.loads(BASELINE.read_text(encoding="utf-8"))[
        f"{'outage' if with_outage else 'normal'}_{language}"
    ]
    with translation.override(language):
        rendered = render_forecast(
            prepared_at=FIXED,
            report_context=_live_context(with_outage=with_outage),
            stale=False,
            mail=ForecastMail(footer="Footer", plant_url=PLANT_URL),
        )
    actual_xlsx = base64.b64decode(rendered["attachment_base64"])
    expected_xlsx = base64.b64decode(expected["xlsx_base64"])
    assert rendered["subject"] == expected["subject"]
    assert rendered["body"] == expected["body"]
    assert rendered["html"] == expected["html"]
    assert rendered["attachment_name"] == expected["attachment_name"]
    assert hashlib.sha256(actual_xlsx).hexdigest() == expected["xlsx_sha256"]
    assert actual_xlsx == expected_xlsx


@pytest.mark.parametrize(
    ("field", "mutated"),
    [("summary_decimals", 0), ("hourly_decimals", 2)],
    ids=["total_format", "hourly_format"],
)
def test_live_plant_byte_check_detects_number_format_drift(field: str, mutated: int) -> None:
    expected_xlsx = base64.b64decode(
        json.loads(BASELINE.read_text(encoding="utf-8"))["normal_en"]["xlsx_base64"]
    )
    units: dict[str, object] = dict(display_units_for(100.0, "licensed").as_dict())
    units[field] = mutated
    context = {**_live_context(with_outage=False), "display_units": units}
    with translation.override("en"):
        rendered = render_forecast(
            prepared_at=FIXED,
            report_context=context,
            stale=False,
            mail=ForecastMail(footer="Footer", plant_url=PLANT_URL),
        )
    assert base64.b64decode(rendered["attachment_base64"]) != expected_xlsx


@pytest.mark.django_db(transaction=True)
def test_prepared_messages_keep_their_original_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.notifications.mail import build_message
    from tests.support.notification_report_data import report_delivery

    _, _, delivery = report_delivery(monkeypatch)
    for kind in ("plain", "xlsx"):
        payload = {"format": kind, "subject": "Old subject", "body": "Old body"}
        if kind == "xlsx":
            payload.update(
                html="<p>Old</p>", attachment_name="original.xlsx", attachment_base64="YWJj"
            )
        delivery.prepared_message = payload
        message = build_message(delivery)
        assert (message.subject, message.body) == ("Old subject", "Old body")
        if kind == "xlsx":
            assert message.alternatives[0][0] == "<p>Old</p>"
            assert message.attachments[0][:2] == ("original.xlsx", b"abc")
        else:
            assert not message.attachments
            assert not message.alternatives


@pytest.mark.django_db(transaction=True)
def test_plain_forecast_failure_names_the_workspace_and_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.terms import legal_url
    from pyracast.notifications.links import reminders_url
    from pyracast.notifications.reminder_notice import reminder_footer, unavailable_text
    from pyracast.notifications.stops import forecast_stop_url
    from tests.support.notification_report_data import report_delivery

    system, plant, delivery = report_delivery(monkeypatch)
    for language, workspace in (("en", "Workspace"), ("tr", "Çal\u0131şma alan\u0131")):
        delivery.language = language
        with translation.override(language):
            subject, body = unavailable_text(delivery, FIXED)
            assert subject.startswith(f"{plant.name}: ")
            assert subject.endswith(f" · {system.tenant.name}")
            assert "(#" not in subject + body
            assert body.splitlines()[:2] == [
                plant.name,
                f"{workspace}: {system.tenant.name}",
            ]
            assert f"{reminder_footer()}\n{reminders_url(delivery.schedule.region)}" in body
            assert legal_url("privacy", language) in body
            assert body.endswith(forecast_stop_url(delivery))


@pytest.mark.django_db(transaction=True)
def test_mail_prepared_before_release_sends_once_after_release_without_rebuilding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import BytesIO

    from django.core import mail
    from openpyxl import Workbook as OpenpyxlWorkbook

    from pyracast.notifications.jobs import process_notification
    from pyracast.notifications.models import NotificationDelivery
    from tests.support.method_email import TOMORROW, enroll_reminder, issue
    from tests.support.notifications import (
        LOCAL_MAIL,
        SLOT,
        configured,
        prepare_without_wait,
    )

    monkeypatch.setattr("django.conf.settings.MAILERS", LOCAL_MAIL)
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    issue(facts, TOMORROW, SLOT - dt.timedelta(hours=1), 50)
    from pyracast.notifications.scheduler import enqueue_due

    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, SLOT)
    assert delivery.prepared_message is not None

    # Replace frozen attachment bytes with a pre-release openpyxl workbook.
    legacy = OpenpyxlWorkbook()
    buf = BytesIO()
    legacy.save(buf)
    legacy_bytes = buf.getvalue()
    pre_release = {
        **delivery.prepared_message,
        "attachment_base64": base64.b64encode(legacy_bytes).decode("ascii"),
    }
    NotificationDelivery.objects.filter(pk=delivery.pk).update(prepared_message=pre_release)

    assert process_notification(delivery.pk, SLOT) is True
    assert process_notification(delivery.pk, SLOT) is False
    assert len(mail.outbox) == 1
    assert mail.outbox[0].attachments[0][1] == legacy_bytes
