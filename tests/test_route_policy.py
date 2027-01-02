import inspect
import json
import re
from collections.abc import Callable
from dataclasses import fields
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, cast
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpRequest
from django.test import Client, override_settings
from django.urls import get_resolver, path
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from pyracast.accounts import authorization
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, SupportVisit, Tenant, WorkspaceRole
from pyracast.api.permissions import ROUTE_POLICIES, Access, Policy, RoutePolicy
from pyracast.api.session import SessionView
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.operations import (
    mark_all_seen,
    mark_seen,
    submit_incident,
    submit_production,
    withdraw_request,
)
from pyracast.errors import ErrorCode, ForbiddenError
from pyracast.incidents.acknowledgements import acknowledge_incident
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.account_sessions import capture_security_events
from tests.support.api import verified_admin
from tests.support.domain import make_system, plant_today
from tests.support.route_requests import concrete, walk_routes
from tests.support.support_visits import (
    changes,
    editing_on,
    open_path,
    operator_in_visit,
    operator_session,
    reads,
    support_headers,
    visits,
)
from tests.support.workspace_screens import workspace_screens

OPENAPI = Path(__file__).resolve().parents[1] / "web" / "openapi.json"
TENANT = "api/tenants/<int:tenant_id>/"
REGION = TENANT + "regions/<int:region_id>/"
PLANT = REGION + "plants/<int:plant_id>/"
PUBLIC, ACCOUNT, MEMBER, ADMIN, PERSONAL, DIRECT_ADMIN, FEED = (
    "public",
    "account",
    "member",
    "admin",
    "personal",
    "direct_admin",
    "feed",
)
(
    FORECAST,
    DAYS,
    PLANT_EXPORT,
    IMPORT,
    REFUSED_ROWS,
    SUBMISSION,
    PLANT_SEARCH,
    INSTALLER,
    INVITATION,
    FEED_READ,
    PROOF_REQUEST,
    PROOF_VIEW,
) = (
    "forecast",
    "days",
    "plant_export",
    "production_import",
    "refused_rows",
    "submission",
    "plant_search",
    "installer",
    "invitation",
    "feed_read",
    "proof_request",
    "proof_view",
)
POLICIES: dict[str, dict[str, tuple[str, str | None]]] = {
    "api/csp-reports/": {"POST": (PUBLIC, None)},
    "api/session/": {"GET": (PUBLIC, None)},
    "api/session/language/": {"POST": (PUBLIC, None)},
    "api/session/support/end/": {"POST": (ACCOUNT, None)},
    "api/session/support/editing/": {"POST": (ACCOUNT, None)},
    "api/tenants/": {"GET": (ACCOUNT, None), "POST": (ACCOUNT, SUBMISSION)},
    "api/invitations/accept/": {"POST": (ACCOUNT, SUBMISSION)},
    "api/invitations/preview/": {"POST": (PUBLIC, INVITATION)},
    "api/forecast-email/one-click/<str:token>/": {"POST": (PUBLIC, INVITATION)},
    "api/forecast-email/stop/": {"POST": (PUBLIC, INVITATION)},
    "api/forecast-email/stop/preview/": {"POST": (PUBLIC, INVITATION)},
    "api/email-refusals/": {"POST": (PUBLIC, INVITATION)},
    "api/email-refusals/preview/": {"POST": (PUBLIC, INVITATION)},
    "api/proof-requests/": {"POST": (PUBLIC, PROOF_REQUEST)},
    "api/proofs/view/": {"POST": (PUBLIC, PROOF_VIEW)},
    "api/proofs/export/": {"POST": (PUBLIC, PROOF_VIEW)},
    "api/feeds/<int:tenant_id>/portfolio.csv": {"GET": (FEED, FEED_READ)},
    "api/feeds/<int:tenant_id>/portfolio.xlsx": {"GET": (FEED, FEED_READ)},
    TENANT + "change-requests/": {"GET": (MEMBER, None)},
    TENANT + "change-requests/<int:request_id>/": {"GET": (MEMBER, None)},
    TENANT + "change-requests/<int:request_id>/approve/": {"POST": (ADMIN, None)},
    TENANT + "change-requests/<int:request_id>/reject/": {"POST": (ADMIN, None)},
    TENANT + "change-requests/<int:request_id>/seen/": {"POST": (PERSONAL, None)},
    TENANT + "change-requests/seen/": {"POST": (PERSONAL, None)},
    TENANT + "change-requests/<int:request_id>/withdraw/": {"POST": (PERSONAL, None)},
    "api/installer/": {"POST": (PUBLIC, INSTALLER)},
    TENANT + "links/installer/": {"POST": (DIRECT_ADMIN, SUBMISSION)},
    TENANT + "links/": {"GET": (DIRECT_ADMIN, None), "POST": (DIRECT_ADMIN, SUBMISSION)},
    TENANT + "feed-tokens/": {"GET": (DIRECT_ADMIN, None), "POST": (DIRECT_ADMIN, SUBMISSION)},
    TENANT + "feed-tokens/<int:token_id>/": {"DELETE": (DIRECT_ADMIN, SUBMISSION)},
    TENANT + "feed-tokens/<int:token_id>/rotate/": {"POST": (DIRECT_ADMIN, SUBMISSION)},
    TENANT + "invitations/": {"GET": (ADMIN, None), "POST": (ADMIN, None)},
    TENANT + "invitations/<int:invitation_id>/": {"DELETE": (ADMIN, None)},
    TENANT + "invitations/<int:invitation_id>/resend/": {"POST": (ADMIN, None)},
    TENANT + "unreachable-addresses/": {"GET": (ADMIN, None)},
    TENANT + "unreachable-addresses/<int:entry_id>/": {"POST": (ADMIN, None)},
    TENANT + "terms/": {"POST": (ADMIN, None)},
    TENANT + "members/": {"GET": (ADMIN, None)},
    TENANT + "members/<int:user_id>/": {"DELETE": (ADMIN, None)},
    TENANT + "outage-acknowledgements/": {"GET": (MEMBER, None)},
    TENANT + "portfolio.csv": {"GET": (MEMBER, PLANT_EXPORT)},
    TENANT + "portfolio.xlsx": {"GET": (MEMBER, PLANT_EXPORT)},
    TENANT + "registered-plants/": {"GET": (ADMIN, PLANT_SEARCH)},
    TENANT + "sites/": {"GET": (MEMBER, None), "POST": (ADMIN, SUBMISSION)},
    TENANT + "sites/location-check/": {"POST": (ADMIN, SUBMISSION)},
    TENANT + "sites/preview/": {"POST": (MEMBER, None)},
    TENANT + "trash/regions/": {"GET": (ADMIN, None)},
    REGION: {"DELETE": (ADMIN, None)},
    REGION + "location-change-requests/": {
        "GET": (MEMBER, None),
        "POST": (ADMIN, SUBMISSION),
    },
    REGION + "location-change-requests/<int:request_id>/withdraw/": {"POST": (ADMIN, None)},
    REGION + "plants/": {"GET": (MEMBER, None), "POST": (ADMIN, None)},
    REGION + "reminders/": {"GET": (MEMBER, None), "PUT": (ADMIN, None)},
    REGION + "reminders/preview/": {"POST": (ADMIN, None)},
    REGION + "reminders/resume/": {"POST": (ADMIN, None)},
    REGION + "restore/": {"POST": (ADMIN, SUBMISSION)},
    REGION + "resubmit/": {"POST": (ADMIN, SUBMISSION)},
    PLANT: {"PUT": (ADMIN, None)},
    PLANT + "capacity/": {"POST": (ADMIN, None)},
    PLANT + "change-requests/incidents/": {"POST": (PERSONAL, SUBMISSION)},
    PLANT + "change-requests/production/": {"POST": (PERSONAL, IMPORT)},
    PLANT + "code/": {"GET": (ADMIN, None), "POST": (ADMIN, None)},
    PLANT + "days/": {"GET": (MEMBER, DAYS)},
    PLANT + "error-cost/": {"GET": (MEMBER, FORECAST)},
    PLANT + "error-cost/export/": {"GET": (MEMBER, FORECAST)},
    PLANT + "export/": {"GET": (MEMBER, PLANT_EXPORT)},
    PLANT + "forecast/": {"GET": (MEMBER, FORECAST)},
    PLANT + "forecast/export/": {"GET": (MEMBER, FORECAST)},
    PLANT + "forecast/return-hours/": {"GET": (MEMBER, FORECAST)},
    PLANT + "panel-care/": {"GET": (ADMIN, None), "PUT": (ADMIN, None)},
    PLANT + "forecast-interval/": {"PUT": (ADMIN, None)},
    PLANT + "outage-candidates/": {"GET": (MEMBER, None)},
    PLANT + "outage-candidates/<int:candidate_id>/confirm/": {"POST": (ADMIN, None)},
    PLANT + "outage-candidates/<int:candidate_id>/link/": {"POST": (ADMIN, None)},
    PLANT + "outage-candidates/<int:candidate_id>/reject/": {"POST": (ADMIN, None)},
    PLANT + "outage-candidates/<int:candidate_id>/take-back/": {"POST": (ADMIN, None)},
    PLANT + "outages/": {"GET": (MEMBER, None), "POST": (ADMIN, None)},
    PLANT + "outages/price-stops/": {"PUT": (ADMIN, None)},
    PLANT + "outages/<int:incident_id>/": {"PUT": (ADMIN, None)},
    PLANT + "outages/<int:incident_id>/cancel/": {"POST": (ADMIN, None)},
    PLANT + "outages/<int:incident_id>/resolve/": {"POST": (ADMIN, None)},
    PLANT + "outages/<int:incident_id>/still-open/": {"POST": (ADMIN, None)},
    PLANT + "outages/<int:incident_id>/acknowledge/": {"POST": (PERSONAL, None)},
    PLANT + "outages/<int:incident_id>/acknowledgements/": {"GET": (MEMBER, None)},
    PLANT + "performance/": {"GET": (MEMBER, FORECAST)},
    PLANT + "performance/export/": {"GET": (MEMBER, FORECAST)},
    PLANT + "filed-plan/": {"GET": (MEMBER, FORECAST), "POST": (PERSONAL, SUBMISSION)},
    PLANT + "filed-plan/retract/": {"POST": (PERSONAL, SUBMISSION)},
    PLANT + "production-plan/": {"POST": (ADMIN, IMPORT)},
    PLANT + "production-source/": {"GET": (MEMBER, None)},
    PLANT + "inverters/": {"GET": (MEMBER, None)},
    PLANT + "production/": {"GET": (MEMBER, None)},
    PLANT + "production/changes/": {"POST": (ADMIN, IMPORT)},
    PLANT + "production/changes/preview/": {"POST": (MEMBER, None)},
    PLANT + "production/imports/": {"GET": (ADMIN, None), "POST": (ADMIN, IMPORT)},
    PLANT + "production/imports/<int:job_id>/": {"GET": (ADMIN, None)},
    PLANT + "production/imports/<int:job_id>/answers/": {"POST": (ADMIN, IMPORT)},
    PLANT + "production/imports/<int:job_id>/confirm/": {"POST": (ADMIN, IMPORT)},
    PLANT + "production/imports/<int:job_id>/cancel/": {"POST": (ADMIN, IMPORT)},
    PLANT + "production/imports/<int:job_id>/refused.xlsx": {"GET": (ADMIN, REFUSED_ROWS)},
    PLANT + "regime/": {"POST": (ADMIN, None)},
}
ROLES = ("anonymous", "outsider", "platform_admin", "viewer", "workspace_admin")
SIGNED_OUT = {"anonymous": (401, "not_authenticated")}
NOT_A_MEMBER = {
    **SIGNED_OUT,
    "outsider": (403, "membership_required"),
    "platform_admin": (403, "membership_required"),
}
REFUSALS: dict[str, dict[str, tuple[int, str]]] = {
    PUBLIC: {},
    ACCOUNT: SIGNED_OUT,
    MEMBER: NOT_A_MEMBER,
    PERSONAL: NOT_A_MEMBER,
    ADMIN: {**NOT_A_MEMBER, "viewer": (403, "workspace_admin_required")},
    DIRECT_ADMIN: {**NOT_A_MEMBER, "viewer": (403, "workspace_admin_required")},
    FEED: dict.fromkeys(ROLES, (401, "feed_auth_invalid")),
}
OK, NO_CONTENT = (200, None), (204, None)
INVALID, NOT_FOUND = (400, "invalid_request"), (404, "not_found")
# Admitted roles' answers with a real tenant, region and plant, other ids absent and body {}.
ANSWERS: dict[str, dict[str, tuple[int, str | None]]] = {
    "api/csp-reports/": {"POST": (415, "unsupported_media_type")},
    "api/session/": {"GET": OK},
    "api/session/language/": {"POST": INVALID},
    "api/session/support/end/": {"POST": NO_CONTENT},
    "api/session/support/editing/": {"POST": INVALID},
    "api/tenants/": {"GET": OK, "POST": INVALID},
    "api/invitations/accept/": {"POST": INVALID},
    "api/invitations/preview/": {"POST": (400, "invitation_unavailable")},
    "api/forecast-email/one-click/<str:token>/": {"POST": (415, "unsupported_media_type")},
    "api/forecast-email/stop/": {"POST": INVALID},
    "api/forecast-email/stop/preview/": {"POST": INVALID},
    "api/email-refusals/": {"POST": NOT_FOUND},
    "api/email-refusals/preview/": {"POST": NOT_FOUND},
    "api/proof-requests/": {"POST": INVALID},
    "api/proofs/view/": {"POST": (404, "proof_unavailable")},
    "api/proofs/export/": {"POST": (404, "proof_unavailable")},
    "api/feeds/<int:tenant_id>/portfolio.csv": {"GET": (401, "feed_auth_invalid")},
    "api/feeds/<int:tenant_id>/portfolio.xlsx": {"GET": (401, "feed_auth_invalid")},
    TENANT + "change-requests/": {"GET": OK},
    TENANT + "change-requests/<int:request_id>/": {"GET": NOT_FOUND},
    TENANT + "change-requests/<int:request_id>/approve/": {"POST": INVALID},
    TENANT + "change-requests/<int:request_id>/reject/": {"POST": INVALID},
    TENANT + "change-requests/<int:request_id>/seen/": {"POST": NOT_FOUND},
    TENANT + "change-requests/seen/": {"POST": OK},
    TENANT + "change-requests/<int:request_id>/withdraw/": {"POST": NOT_FOUND},
    "api/installer/": {"POST": NOT_FOUND},
    TENANT + "links/installer/": {"POST": INVALID},
    TENANT + "links/": {"GET": OK, "POST": INVALID},
    TENANT + "feed-tokens/": {"GET": OK, "POST": INVALID},
    TENANT + "feed-tokens/<int:token_id>/": {"DELETE": (401, "not_authenticated")},
    TENANT + "feed-tokens/<int:token_id>/rotate/": {"POST": INVALID},
    TENANT + "invitations/": {"GET": OK, "POST": INVALID},
    TENANT + "invitations/<int:invitation_id>/": {"DELETE": (400, "invitation_unavailable")},
    TENANT + "invitations/<int:invitation_id>/resend/": {"POST": (400, "invitation_unavailable")},
    TENANT + "unreachable-addresses/": {"GET": OK},
    TENANT + "unreachable-addresses/<int:entry_id>/": {"POST": INVALID},
    TENANT + "terms/": {"POST": INVALID},
    TENANT + "members/": {"GET": OK},
    TENANT + "members/<int:user_id>/": {"DELETE": NO_CONTENT},
    TENANT + "outage-acknowledgements/": {"GET": OK},
    TENANT + "portfolio.csv": {"GET": OK},
    TENANT + "portfolio.xlsx": {"GET": OK},
    TENANT + "registered-plants/": {"GET": INVALID},
    TENANT + "sites/": {"GET": OK, "POST": INVALID},
    TENANT + "sites/location-check/": {"POST": INVALID},
    TENANT + "sites/preview/": {"POST": INVALID},
    TENANT + "trash/regions/": {"GET": OK},
    REGION: {"DELETE": NO_CONTENT},
    REGION + "location-change-requests/": {"GET": OK, "POST": INVALID},
    REGION + "location-change-requests/<int:request_id>/withdraw/": {"POST": NOT_FOUND},
    REGION + "plants/": {"GET": OK, "POST": INVALID},
    REGION + "reminders/": {"GET": OK, "PUT": INVALID},
    REGION + "reminders/preview/": {"POST": INVALID},
    REGION + "reminders/resume/": {"POST": INVALID},
    REGION + "restore/": {"POST": OK},
    REGION + "resubmit/": {"POST": INVALID},
    PLANT: {"PUT": INVALID},
    PLANT + "capacity/": {"POST": INVALID},
    PLANT + "change-requests/incidents/": {"POST": INVALID},
    PLANT + "change-requests/production/": {"POST": INVALID},
    PLANT + "code/": {"GET": OK, "POST": INVALID},
    PLANT + "days/": {"GET": OK},
    PLANT + "error-cost/": {"GET": OK},
    PLANT + "error-cost/export/": {"GET": OK},
    PLANT + "export/": {"GET": OK},
    PLANT + "forecast/": {"GET": OK},
    PLANT + "forecast/export/": {"GET": NOT_FOUND},
    PLANT + "forecast/return-hours/": {"GET": OK},
    PLANT + "panel-care/": {"GET": OK, "PUT": INVALID},
    PLANT + "forecast-interval/": {"PUT": INVALID},
    PLANT + "outage-candidates/": {"GET": OK},
    PLANT + "outage-candidates/<int:candidate_id>/confirm/": {"POST": INVALID},
    PLANT + "outage-candidates/<int:candidate_id>/link/": {"POST": INVALID},
    PLANT + "outage-candidates/<int:candidate_id>/reject/": {"POST": INVALID},
    PLANT + "outage-candidates/<int:candidate_id>/take-back/": {"POST": INVALID},
    PLANT + "outages/": {"GET": OK, "POST": INVALID},
    PLANT + "outages/price-stops/": {"PUT": INVALID},
    PLANT + "outages/<int:incident_id>/": {"PUT": INVALID},
    PLANT + "outages/<int:incident_id>/cancel/": {"POST": INVALID},
    PLANT + "outages/<int:incident_id>/resolve/": {"POST": INVALID},
    PLANT + "outages/<int:incident_id>/still-open/": {"POST": INVALID},
    PLANT + "outages/<int:incident_id>/acknowledge/": {"POST": INVALID},
    PLANT + "outages/<int:incident_id>/acknowledgements/": {"GET": NOT_FOUND},
    PLANT + "performance/": {"GET": OK},
    PLANT + "performance/export/": {"GET": OK},
    PLANT + "filed-plan/": {"GET": OK, "POST": INVALID},
    PLANT + "filed-plan/retract/": {"POST": INVALID},
    PLANT + "production-plan/": {"POST": INVALID},
    PLANT + "production-source/": {"GET": OK},
    PLANT + "inverters/": {"GET": NOT_FOUND},
    PLANT + "production/": {"GET": OK},
    PLANT + "production/changes/": {"POST": INVALID},
    PLANT + "production/changes/preview/": {"POST": INVALID},
    PLANT + "production/imports/": {"GET": OK, "POST": (415, "unsupported_media_type")},
    PLANT + "production/imports/<int:job_id>/": {"GET": NOT_FOUND},
    PLANT + "production/imports/<int:job_id>/answers/": {"POST": INVALID},
    PLANT + "production/imports/<int:job_id>/confirm/": {"POST": INVALID},
    PLANT + "production/imports/<int:job_id>/cancel/": {"POST": NOT_FOUND},
    PLANT + "production/imports/<int:job_id>/refused.xlsx": {"GET": NOT_FOUND},
    PLANT + "regime/": {"POST": INVALID},
}


