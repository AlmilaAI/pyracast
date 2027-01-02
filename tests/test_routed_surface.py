from collections.abc import Callable, Iterator
from json import loads
from pathlib import Path
from typing import Any

import pytest
from django.contrib import admin as django_admin
from django.contrib.auth.models import User
from django.test import Client
from django.urls import NoReverseMatch, URLPattern, URLResolver, get_resolver, reverse

from pyracast.accounts.headless import ManageEmailView
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.notifications.models import NotificationSettings
from pyracast.platform_admin.site import site
from tests.support.api import verified_admin
from tests.support.domain import make_system

TENANT = "api/tenants/<int:tenant_id>/"
REGION = TENANT + "regions/<int:region_id>/"
PLANT = REGION + "plants/<int:plant_id>/"
API_ROUTES = sorted(
    [
        ("api/accounts/google/login/callback/", ()),
        ("api/accounts/microsoft/login/callback/", ()),
        ("api/csp-reports/", ("POST",)),
        ("api/email-refusals/", ("POST",)),
        ("api/email-refusals/preview/", ("POST",)),
        ("api/feeds/<int:tenant_id>/portfolio.csv", ("GET",)),
        ("api/feeds/<int:tenant_id>/portfolio.xlsx", ("GET",)),
        ("api/forecast-email/one-click/<str:token>/", ("POST",)),
        ("api/forecast-email/stop/", ("POST",)),
        ("api/forecast-email/stop/preview/", ("POST",)),
        ("api/installer/", ("POST",)),
        ("api/invitations/accept/", ("POST",)),
        ("api/invitations/preview/", ("POST",)),
        ("api/proof-requests/", ("POST",)),
        ("api/proofs/export/", ("POST",)),
        ("api/proofs/view/", ("POST",)),
        ("api/session/", ("GET",)),
        ("api/session/support/editing/", ("POST",)),
        ("api/session/support/end/", ("POST",)),
        ("api/session/language/", ("POST",)),
        ("api/tenants/", ("GET", "POST")),
        (TENANT + "change-requests/", ("GET",)),
        (TENANT + "change-requests/<int:request_id>/", ("GET",)),
        (TENANT + "change-requests/<int:request_id>/approve/", ("POST",)),
        (TENANT + "change-requests/<int:request_id>/reject/", ("POST",)),
        (TENANT + "change-requests/<int:request_id>/seen/", ("POST",)),
        (TENANT + "change-requests/seen/", ("POST",)),
        (TENANT + "change-requests/<int:request_id>/withdraw/", ("POST",)),
        (TENANT + "feed-tokens/", ("GET", "POST")),
        (TENANT + "feed-tokens/<int:token_id>/", ("DELETE",)),
        (TENANT + "feed-tokens/<int:token_id>/rotate/", ("POST",)),
        (TENANT + "invitations/", ("GET", "POST")),
        (TENANT + "invitations/<int:invitation_id>/", ("DELETE",)),
        (TENANT + "invitations/<int:invitation_id>/resend/", ("POST",)),
        (TENANT + "links/installer/", ("POST",)),
        (TENANT + "links/", ("GET", "POST")),
        (TENANT + "members/", ("GET",)),
        (TENANT + "members/<int:user_id>/", ("DELETE",)),
        (TENANT + "outage-acknowledgements/", ("GET",)),
        (TENANT + "portfolio.csv", ("GET",)),
        (TENANT + "portfolio.xlsx", ("GET",)),
        (TENANT + "registered-plants/", ("GET",)),
        (TENANT + "sites/", ("GET", "POST")),
        (TENANT + "sites/location-check/", ("POST",)),
        (TENANT + "sites/preview/", ("POST",)),
        (TENANT + "terms/", ("POST",)),
        (TENANT + "trash/regions/", ("GET",)),
        (TENANT + "unreachable-addresses/", ("GET",)),
        (TENANT + "unreachable-addresses/<int:entry_id>/", ("POST",)),
        (REGION, ("DELETE",)),
        (REGION + "location-change-requests/", ("GET", "POST")),
        (REGION + "location-change-requests/<int:request_id>/withdraw/", ("POST",)),
        (REGION + "plants/", ("GET", "POST")),
        (REGION + "reminders/", ("GET", "PUT")),
        (REGION + "reminders/preview/", ("POST",)),
        (REGION + "reminders/resume/", ("POST",)),
        (REGION + "restore/", ("POST",)),
        (REGION + "resubmit/", ("POST",)),
        (PLANT, ("PUT",)),
        (PLANT + "capacity/", ("POST",)),
        (PLANT + "change-requests/incidents/", ("POST",)),
        (PLANT + "change-requests/production/", ("POST",)),
        (PLANT + "code/", ("GET", "POST")),
        (PLANT + "days/", ("GET",)),
        (PLANT + "error-cost/", ("GET",)),
        (PLANT + "error-cost/export/", ("GET",)),
        (PLANT + "export/", ("GET",)),
        (PLANT + "filed-plan/", ("GET", "POST")),
        (PLANT + "filed-plan/retract/", ("POST",)),
        (PLANT + "forecast/", ("GET",)),
        (PLANT + "forecast/export/", ("GET",)),
        (PLANT + "forecast/return-hours/", ("GET",)),
        (PLANT + "panel-care/", ("GET", "PUT")),
        (PLANT + "forecast-interval/", ("PUT",)),
        (PLANT + "outage-candidates/", ("GET",)),
        (PLANT + "outage-candidates/<int:candidate_id>/confirm/", ("POST",)),
        (PLANT + "outage-candidates/<int:candidate_id>/link/", ("POST",)),
        (PLANT + "outage-candidates/<int:candidate_id>/reject/", ("POST",)),
        (PLANT + "outage-candidates/<int:candidate_id>/take-back/", ("POST",)),
        (PLANT + "outages/", ("GET", "POST")),
        (PLANT + "outages/price-stops/", ("PUT",)),
        (PLANT + "outages/<int:incident_id>/", ("PUT",)),
        (PLANT + "outages/<int:incident_id>/cancel/", ("POST",)),
        (PLANT + "outages/<int:incident_id>/resolve/", ("POST",)),
        (PLANT + "outages/<int:incident_id>/still-open/", ("POST",)),
        (PLANT + "outages/<int:incident_id>/acknowledge/", ("POST",)),
        (PLANT + "outages/<int:incident_id>/acknowledgements/", ("GET",)),
        (PLANT + "performance/", ("GET",)),
        (PLANT + "performance/export/", ("GET",)),
        (PLANT + "production-plan/", ("POST",)),
        (PLANT + "production-source/", ("GET",)),
        (PLANT + "inverters/", ("GET",)),
        (PLANT + "production/", ("GET",)),
        (PLANT + "production/changes/", ("POST",)),
        (PLANT + "production/changes/preview/", ("POST",)),
        (PLANT + "production/imports/", ("GET", "POST")),
        (PLANT + "production/imports/<int:job_id>/", ("GET",)),
        (PLANT + "production/imports/<int:job_id>/answers/", ("POST",)),
        (PLANT + "production/imports/<int:job_id>/confirm/", ("POST",)),
        (PLANT + "production/imports/<int:job_id>/cancel/", ("POST",)),
        (PLANT + "production/imports/<int:job_id>/refused.xlsx", ("GET",)),
        (PLANT + "regime/", ("POST",)),
    ]
)
AUTH = "api/auth/browser/v1/"
AUTH_ROUTES = sorted(
    AUTH + route
    for route in (
        "account/authenticators",
        "account/authenticators/recovery-codes",
        "account/authenticators/totp",
        "account/authenticators/webauthn",
        "account/email",
        "account/password/change",
        "account/providers",
        "auth/2fa/authenticate",
        "auth/2fa/reauthenticate",
        "auth/email/verify",
        "auth/email/verify/resend",
        "auth/login",
        "auth/password/request",
        "auth/password/reset",
        "auth/provider/complete",
        "auth/provider/redirect",
        "auth/provider/signup",
        "auth/reauthenticate",
        "auth/reauthenticate/code/confirm",
        "auth/reauthenticate/code/request",
        "auth/session",
        "auth/sessions",
        "auth/signup",
        "auth/webauthn/authenticate",
        "auth/webauthn/login",
        "auth/webauthn/reauthenticate",
        "config",
    )
)
CONSOLE_ROUTES = sorted(
    [
        "admin/",
        "admin/(?P<url>.*)$",
        "admin/^(?P<app_label>notifications|orchestration|regions|plants|accounts|incidents)/$",
        "admin/confirm/",
        "admin/emails/",
        "admin/emails/<int:mail_id>/",
        "admin/emails/<int:mail_id>/confirmation/",
        "admin/emails/<int:mail_id>/file/",
        "admin/emails/<int:mail_id>/invoice/",
        "admin/emails/<int:mail_id>/invoice/cancellation/",
        "admin/emails/<int:mail_id>/invoice/payment/",
        "admin/emails/<int:mail_id>/offer/",
        "admin/emails/<int:mail_id>/preview/",
        "admin/emails/<int:mail_id>/reminder/",
        "admin/emails/<int:mail_id>/table/",
        "admin/emails/company/",
        "admin/emails/comparison/",
        "admin/emails/comparisons/<int:comparison_id>/",
        "admin/emails/contacts/<int:contact_id>/deletion/",
        "admin/emails/drafts/<uuid:submission>/",
        "admin/emails/drafts/<uuid:submission>/<int:mail_id>/",
        "admin/emails/drafts/<uuid:submission>/<int:mail_id>/deletion/",
        "admin/emails/drafts/<uuid:submission>/<int:mail_id>/people/",
        "admin/emails/drafts/<uuid:submission>/<int:mail_id>/preview/",
        "admin/emails/drafts/<uuid:submission>/<int:mail_id>/text/",
        "admin/emails/drafts/<uuid:submission>/deletion/",
        "admin/emails/drafts/<uuid:submission>/file/",
        "admin/emails/drafts/<uuid:submission>/offer/",
        "admin/emails/drafts/<uuid:submission>/preview/",
        "admin/emails/drafts/<uuid:submission>/text/",
        "admin/emails/offer/",
        "admin/emails/people/",
        "admin/emails/plants/",
        "admin/emails/plants/<int:plant_id>/",
        "admin/emails/plants/<int:plant_id>/figures/",
        "admin/emails/proof-requests/",
        "admin/emails/proof-requests/<int:request_id>/",
        "admin/emails/proof-requests/<int:request_id>/decline/",
        "admin/emails/proof-requests/<int:request_id>/erase/",
        "admin/emails/proof-requests/<int:request_id>/mark_insufficient_history/",
        "admin/emails/proof-requests/<int:request_id>/release/",
        "admin/emails/proof-requests/<int:request_id>/revoke/",
        "admin/emails/proof-requests/<int:request_id>/verify/",
        "admin/emails/refusals/",
        "admin/emails/refusals/<int:refusal_id>/entered/",
        "admin/emails/refusals/<int:refusal_id>/withdraw/",
        "admin/emails/returned/",
        "admin/emails/returned/<int:entry_id>/mistake/",
        "admin/emails/returned/new/",
        "admin/emails/sender/",
        "admin/emails/sent/",
        "admin/emails/stop/",
        "admin/emails/text/",
        "admin/jsi18n/",
        "admin/language/",
        "admin/login/",
        "admin/logout/",
        "admin/market-collection/",
        "admin/market-collection/<int:collection_id>/stop/",
        "admin/market-collection/<int:collection_id>/reopen/",
        "admin/market-collection/incidents/<int:incident_id>/recheck/",
        "admin/market-rules/",
        "admin/operations/",
        "admin/operations/incidents/<int:incident_id>/check/",
        "admin/operations/past-forecasts/",
        "admin/operations/units/<int:resource_id>/reopen/",
        "admin/operations/units/<int:resource_id>/stop/",
        "admin/passkeys/",
        "admin/passkeys/<int:authenticator_id>/removal/",
        "admin/passkeys/new/",
        "admin/passkeys/new/verify/",
        "admin/password_change/",
        "admin/plants/",
        "admin/plants/<int:region_id>/",
        "admin/plants/<int:region_id>/capacity/<int:entry>/layout/",
        "admin/plants/<int:region_id>/decision/",
        "admin/plants/<int:region_id>/deletion/",
        "admin/plants/<int:region_id>/deletion/final/",
        "admin/plants/<int:region_id>/details/",
        "admin/plants/<int:region_id>/last-email/",
        "admin/plants/<int:region_id>/official-schedules/",
        "admin/plants/<int:region_id>/restore/",
        "admin/plants/<int:region_id>/retrospective/",
        "admin/plants/<int:region_id>/retrospective/delete-estimates/",
        "admin/plants/<int:region_id>/retrospective/delete-live-forecasts/",
        "admin/plants/<int:region_id>/retrospective/progress/",
        "admin/plants/<int:region_id>/retrospective/preview/",
        "admin/plants/<int:region_id>/retrospective/renewal/",
        "admin/plans/retry/",
        "admin/r/<path:content_type_id>/<path:object_id>/",
        "admin/settings/",
        "admin/settings/deletions/",
        "admin/settings/past-days/",
        "admin/settings/weather/",
        "admin/settings/weather/runs/<int:run_id>/withdraw/",
        "admin/weather-grid/",
        "admin/weather-grid/<int:change_id>/",
        "admin/workspaces/",
        "admin/workspaces/new/",
        "admin/workspaces/<int:tenant_id>/",
        "admin/workspaces/<int:tenant_id>/administrator/",
        "admin/workspaces/<int:tenant_id>/call-record/",
        "admin/workspaces/<int:tenant_id>/deletion/",
        "admin/workspaces/<int:tenant_id>/deletion/final/",
        "admin/workspaces/<int:tenant_id>/designation/",
        "admin/workspaces/<int:tenant_id>/forecast-emails/",
        "admin/workspaces/<int:tenant_id>/forecast-emails/trial/",
        "admin/workspaces/<int:tenant_id>/invitations/new/",
        "admin/workspaces/<int:tenant_id>/invitations/<int:invitation_id>/reissue/",
        "admin/workspaces/<int:tenant_id>/invitations/<int:invitation_id>/revocation/",
        "admin/workspaces/<int:tenant_id>/members/<int:user_id>/",
        "admin/workspaces/<int:tenant_id>/members/<int:user_id>/removal/",
        "admin/workspaces/<int:tenant_id>/name/",
        "admin/workspaces/<int:tenant_id>/plants/<int:plant_id>/evidence-pack/",
        "admin/workspaces/<int:tenant_id>/plants/<int:plant_id>/trial-adoption/",
        "admin/workspaces/<int:tenant_id>/plants/<int:plant_id>/trial-pack/",
        "admin/workspaces/<int:tenant_id>/plants/new/",
        "admin/workspaces/<int:tenant_id>/open/",
        "admin/workspaces/<int:tenant_id>/restore/",
        "admin/workspaces/<int:tenant_id>/trial-roles/",
    ]
)
RECORD_BROWSER_MODELS = {
    "accounts.supportvisit",
    "accounts.tenant",
    "accounts.workspaceadminchange",
    "accounts.workspacememberremoval",
    "orchestration.dispatcherstatus",
    "incidents.stopdecision",
    "notifications.notificationdelivery",
    "notifications.notificationsettings",
    "notifications.outboundmail",
    "plants.methodissue",
    "plants.methodissuerefusal",
    "plants.methodissueversion",
    "plants.plant",
    "plants.plantconfiguration",
    "plants.plantevent",
    "regions.auditevent",
    "regions.region",
    "regions.regionlocationchangerequest",
}
RECORD_BROWSER_ROUTES = ("", "<path:object_id>/history/", "<path:object_id>/change/")


