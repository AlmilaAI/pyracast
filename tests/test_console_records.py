from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.messages import get_messages
from django.db.models import Model
from django.test import Client
from django.urls import resolve, reverse
from django.utils import formats, timezone, translation
from django.utils.html import escape

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    SupportChange,
    SupportRead,
    TermsAcceptance,
    UserLanguagePreference,
)
from pyracast.accounts.terms import TERMS_VERSION
from pyracast.api.permissions import ROUTE_POLICIES, TENANT, Access, resource_of
from pyracast.incidents.models import StopDecision
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.stops import forecast_stop_url
from pyracast.plants.models import (
    ForecastUpdateRefusalReason,
    IssueVersionReason,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    PlantEvent,
    ProductionObservation,
)
from pyracast.platform_admin.records import LIVE_ROWS
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from tests.support.api import verified_admin
from tests.support.domain import NOW, make_system
from tests.support.method_email import TOMORROW, issue
from tests.support.method_issues import enroll
from tests.support.notifications import SLOT, member_set
from tests.support.plant_operations import make_plant
from tests.support.support_visits import (
    confirm_with_passkey,
    editing_on,
    operator_in_visit,
    support_headers,
    switch_editing,
)
from tests.support.workspace_screens import client_for, workspace_screens

pytestmark = pytest.mark.django_db(transaction=True)
DOTLESS_I = "\N{LATIN SMALL LETTER DOTLESS I}"


def records_of_one_plant(monkeypatch: pytest.MonkeyPatch) -> dict[type[Model], Model]:
    system, plant = make_plant(monkeypatch)
    configuration = PlantConfiguration.objects.get(plant=plant)
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["default@example.com"],
        now=NOW,
    )
    (delivery,) = enqueue_due(SLOT)
    facts = enroll(system, plant, monkeypatch)
    live_issue = issue(facts, TOMORROW, NOW, 12.5)
    version = MethodIssueVersion.objects.create(
        issue=live_issue,
        plant=plant,
        capacity=live_issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=NOW,
        committed_at=NOW,
        inputs={},
        diagnostics={},
        payloads=live_issue.payloads,
        steps=live_issue.steps,
    )
    refusal = MethodIssueRefusal.objects.create(
        issue=live_issue,
        plant=plant,
        call_fingerprint="c" * 64,
        day_fingerprint="d" * 64,
        reason=ForecastUpdateRefusalReason.WEATHER_WITHDRAWN,
        recorded_at=NOW,
    )
    return {
        Region: system.region,
        RegionLocationChangeRequest: RegionLocationChangeRequest.objects.create(
            region=system.region,
            requested_by=system.member,
            base_revision=system.region.revision,
            latitude=41,
            longitude=29,
            timezone="Europe/Istanbul",
        ),
        AuditEvent: AuditEvent.objects.filter(region=system.region).earliest("pk"),
        NotificationDelivery: NotificationDelivery.objects.get(pk=delivery),
        Plant: plant,
        PlantConfiguration: configuration,
        MethodIssue: live_issue,
        MethodIssueVersion: version,
        MethodIssueRefusal: refusal,
        PlantEvent: PlantEvent.objects.filter(plant=plant).earliest("pk"),
        StopDecision: StopDecision.objects.create(
            plant=plant,
            starts_at=NOW - timedelta(hours=2),
            ends_at=NOW - timedelta(hours=1),
            still_standing=False,
            verdict="recorded",
            evidence={},
            engine_version="stops-1",
            decided_at=NOW,
        ),
    }


def listed(client: Client, record: Model) -> bool:
    options = record._meta
    page = client.get(reverse(f"admin:{options.app_label}_{options.model_name}_changelist"))
    return bool(page.context["cl"].queryset.filter(pk=record.pk).exists())


