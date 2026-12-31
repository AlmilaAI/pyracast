"""The console data boundary is a release condition."""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from typing import Any
from urllib.parse import unquote_plus
from uuid import uuid4

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.admin import SimpleListFilter
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.models import Model
from django.test import Client, SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import URLPattern, reverse
from django.utils import timezone
from django.utils.translation import gettext, override

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    Language,
    Membership,
    OutboundMail,
    SupportVisit,
    Tenant,
    WorkspaceAdminChange,
    WorkspaceMemberRemoval,
    WorkspaceRole,
)
from pyracast.incidents.models import StopDecision
from pyracast.metering.models import (
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleUnit,
)
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    NotificationSettings,
    ReminderSchedule,
)
from pyracast.orchestration.models import DispatcherStatus
from pyracast.outreach.models import (
    Comparison,
    Contact,
    LastMailDay,
    Offer,
    OutreachFile,
    OutreachKind,
    OutreachMail,
    OutreachRecipient,
    OutreachStatus,
    ProofRequest,
    RecipientRole,
    RequesterRole,
)
from pyracast.outreach.offer_terms import TERMS_VERSION
from pyracast.outreach.proof_intake import FIRST_PROOF_NOTICE_DATE, submit_proof_request
from pyracast.plants import events
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    PlantEvent,
    PlantEventAction,
)
from pyracast.platform_admin.site import site
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from pyracast.regions.operations import submit_region
from tests.support.admin_setup import submitted_plant
from tests.support.api import verified_admin
from tests.support.console_records import (
    INVITATION_ADDRESS,
    MARKER_FORECAST,
    MARKER_MAIL,
    MARKER_MAIL_CONTEXT,
    MARKER_METER,
    MARKER_OUTAGE_NOTE,
    MARKER_OUTAGE_TITLE,
    MARKER_RECIPIENT,
    MARKER_REQUEST_REASON,
    MARKER_UPLOAD,
    MEMBER_ADDRESS,
    ConsoleRecords,
)
from tests.support.console_records import console_records as console_records
from tests.support.domain import NOW, System
from tests.support.notifications import freeze
from tests.support.passkeys import PasskeyDevice
from tests.support.retrospective import held_run
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True)

PROOF_ADDRESS = "requester@comparison.example"
MARKERS = (
    str(MARKER_FORECAST),
    str(MARKER_FORECAST).replace(".", ","),
    str(MARKER_METER),
    str(MARKER_METER).replace(".", ","),
    MARKER_RECIPIENT,
    MARKER_MAIL,
    MARKER_MAIL_CONTEXT,
    MARKER_UPLOAD,
    MARKER_OUTAGE_TITLE,
    MARKER_OUTAGE_NOTE,
    MARKER_REQUEST_REASON,
)

RECORD_MODELS: tuple[type[Model], ...] = (
    Tenant,
    SupportVisit,
    WorkspaceAdminChange,
    WorkspaceMemberRemoval,
    DispatcherStatus,
    NotificationDelivery,
    NotificationSettings,
    OutboundMail,
    MethodIssue,
    MethodIssueVersion,
    MethodIssueRefusal,
    Plant,
    PlantConfiguration,
    PlantEvent,
    StopDecision,
    AuditEvent,
    Region,
    RegionLocationChangeRequest,
)

