import re
from datetime import timedelta
from html import unescape
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import OutboundMail
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import CollectionJob
from pyracast.plants.approval import decide_review
from pyracast.plants.models import Plant, PlantConfiguration, PlantMethodFacts
from pyracast.regions.models import AuditEvent, Region
from pyracast.regions.operations import correct_location
from tests.support.admin_setup import form_fields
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
from tests.support.support_visits import operator_session

pytestmark = pytest.mark.django_db(transaction=True)

SETUP_CHANGED = "The plant changed after this page opened. Reload the plant and review it again."
STATUS_CHANGED = (
    "The review status changed after this page opened. Reload the plant and review it again."
)


def plant_url(region: Region) -> str:
    return reverse("admin:workspace_plant", args=(region.pk,))


def record_href(record: str, region: Region) -> str:
    return f'href="{reverse(f"admin:{record}_changelist")}?region={region.pk}"'


def get_html(client: Client, url: str, language: str = "en") -> str:
    response = client.get(url, headers={"Accept-Language": language})
    assert response.status_code == 200
    return response.content.decode()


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
    assert f"<h3>{collection}</h3>" not in html
    assert f"<h3>{history}</h3>" in html
    assert steps(html) == []
    assert_decision_panel_approves(html, decision, approve)
    assert html.index('value="approve"') < html.index('value="reject"')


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


def test_site_free_plant_links_the_records_relevant_to_its_review(site_free: SiteFree) -> None:
    region = site_free.region
    html = get_html(site_free.client, plant_url(region))

    for record in ("regions_auditevent", "plants_plantevent", "notifications_notificationdelivery"):
        assert record_href(record, region) in html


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