class UnlistedView(APIView):
    def get(self, request: Request, **_kwargs: Any) -> Response:
        return Response({"served": True})


urlpatterns = [
    path("api/unlisted/", UnlistedView.as_view()),
    path("api/unlisted/session/", SessionView.as_view()),
]


def framework_views() -> dict[str, type[APIView]]:
    return {
        route: view
        for route, callback in walk_routes(get_resolver().url_patterns)
        if isinstance(view := getattr(callback, "cls", None), type) and issubclass(view, APIView)
    }


def test_every_framework_route_and_method_has_exactly_one_policy() -> None:
    table = ROUTE_POLICIES
    expected = {
        route: {
            method.upper()
            for method in view.http_method_names
            if method not in {"head", "options"} and hasattr(view, method)
        }
        for route, view in framework_views().items()
    }
    assert {route: set(methods) for route, methods in table.items()} == expected


def test_every_framework_view_takes_its_permission_from_the_route_policy() -> None:
    views = framework_views()
    assert {
        route: [type(permission) for permission in view().get_permissions()]
        for route, view in views.items()
    } == {route: [RoutePolicy] for route in views}


def test_the_policy_table_is_the_reviewed_access_matrix() -> None:
    table = ROUTE_POLICIES
    assert {
        route: {method: (rule.access, rule.throttle) for method, rule in methods.items()}
        for route, methods in table.items()
    } == POLICIES