PAGES = (
    ("index", (), 200),
    ("workspace_plants", (), 200),
    ("workspace_operations", (), 200),
    ("workspace_market_collection", (), 200),
    ("workspace_market_rules", (), 200),
    ("workspace_weather_grid", (), 200),
    ("workspace_weather_grid_change", ("change_id",), 200),
    ("workspace_settings", (), 200),
    ("workspace_deletion_records", (), 200),
    ("workspace_weather_runs", (), 200),
    ("workspace_weather_withdraw", ("run_id",), 200),
    ("workspace_plant", ("region_id",), 200),
    ("workspace_plant_details", ("pending_region_id",), 200),
    ("workspace_plant_last_mail", ("region_id",), 200),
    ("workspace_plant_deletion", ("region_id",), 200),
    # Nothing is final before it lies in the bin.
    ("workspace_plant_deletion_final", ("region_id",), 302),
    ("workspace_plant_layout", ("region_id", "entry"), 200),
    ("workspace_official_schedules", ("region_id",), 200),
    ("workspace_retrospective", ("region_id",), 200),
    ("workspace_retrospective_progress", ("region_id",), 200),
    ("workspace_retrospective_preview", ("region_id",), 200),
    # A plant without a past forecast has nothing to delete.
    ("workspace_delete_estimates", ("region_id",), 302),
    ("workspace_delete_live_forecasts", ("region_id",), 302),
    ("workspace_tenants", (), 200),
    ("workspace_tenant_new", (), 200),
    ("workspace_tenant", ("tenant_id",), 200),
    ("workspace_tenant_name", ("tenant_id",), 200),
    ("workspace_tenant_deletion", ("tenant_id",), 200),
    ("workspace_tenant_deletion_final", ("tenant_id",), 302),
    ("workspace_tenant_trial_roles", ("tenant_id",), 200),
    ("workspace_tenant_call_record", ("tenant_id",), 200),
    ("workspace_plant_trial_adoption", ("tenant_id", "plant_id"), 200),
    ("workspace_tenant_designation", ("tenant_id",), 200),
    ("workspace_tenant_administrator", ("tenant_id",), 200),
    ("workspace_tenant_mail", ("tenant_id",), 200),
    ("workspace_invitation_new", ("tenant_id",), 200),
    ("workspace_member_removal", ("tenant_id", "user_id"), 200),
    ("workspace_plant_new", ("tenant_id",), 200),
    ("workspace_plant_evidence_pack", ("tenant_id", "plant_id"), 200),
    ("workspace_plant_trial_pack", ("tenant_id", "plant_id"), 200),
    ("workspace_emails", (), 200),
    ("workspace_emails_sent", (), 200),
    ("workspace_proof_requests", (), 200),
    ("workspace_proof_request", ("request_id",), 200),
    ("workspace_email", ("mail_id",), 200),
    ("workspace_email_preview", ("mail_id",), 200),
    ("workspace_email_look", ("submission",), 200),
    ("workspace_email_edit", ("submission",), 200),
    ("workspace_email_draft_people", ("submission", "draft_mail_id"), 200),
    ("workspace_email_draft_preview", ("submission",), 200),
    ("workspace_email_people", (), 200),
    ("workspace_email_draft", ("differing_submission", "differing_mail_id"), 200),
    ("workspace_email_one_preview", ("differing_submission", "differing_mail_id"), 200),
    ("workspace_email_one_edit", ("differing_submission", "differing_mail_id"), 200),
    # Without chosen people the second step leads back to the first.
    ("workspace_email_text", (), 302),
    ("workspace_email_offer", (), 302),
    ("workspace_email_comparison", (), 302),
    # Without a company in the address there is nothing to show.
    ("workspace_email_firm", (), 404),
    ("workspace_email_offer_edit", ("offer_submission",), 200),
    ("workspace_email_draft_file", ("offer_submission",), 200),
    ("workspace_email_file", ("offer_mail_id",), 200),
    ("workspace_email_offer_answer", ("offer_mail_id",), 302),
    ("workspace_email_comparison_table", ("comparison_id",), 200),
    ("workspace_email_plants", (), 200),
    ("workspace_email_plant", ("plant_id",), 200),
    ("workspace_email_plant_figures", ("plant_id",), 200),
    ("workspace_email_sender", (), 200),
    ("workspace_email_refusals", (), 200),
    ("workspace_email_contact", ("contact_id",), 200),
    ("jsi18n", (), 200),
    ("workspace_confirm", (), 200),
    ("workspace_passkeys", (), 200),
    ("workspace_passkey_new", (), 200),
    ("workspace_passkey_removal", ("passkey_id",), 200),
    ("login", (), 302),
    ("password_change", (), 302),
)
POST_ONLY = {
    "workspace_emails_stop",
    "workspace_proof_request_decline",
    "workspace_proof_request_erase",
    "workspace_proof_request_mark_insufficient_history",
    "workspace_proof_request_release",
    "workspace_proof_request_revoke",
    "workspace_proof_request_verify",
    "workspace_email_draft_deletion",
    "workspace_email_one_deletion",
    "workspace_email_contact_deletion",
    "workspace_email_offer_confirmation",
    "workspace_email_invoice",
    "workspace_email_invoice_payment",
    "workspace_email_invoice_cancellation",
    "workspace_email_reminder",
    "workspace_email_refusal_withdraw",
    "workspace_email_register",
    "workspace_email_register_event",
    "workspace_email_table",
    "workspace_market_collection_stop",
    "workspace_market_collection_reopen",
    "workspace_market_collection_incident_recheck",
    "workspace_language",
    "workspace_check_official_incident",
    "workspace_renew_all",
    "workspace_renew_plant",
    "workspace_retry_missed_plans",
    "workspace_stop_official_unit",
    "workspace_reopen_official_unit",
    "logout",
    "workspace_decision",
    "workspace_support_open",
    "workspace_tenant_trial",
    "workspace_passkey_verify",
    "workspace_invitation_reissue",
    "workspace_plant_restore",
    "workspace_tenant_restore",
    "workspace_invitation_revocation",
}
SEARCH_INPUT = re.compile(r'<input\b[^>]*\bid="searchbar"[^>]*>')
LINK = re.compile(r'\bhref="([^"<>]*)"')
SEARCH_ARGUMENT = re.compile(
    r"(?P<prefix>(?:\?|&amp;)(?:q=|_changelist_filters=q%3D))(?P<value>[^&#]*)"
)


def test_every_console_route_and_registration_has_a_data_boundary_check() -> None:
    patterns = [url for url in site.get_urls() if isinstance(url, URLPattern)]
    names = {url.name for url in patterns}
    assert len(patterns) == len(names)
    assert names == {name for name, _, _ in PAGES} | POST_ONLY | {None, "app_list", "view_on_site"}
    assert set(site._registry) == set(RECORD_MODELS)


def record_url(model: type[Model], view: str, *args: int | str) -> str:
    return reverse(f"admin:{model._meta.label_lower.replace('.', '_')}_{view}", args=args)


