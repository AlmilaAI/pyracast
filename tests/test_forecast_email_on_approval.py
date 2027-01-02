from dataclasses import replace
from datetime import date
from html import unescape
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings, settings
from django.core.mail import EmailMultiAlternatives
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    UserLanguagePreference,
    WorkspaceRole,
)
from pyracast.method_forecasts.readiness import (
    ForecastReason,
    ForecastReasonActor,
    ForecastWaitCode,
    ProductionDataRemedy,
)
from pyracast.notifications import event_messages
from pyracast.notifications.event_messages import compose_event_mail
from pyracast.notifications.first_schedule import start_forecast_email
from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
from pyracast.plants.models import LicenceKind, Plant, RegimeOrigin, SellerKind
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from pyracast.platform_admin import plant_review
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from tests.support.admin_setup import form_fields, submitted_plant
from tests.support.api import verified_admin
from tests.support.domain import System, make_system
from tests.support.notification_groups import member
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)

ORIGIN = "https://pyracast.example"
CREATOR = "creator@example.com"


def with_address(
    system: System, *, address: str = CREATOR, verified: bool = True, language: str = "en"
) -> System:
    system.member.email = address
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(user=system.member, email=address, verified=verified, primary=True)
    UserLanguagePreference.objects.create(user=system.member, language=language)
    return system


def registered(*, address: str = CREATOR, verified: bool = True, language: str = "tr") -> System:
    system = make_system()
    submitted_plant(system)
    return with_address(system, address=address, verified=verified, language=language)


def approve(
    system: System, client: Client | None = None, entered: dict[str, str] | None = None
) -> int:
    client = client or verified_admin()[0]
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    seen = form_fields(client.get(url).content, "approve")
    return client.post(url, {**seen, **(entered or {}), "action": "approve"}).status_code


def decide(system: System, client: Client, action: str) -> None:
    system.region.refresh_from_db()
    client.post(
        reverse("admin:workspace_decision", args=(system.region.pk,)),
        {
            "expected_revision": system.region.revision,
            "expected_status": system.region.status,
            "action": action,
            "decision_reason": "The capacity is unclear.",
        },
    )


def status(system: System) -> str:
    system.region.refresh_from_db()
    return system.region.status


def test_the_first_approval_switches_the_email_on_for_the_person_who_added_the_plant() -> None:
    system = registered()

    assert approve(system) == 302

    schedule = ReminderSchedule.objects.get()
    assert schedule.region_id == system.region.pk
    assert (schedule.enabled, schedule.hide_recipients, schedule.include_workspace_members) == (
        True,
        True,
        False,
    )
    assert (schedule.language, schedule.configured_by_id, schedule.revision) == ("tr", None, 1)
    assert list(ReminderRecipient.objects.values_list("address", flat=True)) == [CREATOR]
    event = AuditEvent.objects.get(action=AuditAction.REMINDER_SCHEDULE_UPDATED)
    assert event.region_id == system.region.pk


def registered_in_a_support_visit(*, language: str = "tr") -> System:
    """Our operator adds the plant for the company: no member of it is the creator."""
    system = with_address(make_system(), language=language)
    client, visit = operator_in_visit(system.tenant)
    editing_on(client, visit)
    added = client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {
            "name": "Added for them",
            "latitude": 39.0,
            "longitude": 33.0,
            "mount_card": "ground_fixed",
            "direction": "south",
            "licence_choice": "licensed",
            "seller": "self",
            "dc_capacity_mw": 12.0,
            "permitted_power_mw": 10.0,
            "production_start": "2025-10-01",
            "site_equipment": "none",
        },
        content_type="application/json",
        headers=support_headers(client, visit),
    )
    assert added.status_code == 201, added.content
    return replace(system, region=Region.objects.get(pk=added.json()["id"]))


DOCUMENT = {"checked_document-kind": "epdk_licence", "checked_document-reference": "EU/1"}


NOBODY = "No forecast email will start."


def approval_page(system: System) -> str:
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    response = verified_admin()[0].get(url, headers={"Accept-Language": "en"})
    return unescape(response.content.decode())


