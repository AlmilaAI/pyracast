from datetime import datetime, timedelta
from html import unescape
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.utils import translation

from pyracast.accounts.models import UserLanguagePreference
from pyracast.forecasts.models import RequestAttempt
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail import build_message
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from tests.support.domain import NOW
from tests.support.method_email import TODAY, TOMORROW, enroll_reminder, issue
from tests.support.notifications import (
    SLOT,
    attached_sheet,
    configured,
    prepare_without_wait,
    store,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("language", [None, "en", "tr"])
def test_schedule_pins_explicit_language_for_every_recipient_and_defaults_to_english(
    language: str | None,
) -> None:
    system, schedule = configured()
    recipient_user = User.objects.create(username="recipient", email="recipient@example.com")
    UserLanguagePreference.objects.create(user=recipient_user, language="tr")
    store(schedule, [recipient_user.email, "external@example.com"])
    if language is not None:
        schedule.language = language
    schedule.save()
    UserLanguagePreference.objects.create(
        user=system.member, language="tr" if language != "tr" else "en"
    )
    with translation.override("tr" if language != "tr" else "en"):
        ids = enqueue_due(SLOT)
    assert len(ids) == 1
    assert set(NotificationDelivery.objects.values_list("language", flat=True)) == {
        language or "en"
    }
    UserLanguagePreference.objects.update_or_create(
        user=system.member, defaults={"language": language or "en"}
    )
    schedule.language = "tr" if language != "tr" else "en"
    schedule.save(update_fields=["language"])
    queued_ids = enqueue_due(SLOT)
    assert sorted(queued_ids) == sorted(ids)
    assert set(NotificationDelivery.objects.values_list("language", flat=True)) == {
        language or "en"
    }


@pytest.mark.parametrize(
    ("language", "subject", "missing"),
    [
        (
            "en",
            "no forecast for Wed 11 Nov",
            "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again "
            "by 15:25.",
        ),
        (
            "tr",
            "11 Kas\u0131m Çarşamba tahmini haz\u0131rlanamad\u0131",
            "Yar\u0131n\u0131n tahmini henüz haz\u0131r değil. "
            "Haz\u0131r olursa en geç 15:25'te yeniden e-posta göndeririz.",
        ),
    ],
)
def test_missing_saved_data_is_reported_in_the_pinned_language_without_inventing_zero(
    language: str, subject: str, missing: str
) -> None:
    _system, schedule = configured()
    schedule.language = language
    schedule.save(update_fields=["language"])
    requests = RequestAttempt.objects.count()
    (delivery_id,) = enqueue_due(SLOT)
    delivered = process_notification(delivery_id, SLOT)
    assert delivered
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    assert message.subject == f"Site: {subject} · Tenant"
    assert missing in message.body
    assert missing in unescape(str(message.alternatives[0][0]))
    assert "kWh/m²" not in message.body
    assert not message.attachments
    assert message.extra_headers["Content-Language"] == language
    assert RequestAttempt.objects.count() == requests


def test_mail_rendering_restores_the_caller_language_and_preserves_typed_workbook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    issue(facts, TODAY, NOW, 50.125)
    issue(facts, TOMORROW, NOW, 75)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    delivery.language = "tr"
    with translation.override("en"):
        prepare_without_wait(delivery, SLOT)
        message = build_message(delivery)
        assert translation.get_language() == "en"
    assert "\u00fcretim tahmini" in message.body
    assert "Yar\u0131n · 11 Kas\u0131m 2026 \u00c7ar\u015famba: 150,00 MWh" in message.body
    sheet = attached_sheet(message)
    assert sheet.title == "Tahmin"
    assert sheet["A7"].value == datetime(2026, 11, 11)
    assert sheet["A7"].number_format == "dd.mm.yyyy"
    assert sheet["C7"].value == 150
    assert sheet["A8"].value == datetime(2026, 11, 10)
    assert isinstance(sheet["C8"].value, float)


def test_delivery_language_is_database_constrained() -> None:
    system, schedule = configured()
    with (
        pytest.raises(IntegrityError, match="notificationdelivery_language_chk"),
        transaction.atomic(),
    ):
        NotificationDelivery.objects.create(
            schedule=schedule,
            region_revision=system.binding.region_revision,
            language="de",
            scheduled_for=SLOT,
            preparation_deadline=SLOT,
            available_at=SLOT,
        )


@pytest.mark.parametrize("days", [1, 2])
def test_an_old_forecast_shows_its_localized_time_under_the_unavailable_sentence(
    monkeypatch: pytest.MonkeyPatch,
    days: int,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    selected = issue(facts, TOMORROW, NOW - timedelta(days=days), 50, delay=timedelta(minutes=2))
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    delivery.language = "tr"
    prepare_without_wait(delivery, SLOT)
    message = build_message(delivery)
    expected = f"Tahmin güncellenemedi. Son güncelleme: {9 - days} Kas\u0131m 2026, 16:00"
    assert expected in message.body
    assert (
        selected.slot_at.astimezone(ZoneInfo(system.region.timezone)).strftime("%H:%M") == "16:00"
    )
    sheet_values = [cell.value for cell in attached_sheet(message)["A"]]
    assert expected in sheet_values
