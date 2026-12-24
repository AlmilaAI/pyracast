import re
from datetime import date, timedelta
from html import unescape
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import OutboundMail
from pyracast.connections.models import Provider, ProviderAccount, SiteBinding
from pyracast.connections.secrets import encrypt_secret
from pyracast.forecasts.models import CollectionJob, RequestAttempt
from pyracast.forecasts.validation import validate_binding
from pyracast.plants.approval import decide_review
from pyracast.plants.models import Plant, PlantConfiguration, PlantMethodFacts
from pyracast.regions.models import AuditEvent, Region
from pyracast.regions.operations import configure_binding, correct_location
from tests.support.admin_setup import admin_system, form_fields, setup_input, submitted_plant
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import NOW, FakeAdapter, ProviderSystem, provider_key
from tests.support.method_email import issue
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.ob4 import (
    APPROVED_AT,
    MORNING,
    SiteFree,
    approve_without_site,
    site_free_approval,
)
from tests.support.ob4 import site_free as site_free
from tests.support.providers import replace_key
from tests.support.support_visits import operator_session

pytestmark = pytest.mark.django_db(transaction=True)

SETUP_CHANGED = "The plant changed after this page opened. Reload the plant and review it again."
STATUS_CHANGED = (
    "The review status changed after this page opened. Reload the plant and review it again."
)
SETUP_REFUSED = (
    "The setup could not be applied. Check the values or reload if the plant or account changed."
)
PROVIDER_RECORDS = (
    "forecasts_collectionjob",
    "forecasts_requestattempt",
    "connections_sitebinding",
)


def plant_url(region: Region) -> str:
    return reverse("admin:workspace_plant", args=(region.pk,))


def record_href(record: str, region: Region) -> str:
    return f'href="{reverse(f"admin:{record}_changelist")}?region={region.pk}"'


def get_html(client: Client, url: str, language: str = "en") -> str:
    response = client.get(url, headers={"Accept-Language": language})
    assert response.status_code == 200
    return response.content.decode()


@pytest.fixture
def unrelated_account() -> ProviderAccount:
    return ProviderAccount.objects.create(
        provider=Provider.SOLCAST,
        external_account_id="other-account",
        encrypted_api_key=encrypt_secret("unrelated-fixture-key"),
        enabled=True,
        credential_revision=3,
    )


@pytest.mark.parametrize("action", ["view", "approve"])
def test_site_free_review_does_not_query_provider_accounts(
    site_free: SiteFree, unrelated_account: ProviderAccount, action: str
) -> None:
    with CaptureQueriesContext(connection) as queries:
        if action == "view":
            html = get_html(site_free.client, plant_url(site_free.region))
            assert 'value="approve"' in html
            assert unrelated_account.external_account_id not in html
        else:
            assert approve_without_site(site_free).status_code == 302

    assert not any('"connections_provideraccount"' in query["sql"] for query in queries)


def steps(html: str) -> list[str]:
    return re.findall(r'<span class="step-name">([^<]+)</span>', html)


def assert_decision_panel_approves(html: str, title: str, label: str) -> None:
    panels = re.findall(r"<section .*?</section>", html, re.S)
    assert html.count('value="approve"') == 1
    assert f'<h2 id="decision-title">{title}</h2>' in panels[-1]
    button = re.search(rf'<button [^>]*value="approve"[^>]*>{label}</button>', panels[-1])
    assert button is not None
    assert " disabled" not in button[0]


@pytest.mark.parametrize(
    ("language", "connection", "decision", "approve", "history", "collection"),
    [
        (
            "en",
            "Connection",
            "Decision",
            "Approve plant",
            "Forecast email history",
            "Data collection",
        ),
        (
            "tr",
            "Bağlant\u0131",
            "Karar",
            "Santrali onayla",
            "Tahmin e-postas\u0131 geçmişi",
            "Veri toplama",
        ),
    ],
)
def test_pending_plant_without_a_site_shows_only_plant_review_actions(
    site_free: SiteFree,
    language: str,
    connection: str,
    decision: str,
    approve: str,
    history: str,
    collection: str,
) -> None:
    html = get_html(site_free.client, plant_url(site_free.region), language)

    assert f"<dt>{connection}</dt>" not in html
    for panel in ("historical-title", "provider-title"):
        assert f'id="{panel}"' not in html
    assert 'value="validate"' not in html
    assert f"<h3>{collection}</h3>" not in html
    assert f"<h3>{history}</h3>" in html
    assert steps(html) == []
    assert_decision_panel_approves(html, decision, approve)
    assert html.index('value="approve"') < html.index('value="reject"')
    assert form_fields(html.encode(), "approve")["binding_id"] == ""