def client_for(role: str, tenant_id: int, admin: User) -> Client:
    if role == "platform_admin":
        return verified_admin()[0]
    client = Client(raise_request_exception=False)
    if role == "workspace_admin":
        client.force_login(admin)
    elif role in {"outsider", "viewer"}:
        user = User.objects.create_user(username=role)
        if role == "viewer":
            Membership.objects.create(user=user, tenant_id=tenant_id, role=WorkspaceRole.VIEWER)
        client.force_login(user)
    return client


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize(
    ("route", "method"),
    [(route, method) for route, methods in POLICIES.items() for method in methods],
)
@override_settings(PYRACAST_PLANT_LINKS=True)
def test_each_role_meets_the_route_policy(route: str, method: str) -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(10, 10),
    )
    access = POLICIES[route][method][0]
    present = {"tenant_id": system.tenant.pk, "region_id": system.region.pk, "plant_id": plant.pk}
    absent = dict.fromkeys(
        (
            "request_id",
            "invitation_id",
            "entry_id",
            "token_id",
            "user_id",
            "incident_id",
            "candidate_id",
            "job_id",
        ),
        999999,
    )
    url = concrete(route, {**present, **absent})
    if route.endswith(
        ("/filed-plan/", "/forecast/", "/forecast/export/", "/forecast/return-hours/")
    ):
        url += f"?date={timezone.localdate(timezone=ZoneInfo(system.region.timezone))}"
    outcomes = {}
    for role in ROLES:
        client = client_for(role, system.tenant.pk, system.member)
        response = client.generic(method, url, b"{}", content_type="application/json")
        code = response.json()["code"] if response.status_code >= 400 else None
        outcomes[role] = (response.status_code, code)
    assert outcomes == {role: REFUSALS[access].get(role, ANSWERS[route][method]) for role in ROLES}