def test_plant_record_keeps_panel_care_private(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    Plant.objects.filter(pk=plant.pk).update(panel_washing="robot", snow_clearing="machine")
    client, _ = verified_admin()
    response = client.get(reverse("admin:plants_plant_change", args=(plant.pk,)))
    assert response.status_code == 200
    assert b"field-name" in response.content
    assert b"field-panel_washing" not in response.content
    assert b"field-snow_clearing" not in response.content


def test_the_record_browser_leaves_out_every_record_of_a_trashed_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = records_of_one_plant(monkeypatch)
    region = records[Region]
    client, _ = verified_admin()
    assert records.keys() == LIVE_ROWS.keys()
    assert [
        model._meta.label for model, record in records.items() if not listed(client, record)
    ] == []

    Region.objects.filter(pk=region.pk).update(deleted_at=timezone.now())

    assert [model._meta.label for model, record in records.items() if listed(client, record)] == []
    for view in ("change", "history"):
        page = client.get(reverse(f"admin:regions_region_{view}", args=(region.pk,)))
        assert (page.status_code, page["Location"]) == (302, "/admin/")


def test_support_visits_show_their_workspace_and_accessed_data_read_only() -> None:

    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    assert (
        client.get(
            f"/api/tenants/{tenant.pk}/sites/", headers=support_headers(client, visit)
        ).status_code
        == 200
    )
    records = "/admin/accounts/supportvisit/"
    page = client.get(records, {"tenant_id": tenant.pk})
    assert page.status_code == 200
    assert b"Support visits" in page.content
    assert b"Ticket 12" in page.content
    assert b"Add support visit" not in page.content
    detail = client.get(f"{records}{visit.pk}/change/")
    assert detail.status_code == 200
    assert b"Data viewed" in detail.content
    assert "<p>Plants · ".encode() in detail.content
    assert b'name="_save"' not in detail.content
    assert client.post(f"{records}{visit.pk}/change/", {}).status_code == 403
    assert client.get(f"{records}{visit.pk}/delete/").status_code == 404
    assert client.get(f"{records}add/").status_code == 404


@pytest.mark.parametrize("has_passkey", [False, True])
@pytest.mark.parametrize(
    ("language", "notice", "link"),
    [
        ("en", "Protect the console with a passkey.", "Add a passkey"),
        ("tr", "Konsolu bir geçiş anahtar\u0131yla koruyun.", "Geçiş anahtar\u0131 ekle"),
    ],
)
def test_the_stock_visit_record_offers_a_passkey_only_to_bridge_operators(
    has_passkey: bool, language: str, notice: str, link: str
) -> None:

    client, visit = operator_in_visit(make_system().tenant)
    UserLanguagePreference.objects.update_or_create(
        user=visit.user, defaults={"language": language}
    )
    if has_passkey:
        confirm_with_passkey(client, visit.user)
    missing = client.get(reverse("admin:accounts_supportvisit_change", args=(visit.pk + 1,)))
    assert (missing.status_code, missing["Location"]) == (302, "/admin/")
    (warning,) = get_messages(missing.wsgi_request)
    detail = client.get(reverse("admin:accounts_supportvisit_change", args=(visit.pk,)))
    assert detail.status_code == 200
    html = detail.content.decode()
    assert f'<html lang="{language}"' in html
    assert f"<h1>{escape(detail.context['title'])}</h1>" in html
    assert 'class="messagelist"' in html
    assert str(escape(warning)) in html
    href = reverse("admin:workspace_passkey_new")
    assert html.count(notice) == html.count(f'<a href="{href}">{link}</a>') == int(not has_passkey)
    if not has_passkey:
        assert html.index("</header>") < html.index(notice)


def test_support_visit_filters_and_times_use_the_console_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts import support
    from pyracast.accounts.models import SupportClosing, Tenant
    from tests.support.support_visits import open_path, operator_in_visit, visits

    system = make_system()
    tenant = system.tenant
    other = Tenant.objects.create(name="Other workspace")
    client, closed = operator_in_visit(tenant)
    support.close(closed, SupportClosing.LEFT)
    assert client.post(open_path(other), {"reason": "Another visit"}).status_code == 303
    expired = visits().objects.get(tenant_id=other.pk)
    plant = Plant.objects.create(region=system.region, name="Removed plant")
    read = SupportRead.objects.create(
        visit=closed,
        resource="regions/plants/forecast",
        site_id=system.region.pk,
        read_at=closed.started_at,
    )
    plant.delete()
    closed.refresh_from_db()
    assert closed.closed_at is not None
    monkeypatch.setattr(timezone, "now", lambda: expired.ends_at)
    records = "/admin/accounts/supportvisit/"
    all_rows = client.get(records)
    assert set(all_rows.context["cl"].result_list) == {closed, expired}
    for value in ("", "abc", "9223372036854775808"):
        page = client.get(records, {"tenant_id": value})
        assert page.status_code == 200
        assert list(page.context["cl"].result_list) == []

    def formatted(moment: datetime) -> str:
        local = timezone.localtime(moment, ZoneInfo("Europe/Istanbul"))
        return f"{local.day} {local:%b %Y, %H:%M}"

    assert f"{formatted(closed.closed_at)} · Left".encode() in all_rows.content
    assert f"{formatted(expired.ends_at)} · Expired".encode() in all_rows.content
    detail = client.get(f"{records}{closed.pk}/change/")
    assert formatted(closed.started_at).encode() in detail.content
    assert f"Forecast · {system.region.pk} · {formatted(read.read_at)}".encode() in detail.content
    assert b"Removed plant" not in detail.content
    assert str(closed.started_at).encode() not in detail.content


@pytest.mark.parametrize(
    ("language", "title", "plants", "forecast", "members"),
    [
        ("en", "Data viewed", "Plants", "Forecast", "Members"),
        ("tr", "Görüntülenen veriler", "Santraller", "Tahmin", "Üyeler"),
    ],
)
def test_the_console_lists_the_data_viewed_in_a_visit_oldest_first(
    language: str,
    title: str,
    plants: str,
    forecast: str,
    members: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    UserLanguagePreference.objects.update_or_create(
        user=visit.user, defaults={"language": language}
    )
    headers = support_headers(client, visit)
    paths = screens.paths()
    for name in ("sites", "forecast", "members"):
        assert client.get(paths[name], headers=headers).status_code == 200, name
    detail = client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/")
    assert detail.status_code == 200
    html = detail.content.decode()
    assert f'<html lang="{language}"' in html
    assert title in html
    rows = (
        f"<p>{plants} · ",
        f"<p>{forecast} · {screens.plant.name} · ",
        f"<p>{members} · ",
    )
    positions = [html.index(row) for row in rows]
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    ("language", "title", "on", "off", "none", "added", "changed", "viewed"),
    [
        (
            "en",
            "Changes",
            "Editing on",
            "Editing off",
            "No changes",
            "Outage added",
            "Changed {resource}",
            "Viewed {resource}",
        ),
        (
            "tr",
            "Değişiklikler",
            f"Düzenleme aç{DOTLESS_I}ld{DOTLESS_I}",
            f"Düzenleme kapand{DOTLESS_I}",
            "Değişiklik yok",
            "Kesinti eklendi",
            "{resource} değiştirildi",
            "{resource} görüntülendi",
        ),
    ],
)
def test_the_console_lists_the_changes_of_a_visit_oldest_first(
    language: str,
    title: str,
    on: str,
    off: str,
    none: str,
    added: str,
    changed: str,
    viewed: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    UserLanguagePreference.objects.update_or_create(
        user=visit.user, defaults={"language": language}
    )
    assert (
        client.get(screens.paths()["sites"], headers=support_headers(client, visit)).status_code
        == 200
    )
    quiet = client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/").content.decode()
    assert title in quiet
    assert f"<p>{none}</p>" in quiet

    editing_on(client, visit)
    switched = client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/").content.decode()
    assert switched.index(f"<p>{on} · ") < switched.index(f"<p>{none}</p>")
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    outage = {
        "kind": "inverter",
        "title": "Console listed outage",
        "starts_at": (NOW - timedelta(days=1)).isoformat(),
        "ends_at": (NOW - timedelta(hours=23)).isoformat(),
        "effect": "plant_stopped",
    }
    written = client.post(
        screens.plant_path + "outages/",
        outage,
        content_type="application/json",
        headers=support_headers(client, visit),
    )
    assert written.status_code == 201
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=2))
    assert switch_editing(client, visit, False).status_code == 200
    historical_resource = "old/<mark> & information"
    historical_at = NOW + timedelta(minutes=3)
    SupportChange.objects.bulk_create(
        [
            SupportChange(
                visit=visit,
                method="PATCH",
                resource=resource,
                at=historical_at,
                mark=uuid4(),
            )
            for resource in ("regions/plants/outages", historical_resource)
        ]
    )
    SupportRead.objects.create(visit=visit, resource=historical_resource, read_at=historical_at)

    assert list(
        SupportChange.objects.filter(visit=visit)
        .order_by("at", "pk")
        .values_list("method", "resource", "site_id")
    ) == [
        ("POST", "regions/plants/outages", screens.plant.region_id),
        ("PATCH", "regions/plants/outages", None),
        ("PATCH", historical_resource, None),
    ]
    assert set(SupportRead.objects.filter(visit=visit).values_list("resource", flat=True)) == {
        "sites",
        historical_resource,
    }

    html = client.get(f"/admin/accounts/supportvisit/{visit.pk}/change/").content.decode()
    assert "Data viewed" in html or "Görüntülenen veriler" in html
    with translation.override(language):
        outage_time = formats.date_format(
            timezone.localtime(NOW + timedelta(minutes=1), ZoneInfo("Europe/Istanbul")),
            "j M Y, H:i",
        )
        historical_time = formats.date_format(
            timezone.localtime(historical_at, ZoneInfo("Europe/Istanbul")), "j M Y, H:i"
        )
    escaped_resource = escape(historical_resource)
    rows = (
        f"<p>{on} · ",
        f"<p>{added} · {escape(screens.plant.name)} · {outage_time}</p>",
        f"<p>{off} · ",
        f"<p>{changed.format(resource='regions/plants/outages')} · {historical_time}</p>",
        f"<p>{changed.format(resource=escaped_resource)} · {historical_time}</p>",
    )
    positions = [html.index(row) for row in rows]
    assert positions == sorted(positions)
    assert f"<p>{none}</p>" not in html
    assert "Console listed outage" not in html
    assert f"<p>{viewed.format(resource=escaped_resource)} · {historical_time}</p>" in html
    assert historical_resource not in html