@pytest.mark.parametrize(
    ("route", "language", "lead"),
    [
        ("new", "en", "The plant starts in review."),
        ("new", "tr", "Santral incelemede başlar."),
        ("list", "en", "Find a plant and open it."),
        ("list", "tr", "Bir santral bulun ve aç\u0131n."),
    ],
)
def test_plant_console_leads_explain_the_site_free_workflow(
    site_free: SiteFree, route: str, language: str, lead: str
) -> None:
    url = (
        reverse("admin:workspace_plant_new", args=(site_free.tenant.pk,))
        if route == "new"
        else reverse("admin:workspace_plants")
    )
    assert f'<p class="lead">{lead}</p>' in get_html(site_free.client, url, language)


def test_site_free_plant_has_only_the_records_relevant_to_its_review(site_free: SiteFree) -> None:
    region = site_free.region
    html = get_html(site_free.client, plant_url(region))

    for record in ("regions_auditevent", "plants_plantevent", "notifications_notificationdelivery"):
        assert record_href(record, region) in html
    for record in PROVIDER_RECORDS:
        assert record_href(record, region) not in html


@pytest.mark.parametrize(
    ("language", "connection", "latest", "empty"),
    [
        ("en", "Connection", "Latest forecast", "No forecast yet."),
        ("tr", "Bağlant\u0131", "Son tahmin", "Henüz tahmin yok."),
    ],
)
def test_lists_show_latest_forecast_and_hide_connection_for_a_plant_without_a_site(
    site_free: SiteFree, language: str, connection: str, latest: str, empty: str
) -> None:
    client = site_free.client
    urls = (
        reverse("admin:workspace_plants"),
        reverse("admin:workspace_tenant", args=(site_free.tenant.pk,)),
        reverse("admin:index"),
    )
    listing, workspace, overview = (get_html(client, url, language) for url in urls)

    for html in (listing, workspace, overview):
        assert f'href="{plant_url(site_free.region)}"' in html
        assert "badge--not-configured" not in html
    assert f'data-label="{connection}"' not in listing
    assert f'data-label="{latest}"' in listing
    assert empty in listing