def company_mail(
    system: System, *, address: str = "person@company.example", **state: Any
) -> OutreachMail:
    written = {
        "submission": uuid4(),
        "tenant": system.tenant,
        "of_workspace": True,
        "firm_name": system.tenant.name,
        "subject": "Trial",
        "message": "Hello",
        "author": system.admin,
        "created_at": NOW,
    }
    mail = OutreachMail.objects.create(**written | state)
    OutreachRecipient.objects.create(
        mail=mail, role=RecipientRole.TO, name="Person", address=address
    )
    return mail


def company_mails(system: System) -> tuple[OutreachMail, OutreachMail]:
    sent: dict[str, Any] = {"planned_at": NOW, "transmit_started_at": NOW, "finished_at": NOW}
    return company_mail(system), company_mail(
        system, status=OutreachStatus.SENT, html="<p>Hello</p>", text="Hello", **sent
    )


def mails_that_differ(system: System) -> OutreachMail:
    """One of two drafts that leave together, each with a text of its own."""
    first = company_mail(system)
    company_mail(
        system,
        submission=first.submission,
        tenant=None,
        of_workspace=False,
        firm_name="Other Company",
        address="other@company.example",
        message="Good day",
    )
    return first


def company_offer(system: System) -> OutreachMail:
    mail, _sent = company_mails(system)
    OutreachMail.objects.filter(pk=mail.pk).update(kind=OutreachKind.OFFER)
    Offer.objects.create(
        year=2026,
        counter=13,
        mail=mail,
        plant_name="Plant",
        legal_name="Company",
        net_price=84000,
        vat_rate=20,
        total_price=100800,
        starts_on=NOW.date(),
        ends_on=NOW.date() + timedelta(days=365),
        valid_until=NOW.date(),
        terms_version=TERMS_VERSION,
    )
    OutreachFile.objects.create(mail=mail, name="offer.pdf", content=b"%PDF-")
    return mail


def console_pages(
    records: ConsoleRecords, pending_region_id: int, passkey_id: int
) -> list[tuple[str, int]]:
    system = records.system
    written, sent = company_mails(system)
    offered = company_offer(system)
    differing = mails_that_differ(system)
    LastMailDay.objects.create(
        plant=records.plant,
        day=NOW.date() + timedelta(days=20),
        trial=True,
        set_by=system.admin,
        set_at=NOW - timedelta(days=5),
    )
    submit_proof_request(
        client_ip=None,
        email=PROOF_ADDRESS,
        role=RequesterRole.PLANT_OWNER,
        company_name="",
        plant_name=records.plant.name,
        plant_eic="",
        province="Antalya",
        capacity_mw=None,
        language=Language.TR,
        notice_version=FIRST_PROOF_NOTICE_DATE,
        website="",
    )
    arguments = {
        "request_id": ProofRequest.objects.get(requester_email=PROOF_ADDRESS).pk,
        "run_id": held_run(NOW.replace(hour=0), fetched_at=NOW).pk,
        "change_id": records.change_id,
        "region_id": system.region.pk,
        "pending_region_id": pending_region_id,
        "entry": 1,
        "passkey_id": passkey_id,
        "tenant_id": system.tenant.pk,
        "plant_id": records.plant.pk,
        "user_id": system.member.pk,
        "contact_id": Contact.objects.create(
            tenant=system.tenant,
            address="contact@company.example",
            created_by=system.admin,
            created_at=NOW,
        ).pk,
        "submission": written.submission,
        "draft_mail_id": written.pk,
        "mail_id": sent.pk,
        "differing_submission": differing.submission,
        "differing_mail_id": differing.pk,
        "offer_submission": offered.submission,
        "offer_mail_id": offered.pk,
        "comparison_id": Comparison.objects.create(
            plant=records.plant,
            plant_name=records.plant.name,
            first_month=NOW.date(),
            last_month=NOW.date(),
            public=True,
            statement={},
            table=b"table",
            table_name="table.xlsx",
            created_at=NOW,
        ).pk,
    }
    pages = [
        (reverse(f"admin:{name}", args=[arguments[arg] for arg in args]), status)
        for name, args, status in PAGES
    ]
    for app in sorted({model._meta.app_label for model in RECORD_MODELS}):
        pages.append((reverse("admin:app_list", args=(app,)), 200))
    content_type = ContentType.objects.get_for_model(Plant)
    pages.append((reverse("admin:view_on_site", args=(content_type.pk, records.plant.pk)), 404))
    return pages


def record_pages() -> list[tuple[str, int]]:
    pages = []
    for model in RECORD_MODELS:
        pages.append((record_url(model, "changelist"), 200))
        ids = list(model._base_manager.order_by("pk").values_list("pk", flat=True))
        assert ids, model._meta.label
        for pk in ids:
            pages.extend((record_url(model, view, pk), 200) for view in ("change", "history"))
    return pages


def leaked_markers(html: str, query: str = "") -> list[str]:
    if query:
        value = f' value="{escape(query)}"'
        html = SEARCH_INPUT.sub(lambda match: match[0].replace(value, "", 1), html)
        html = LINK.sub(lambda match: f'href="{without_search_argument(match[1], query)}"', html)
    return [marker for marker in MARKERS if marker in html]