def _walk(
    patterns: list[URLPattern | URLResolver], prefix: str = ""
) -> Iterator[tuple[str, Callable[..., Any]]]:
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _walk(pattern.url_patterns, prefix + str(pattern.pattern))
        else:
            yield prefix + str(pattern.pattern), pattern.callback


def _methods(callback: Callable[..., Any]) -> tuple[str, ...]:
    view = getattr(callback, "cls", None)
    if view is None:
        return ()
    return tuple(
        sorted(
            method.upper()
            for method in view.http_method_names
            if method not in {"head", "options"} and hasattr(view, method)
        )
    )


def _routes(prefix: str) -> list[tuple[str, Callable[..., Any]]]:
    return [
        (route, callback)
        for route, callback in _walk(get_resolver().url_patterns)
        if route.startswith(prefix)
    ]


def test_api_routes_equal_the_product_surface() -> None:
    routed = sorted(
        (route, _methods(callback))
        for route, callback in _routes("api/")
        if not route.startswith("api/auth/")
    )
    assert routed == API_ROUTES


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("method", ["get", "put"])
@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
def test_forecast_update_times_answer_404_for_workspace_roles(
    method: str, role: WorkspaceRole
) -> None:
    system = make_system(approved=True)
    Membership.objects.filter(tenant=system.tenant, user=system.member).update(role=role)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/collection-schedule/"
    response = getattr(client, method)(
        path, {"enabled": True, "times": ["08:40"]}, content_type="application/json"
    )
    assert response.status_code == 404