def test_a_plant_we_added_for_the_company_mails_its_administrator() -> None:
    system = registered_in_a_support_visit()

    assert approve(system, entered=DOCUMENT) == 302

    schedule = ReminderSchedule.objects.get(region=system.region)
    assert (schedule.enabled, schedule.language) == (True, "tr")
    assert list(ReminderRecipient.objects.values_list("address", flat=True)) == [CREATOR]


def test_a_plant_our_office_added_mails_the_administrator_it_was_handed_to(
    settings: LazySettings,
) -> None:
    settings.DEFAULT_FROM_EMAIL = "Pyracast <noreply@office.example>"
    system = registered(address="info@office.example")
    Membership.objects.filter(user=system.member).update(role=WorkspaceRole.VIEWER)
    firm = member(system, "firm@example.com")
    Membership.objects.filter(user=firm).update(role=WorkspaceRole.ADMIN)

    assert approve(system, entered=DOCUMENT) == 302

    assert list(ReminderRecipient.objects.values_list("address", flat=True)) == [firm.email]


@pytest.mark.parametrize("case", ["no_administrator", "ours", "unverified"])
def test_a_plant_we_added_mails_nobody_and_the_card_says_so(
    case: str, settings: LazySettings
) -> None:
    system = registered_in_a_support_visit()
    if case == "no_administrator":
        Membership.objects.filter(tenant=system.tenant).delete()
    if case == "ours":
        settings.DEFAULT_FROM_EMAIL = "Pyracast <noreply@example.com>"
    if case == "unverified":
        EmailAddress.objects.filter(user=system.member).update(verified=False)

    assert NOBODY in approval_page(system)
    assert approve(system, entered=DOCUMENT) == 302

    assert status(system) == RegionStatus.APPROVED
    assert not ReminderSchedule.objects.exists()


def test_the_card_promises_nothing_extra_where_somebody_gets_the_email() -> None:
    assert NOBODY not in approval_page(registered_in_a_support_visit())


@pytest.mark.parametrize(("added_by_us", "reader"), [(True, "administrator"), (False, "creator")])
def test_the_screen_before_approval_names_who_the_email_starts_for(
    added_by_us: bool, reader: str
) -> None:
    system = registered_in_a_support_visit() if added_by_us else registered()
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"

    assert client.get(url).json()["first_email_to"] == reader
    Membership.objects.filter(tenant=system.tenant).update(role=WorkspaceRole.VIEWER)
    assert client.get(url).json()["first_email_to"] == (None if added_by_us else reader)


def test_a_second_approval_does_not_switch_the_email_on_again() -> None:
    system = registered()
    client, _ = verified_admin()
    approve(system, client)
    ReminderSchedule.objects.all().delete()
    decide(system, client, "suspend")

    assert approve(system, client) == 302

    assert status(system) == RegionStatus.APPROVED
    assert not ReminderSchedule.objects.exists()


def test_a_saved_schedule_stays_as_it_is() -> None:
    system = registered()
    saved = ReminderSchedule.objects.create(
        region=system.region,
        configured_by=system.member,
        enabled=False,
        language="en",
        effective_from=timezone.now(),
    )
    before = ReminderSchedule.objects.values().get(pk=saved.pk)

    assert approve(system) == 302

    assert ReminderSchedule.objects.values().get() == before
    assert not ReminderRecipient.objects.exists()


@pytest.mark.parametrize("case", ["departed", "unverified", "inactive", "not_plain"])
def test_nobody_else_receives_the_email_when_its_creator_cannot(case: str) -> None:
    system = registered(
        address="g\u00fcne\u015f@example.com" if case == "not_plain" else CREATOR,
        verified=case != "unverified",
    )
    if case == "departed":
        Membership.objects.filter(user=system.member).delete()
    if case == "inactive":
        system.member.is_active = False
        system.member.save(update_fields=["is_active"])

    assert approve(system) == 302

    assert status(system) == RegionStatus.APPROVED
    assert not ReminderSchedule.objects.exists()