@pytest.mark.parametrize(
    ("language", "latest", "empty", "missing"),
    [
        ("en", "Latest forecast", "No forecast yet.", "Waiting for weather data."),
        ("tr", "Son tahmin", "Henüz tahmin yok.", "Hava verileri bekleniyor."),
    ],
)
def test_approved_plant_without_a_site_shows_its_first_issue(
    site_free: SiteFree,
    language: str,
    latest: str,
    empty: str,
    missing: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert approve_without_site(site_free).status_code == 302
    url = plant_url(site_free.region)
    html = get_html(site_free.client, url, language)
    assert 'value="approve"' not in html
    assert html.index(f"<dt>{latest}</dt>") < html.index(empty) < html.index(missing)

    site_free.plant.refresh_from_db()
    enrol_capacity(site_free.plant, site_free.operator, APPROVED_AT + timedelta(hours=2))
    facts = PlantMethodFacts.objects.create(
        latitude=site_free.plant.region.latitude,
        longitude=site_free.plant.region.longitude,
        plant=site_free.plant,
        revision=1,
        altitude_m=1000,
        history_from=HISTORY_FROM,
        recorded_at=APPROVED_AT + timedelta(hours=2),
        actor=site_free.operator,
        reason="Use the dated capacity declaration",
    )
    assert missing in get_html(site_free.client, url, language)
    monkeypatch.setattr(timezone, "now", lambda: MORNING)
    client = operator_session(site_free.operator)
    saved = issue(facts, MORNING.date() + timedelta(days=1), MORNING, 50)
    timestamp = (
        f'datetime="{timezone.localtime(saved.issued_at, ZoneInfo("Europe/Istanbul")).isoformat()}"'
    )
    html = get_html(client, url, language)
    assert empty not in html
    assert missing not in html
    assert re.search(rf"<dt>{latest}</dt>\s*<dd>.*?{re.escape(timestamp)}.*?</dd>", html, re.S)
    listing = get_html(client, reverse("admin:workspace_plants"), language)
    assert re.search(rf'<td data-label="{latest}">.*?{re.escape(timestamp)}.*?</td>', listing, re.S)


@pytest.mark.parametrize(
    ("language", "waiting"),
    [("en", "Waiting for weather data."), ("tr", "Hava verileri bekleniyor.")],
)
def test_missing_forecast_details_use_a_plain_waiting_notice(
    site_free: SiteFree, language: str, waiting: str
) -> None:
    assert approve_without_site(site_free).status_code == 302
    html = get_html(site_free.client, plant_url(site_free.region), language)

    assert f'<p class="row-meta">{waiting}</p>' in html
    assert f'<p class="callout callout--warn">{waiting}</p>' not in html


@pytest.fixture
def provider_plant() -> ProviderSystem:
    system = admin_system()
    submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    return system


def test_provider_setup_renders_an_account_choice_from_projected_fields(
    provider_plant: ProviderSystem, unrelated_account: ProviderAccount
) -> None:
    client, _ = verified_admin()
    with CaptureQueriesContext(connection) as queries:
        html = get_html(client, plant_url(provider_plant.region))

    choice = f"{unrelated_account.pk}:{unrelated_account.credential_revision}"
    assert f'<option value="{choice}">solcast · other-account · key revision 3</option>' in html
    account_choices = [
        query["sql"].partition(" FROM ")[0]
        for query in queries
        if 'FROM "connections_provideraccount"' in query["sql"]
        and " ORDER BY " in query["sql"]
        and '"external_account_id"' in query["sql"]
    ]
    assert account_choices
    for select in account_choices:
        columns = set(re.findall(r'"connections_provideraccount"\."([^"]+)"', select))
        assert {"id", "external_account_id", "credential_revision"} <= columns
        assert columns <= {"id", "external_account_id", "credential_revision", "provider"}


@pytest.mark.parametrize(
    ("language", "quota", "obsolete"),
    [
        (
            "en",
            "sends a real Solcast request and uses the selected account's daily quota.",
            "queues the first forecast. Customers see data only after it has been saved.",
        ),
        (
            "tr",
            "gerçek bir Solcast isteği gönderir ve seçili hesab\u0131n günlük kotas\u0131n\u0131 "
            "kullan\u0131r.",
            "ilk tahmini s\u0131raya al\u0131r. Müşteriler verileri ancak kaydedildikten sonra "
            "görür.",
        ),
    ],
)
def test_provider_validation_explains_the_quota_without_promising_a_customer_forecast(
    provider_plant: ProviderSystem, language: str, quota: str, obsolete: str
) -> None:
    client, _ = verified_admin()
    html = get_html(client, plant_url(provider_plant.region), language)

    assert obsolete not in html
    assert quota in unescape(html)


def test_approved_provider_plant_keeps_validation_and_uses_the_short_approval_message(
    provider_plant: ProviderSystem,
) -> None:
    system = provider_plant
    client, _ = verified_admin()
    url = plant_url(system.region)
    page = client.get(url)
    assert steps(page.content.decode()) == [
        "Plant sent for approval",
        "Private connection saved",
        "Connection validated",
        "Plant approved",
    ]
    response = client.post(
        url, {**form_fields(page.content, "approve"), "action": "approve"}, follow=True
    )
    assert response.status_code == 200
    html = response.content.decode()

    assert 'value="validate"' in html
    assert 'value="approve"' not in html
    assert steps(html) == []
    assert html.index('id="outcomes-title"') < html.index('id="details-title"')
    assert re.search(r'role="status">Plant approved\.</p>', html)
    assert "<dt>Latest forecast</dt>" in html


def test_moved_provider_plant_keeps_history_without_an_unusable_validation_action(
    provider_plant: ProviderSystem,
) -> None:
    system = provider_plant
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )
    correct_location(
        Platform(system.admin),
        system.region.pk,
        expected_revision=1,
        latitude=39,
        longitude=35,
    )
    client, _ = verified_admin()
    html = get_html(client, plant_url(system.region))

    for panel in ("historical-title", "provider-title"):
        assert f'id="{panel}"' in html
    for record in PROVIDER_RECORDS:
        assert record_href(record, system.region) in html
    assert "<dt>Connection</dt>" in html
    assert "<h3>Data collection</h3>" in html
    assert 'value="validate"' not in html
    assert steps(html) == []
    assert_decision_panel_approves(html, "Decision", "Approve plant")