VISIT_ACTIVITY = (
    ("GET", "regions/plants/inverters", "Inverters", "İnverterler"),
    ("GET", "regions/plants/panel-care", "Panel care", "Panel bak\u0131m\u0131"),
    (
        "PUT",
        "regions/plants/panel-care",
        "Panel care saved",
        "Panel bak\u0131m\u0131 kaydedildi",
    ),
    ("GET", "tenants", "Workspaces", "Çal\u0131şma alanlar\u0131"),
    ("GET", "sites", "Plants", "Santraller"),
    ("GET", "portfolio.csv", "Portfolio forecast CSV", "Portföy tahmini CSV"),
    (
        "GET",
        "portfolio.xlsx",
        "Portfolio forecast spreadsheet",
        "Portföy tahmini dosyas\u0131",
    ),
    ("GET", "change-requests", "Change requests", "Değişiklik talepleri"),
    ("GET", "invitations", "Invitations", "Davetler"),
    ("GET", "members", "Members", "Üyeler"),
    (
        "GET",
        "unreachable-addresses",
        "Addresses no email reaches",
        "E-posta ulaşmayan adresler",
    ),
    ("GET", "registered-plants", "Plant name search", "Santral ad\u0131 aramas\u0131"),
    ("GET", "trash/regions", "Deleted plants", "Silinen santraller"),
    (
        "GET",
        "regions/location-change-requests",
        "Location change requests",
        "Konum değişikliği talepleri",
    ),
    ("GET", "regions/plants", "Plant technical details", "Santral teknik bilgileri"),
    ("GET", "regions/reminders", "Forecast email settings", "Tahmin e-postas\u0131 ayarlar\u0131"),
    ("GET", "regions/plants/code", "Plant EIC code", "Santral EIC kodu"),
    ("GET", "regions/plants/days", "Available days", "Verisi olan günler"),
    ("GET", "regions/plants/export", "Plant data spreadsheet", "Santral veri tablosu"),
    ("GET", "regions/plants/filed-plan", "Filed production plan", "Bildirilen üretim plan\u0131"),
    ("GET", "regions/plants/forecast", "Forecast", "Tahmin"),
    ("GET", "regions/plants/forecast/export", "Forecast spreadsheet", "Tahmin tablosu"),
    (
        "GET",
        "regions/plants/forecast/return-hours",
        "Forecast return hours",
        "Tahmin dönüş saatleri",
    ),
    ("GET", "regions/plants/outage-candidates", "Possible outages", "Olas\u0131 kesintiler"),
    ("GET", "regions/plants/outages", "Outages", "Kesintiler"),
    (
        "GET",
        "outage-acknowledgements",
        "Outage acknowledgements",
        "Kesinti g\xf6r\xfcld\xfc onaylar\u0131",
    ),
    (
        "GET",
        "regions/plants/outages/acknowledgements",
        "Outage acknowledgement history",
        "Kesinti g\xf6r\xfcld\xfc ge\xe7mi\u015fi",
    ),
    ("GET", "regions/plants/performance", "Plant performance", "Santral performans\u0131"),
    (
        "GET",
        "regions/plants/performance/export",
        "Plant performance spreadsheet",
        "Santral performans tablosu",
    ),
    ("GET", "regions/plants/error-cost", "Plant error cost", "Santral hata maliyeti"),
    (
        "GET",
        "regions/plants/error-cost/export",
        "Plant error cost spreadsheet",
        "Santral hata maliyeti tablosu",
    ),
    (
        "GET",
        "regions/plants/production/imports",
        "Production imports",
        "\xdcretim i\xe7e aktarmalar\u0131",
    ),
    (
        "GET",
        "regions/plants/production/imports/refused.xlsx",
        "Refused production rows",
        "Reddedilen \xfcretim sat\u0131rlar\u0131",
    ),
    (
        "POST",
        "regions/plants/production/imports",
        "Production file uploaded",
        "\xdcretim dosyas\u0131 y\xfcklendi",
    ),
    (
        "POST",
        "regions/plants/production/imports/answers",
        "Production file details updated",
        "\xdcretim dosyas\u0131 bilgileri g\xfcncellendi",
    ),
    (
        "POST",
        "regions/plants/production/imports/confirm",
        "Production import confirmed",
        "\xdcretim i\xe7e aktarma onayland\u0131",
    ),
    (
        "POST",
        "regions/plants/production/imports/cancel",
        "Production import cancelled",
        "\xdcretim i\xe7e aktarma iptal edildi",
    ),
    ("GET", "regions/plants/production", "Production history", "Üretim geçmişi"),
    (
        "GET",
        "regions/plants/production-source",
        "Production data connection",
        "Üretim verisi bağlant\u0131s\u0131",
    ),
    ("POST", "change-requests/approve", "Request approved", "Talep onayland\u0131"),
    ("POST", "change-requests/reject", "Request rejected", "Talep reddedildi"),
    ("POST", "invitations", "Invitation created", "Davet oluşturuldu"),
    ("POST", "invitations/resend", "Invitation reissued", "Davet yenilendi"),
    ("DELETE", "invitations", "Invitation revoked", "Davet iptal edildi"),
    ("DELETE", "members", "Member removed", "Üye ç\u0131kar\u0131ld\u0131"),
    (
        "POST",
        "unreachable-addresses",
        "Decided on an address no email reaches",
        "E-posta ulaşmayan adres için karar verildi",
    ),
    ("POST", "sites", "Plant submitted for review", "Santral incelemeye gönderildi"),
    ("DELETE", "regions", "Plant moved to trash", "Santral çöp kutusuna taş\u0131nd\u0131"),
    ("POST", "regions/restore", "Plant restored", "Santral geri yüklendi"),
    (
        "POST",
        "regions/resubmit",
        "Plant resubmitted for review",
        "Santral yeniden incelemeye gönderildi",
    ),
    (
        "POST",
        "regions/location-change-requests",
        "Location change requested",
        "Konum değişikliği talep edildi",
    ),
    (
        "POST",
        "regions/location-change-requests/withdraw",
        "Location change request withdrawn",
        "Konum değişikliği talebi geri çekildi",
    ),
    (
        "POST",
        "regions/plants",
        "Plant technical details added",
        "Santral teknik bilgileri eklendi",
    ),
    ("PUT", "regions/plants", "Technical details saved", "Teknik bilgiler kaydedildi"),
    (
        "POST",
        "regions/plants/capacity",
        "Capacity details saved",
        "Kapasite bilgileri kaydedildi",
    ),
    (
        "POST",
        "regions/plants/code",
        "Plant EIC code updated",
        "Santral EIC kodu güncellendi",
    ),
    (
        "PUT",
        "regions/reminders",
        "Forecast email settings saved",
        "Tahmin e-postas\u0131 ayarlar\u0131 kaydedildi",
    ),
    (
        "POST",
        "regions/plants/outage-candidates/confirm",
        "Possible outage confirmed",
        "Olas\u0131 kesinti doğruland\u0131",
    ),
    (
        "POST",
        "regions/plants/outage-candidates/link",
        "Possible outage linked to an existing outage",
        "Olas\u0131 kesinti mevcut bir kesintiyle ilişkilendirildi",
    ),
    (
        "POST",
        "regions/plants/outage-candidates/reject",
        "Possible outage rejected",
        "Olas\u0131 kesinti reddedildi",
    ),
    (
        "POST",
        "regions/plants/outage-candidates/take-back",
        "Answer about a stop taken back",
        "Duru\u015f yan\u0131t\u0131 geri al\u0131nd\u0131",
    ),
    ("POST", "regions/plants/outages", "Outage added", "Kesinti eklendi"),
    ("PUT", "regions/plants/outages", "Outage updated", "Kesinti güncellendi"),
    (
        "PUT",
        "regions/plants/outages/price-stops",
        "Stops at low prices switched",
        "Dü\u015fük fiyatta duru\u015f ayar\u0131 de\u011fi\u015ftirildi",
    ),
    ("POST", "regions/plants/outages/cancel", "Outage cancelled", "Kesinti iptal edildi"),
    ("POST", "regions/plants/outages/resolve", "Outage ended", "Kesinti sona erdi"),
    (
        "POST",
        "regions/plants/outages/still-open",
        "Open loss confirmed as ongoing",
        "Aç\u0131k kayb\u0131n sürdüğü onayland\u0131",
    ),
    (
        "POST",
        "regions/plants/production-plan",
        "Production plan import processed",
        "Üretim plan\u0131 içe aktarma işlemi tamamland\u0131",
    ),
    (
        "POST",
        "regions/plants/production/changes",
        "Production records saved",
        "Üretim kay\u0131tlar\u0131 kaydedildi",
    ),
    (
        "POST",
        "regions/plants/regime",
        "Licence and sales saved",
        "Lisans ve sat\u0131ş bilgileri kaydedildi",
    ),
    (
        "PUT",
        "regions/plants/forecast-interval",
        "Forecast interval saved",
        "Tahmin aral\u0131ğ\u0131 kaydedildi",
    ),
)
MEMBER_ONLY_POSTS = {
    ("POST", "terms"),
    ("POST", "regions/reminders/resume"),
}
NON_RECORDING_POSTS = {
    ("POST", "sites/location-check"),
    ("POST", "sites/preview"),
    ("POST", "regions/reminders/preview"),
    ("POST", "regions/plants/production/changes/preview"),
}