def without_search_argument(url: str, query: str) -> str:
    def strip_echo(match: re.Match[str]) -> str:
        prefix = match["prefix"]
        value = unquote_plus(match["value"])
        if "_changelist_filters=" in prefix:
            value = unquote_plus(value)
        return prefix if value == query else match[0]

    return SEARCH_ARGUMENT.sub(strip_echo, url)


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize(
    "uses_passkey", [pytest.param(False, id="bridge"), pytest.param(True, id="passkey")]
)
def test_the_console_keeps_customer_values_out_of_pages_and_records(
    console_records: ConsoleRecords,
    language: str,
    uses_passkey: bool,
) -> None:
    system = console_records.system
    pending = submit_region(
        Member(system.member),
        system.tenant.pk,
        name="Plant in review",
        latitude=39.91,
        longitude=32.8,
    )
    submitted_plant(replace(system, region=pending))
    bridge_client, bridge_operator = verified_admin(confirmed=False, enforce_csrf_checks=True)
    totp = Authenticator.objects.get(user=bridge_operator)
    assert totp.type == Authenticator.Type.TOTP

    passkey_operator = User.objects.create_user(
        username="passkey-operator", is_staff=True, is_superuser=True
    )
    passkey = PasskeyDevice().seed(passkey_operator, "Computer key")
    spare = PasskeyDevice().seed(passkey_operator, "Spare key")
    assert set(Authenticator.objects.filter(user=passkey_operator).values_list("pk", "type")) == {
        (passkey.pk, Authenticator.Type.WEBAUTHN),
        (spare.pk, Authenticator.Type.WEBAUTHN),
    }

    if uses_passkey:
        client, operator, factor = Client(enforce_csrf_checks=True), passkey_operator, passkey
        client.force_login(operator)
        with_proof(
            client, operator, "mfa", age=0, reauthenticated=False, type=factor.type, id=factor.pk
        )
    else:
        client, operator, factor = bridge_client, bridge_operator, totp
    client.defaults["HTTP_ACCEPT_LANGUAGE"] = language
    workspace_url = reverse("admin:workspace_tenant", args=(system.tenant.pk,))
    workspace = client.get(workspace_url)
    assert workspace.status_code == 200, workspace_url
    assert workspace.headers["Content-Language"] == language, workspace_url
    workspace_html = workspace.content.decode()
    support_url = reverse("admin:workspace_support_open", args=(system.tenant.pk,))
    assert f'<form method="post" action="{support_url}"' in workspace_html
    assert 'name="reason"' in workspace_html
    assert 'name="code"' not in workspace_html
    assert ('data-passkey-action="support"' in workspace_html) is uses_passkey
    assert MEMBER_ADDRESS in workspace_html

    with_proof(client, operator, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    add_url = reverse("admin:workspace_passkey_new")
    removal_url = reverse("admin:workspace_passkey_removal", args=(passkey.pk,))
    index_url = reverse("admin:index")
    with override(language):
        invitation = gettext("Protect the console with a passkey.")
        add_label = gettext("Add a passkey")
    bridge_notice = (
        f'<p class="notice" role="status" data-console-bridge>{escape(invitation)} '
        f'<a href="{add_url}">{escape(add_label)}</a></p>'
    )
    mode_markup = {
        reverse("admin:workspace_confirm"): {
            'name="code"': not uses_passkey,
            'data-passkey-action="confirm"': uses_passkey,
            'name="passkey" value="1"': uses_passkey,
        },
        reverse("admin:workspace_passkeys"): {
            f'href="{removal_url}"': uses_passkey,
            "Computer key": uses_passkey,
            "Spare key": uses_passkey,
        },
        add_url: {'data-passkey-action="enroll"': True, "data-passkey-bridge": not uses_passkey},
        removal_url: {'data-passkey-action="removal"': uses_passkey, "Computer key": uses_passkey},
    }
    pages = dict(console_pages(console_records, pending.pk, passkey.pk))
    if not uses_passkey:
        pages[removal_url] = 404
        # Emails and sales packs open only with a passkey.
        emails = reverse("admin:workspace_emails")
        passkey_only = {
            reverse(
                "admin:workspace_plant_evidence_pack",
                args=(system.tenant.pk, console_records.plant.pk),
            ),
            reverse(
                "admin:workspace_plant_trial_pack",
                args=(system.tenant.pk, console_records.plant.pk),
            ),
        }
        pages |= {url: 403 for url in pages if url.startswith(emails) or url in passkey_only}
    proof_queue = reverse("admin:workspace_proof_requests")
    leaks = []
    if markers := leaked_markers(workspace_html):
        leaks.append(f"{workspace_url} {markers}")
    draft_people_url = next(
        page_url
        for page_url in pages
        if page_url.startswith(reverse("admin:workspace_emails"))
        and "/drafts/" in page_url
        and page_url.endswith("/people/")
    )
    for url, status in [*pages.items(), *record_pages()]:
        response = client.get(url)
        assert response.status_code == status, url
        assert response.headers["Content-Language"] == language, url
        html = response.content.decode(errors="replace")
        assert (PROOF_ADDRESS in html) is (uses_passkey and url.startswith(proof_queue)), url
        if url == index_url:
            SimpleTestCase().assertInHTML(bridge_notice, html, count=int(not uses_passkey))
            assert (invitation in html) is (not uses_passkey), url
        for marker, expected in mode_markup.get(url, {}).items():
            assert (marker in html) is expected, (url, marker)
        if markers := leaked_markers(html):
            # Passkey-gated outreach recipient pickers intentionally offer forecast-email addresses.
            if uses_passkey and url == draft_people_url:
                markers = [m for m in markers if m != MARKER_RECIPIENT]
            if markers:
                leaks.append(f"{url} {markers}")

    for model in RECORD_MODELS:
        searchable = bool(site._registry[model].search_fields)
        url = record_url(model, "changelist")
        for query in MARKERS:
            response = client.get(url, {"q": query})
            assert response.status_code == 200, (url, query)
            if searchable:
                assert response.context["cl"].result_count == 0, (url, query)
            if markers := leaked_markers(response.content.decode(), query):
                leaks.append(f"{url} q={query} {markers}")

    for name in ("workspace_plants", "workspace_tenants"):
        url = reverse(f"admin:{name}")
        for query in MARKERS:
            response = client.get(url, {"q": query})
            assert response.status_code == 200, (url, query)
            assert response.context["page_obj"].paginator.count == 0, (url, query)

    for name, args in (("workspace_plant", (system.region.pk,)), ("workspace_operations", ())):
        assert (
            console_records.plant.name.encode()
            in client.get(reverse(f"admin:{name}", args=args)).content
        )
    assert not leaks, "\n".join(leaks)
    detail = client.get(record_url(NotificationDelivery, "change", console_records.delivery.pk))
    assert '<div class="readonly">1</div>' in detail.content.decode()


def test_first_kgup_console_keeps_provider_values_scoped_to_the_selected_plant(
    console_records: ConsoleRecords,
) -> None:
    system = console_records.system
    other_tenant = Tenant.objects.create(name="Unrelated workspace")
    other_member = User.objects.create_user(username="unrelated-member")
    Membership.objects.create(user=other_member, tenant=other_tenant, role=WorkspaceRole.ADMIN)
    other_region = submit_region(
        Member(other_member),
        other_tenant.pk,
        name="Unrelated region",
        latitude=41,
        longitude=30,
    )
    other_plant = Plant.objects.create(region=other_region, name=other_region.name)
    for plant, name, eic in (
        (console_records.plant, "Selected market unit", "40W0000000000001"),
        (other_plant, "Unrelated market unit", "40W0000000000002"),
    ):
        mapping = OfficialScheduleMapping.objects.create(plant=plant, starts_on=NOW.date())
        OfficialScheduleUnit.objects.create(
            mapping=mapping, organization_id=42, uevcb_id=51, uevcb_eic=eic, name=name
        )
        snapshot = OfficialScheduleSnapshot.objects.create(
            mapping=mapping, target_date=NOW.date(), retrieved_at=NOW, content_sha256="0" * 64
        )
        OfficialScheduleHour.objects.create(
            snapshot=snapshot, interval_start=NOW, planned_mwh=Decimal(str(MARKER_METER))
        )

    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    client, _ = verified_admin()
    history = client.get(url)
    assert history.status_code == 200
    assert b"Selected market unit" not in history.content
    assert not leaked_markers(history.content.decode())
    response = client.get(f"{url}?advanced=1")
    assert response.status_code == 200
    html = response.content.decode()
    assert "Selected market unit" in html
    assert "40W0000000000001" in html
    assert "Unrelated market unit" not in html
    assert "40W0000000000002" not in html
    assert not leaked_markers(html)

    outsider = Client()
    outsider.force_login(other_member)
    denied = outsider.get(f"{url}?advanced=1")
    assert denied.status_code == 302
    assert denied.headers["Location"].startswith(reverse("admin:login") + "?")
    assert b"Selected market unit" not in denied.content


@pytest.mark.parametrize(
    ("model", "lookup", "value"),
    [
        (OutboundMail, "recipient__icontains", MARKER_MAIL),
        (OutboundMail, "context__to_email__startswith", MARKER_MAIL_CONTEXT),
        (PlantEvent, "details__file_name", MARKER_UPLOAD),
        (NotificationDelivery, "prepared_message__icontains", str(MARKER_FORECAST)),
        (MethodIssue, "payloads__icontains", str(MARKER_FORECAST)),
        (MethodIssue, "diagnostics__icontains", str(MARKER_FORECAST)),
    ],
)
def test_the_console_refuses_filters_on_hidden_values(
    console_records: ConsoleRecords, model: type[Model], lookup: str, value: str
) -> None:
    client, _ = verified_admin()
    listed = client.get(record_url(model, "changelist"), {lookup: value})
    selected = list(listed.context["cl"].result_list) if listed.status_code == 200 else []
    assert (listed.status_code, selected) == (400, [])


def test_each_console_record_list_allows_only_its_declared_filters(
    console_records: ConsoleRecords,
) -> None:
    client, _ = verified_admin()
    mismatches = []
    for model in RECORD_MODELS:
        model_admin = site._registry[model]
        filters = {item for item in model_admin.list_filter if isinstance(item, str)}
        hierarchy = model_admin.date_hierarchy
        url = record_url(model, "changelist")
        row = model._base_manager.order_by("pk").first()
        assert row is not None
        for field in model._meta.concrete_fields:
            if field.name == hierarchy:
                continue
            value = field.value_from_object(row)
            lookup = f"{field.name}__exact" if value is not None else f"{field.name}__isnull"
            expected = 200 if field.name in filters else 400
            query = (
                "True" if value is None else field.value_to_string(row) if expected == 200 else "1"
            )
            response = client.get(url, {lookup: query})
            if response.status_code != expected:
                mismatches.append((model._meta.label, lookup, response.status_code, expected))
        for item in model_admin.list_filter:
            if isinstance(item, type) and issubclass(item, SimpleListFilter):
                parameter = item.parameter_name
                assert parameter is not None
                response = client.get(url, {parameter: console_records.system.region.pk})
                assert response.status_code == 200, (url, parameter)
        if hierarchy:
            response = client.get(url, {f"{hierarchy}__year": NOW.year})
            assert response.status_code == 200, (url, hierarchy)
    assert mismatches == []


def test_the_uncertain_mail_health_link_opens_the_mail_records() -> None:
    client, _ = verified_admin()
    url = record_url(OutboundMail, "changelist")
    assert client.get(f"{url}?status__exact=uncertain").status_code == 200


def test_the_plant_event_record_shows_operational_details(console_records: ConsoleRecords) -> None:
    event = PlantEvent.objects.get(
        plant=console_records.plant, action=PlantEventAction.PRODUCTION_CHANGED
    )
    client, _ = verified_admin()
    detail = client.get(record_url(PlantEvent, "change", event.pk))
    assert detail.status_code == 200
    assert b"&quot;origin&quot;: &quot;csv&quot;" in detail.content
    assert f"&quot;file_sha256&quot;: &quot;{'e' * 64}&quot;".encode() in detail.content
    assert MARKER_UPLOAD.encode() not in detail.content


def test_shadow_method_issues_stay_read_only_and_within_the_console_data_boundary(
    console_records: ConsoleRecords,
) -> None:
    live = MethodIssue.objects.get(plant=console_records.plant)
    shadow_slot = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    shadow = MethodIssue.objects.create(
        plant=console_records.plant,
        capacity=live.capacity,
        facts=live.facts,
        configuration=live.configuration,
        version=live.version,
        target_date=live.target_date,
        slot_at=shadow_slot,
        reference_at=shadow_slot,
        issued_at=shadow_slot,
        cutoff_at=live.cutoff_at,
        mode=live.mode,
        origin=MethodIssueOrigin.SHADOW,
        status=MethodIssueStatus.ISSUED,
        payloads={"60": {"energy_mwh": MARKER_FORECAST}},
        outage_scenarios={"note": MARKER_OUTAGE_TITLE},
        steps=[{"power_mw": MARKER_FORECAST}],
        stages={"note": MARKER_OUTAGE_NOTE},
        inputs={
            "target_runs": {
                "icon_global": {"id": 1, "initialised_at": "2026-12-20T00:00:00+00:00"},
                "ecmwf_ifs025": {"id": 2, "initialised_at": "2026-12-20T00:00:00+00:00"},
            }
        },
        diagnostics={"note": MARKER_OUTAGE_NOTE},
    )
    client, _ = verified_admin()
    region_id = console_records.system.region.pk

    plant_page = client.get(reverse("admin:workspace_plant", args=(region_id,)))
    assert plant_page.status_code == 200
    changelist_url = record_url(MethodIssue, "changelist")
    assert f"{changelist_url}?region={region_id}".encode() in plant_page.content
    assert b"Forecast issues" in plant_page.content

    deferred = ("payloads", "outage_scenarios", "steps", "stages", "diagnostics")
    with CaptureQueriesContext(connection) as list_queries:
        listed = client.get(changelist_url, {"origin__exact": "shadow", "region": str(region_id)})
    assert listed.status_code == 200
    assert list(listed.context["cl"].result_list) == [shadow]
    assert not leaked_markers(listed.content.decode())
    list_sql = "\n".join(
        q["sql"] for q in list_queries.captured_queries if q["sql"].startswith("SELECT")
    )
    assert [field for field in deferred if f'"{field}"' in list_sql] == []

    change_url = record_url(MethodIssue, "change", shadow.pk)
    with CaptureQueriesContext(connection) as detail_queries:
        detail = client.get(change_url)
    assert detail.status_code == 200
    html = detail.content.decode()
    assert "Weather runs" in html
    assert "ecmwf_ifs025: 2026-12-20T00:00:00+00:00" in html
    assert "icon_global: 2026-12-20T00:00:00+00:00" in html
    assert not leaked_markers(html)
    assert 'name="_save"' not in html
    detail_sql = "\n".join(
        q["sql"] for q in detail_queries.captured_queries if q["sql"].startswith("SELECT")
    )
    assert [field for field in deferred if f'"{field}"' in detail_sql] == []

    assert client.post(change_url, {}).status_code == 403
    assert client.get(f"{changelist_url}add/").status_code == 404
    assert client.get(f"{changelist_url}{shadow.pk}/delete/").status_code == 404

    Region.objects.filter(pk=region_id).update(deleted_at=timezone.now())
    after_trash = client.get(changelist_url)
    assert after_trash.status_code == 200
    assert not after_trash.context["cl"].queryset.filter(pk=shadow.pk).exists()


def test_meter_readings_have_no_console_records(console_records: ConsoleRecords) -> None:
    client, _ = verified_admin()
    row = console_records.observation
    assert [
        client.get(f"/admin/plants/productionobservation/{suffix}").status_code
        for suffix in ("", f"{row.pk}/change/", f"{row.pk}/history/")
    ] == [404, 404, 404]


def test_each_plant_event_declares_the_details_the_console_may_show() -> None:
    allowed = getattr(events, "CONSOLE_PLANT_EVENT_DETAILS", None)
    assert allowed is not None
    assert set(allowed) == set(PlantEventAction)
    for action, keys in allowed.items():
        assert keys <= events.PLANT_EVENT_DETAILS[action].keys(), action
    assert "file_name" not in allowed[PlantEventAction.PRODUCTION_CHANGED]


def test_workspaces_keep_member_and_invitation_addresses(console_records: ConsoleRecords) -> None:
    client, _ = verified_admin()
    tenant = console_records.system.tenant
    detail = client.get(reverse("admin:workspace_tenant", args=(tenant.pk,)))
    assert detail.status_code == 200
    for address in (MEMBER_ADDRESS, INVITATION_ADDRESS):
        assert address.encode() in detail.content
    listed = client.get(reverse("admin:workspace_tenants"), {"q": MEMBER_ADDRESS})
    assert reverse("admin:workspace_tenant", args=(tenant.pk,)).encode() in listed.content


def test_the_plant_page_links_to_its_forecast_email_records(
    console_records: ConsoleRecords,
) -> None:
    system = console_records.system
    other = submit_region(
        Member(system.member),
        system.tenant.pk,
        name="Other",
        latitude=41,
        longitude=30,
    )
    other_schedule = ReminderSchedule.objects.create(
        region=other, configured_by=system.member, effective_from=NOW
    )
    other_delivery = NotificationDelivery.objects.create(
        region_revision=other.revision,
        schedule=other_schedule,
        scheduled_for=NOW,
        preparation_deadline=NOW,
        available_at=NOW,
    )
    client, _ = verified_admin()
    region_id = system.region.pk
    page = client.get(reverse("admin:workspace_plant", args=(region_id,)))
    link = f"{record_url(NotificationDelivery, 'changelist')}?region={region_id}"
    assert f'href="{link}">Forecast email history</a>'.encode() in page.content
    listed = client.get(link)
    assert listed.status_code == 200
    assert list(listed.context["cl"].result_list) == [console_records.delivery]
    other_list = client.get(f"{record_url(NotificationDelivery, 'changelist')}?region={other.pk}")
    assert list(other_list.context["cl"].result_list) == [other_delivery]


@pytest.mark.parametrize(
    ("language", "label", "plural", "singular"),
    [
        ("en", "Recipients", "3 recipients", "1 recipient"),
        (
            "tr",
            "Al\u0131c\u0131lar",
            "3 al\u0131c\u0131",
            "1 al\u0131c\u0131",
        ),
    ],
)
def test_console_counts_the_frozen_envelope_and_only_active_candidates_before_transmit(
    console_records: ConsoleRecords,
    language: str,
    label: str,
    plural: str,
    singular: str,
) -> None:
    delivery = console_records.delivery
    freeze(delivery, [MARKER_RECIPIENT, "second@example.com", "third@example.com"])
    delivery.recipient_rows.exclude(address=MARKER_RECIPIENT).update(revoked=True)
    client, _ = verified_admin()
    client.defaults["HTTP_ACCEPT_LANGUAGE"] = language
    operations = reverse("admin:workspace_operations")
    plant = reverse("admin:workspace_plant", args=(console_records.system.region.pk,))
    for count, plant_text, transmit in ((1, singular, None), (3, plural, NOW)):
        delivery.transmit_started_at = transmit
        delivery.save(update_fields=("transmit_started_at",))
        assert f'<td data-label="{label}">{count}</td>'.encode() in client.get(operations).content
        assert f'<p class="row-meta">{plant_text}</p>'.encode() in client.get(plant).content


@pytest.mark.parametrize(
    ("language", "label"), [("en", "Recipients"), ("tr", "Al\u0131c\u0131lar")]
)
def test_operations_shows_zero_as_a_recipient_count(
    console_records: ConsoleRecords, language: str, label: str
) -> None:
    console_records.delivery.recipient_rows.update(revoked=True)
    client, _ = verified_admin()
    response = client.get(reverse("admin:workspace_operations"), HTTP_ACCEPT_LANGUAGE=language)
    assert response.status_code == 200
    assert f'<td data-label="{label}">0</td>'.encode() in response.content


@pytest.mark.parametrize(
    ("language", "empty"), [("en", "No recipients"), ("tr", "Al\u0131c\u0131 yok")]
)
@pytest.mark.parametrize(
    "error",
    [NotificationDeliveryError.NO_RECIPIENTS, NotificationDeliveryError.INVALID_RECIPIENT, ""],
)
def test_plant_delivery_shows_one_zero_recipient_line(
    console_records: ConsoleRecords, language: str, empty: str, error: str
) -> None:
    delivery = console_records.delivery
    delivery.status = NotificationDeliveryStatus.SKIPPED
    delivery.last_error = error
    delivery.save(update_fields=("status", "last_error"))
    delivery.recipient_rows.update(revoked=True)
    client, _ = verified_admin()
    plant = reverse("admin:workspace_plant", args=(console_records.system.region.pk,))
    response = client.get(plant, HTTP_ACCEPT_LANGUAGE=language)
    assert response.status_code == 200
    assert response.content.count(f'<p class="row-meta">{empty}</p>'.encode()) == 1


@pytest.mark.parametrize(
    ("kind", "complete", "note"),
    [
        ("current", False, "Partial forecast"),
        ("unavailable", None, "Forecast unavailable"),
    ],
)
def test_delivery_outcomes_keep_their_operational_context(
    console_records: ConsoleRecords,
    kind: str,
    complete: bool | None,
    note: str,
) -> None:
    delivery = console_records.delivery
    NotificationDelivery.objects.filter(pk=delivery.pk).update(
        forecast_kind=kind,
        forecast_complete=complete,
        prepared_at=NOW,
        status="sent",
        sent_at=NOW,
        transmit_started_at=NOW,
        attempts=3,
    )
    client, _ = verified_admin()
    operations = client.get(reverse("admin:workspace_operations"))
    for text in (
        f'<span class="row-meta">{note}</span>',
        ">Sent</span>",
        '<td data-label="Attempts">3</td>',
        'data-label="Scheduled for"><time',
        'data-label="Accepted"><time',
        'data-label="Last error">',
    ):
        assert text.encode() in operations.content

    plant = client.get(reverse("admin:workspace_plant", args=(console_records.system.region.pk,)))
    assert b">Sent</span> <time" in plant.content
    detail = client.get(record_url(NotificationDelivery, "change", delivery.pk))
    assert b'<div class="readonly">Sent</div>' in detail.content
    for field in ("attempts", "last_error", "scheduled_for", "sent_at"):
        assert f"field-{field}".encode() in detail.content


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_code_wait_denies_holder_reads_and_connection_actions_during_any_visit(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.accounts.models import UserLanguagePreference
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.models import PlantCodeProposal
    from tests.support.meter_periods import CODE
    from tests.support.plant_operations import make_plant
    from tests.support.support_visits import operator_in_visit, operator_session

    system, plant = make_plant(monkeypatch, label="visit", eic=CODE)
    client, visit = operator_in_visit(system.tenant)
    UserLanguagePreference.objects.create(user=visit.user, language=language)
    tr = language == "tr"
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    holder = f"/admin/plants/{plant.region_id}/code-holder/"
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    proposal.outcome = "not_found"
    proposal.looked_up_at = NOW
    proposal.save()
    for session in (client, operator_session(visit.user)):
        with CaptureQueriesContext(connection) as protected:
            assert session.get("/admin/weather-grid/").status_code == 403
            assert session.get("/admin/weather-grid/1/").status_code == 403
            refused = session.post("/admin/weather-grid/1/", {"reason": "invalid"})
            assert refused.status_code == 403
            assert (
                "destek ziyaretini bitirin" if tr else "End the active support visit"
            ) in refused.content.decode()
        assert not any(
            table in query["sql"]
            for query in protected
            for table in ("hosted_weather_weathergrid", "plants_plant", "regions_region")
        )
        with CaptureQueriesContext(connection) as queries:
            refusal = session.get(holder)
        assert refusal.status_code == 404
        assert not any(
            'FROM "plants_plant"' in q["sql"] or "metering_epiasconnection" in q["sql"]
            for q in queries
        )
        page = session.get(url)
        assert page.status_code == 200
        assert holder not in page.content.decode()
        assert b'value="epias_connect"' not in page.content
        for action in (
            "epias_connect",
            "epias_connect_proposal",
            "epias_reconnect",
            "epias_resolve_contradiction",
        ):
            response = session.post(
                url,
                {
                    "action": action,
                    "epias-expected_version": plant_code_state(plant).version,
                    "epias-proposal_id": proposal.pk,
                    "epias-provider_plant_id": 7,
                },
            )
            assert response.status_code == 400
            assert (
                "Piyasa kodu bağlamadan önce etkin destek ziyaretini sonland\u0131r\u0131n."
                if tr
                else "End the active support visit before connecting a market code."
            ) in response.content.decode()
    assert plant_code_state(plant).proposal.state == "not_found"

    proposal.outcome = "matched"
    proposal.provider_plant_id = 7
    proposal.epias_name = ""
    proposal.save(update_fields=("outcome", "provider_plant_id", "epias_name"))
    retry_page = client.get(url)
    assert retry_page.status_code == 200
    assert retry_page.content.count(b'value="epias_retry"') == 1
    assert holder not in retry_page.content.decode()