def assert_stale_approval_refused(
    client: Client, region: Region, post: dict[str, object], message: str
) -> str:
    rows = (
        Region.objects.all(),
        Plant.objects.all(),
        PlantConfiguration.objects.all(),
        SiteBinding.objects.all(),
        CollectionJob.objects.all(),
        AuditEvent.objects.all(),
        OutboundMail.objects.all(),
    )
    before = [list(query.order_by("pk").values()) for query in rows]
    url = plant_url(region)
    response = client.post(url, post)
    assert response.status_code == 400
    assert [list(query.order_by("pk").values()) for query in rows] == before

    html = response.content.decode()
    summary = re.search(r"<section ([^>]*\bdata-error-summary\b[^>]*)>(.*?)</section>", html, re.S)
    assert summary is not None
    assert 'role="alert"' in summary[1]
    assert 'tabindex="-1"' in summary[1]
    assert message in summary[2]
    assert html.count(message) == 1
    assert f'<a href="{url}">Reload plant</a>' in summary[2]
    assert client.get(url).status_code == 200
    return html


@pytest.mark.parametrize(
    ("change", "message"), [("move", SETUP_CHANGED), ("reject", STATUS_CHANGED)]
)
def test_site_free_page_refuses_approval_after_the_plant_changes(
    site_free: SiteFree, change: str, message: str
) -> None:
    region = site_free.region
    get_html(site_free.client, plant_url(region))
    post = site_free_approval(region)
    if change == "move":
        correct_location(
            Platform(site_free.operator),
            region.pk,
            expected_revision=1,
            latitude=40,
            longitude=36,
        )
    else:
        decide_review(
            site_free.operator, region.pk, "reject", reason="Confirm the declared address."
        )

    html = assert_stale_approval_refused(site_free.client, region, post, message)
    assert 'value="approve"' not in html
    assert 'value="validate"' not in html


def test_validating_a_region_without_a_site_is_refused_and_spends_no_provider_request(
    site_free: SiteFree,
) -> None:
    events = AuditEvent.objects.count()

    response = site_free.client.post(
        plant_url(site_free.region),
        {
            "action": "validate",
            "binding_id": "",
            "expected_revision": site_free.region.revision,
            "expected_status": site_free.region.status,
        },
    )

    assert response.status_code == 400
    assert SETUP_REFUSED in response.content.decode()
    assert not RequestAttempt.objects.exists()
    assert not CollectionJob.objects.exists()
    assert AuditEvent.objects.count() == events


@pytest.mark.parametrize("action", ["configure", "validate"])
def test_provider_conflict_hides_approval_and_validation_until_reload(
    provider_plant: ProviderSystem, action: str
) -> None:
    system = provider_plant
    client, _ = verified_admin()
    url = plant_url(system.region)
    page = client.get(url)
    assert page.status_code == 200
    assert b'value="approve"' in page.content
    assert b'value="validate"' in page.content

    post = (
        setup_input(system, expected_revision=999)
        if action == "configure"
        else {
            **form_fields(page.content, "validate"),
            "action": "validate",
            "expected_revision": 999,
        }
    )
    response = client.post(url, post)

    assert response.status_code == 400
    assert b'value="approve"' not in response.content
    assert b'value="validate"' not in response.content
    assert f'<a href="{url}">Reload plant</a>'.encode() in response.content