@pytest.mark.django_db
@pytest.mark.urls("tests.test_route_policy")
@pytest.mark.parametrize("unlisted", ["/api/unlisted/", "/api/unlisted/session/"])
def test_a_route_without_a_policy_is_refused(unlisted: str) -> None:
    assert Client().get(unlisted).status_code == 401
    client = Client()
    client.force_login(User.objects.create_user(username="person"))
    response = client.get(unlisted)
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"


@pytest.mark.django_db
def test_a_method_without_a_policy_answers_405_before_the_view_runs() -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    members = f"/api/tenants/{system.tenant.pk}/members/"
    response = client.options(members)
    assert response.status_code == 405
    assert response.json()["code"] == "method_not_allowed"
    assert client.head(members).status_code == 200
    outsider = Client()
    outsider.force_login(User.objects.create_user(username="outsider"))
    assert outsider.head(members).status_code == 403


def test_operations_document_the_refusals_their_policy_allows() -> None:
    schema = json.loads(OPENAPI.read_text(encoding="utf-8"))
    documented = {}
    for route, methods in schema["paths"].items():
        for method, operation in methods.items():
            documented[(route, method)] = sorted(
                status for status in operation["responses"] if status.startswith(("4", "5"))
            )
    error = {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
    conflicts = [
        {"application/json": {"schema": {"$ref": f"#/components/schemas/{name}"}}}
        for name in (
            "IncidentConflict",
            "FiledPlanConflictOutput",
            "PlantCodeConflict",
            "PlantConflict",
        )
    ]
    candidate_conflict = {
        "application/json": {"schema": {"$ref": "#/components/schemas/OutageCandidateConflict"}}
    }
    plant = "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/"
    candidate_reviews = {
        (f"{plant}outage-candidates/{{candidate_id}}/{action}/", "post")
        for action in ("confirm", "link", "reject", "take-back")
    }
    reminders = "/api/tenants/{tenant_id}/regions/{region_id}/reminders/"
    plain_conflicts = {
        ("/api/tenants/", "post"),
        ("/api/tenants/{tenant_id}/feed-tokens/{token_id}/rotate/", "post"),
        ("/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/export/", "get"),
        (
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/return-hours/",
            "get",
        ),
        ("/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production-plan/", "post"),
        (reminders, "put"),
        (f"{reminders}preview/", "post"),
    }
    location = {"application/json": {"schema": {"$ref": "#/components/schemas/LocationRefusal"}}}
    located = {
        ("/api/tenants/{tenant_id}/sites/", "post"),
        ("/api/tenants/{tenant_id}/sites/location-check/", "post"),
        ("/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/", "post"),
    }
    assert schema["components"]["schemas"]["LocationRefusal"]["allOf"][0] == {
        "$ref": "#/components/schemas/Error"
    }
    for name in ("IncidentConflict", "OutageCandidateConflict"):
        assert schema["components"]["schemas"][name]["properties"].keys() == {
            "code",
            "message",
            "current",
            "changed_days",
            "first_date",
            "last_date",
        }
    for name in (
        "FiledPlanConflictOutput",
        "PlantCodeConflict",
        "PlantConflict",
    ):
        assert schema["components"]["schemas"][name]["properties"].keys() == {
            "code",
            "message",
            "current",
        }
    for operation in candidate_reviews:
        assert "409" in documented[operation]
    assert documented[("/api/session/", "get")] == []
    assert documented[("/api/session/language/", "post")] == ["400", "403", "415"]
    assert documented[("/api/tenants/", "get")] == ["401", "404"]
    assert documented[("/api/tenants/{tenant_id}/members/", "get")] == ["401", "403"]
    assert documented[("/api/tenants/{tenant_id}/members/{user_id}/", "delete")] == [
        "401",
        "403",
        "404",
    ]
    assert documented[("/api/tenants/{tenant_id}/sites/", "post")] == [
        "400",
        "401",
        "403",
        "415",
        "429",
    ]
    assert documented[("/api/tenants/{tenant_id}/sites/location-check/", "post")] == [
        "400",
        "401",
        "403",
        "415",
        "429",
    ]
    for operation in ((reminders, "put"), (f"{reminders}preview/", "post")):
        assert documented[operation] == ["400", "401", "403", "404", "409", "415"]
    forecast = schema["paths"][
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/"
    ]["get"]
    refusals = ("400", "401", "403", "404", "429")
    assert sorted(forecast["responses"]) == ["200", *refusals, "default"]
    assert all(forecast["responses"][status]["content"] == error for status in refusals)
    for route, methods in schema["paths"].items():
        pattern = re.sub(r"\{(\w+)\}", r"<int:\1>", route.removeprefix("/"))
        for method, operation in methods.items():
            access, throttle = POLICIES[pattern][method.upper()]
            responses = operation["responses"]
            assert ("401" in responses) == (access != PUBLIC)
            assert ("403" in responses) == (
                method != "get" or access in {MEMBER, ADMIN, DIRECT_ADMIN}
            )
            assert ("429" in responses) == (throttle is not None)
            if "requestBody" in operation:
                assert "415" in responses
            for status, response in responses.items():
                if status.startswith(("4", "5")) or status == "default":
                    if status == "409" and (route, method) in plain_conflicts:
                        assert response["content"] == error
                    elif status == "409" and (route, method) in candidate_reviews:
                        assert response["content"] == candidate_conflict
                    elif status == "409":
                        assert response["content"] in conflicts
                    elif status == "400" and (route, method) in located:
                        assert response["content"] == location
                    else:
                        assert response["content"] == error


def test_a_request_that_bypassed_the_url_resolver_is_refused() -> None:
    request = Request(APIRequestFactory().get("/api/session/"))
    assert not RoutePolicy().has_permission(request, APIView())


SAFE_METHODS = frozenset({"GET", "HEAD"})
DENIED = (403, "permission_denied")
READ_ONLY = (403, "support_read_only")
PERSONAL_ROUTES = {
    TENANT + "change-requests/<int:request_id>/seen/",
    TENANT + "change-requests/seen/",
    TENANT + "change-requests/<int:request_id>/withdraw/",
    PLANT + "change-requests/incidents/",
    PLANT + "change-requests/production/",
    PLANT + "filed-plan/",
    PLANT + "filed-plan/retract/",
    PLANT + "outages/<int:incident_id>/acknowledge/",
}
PROBE_MARKER = "Future route marker"


def test_a_policy_holds_only_its_access_and_throttle() -> None:
    assert [field.name for field in fields(Policy)] == ["access", "throttle"]


def test_only_what_a_person_does_for_themself_is_personal() -> None:
    assert {
        route
        for route, methods in ROUTE_POLICIES.items()
        if any(policy.access == PERSONAL for policy in methods.values())
    } == PERSONAL_ROUTES


def visit_answer(route: str, method: str, *, editing: bool) -> tuple[int, str | None]:
    policy_method = "GET" if method == "HEAD" else method
    if POLICIES[route][policy_method][0] in {PERSONAL, DIRECT_ADMIN}:
        return (403, None) if method == "HEAD" else DENIED
    if method == "HEAD":
        return ANSWERS[route]["GET"][0], None
    if method in SAFE_METHODS or editing:
        return (
            DENIED
            if method == "POST" and route in {TENANT + "terms/", REGION + "reminders/resume/"}
            else ANSWERS[route][method]
        )
    return READ_ONLY


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("route", "method"),
    [
        (route, method)
        for route, methods in ROUTE_POLICIES.items()
        if route.startswith(TENANT)
        for method in methods
    ]
    + [(PLANT + "export/", "HEAD"), (PLANT + "performance/export/", "HEAD")],
)
@override_settings(PYRACAST_PLANT_LINKS=True)
def test_a_visit_answers_every_tenant_route_as_the_administrator_and_changes_only_while_editing(
    route: str,
    method: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(10, 10),
    )
    ids = {"tenant_id": system.tenant.pk, "region_id": system.region.pk, "plant_id": plant.pk}
    ids.update(
        dict.fromkeys(
            (
                "request_id",
                "invitation_id",
                "entry_id",
                "token_id",
                "user_id",
                "incident_id",
                "candidate_id",
                "job_id",
            ),
            999999,
        )
    )
    url = concrete(route, ids)
    if route.endswith(
        ("/filed-plan/", "/forecast/", "/forecast/export/", "/forecast/return-hours/")
    ):
        url += f"?date={timezone.localdate(timezone=ZoneInfo(system.region.timezone))}"
    client, visit = operator_in_visit(system.tenant)
    headers = support_headers(client, visit)

    def call(actor: Client, current: dict[str, str]) -> tuple[int, str | None]:
        response = actor.generic(
            method, url, b"{}", content_type="application/json", headers=current
        )
        code = response.json()["code"] if method != "HEAD" and response.status_code >= 400 else None
        return response.status_code, code

    ended = (403, None if method == "HEAD" else "support_ended")
    assert call(client, headers) == visit_answer(route, method, editing=False)
    assert not changes().objects.exists()
    editing_on(client, visit)
    headers = support_headers(client, visit)
    assert call(client, headers) == visit_answer(route, method, editing=True)
    recorded = reads().objects.count()
    changed = changes().objects.count()
    second = operator_session(visit.user)
    assert call(second, support_headers(second, visit)) == ended
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: visit.ends_at)
        assert call(client, headers) == ended
    assert call(client, headers) == ended

    other = Tenant.objects.create(name="Another workspace")
    assert client.post(open_path(other), {"reason": "Open another workspace"}).status_code == 303
    current = visits().objects.get(user=visit.user, closed_at__isnull=True)
    assert call(client, support_headers(client, current)) == ended
    assert (
        client.post(
            "/api/session/support/end/",
            {},
            content_type="application/json",
            headers=support_headers(client, current),
        ).status_code
        == 204
    )
    assert client.post(open_path(system.tenant), {"reason": "Reopen workspace"}).status_code == 303
    current = visits().objects.get(user=visit.user, closed_at__isnull=True)
    assert (
        client.post(
            "/api/session/support/end/",
            {},
            content_type="application/json",
            headers=support_headers(client, current),
        ).status_code
        == 204
    )
    assert call(client, support_headers(client, current)) == ended
    assert reads().objects.count() == recorded
    assert changes().objects.count() == changed

    if method != "HEAD":
        access = POLICIES[route][method][0]
        assert call(client, {}) == REFUSALS[access]["platform_admin"]