def test_a_failed_approval_leaves_no_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    system = registered()

    def fail_after(*args: Any) -> None:
        start_forecast_email(*args)
        assert ReminderSchedule.objects.exists()
        raise RuntimeError

    monkeypatch.setattr(plant_review, "start_forecast_email", fail_after)
    with pytest.raises(RuntimeError):
        approve(system)

    assert status(system) == RegionStatus.PENDING
    assert not ReminderSchedule.objects.exists()


def test_a_save_and_preview_before_the_first_approval_are_refused_and_store_nothing() -> None:
    system = registered()
    client = Client()
    client.force_login(system.member)
    reminders_url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    preview_url = f"{reminders_url}preview/"

    before = client.get(reminders_url)
    assert before.status_code == 200
    assert before.json()["awaits_first_approval"] is True

    body = {
        "enabled": False,
        "include_workspace_members": False,
        "hide_recipients": True,
        "language": "tr",
        "recipients": [],
        "expected_revision": before.json()["revision"],
        "expected_member_set": before.json()["member_set"],
    }
    saved = client.put(reminders_url, body, content_type="application/json")
    previewed = client.post(preview_url, body, content_type="application/json")

    assert (saved.status_code, saved.json()["code"]) == (400, "plant_not_approved")
    assert (previewed.status_code, previewed.json()["code"]) == (400, "plant_not_approved")
    assert not ReminderSchedule.objects.exists()

    assert approve(system) == 302
    schedule = ReminderSchedule.objects.get(region=system.region)
    assert schedule.enabled is True
    assert list(ReminderRecipient.objects.values_list("address", flat=True)) == [CREATOR]
    assert client.get(reminders_url).json()["awaits_first_approval"] is False


def test_a_plant_approved_once_and_pending_again_can_still_save_its_schedule() -> None:
    system = registered()
    admin_client, _ = verified_admin()
    assert approve(system, admin_client) == 302
    system.region.refresh_from_db()
    system.region.status = RegionStatus.PENDING
    system.region.save(update_fields=["status"])

    client = Client()
    client.force_login(system.member)
    reminders_url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    before = client.get(reminders_url).json()
    assert before["awaits_first_approval"] is False

    body = {
        "enabled": False,
        "include_workspace_members": False,
        "hide_recipients": True,
        "language": "en",
        "recipients": [CREATOR],
        "expected_revision": before["revision"],
        "expected_member_set": before["member_set"],
    }
    previewed = client.post(f"{reminders_url}preview/", body, content_type="application/json")
    saved = client.put(reminders_url, body, content_type="application/json")

    assert previewed.status_code == 200
    assert saved.status_code == 200
    assert saved.json()["enabled"] is False
    assert saved.json()["awaits_first_approval"] is False


ASKED = ForecastReasonActor.WORKSPACE_ADMIN
DETAILS_PAGE = "settings/?view=configuration"
CODE_PAGE = f"{DETAILS_PAGE}#plant-code"
EMAIL_PAGE = "settings/?view=reminders"


def no_production(remedy: ProductionDataRemedy) -> ForecastReason:
    return ForecastReason(ForecastWaitCode.NO_PRODUCTION_DATA, ASKED, remedy=remedy)