def test_saving_setup_from_before_an_account_key_change_requires_reloading(
    provider_plant: ProviderSystem,
) -> None:
    system = provider_plant
    client, _ = verified_admin()
    url = plant_url(system.region)
    page = client.get(url)
    post = setup_input(system, site_id="updated-site")
    assert f'value="{post["existing_account"]}"'.encode() in page.content
    replace_key(system.admin, system.account.pk, provider_key("ROTATED"))
    events = AuditEvent.objects.count()

    response = client.post(url, post)

    assert response.status_code == 400
    html = response.content.decode()
    assert SETUP_CHANGED in html
    assert f'<a href="{url}">Reload plant</a>' in html
    assert 'value="approve"' not in html
    assert 'value="validate"' not in html
    assert SiteBinding.objects.get(region=system.region).site_id == system.binding.site_id
    assert AuditEvent.objects.count() == events


def test_page_opened_without_a_site_refuses_approval_after_a_replacement_is_saved(
    provider_plant: ProviderSystem,
) -> None:
    system = provider_plant
    region = system.region
    approve_region(system.admin, region.pk, system.binding.pk, NOW, verified_market_code=False)
    correct_location(
        Platform(system.admin),
        region.pk,
        expected_revision=1,
        latitude=39,
        longitude=35,
    )
    region.refresh_from_db()
    client, _ = verified_admin()
    get_html(client, plant_url(region))
    post = site_free_approval(region)
    replacement = configure_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id="replacement",
        capacity_kw=1,
        capacity_semantics_verified=True,
        installation_date=date(2020, 1, 1),
        settings_verification_reference="Verified synthetic site settings",
    )
    assert replacement.region_revision == region.revision

    assert_stale_approval_refused(client, region, post, SETUP_CHANGED)


def test_site_free_declared_plant_held_by_missing_evidence_shows_hint_and_weather_estimate(
    site_free: SiteFree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.platform_admin import weather_history

    monkeypatch.setattr(
        weather_history,
        "_initial_notice",
        lambda _estimate, _now: weather_history.ApprovalEstimate(
            "Approving starts 2 weather history calls."
        ),
    )
    member_client = Client()
    member_client.force_login(site_free.member)
    day = (site_free.plant.submission.production_start - timedelta(days=5)).isoformat()
    created = member_client.post(
        f"/api/tenants/{site_free.tenant.pk}/regions/{site_free.region.pk}"
        f"/plants/{site_free.plant.pk}/regime/",
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
        },
        content_type="application/json",
    )
    assert created.status_code == 200, created.content

    url = plant_url(site_free.region)
    html = get_html(site_free.client, url, "en")
    assert 'id="approve-hint"' in html
    assert (
        "Record the licence or connection evidence you checked, "
        "or verify the plant's market code before approval."
    ) in unescape(html)
    assert 'value="approve" class="btn btn--primary" disabled' in html
    assert 'id="weather-approval-estimate"' in html

    # Direct POST to approve is refused while evidence is missing.
    blocked = approve_without_site(site_free)
    assert blocked.status_code == 400
    assert Region.objects.get(pk=site_free.region.pk).status == "pending"

    # Recording evidence via console enables Approve and allows approval with the same snapshot.
    approve_data = {**form_fields(html.encode(), "approve"), "action": "approve"}
    recorded = site_free.client.post(
        url,
        {
            "action": "record_regime_evidence",
            "regime_evidence-kind": "call_letter_or_connection",
            "regime_evidence-reference": "CM-2026-42",
            "regime_evidence-note": "",
        },
    )
    assert recorded.status_code == 302
    after_html = get_html(site_free.client, url, "en")
    assert 'id="approve-hint"' not in after_html
    assert 'value="approve" class="btn btn--primary" disabled' not in after_html
    approved = site_free.client.post(url, approve_data)
    assert approved.status_code == 302
    assert Region.objects.get(pk=site_free.region.pk).status == "approved"


def test_site_free_undeclared_plant_approves_without_evidence_guard(site_free: SiteFree) -> None:
    response = approve_without_site(site_free)
    assert response.status_code == 302
    assert Region.objects.get(pk=site_free.region.pk).status == "approved"