@pytest.mark.parametrize("language", ["en", "tr"])
def test_every_recorded_operation_has_its_own_console_words(language: str) -> None:

    policy_pairs = {
        (method, resource_of(route))
        for route, methods in ROUTE_POLICIES.items()
        for method, policy in methods.items()
        if route.startswith(TENANT) and policy.access in {Access.MEMBER, Access.ADMIN}
    }
    policy_pairs.add(("GET", "tenants"))
    assert not (MEMBER_ONLY_POSTS & NON_RECORDING_POSTS)
    excluded = MEMBER_ONLY_POSTS | NON_RECORDING_POSTS
    assert policy_pairs >= excluded
    expected_pairs = {(method, resource) for method, resource, _, _ in VISIT_ACTIVITY}
    assert expected_pairs == policy_pairs - excluded
    assert len(VISIT_ACTIVITY) == len(expected_pairs)

    client, visit = operator_in_visit(make_system().tenant)
    UserLanguagePreference.objects.update_or_create(
        user=visit.user, defaults={"language": language}
    )
    for method, resource, _, _ in VISIT_ACTIVITY:
        if method == "GET":
            SupportRead.objects.create(visit=visit, resource=resource, read_at=visit.started_at)
        else:
            SupportChange.objects.create(
                visit=visit, method=method, resource=resource, at=visit.started_at, mark=uuid4()
            )
    detail = client.get(reverse("admin:accounts_supportvisit_change", args=(visit.pk,)))
    assert detail.status_code == 200
    html = detail.content.decode()
    with translation.override(language):
        at = formats.date_format(
            timezone.localtime(visit.started_at, ZoneInfo("Europe/Istanbul")), "j M Y, H:i"
        )
    for _, _, english, turkish in VISIT_ACTIVITY:
        label = turkish if language == "tr" else english
        assert html.count(f"<p>{escape(label)} · {at}</p>") == 1