@pytest.mark.parametrize(
    ("reasons", "language", "text", "label", "page"),
    [
        (
            (no_production(ProductionDataRemedy.PRODUCTION_FILE),),
            "tr",
            "Geçmiş üretim dosyan\u0131z\u0131 yükleyin. "
            "Dosyada en az son 14 günün saatlik üretimi olsun (önerimiz 3 hafta). "
            "Üç ay ve daha uzun bir dosya geçmiş "
            "günlerinizi Karş\u0131laşt\u0131rma'da da gösterir.",
            "Üretim dosyas\u0131 yükle",
            "production/",
        ),
        (
            (no_production(ProductionDataRemedy.PRODUCTION_FILE),),
            "en",
            "Upload your past production file. Include at least the last "
            "14 days of hourly production (ideally 3 weeks). A file of three months or longer "
            "also shows your past days in Comparison.",
            "Upload production file",
            "production/",
        ),
        (
            (no_production(ProductionDataRemedy.MARKET_CODE),),
            "tr",
            "EIC kodunuzu ekleyin; üretiminizi piyasa sayac\u0131n\u0131zdan biz al\u0131r\u0131z.",
            "EIC kodunu ekle",
            CODE_PAGE,
        ),
        (
            (no_production(ProductionDataRemedy.MARKET_CODE),),
            "en",
            "Add your EIC code; we fetch your production from the market meter.",
            "Add EIC code",
            CODE_PAGE,
        ),
        (
            (no_production(ProductionDataRemedy.MARKET_CODE_CONNECT),),
            "tr",
            "EIC kodunuz bulundu. Onaylay\u0131n; "
            "üretiminizi piyasa sayac\u0131n\u0131zdan biz al\u0131r\u0131z.",
            "EIC kodunu onayla",
            CODE_PAGE,
        ),
        (
            (no_production(ProductionDataRemedy.MARKET_CODE_CONNECT),),
            "en",
            "Your EIC code was found. Confirm it; we fetch your production from the market meter.",
            "Confirm EIC code",
            CODE_PAGE,
        ),
        (
            (ForecastReason(ForecastWaitCode.GATHERING_HISTORY),),
            "tr",
            "Teklifi veya KGÜP'ü başkas\u0131 haz\u0131rl\u0131yorsa onun adresini de ekleyin.",
            "Tahmin e-postas\u0131n\u0131 ayarla",
            EMAIL_PAGE,
        ),
        (
            (
                ForecastReason(
                    ForecastWaitCode.GATHERING_HISTORY,
                    ASKED,
                    remedy=ProductionDataRemedy.PRODUCTION_FILE,
                ),
            ),
            "en",
            "Upload your past production file. Include at least the last "
            "14 days of hourly production (ideally 3 weeks). A file of three months or longer "
            "also shows your past days in Comparison.",
            "Upload production file",
            "production/",
        ),
        (
            (),
            "en",
            "If someone else prepares the bids or the plan, add their address too.",
            "Set up the forecast email",
            EMAIL_PAGE,
        ),
        (
            (ForecastReason(ForecastWaitCode.EXPORT_LIMIT_NOT_KNOWN, ASKED, date(2026, 1, 1)),),
            "en",
            "Enter the grid export limit; the forecast is waiting for it.",
            "Enter the grid export limit",
            DETAILS_PAGE,
        ),
        (
            (
                ForecastReason(ForecastWaitCode.EXPORT_LIMIT_ZERO, first_day=date(2026, 1, 1)),
                no_production(ProductionDataRemedy.PRODUCTION_FILE),
            ),
            "tr",
            "Bu santral için şu an tahmin yap\u0131lm\u0131yor; nedeni santral sayfas\u0131nda "
            "yaz\u0131yor.",
            "Santrali aç",
            "forecast/",
        ),
    ],
)
@override_settings(PYRACAST_PUBLIC_ORIGIN=ORIGIN)
def test_the_approval_mail_says_the_one_next_step(
    monkeypatch: pytest.MonkeyPatch,
    reasons: tuple[ForecastReason, ...],
    language: str,
    text: str,
    label: str,
    page: str,
) -> None:
    system = registered(language=language)
    approve(system)
    monkeypatch.setattr(event_messages, "plant_forecast_reasons", lambda plant: reasons)

    message = compose_event_mail(OutboundMail.objects.get(kind=OutboundMailKind.PLANT_APPROVED))

    assert isinstance(message, EmailMultiAlternatives)
    link = f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/{page}"
    switched_on = (
        "Tahmin e-postas\u0131 aç\u0131ld\u0131."
        if language == "tr"
        else "The forecast email is switched on."
    )
    assert text in unescape(str(message.alternatives[0][0]))
    assert message.body.endswith(f"\n\n{text}\n\n{label}: {link}")
    assert message.body.count("https://") == 1
    assert switched_on in message.body