def test_the_published_api_has_no_forecast_update_time_schemas() -> None:
    path = Path(__file__).resolve().parents[1] / "web/openapi.json"
    schemas = loads(path.read_text(encoding="utf-8"))["components"]["schemas"]
    assert {
        "CollectionScheduleInput",
        "CollectionScheduleOutput",
        "CollectionStateEnum",
        "CollectionInactiveReasonEnum",
    }.isdisjoint(schemas)


def test_sign_in_routes_are_the_listed_allauth_views() -> None:
    assert sorted(route for route, _ in _routes("api/auth/")) == AUTH_ROUTES


def test_email_management_is_routed_once_to_the_project_view() -> None:
    (callback,) = [
        callback for route, callback in _routes("api/auth/") if route == AUTH + "account/email"
    ]
    assert getattr(callback, "view_class", None) is ManageEmailView


def test_console_routes_equal_the_operator_workspace() -> None:
    assert {model._meta.label_lower for model in site._registry} == RECORD_BROWSER_MODELS
    model_routes = {
        f"admin/{label.replace('.', '/')}/{suffix}"
        for label in RECORD_BROWSER_MODELS
        for suffix in RECORD_BROWSER_ROUTES
    }
    routed = [route for route, _ in _routes("admin/")]
    assert len(routed) == len(set(routed))
    assert sorted(set(routed) - model_routes) == CONSOLE_ROUTES
    assert model_routes <= set(routed)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "route"),
    [
        ("get", "account/phone"),
        ("post", "auth/code/confirm"),
        ("post", "auth/phone/verify"),
        ("post", "auth/phone/verify/resend"),
        ("post", "auth/reauthenticate/code/resend"),
        ("get", "auth/provider/token"),
        ("post", "auth/provider/token"),
        ("put", "auth/provider/token"),
    ],
)
def test_unlisted_allauth_routes_answer_404(method: str, route: str) -> None:
    client = Client(raise_request_exception=False)
    client.force_login(User.objects.create_user(username="member", email="member@example.com"))
    response = getattr(client, method)("/" + AUTH + route, {}, content_type="application/json")
    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("get", "/api/schema/"),
        ("post", "/api/platform/regions/{region}/approve/"),
        ("post", "/api/platform/regions/{region}/transition/"),
        ("get", "/api/tenants/{tenant}/regions/"),
        ("post", "/api/tenants/{tenant}/regions/"),
        ("get", "/api/tenants/{tenant}/sites/{region}/"),
        ("get", "/api/tenants/{tenant}/regions/{region}/plants/{plant}/observations/"),
        ("post", "/api/tenants/{tenant}/regions/{region}/plants/{plant}/observations/"),
        ("get", "/api/tenants/{tenant}/regions/{region}/plants/{plant}/reported-production/"),
    ],
)
def test_routes_without_a_product_caller_answer_404(method: str, suffix: str) -> None:
    system = make_system()
    client, _ = verified_admin()
    path = suffix.format(
        region=system.region.pk,
        tenant=system.tenant.pk,
        plant=1,
    )
    response = getattr(client, method)(path, {}, content_type="application/json")
    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("get", "regions/{region}/"),
        ("put", "regions/{region}/"),
        ("patch", "regions/{region}/"),
        ("get", "regions/{region}/plants/{plant}/"),
        ("put", "regions/{region}/plants/{plant}/production-source/"),
        ("delete", "regions/{region}/plants/{plant}/production-source/"),
    ],
)
def test_methods_without_a_product_caller_answer_405(method: str, suffix: str) -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/" + suffix.format(region=system.region.pk, plant=1)
    response = getattr(client, method)(path, {"name": "Renamed"}, content_type="application/json")
    assert response.status_code == 405
    system.region.refresh_from_db()
    assert system.region.name == "Site"