class FutureProbeView(APIView):
    posts_entered: ClassVar[list[int]] = []

    def get(self, request: Request, tenant_id: int) -> Response:
        authority = authorization.authorize(authorization.access_of(request._request), tenant_id)
        return Response({"administrator": authority.administrator})

    def post(self, request: Request, tenant_id: int) -> Response:
        self.posts_entered.append(tenant_id)
        with transaction.atomic():
            authorization.authorize_change(authorization.access_of(request._request), tenant_id)
            Tenant.objects.create(name=PROBE_MARKER)
        return Response({"written": True})


def answered(response: Any) -> tuple[int, Any]:
    body = response.json()
    return response.status_code, body["code"] if response.status_code >= 400 else body


@pytest.mark.django_db(transaction=True)
def test_a_route_added_later_is_read_in_a_visit_and_changed_only_while_editing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lines = capture_security_events(caplog, monkeypatch)
    system = make_system()
    admin = Client()
    admin.force_login(system.member)
    client, visit = operator_in_visit(system.tenant)
    headers = support_headers(client, visit)
    future, unlisted = TENANT + "future-probe/", TENANT + "unlisted-probe/"
    policies = dict(ROUTE_POLICIES)
    policies[future] = {"GET": Policy(Access.ADMIN), "POST": Policy(Access.ADMIN)}
    monkeypatch.setattr("pyracast.api.permissions.ROUTE_POLICIES", policies)
    urls = ModuleType("future_route_urlconf")
    vars(urls)["urlpatterns"] = [
        path(future, FutureProbeView.as_view()),
        path(unlisted, UnlistedView.as_view()),
        *get_resolver().url_patterns,
    ]
    url = concrete(future, {"tenant_id": system.tenant.pk})
    unlisted_url = concrete(unlisted, {"tenant_id": system.tenant.pk})
    markers = Tenant.objects.filter(name=PROBE_MARKER)
    posts_entered: list[int] = []
    monkeypatch.setattr(FutureProbeView, "posts_entered", posts_entered)
    with override_settings(ROOT_URLCONF=urls):
        assert answered(client.get(url, headers=headers)) == (200, {"administrator": True})
        assert answered(admin.get(url)) == (200, {"administrator": True})
        assert list(reads().objects.values_list("visit_id", "resource", "site_id")) == [
            (visit.pk, "future-probe", None)
        ]
        refused = client.post(url, {}, content_type="application/json", headers=headers)
        assert answered(refused) == READ_ONLY
        assert posts_entered == []
        assert not markers.exists()
        assert not changes().objects.exists()
        written = admin.post(url, {}, content_type="application/json")
        assert answered(written) == (200, {"written": True})
        assert posts_entered == [system.tenant.pk]
        assert markers.count() == 1
        editing_on(client, visit)
        headers = support_headers(client, visit)
        written = client.post(url, {}, content_type="application/json", headers=headers)
        assert answered(written) == (200, {"written": True})
        assert markers.count() == 2
        for actor, current in ((admin, {}), (client, headers)):
            assert answered(actor.get(unlisted_url, headers=current)) == DENIED
    assert reads().objects.count() == 1
    assert list(changes().objects.values_list("visit_id", "method", "resource", "site_id")) == [
        (visit.pk, "POST", "future-probe", None)
    ]
    assert [line for line in lines() if line["event"] == "support_changed"] == [
        {
            "event": "support_changed",
            "user_id": visit.user_id,
            "client_ip": "127.0.0.1",
            "tenant_id": system.tenant.pk,
            "target_id": visit.pk,
            "view": "future-probe",
            "method": "POST",
        }
    ]


