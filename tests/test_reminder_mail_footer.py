from html import unescape

import pytest
from django.core.mail import EmailMultiAlternatives
from django.test import override_settings

from pyracast.accounts.authorization import Member
from pyracast.connections.models import ProviderAccount
from pyracast.notifications import jobs
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System, make_system
from tests.support.notification_transmission import replying
from tests.support.notifications import ABSENT_HEADERS, SLOT, member_set
from tests.support.provider_rows import with_provider_rows

pytestmark = pytest.mark.django_db(transaction=True)

KEPT_HEADERS = ("Auto-Submitted", "X-Auto-Response-Suppress", "Content-Language")
ORIGIN = "https://pyracast.example"
RECIPIENT = "reader@example.com"
FOOTERS = {
    "en": "The workspace administrators choose the send time, the updates and the recipients.",
    "tr": "Gönderim saatini, güncellemeleri ve al\u0131c\u0131lar\u0131 "
    "çal\u0131şma alan\u0131 yöneticileri belirler.",
}


@pytest.fixture(autouse=True)
def the_email_has_begun(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "record_too_short", lambda *_: False)


def delivery(language: str, system: System | None = None) -> NotificationDelivery:
    system = system or make_system(approved=True)
    system.tenant.name = "Footer workspace"
    system.tenant.save(update_fields=["name"])
    Plant.objects.create(region=system.region, name="Kayseri solar park")
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language=language,
        enabled=True,
        recipients=[RECIPIENT],
        now=NOW,
    )
    (delivery_id,) = enqueue_due(SLOT)
    return NotificationDelivery.objects.get(pk=delivery_id)


def sent(delivery: NotificationDelivery) -> EmailMultiAlternatives:
    with replying(lambda message: None) as messages:
        delivered = jobs.process_notification(delivery.pk, SLOT)
        assert delivered
    (message,) = messages
    assert isinstance(message, EmailMultiAlternatives)
    return message


def unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("The renderer cannot be used.")

    monkeypatch.setattr("pyracast.notifications.jobs.build_message", broken)


@override_settings(PYRACAST_PUBLIC_ORIGIN=ORIGIN)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_failure_notice_says_no_forecast_was_prepared_and_links_to_the_plant(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    unavailable(monkeypatch)
    reminder = delivery(language)

    message = sent(reminder)

    region = reminder.schedule.region
    subject, sentence, action = {
        "en": (
            "Kayseri solar park: no forecast for Wed 11 Nov",
            "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again "
            "by 15:25.",
            "Open plant in Pyracast:",
        ),
        "tr": (
            "Kayseri solar park: 11 Kas\u0131m Çarşamba tahmini henüz yok",
            "Yar\u0131n\u0131n tahmini henüz haz\u0131r değil. "
            "Haz\u0131r olursa en geç 15:25'te yeniden e-posta göndeririz.",
            "Santrali Pyracast'te aç:",
        ),
    }[language]
    assert message.subject == f"{subject} · Footer workspace"
    workspace = "Workspace" if language == "en" else "Çal\u0131şma alan\u0131"
    assert message.body.startswith(
        f"Kayseri solar park\n{workspace}: Footer workspace\n\n{sentence}\n\n{action}\n"
    )
    assert f"\n{ORIGIN}/app/w/{region.tenant_id}/plants/{region.pk}/forecast/\n" in message.body
    assert "Europe/Istanbul" not in message.body
    assert not message.alternatives
    assert not message.attachments


@pytest.mark.parametrize(
    ("kind", "language", "subject"),
    [
        (
            "forecast",
            "en",
            "Kayseri solar park: no forecast for Wed 11 Nov · Footer workspace",
        ),
        (
            "unavailable",
            "tr",
            "Kayseri solar park: 11 Kas\u0131m Çarşamba tahmini henüz yok · Footer workspace",
        ),
    ],
)
def test_a_mail_without_figures_names_the_day_and_no_clock(
    monkeypatch: pytest.MonkeyPatch, kind: str, language: str, subject: str
) -> None:
    if kind == "unavailable":
        unavailable(monkeypatch)
    reminder = delivery(language)

    message = sent(reminder)

    assert message.subject == subject
    assert not message.attachments
    assert "09:00" not in message.body


def test_the_subject_is_the_same_at_a_quota_of_one() -> None:
    system = with_provider_rows(make_system(approved=True))
    reminder = delivery("en", system)
    assert ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=1) == 1

    message = sent(reminder)

    assert message.subject == "Kayseri solar park: no forecast for Wed 11 Nov · Footer workspace"


@pytest.mark.parametrize("kind", ["forecast", "unavailable"])
@pytest.mark.parametrize("language", ["en", "tr"])
def test_every_reminder_mail_names_its_plant_workspace_and_who_manages_its_recipients(
    monkeypatch: pytest.MonkeyPatch, kind: str, language: str
) -> None:
    if kind == "unavailable":
        unavailable(monkeypatch)
    reminder = delivery(language)

    message = sent(reminder)

    region = reminder.schedule.region
    settings = f"/w/{region.tenant_id}/plants/{region.pk}/settings/?view=reminders"
    foot = str(message.body).rpartition("\n\n--\n")[2].splitlines()
    assert foot[0] == FOOTERS[language]
    assert foot[1].endswith(settings)
    if kind == "forecast":
        assert FOOTERS[language] in " ".join(unescape(str(message.alternatives[0][0])).split())
    assert {name: message.extra_headers[name] for name in KEPT_HEADERS} == {
        "Auto-Submitted": "auto-generated",
        "X-Auto-Response-Suppress": "OOF, AutoReply",
        "Content-Language": language,
    }
    wire = message.message()
    assert [name for name in ABSENT_HEADERS if wire[name] is not None] == []
    assert RECIPIENT not in str(message.body)