def test_successful_checks_and_previews_do_not_record_a_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    editing_on(client, visit)
    headers = support_headers(client, visit)
    region = screens.region_path(screens.plant)
    schedule = client.get(region + "reminders/", headers=headers).json()
    start = NOW - timedelta(days=1)
    observation = ProductionObservation.objects.get(plant=screens.plant, is_current=True)
    operations = (
        (
            screens.base + "sites/location-check/",
            {"latitude": 41.2, "longitude": 29},
            204,
        ),
        (
            screens.base + "sites/preview/",
            {
                "name": "Preview Plant",
                "latitude": 41.2,
                "longitude": 29.0,
                "mount_card": "tracker",
                "licence_choice": "licensed",
                "seller": "self",
                "dc_capacity_mw": 10.0,
                "permitted_power_mw": 8.0,
                "production_start": "2026-10-01",
                "site_equipment": "none",
            },
            200,
        ),
        (
            region + "reminders/preview/",
            {
                "enabled": False,
                "include_workspace_members": False,
                "language": "en",
                "recipients": [],
                "expected_revision": schedule["revision"],
                "expected_member_set": schedule["member_set"],
            },
            200,
        ),
        (
            screens.plant_path + "production/changes/preview/",
            {
                "configuration_id": screens.plant.current_configuration_id,
                "unit": "MWh",
                "changes": [
                    {
                        "starts_at": observation.starts_at.isoformat(),
                        "ends_at": observation.ends_at.isoformat(),
                        "expected_revision_id": observation.pk,
                        "action": "revert",
                    },
                    {
                        "starts_at": start.isoformat(),
                        "ends_at": (start + timedelta(hours=1)).isoformat(),
                        "expected_revision_id": None,
                        "action": "set",
                        "energy": 1,
                        "source": "Meter",
                    },
                ],
            },
            200,
        ),
    )
    assert {("POST", resource_of(resolve(path).route)) for path, _, _ in operations} == (
        NON_RECORDING_POSTS
    )
    for path, payload, expected_status in operations:
        response = client.post(path, payload, content_type="application/json", headers=headers)
        assert response.status_code == expected_status, response.content
        assert not SupportChange.objects.filter(visit=visit).exists()
    delivery = NotificationDelivery.objects.get(schedule__region_id=screens.plant.region_id)
    _, _, stop_token = forecast_stop_url(delivery).partition("#token=")
    preview = client.post(
        "/api/forecast-email/stop/preview/",
        {"token": stop_token},
        content_type="application/json",
        headers=headers,
    )
    assert preview.status_code == 200
    delivery.schedule.refresh_from_db()
    assert delivery.schedule.stopped_recipients == []
    assert not SupportChange.objects.filter(visit=visit).exists()

    observation.refresh_from_db()
    assert observation.is_current
    assert not observation.is_reverted


def test_terms_acceptance_changes_the_members_record_outside_a_visit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    visitor, visit = operator_in_visit(screens.tenant)
    editing_on(visitor, visit)
    path = screens.base + "terms/"
    payload = {"version": str(TERMS_VERSION)}
    refused = visitor.post(
        path, payload, content_type="application/json", headers=support_headers(visitor, visit)
    )
    assert refused.status_code == 403
    assert not TermsAcceptance.objects.filter(account=screens.admin, version=TERMS_VERSION).exists()

    admin = client_for(screens.admin)
    assert admin.post(path, payload, content_type="application/json").status_code == 204
    acceptance = TermsAcceptance.objects.get(account=screens.admin, version=TERMS_VERSION)
    assert acceptance.way == "notice"
    assert not SupportChange.objects.filter(visit=visit).exists()