@pytest.mark.django_db(transaction=True)
def test_a_visit_refuses_what_a_person_does_for_themself_also_while_editing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    editing_on(client, visit)
    headers = support_headers(client, visit)
    plant = screens.plant_path
    personal = (
        screens.base + f"change-requests/{screens.decided.pk}/seen/",
        screens.base + "change-requests/seen/",
        screens.base + f"change-requests/{screens.proposal.pk}/withdraw/",
        plant + "change-requests/incidents/",
        plant + "change-requests/production/",
        plant + "filed-plan/",
        plant + "filed-plan/retract/",
        plant + f"outages/{screens.outage.pk}/acknowledge/",
    )
    requests = ChangeRequest.objects.order_by("pk").values_list("pk", "status", "outcome_seen_at")
    before = list(requests)
    assert any(seen is None for _, _, seen in before)
    for url in personal:
        response = client.post(url, {}, content_type="application/json", headers=headers)
        assert answered(response) == DENIED, url
    assert list(requests.all()) == before
    assert not changes().objects.exists()


@pytest.mark.django_db(transaction=True)
def test_a_personal_route_opened_to_members_still_refuses_a_visit_in_its_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    editing_on(client, visit)
    seen = TENANT + "change-requests/<int:request_id>/seen/"
    policies = dict(ROUTE_POLICIES)
    policies[seen] = {"POST": Policy(Access.MEMBER)}
    monkeypatch.setattr("pyracast.api.permissions.ROUTE_POLICIES", policies)
    asked: list[object] = []

    def spy(request: HttpRequest) -> authorization.Member:
        asked.append(authorization.access_of(request))
        return authorization.member_of(request)

    monkeypatch.setattr("pyracast.change_requests.api.member_of", spy)
    requests = ChangeRequest.objects.order_by("pk").values_list("pk", "status", "outcome_seen_at")
    before = list(requests)
    response = client.post(
        screens.base + f"change-requests/{screens.decided.pk}/seen/",
        {},
        content_type="application/json",
        headers=support_headers(client, visit),
    )
    assert answered(response) == DENIED
    assert [type(access) for access in asked] == [authorization.Support]
    assert list(requests.all()) == before
    assert not changes().objects.exists()


def test_member_of_gives_the_member_and_refuses_a_visit() -> None:
    request = cast(authorization.WorkspaceRequest, HttpRequest())
    request.workspace_access = authorization.Support(
        SupportVisit(pk=1), authorization.VisitAct("POST", "change-requests/seen", None)
    )
    with pytest.raises(ForbiddenError) as refused:
        authorization.member_of(request)
    assert refused.value.code == ErrorCode.PERMISSION_DENIED
    member = authorization.Member(User(username="person"))
    request.workspace_access = member
    assert authorization.member_of(request) is member


@pytest.mark.parametrize(
    "operation",
    [
        submit_production,
        submit_incident,
        withdraw_request,
        mark_all_seen,
        mark_seen,
        acknowledge_incident,
    ],
)
def test_what_a_person_does_for_themself_takes_a_member(operation: Callable[..., Any]) -> None:
    first, *_ = inspect.signature(operation, eval_str=True).parameters.values()
    assert (first.name, first.annotation) == ("member", authorization.Member)