def test_the_approval_mail_of_a_plant_without_a_plan_asks_for_nobody_who_files_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = registered(language="en")
    approve(system)
    plant = Plant.objects.get(region=system.region)
    declare_initial_regime(
        system.member,
        plant,
        system.region,
        InitialRegime(LicenceKind.UNLICENSED, SellerKind.INCUMBENT_SUPPLIER),
        date(2026, 1, 1),
        origin=RegimeOrigin.WORKSPACE,
    )
    monkeypatch.setattr(event_messages, "plant_forecast_reasons", lambda plant: ())

    message = compose_event_mail(OutboundMail.objects.get(kind=OutboundMailKind.PLANT_APPROVED))

    assert isinstance(message, EmailMultiAlternatives)
    assert "There is nothing for you to do." in message.body
    assert "The forecast email is switched on." in message.body


@pytest.mark.parametrize("creator_left", [False, True])
def test_a_later_approval_mail_tells_the_state_of_the_forecast_email(
    monkeypatch: pytest.MonkeyPatch, creator_left: bool
) -> None:
    system = registered(language="en")
    colleague = member(system, "colleague@example.com")
    monkeypatch.setattr(event_messages, "plant_forecast_reasons", lambda plant: ())
    client, _ = verified_admin()
    approve(system, client)
    decide(system, client, "suspend")
    creator = Membership.objects.filter(user=system.member)
    if creator_left:
        creator.delete()
    else:
        creator.update(role=WorkspaceRole.VIEWER)
    Membership.objects.filter(user=colleague).update(role=WorkspaceRole.ADMIN)
    assert approve(system, client) == 302

    message = compose_event_mail(
        OutboundMail.objects.filter(
            kind=OutboundMailKind.PLANT_APPROVED, recipient_user=colleague
        ).latest("pk")
    )

    assert isinstance(message, EmailMultiAlternatives)
    assert "switched on" not in message.body
    assert ("Choose who receives the forecast email." in message.body) is creator_left
    assert ("There is nothing for you to do." in message.body) is not creator_left
    html = str(message.alternatives[0][0])
    approval_target = (
        f"{settings.PYRACAST_PUBLIC_ORIGIN}/app/w/{system.tenant.pk}"
        f"/plants/{system.region.pk}/forecast/?from=approval"
    )
    if creator_left:
        assert f'<a href="{approval_target}"' in html
        assert "settings/?view=reminders" in message.body
        assert approval_target not in message.body
    else:
        assert f"Open plant: {approval_target}" in message.body
        assert f'href="{approval_target}"' in html
        assert "<h1 " in html
        assert f'<a href="{approval_target}"' not in html.split("</h1>", 1)[0]


@override_settings(PYRACAST_PUBLIC_ORIGIN=ORIGIN)
def test_approval_html_title_escapes_plant_name_and_preserves_blocked_forecast_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = registered(language="en")
    plant = Plant.objects.get(region=system.region)
    plant.name = "A & <B> Solar"
    plant.save(update_fields=["name"])
    approve(system)

    # Task-only approval links the HTML title; plain text keeps only the task URL.
    monkeypatch.setattr(event_messages, "plant_forecast_reasons", lambda _p: ())
    mail_row = OutboundMail.objects.get(kind=OutboundMailKind.PLANT_APPROVED)
    message = compose_event_mail(mail_row)
    assert isinstance(message, EmailMultiAlternatives)
    approval_link = (
        f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/forecast/?from=approval"
    )
    html = str(message.alternatives[0][0])
    expected_link = (
        f'<a href="{approval_link}" style="color:#172b36;text-decoration:underline;">'
        "A &amp; &lt;B&gt; Solar is approved</a>"
    )
    assert expected_link in html
    assert approval_link not in message.body
    assert message.body.count("https://") == 1

    # Blocked forecast explanation preserves plain forecast/ destination without approval hint.
    monkeypatch.setattr(
        event_messages,
        "plant_forecast_reasons",
        lambda _p: (
            ForecastReason(ForecastWaitCode.EXPORT_LIMIT_ZERO, first_day=date(2026, 1, 1)),
        ),
    )
    blocked = compose_event_mail(mail_row)
    assert isinstance(blocked, EmailMultiAlternatives)
    assert "?from=approval" not in blocked.body
    assert "?from=approval" not in str(blocked.alternatives[0][0])
    assert f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/forecast/" in blocked.body