@pytest.mark.django_db
def test_form_encoded_body_answers_415() -> None:
    client = Client()
    response = client.post("/api/session/language/", {"language": "tr"})
    assert response.status_code == 415
    assert response.json()["code"] == "unsupported_media_type"


@pytest.mark.django_db
def test_permission_refusal_precedes_body_parsing() -> None:
    system = make_system()
    outsider = Client()
    outsider.force_login(User.objects.create_user(username="outsider"))
    response = outsider.post(f"/api/tenants/{system.tenant.pk}/sites/", {"name": "Form"})
    assert response.status_code == 403


@pytest.mark.django_db
def test_console_offers_no_bulk_or_raw_write_actions() -> None:
    system = make_system()
    client, _ = verified_admin()
    for model_admin in site._registry.values():
        request = client.get("/admin/").wsgi_request
        assert model_admin.get_actions(request) == {}
    settings_row, _ = NotificationSettings.objects.update_or_create(
        pk=1, defaults={"max_recipients": 5}
    )
    record = f"/admin/notifications/notificationsettings/{settings_row.pk}/"
    assert client.post(record + "change/", {"max_recipients": 9}).status_code == 403
    assert client.post(record + "delete/", {"post": "yes"}).status_code == 404
    add = "/admin/notifications/notificationsettings/add/"
    assert client.post(add, {"max_recipients": 9}).status_code == 404
    settings_row.refresh_from_db()
    assert settings_row.max_recipients == 5
    region_record = f"/admin/regions/region/{system.region.pk}/"
    assert client.get(region_record).status_code == 404
    assert client.get(region_record + "setup/").status_code == 404
    assert client.get(region_record + "change/").status_code == 200
    with pytest.raises(NoReverseMatch):
        reverse("admin:regions_region_setup", args=(system.region.pk,))
    assert client.get("/admin/autocomplete/").status_code == 404
    assert client.get("/admin/password_change/done/").status_code == 404
    assert django_admin.site._registry == {}
