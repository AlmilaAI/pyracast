from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from django.contrib.auth.models import User
from django.urls import ResolverMatch
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from pyracast.accounts import support
from pyracast.accounts.audit import request_client_ip
from pyracast.accounts.authorization import (
    Member,
    Support,
    VisitAct,
    WorkspaceAccess,
    WorkspaceRequest,
    authorize,
    visit_in_progress,
)
from pyracast.accounts.feed_tokens import FeedAuthError, FeedGrant
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import ErrorCode, ForbiddenError
from pyracast.log_context import bind_context

if TYPE_CHECKING:
    from rest_framework.views import APIView


class Access(StrEnum):
    PUBLIC = "public"
    ACCOUNT = "account"
    MEMBER = "member"
    ADMIN = "admin"
    # A member acting for themself: no one else, not even a support visit, acts in their name.
    PERSONAL = "personal"
    # A workspace administrator acting directly; never admitted during a support visit.
    DIRECT_ADMIN = "direct_admin"
    # A tenant-scoped read-only feed token for Excel Power Query and ETRM ingestion.
    FEED = "feed"


class Throttle(StrEnum):
    FORECAST = "forecast"
    DAYS = "days"
    PLANT_EXPORT = "plant_export"
    PRODUCTION_IMPORT = "production_import"
    REFUSED_ROWS = "refused_rows"
    SUBMISSION = "submission"
    PLANT_SEARCH = "plant_search"
    INSTALLER = "installer"
    INVITATION = "invitation"
    FEED_READ = "feed_read"
    PROOF_REQUEST = "proof_request"
    PROOF_VIEW = "proof_view"


@dataclass(frozen=True)
class Policy:
    access: Access
    throttle: Throttle | None = None


TENANT = "api/tenants/<int:tenant_id>/"
REGION = TENANT + "regions/<int:region_id>/"
PLANT = REGION + "plants/<int:plant_id>/"
PUBLIC = Policy(Access.PUBLIC)
ACCOUNT = Policy(Access.ACCOUNT)
MEMBER = Policy(Access.MEMBER)
ADMIN = Policy(Access.ADMIN)
PERSONAL = Policy(Access.PERSONAL)
DIRECT_ADMIN = Policy(Access.DIRECT_ADMIN)
READ_METHODS = frozenset({"GET", "HEAD"})

# Keys are Django route patterns; a framework view whose route or method is missing is refused.
ROUTE_POLICIES: Mapping[str, Mapping[str, Policy]] = {
    "api/csp-reports/": {"POST": PUBLIC},
    "api/session/": {"GET": PUBLIC},
    "api/session/language/": {"POST": PUBLIC},
    "api/session/support/end/": {"POST": ACCOUNT},
    "api/session/support/editing/": {"POST": ACCOUNT},
    "api/tenants/": {"GET": ACCOUNT, "POST": Policy(Access.ACCOUNT, Throttle.SUBMISSION)},
    "api/invitations/accept/": {"POST": Policy(Access.ACCOUNT, Throttle.SUBMISSION)},
    "api/invitations/preview/": {"POST": Policy(Access.PUBLIC, Throttle.INVITATION)},
    "api/forecast-email/one-click/<str:token>/": {
        "POST": Policy(Access.PUBLIC, Throttle.INVITATION)
    },
    "api/forecast-email/stop/": {"POST": Policy(Access.PUBLIC, Throttle.INVITATION)},
    "api/forecast-email/stop/preview/": {"POST": Policy(Access.PUBLIC, Throttle.INVITATION)},
    "api/email-refusals/": {"POST": Policy(Access.PUBLIC, Throttle.INVITATION)},
    "api/email-refusals/preview/": {"POST": Policy(Access.PUBLIC, Throttle.INVITATION)},
    "api/proof-requests/": {"POST": Policy(Access.PUBLIC, Throttle.PROOF_REQUEST)},
    "api/proofs/view/": {"POST": Policy(Access.PUBLIC, Throttle.PROOF_VIEW)},
    "api/proofs/export/": {"POST": Policy(Access.PUBLIC, Throttle.PROOF_VIEW)},
    "api/feeds/<int:tenant_id>/portfolio.csv": {"GET": Policy(Access.FEED, Throttle.FEED_READ)},
    "api/feeds/<int:tenant_id>/portfolio.xlsx": {"GET": Policy(Access.FEED, Throttle.FEED_READ)},
    TENANT + "change-requests/": {"GET": MEMBER},
    TENANT + "change-requests/<int:request_id>/": {"GET": MEMBER},
    TENANT + "change-requests/<int:request_id>/approve/": {"POST": ADMIN},
    TENANT + "change-requests/<int:request_id>/reject/": {"POST": ADMIN},
    TENANT + "change-requests/<int:request_id>/seen/": {"POST": PERSONAL},
    TENANT + "change-requests/seen/": {"POST": PERSONAL},
    TENANT + "change-requests/<int:request_id>/withdraw/": {"POST": PERSONAL},
    "api/installer/": {"POST": Policy(Access.PUBLIC, Throttle.INSTALLER)},
    TENANT + "links/installer/": {"POST": Policy(Access.DIRECT_ADMIN, Throttle.SUBMISSION)},
    TENANT + "links/": {
        "GET": DIRECT_ADMIN,
        "POST": Policy(Access.DIRECT_ADMIN, Throttle.SUBMISSION),
    },
    TENANT + "feed-tokens/": {
        "GET": DIRECT_ADMIN,
        "POST": Policy(Access.DIRECT_ADMIN, Throttle.SUBMISSION),
    },
    TENANT + "feed-tokens/<int:token_id>/": {
        "DELETE": Policy(Access.DIRECT_ADMIN, Throttle.SUBMISSION),
    },
    TENANT + "feed-tokens/<int:token_id>/rotate/": {
        "POST": Policy(Access.DIRECT_ADMIN, Throttle.SUBMISSION),
    },
    TENANT + "invitations/": {
        "GET": ADMIN,
        "POST": ADMIN,
    },
    TENANT + "invitations/<int:invitation_id>/": {"DELETE": ADMIN},
    TENANT + "invitations/<int:invitation_id>/resend/": {"POST": ADMIN},
    TENANT + "terms/": {"POST": ADMIN},
    TENANT + "members/": {"GET": ADMIN},
    TENANT + "members/<int:user_id>/": {"DELETE": ADMIN},
    TENANT + "outage-acknowledgements/": {"GET": MEMBER},
    TENANT + "portfolio.csv": {"GET": Policy(Access.MEMBER, Throttle.PLANT_EXPORT)},
    TENANT + "portfolio.xlsx": {"GET": Policy(Access.MEMBER, Throttle.PLANT_EXPORT)},
    TENANT + "registered-plants/": {"GET": Policy(Access.ADMIN, Throttle.PLANT_SEARCH)},
    TENANT + "sites/": {
        "GET": MEMBER,
        "POST": Policy(Access.ADMIN, Throttle.SUBMISSION),
    },
    TENANT + "sites/location-check/": {"POST": Policy(Access.ADMIN, Throttle.SUBMISSION)},
    TENANT + "sites/preview/": {"POST": MEMBER},
    TENANT + "trash/regions/": {"GET": ADMIN},
    TENANT + "unreachable-addresses/": {"GET": ADMIN},
    TENANT + "unreachable-addresses/<int:entry_id>/": {"POST": ADMIN},
    REGION: {"DELETE": ADMIN},
    REGION + "location-change-requests/": {
        "GET": MEMBER,
        "POST": Policy(Access.ADMIN, Throttle.SUBMISSION),
    },
    REGION + "location-change-requests/<int:request_id>/withdraw/": {"POST": ADMIN},
    REGION + "plants/": {"GET": MEMBER, "POST": ADMIN},
    REGION + "reminders/": {
        "GET": MEMBER,
        "PUT": ADMIN,
    },
    REGION + "reminders/preview/": {"POST": ADMIN},
    REGION + "reminders/resume/": {"POST": ADMIN},
    REGION + "restore/": {"POST": Policy(Access.ADMIN, Throttle.SUBMISSION)},
    REGION + "resubmit/": {"POST": Policy(Access.ADMIN, Throttle.SUBMISSION)},
    PLANT: {"PUT": ADMIN},
    PLANT + "capacity/": {"POST": ADMIN},
    PLANT + "code/": {"GET": ADMIN, "POST": ADMIN},
    PLANT + "change-requests/incidents/": {"POST": Policy(Access.PERSONAL, Throttle.SUBMISSION)},
    PLANT + "change-requests/production/": {
        "POST": Policy(Access.PERSONAL, Throttle.PRODUCTION_IMPORT)
    },
    PLANT + "days/": {"GET": Policy(Access.MEMBER, Throttle.DAYS)},
    PLANT + "error-cost/": {"GET": Policy(Access.MEMBER, Throttle.FORECAST)},
    PLANT + "error-cost/export/": {"GET": Policy(Access.MEMBER, Throttle.FORECAST)},
    PLANT + "export/": {"GET": Policy(Access.MEMBER, Throttle.PLANT_EXPORT)},
    PLANT + "panel-care/": {"GET": ADMIN, "PUT": ADMIN},
    PLANT + "forecast-interval/": {"PUT": ADMIN},
    PLANT + "forecast/": {
        "GET": Policy(Access.MEMBER, Throttle.FORECAST),
    },
    PLANT + "forecast/export/": {"GET": Policy(Access.MEMBER, Throttle.FORECAST)},
    PLANT + "forecast/return-hours/": {"GET": Policy(Access.MEMBER, Throttle.FORECAST)},
    PLANT + "outage-candidates/": {"GET": MEMBER},
    PLANT + "outage-candidates/<int:candidate_id>/confirm/": {"POST": ADMIN},
    PLANT + "outage-candidates/<int:candidate_id>/link/": {"POST": ADMIN},
    PLANT + "outage-candidates/<int:candidate_id>/reject/": {"POST": ADMIN},
    PLANT + "outage-candidates/<int:candidate_id>/take-back/": {"POST": ADMIN},
    PLANT + "outages/": {
        "GET": MEMBER,
        "POST": ADMIN,
    },
    PLANT + "outages/price-stops/": {"PUT": ADMIN},
    PLANT + "outages/<int:incident_id>/": {"PUT": ADMIN},
    PLANT + "outages/<int:incident_id>/cancel/": {"POST": ADMIN},
    PLANT + "outages/<int:incident_id>/resolve/": {"POST": ADMIN},
    PLANT + "outages/<int:incident_id>/still-open/": {"POST": ADMIN},
    PLANT + "outages/<int:incident_id>/acknowledge/": {"POST": PERSONAL},
    PLANT + "outages/<int:incident_id>/acknowledgements/": {"GET": MEMBER},
    PLANT + "performance/": {
        "GET": Policy(Access.MEMBER, Throttle.FORECAST),
    },
    PLANT + "performance/export/": {"GET": Policy(Access.MEMBER, Throttle.FORECAST)},
    PLANT + "filed-plan/": {
        "GET": Policy(Access.MEMBER, Throttle.FORECAST),
        "POST": Policy(Access.PERSONAL, Throttle.SUBMISSION),
    },
    PLANT + "filed-plan/retract/": {"POST": Policy(Access.PERSONAL, Throttle.SUBMISSION)},
    PLANT + "production-plan/": {"POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)},
    PLANT + "production-source/": {"GET": MEMBER},
    PLANT + "inverters/": {"GET": MEMBER},
    PLANT + "production/": {"GET": MEMBER},
    PLANT + "production/changes/": {"POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)},
    PLANT + "production/changes/preview/": {"POST": MEMBER},
    PLANT + "production/imports/": {
        "GET": ADMIN,
        "POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT),
    },
    PLANT + "production/imports/<int:job_id>/": {"GET": ADMIN},
    PLANT + "production/imports/<int:job_id>/answers/": {
        "POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)
    },
    PLANT + "production/imports/<int:job_id>/confirm/": {
        "POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)
    },
    PLANT + "production/imports/<int:job_id>/cancel/": {
        "POST": Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)
    },
    PLANT + "production/imports/<int:job_id>/refused.xlsx": {
        "GET": Policy(Access.ADMIN, Throttle.REFUSED_ROWS)
    },
    PLANT + "regime/": {"POST": ADMIN},
}


def route_policy(request: Request) -> Policy | None:
    """The policy of the request's route and method; raises 405 for a method the route lacks."""
    match = request.resolver_match
    methods = ROUTE_POLICIES.get(match.route) if match is not None else None
    if methods is None:
        return None
    method = cast(str, request.method)
    policy = methods.get("GET" if method == "HEAD" else method)
    if policy is None:
        raise MethodNotAllowed(method)
    return policy


def resource_of(route: str) -> str:
    """The route without its workspace or API prefix, its ids and its final slash."""
    relative = route.removeprefix(TENANT).removeprefix("api/")
    return "/".join(part for part in relative.split("/") if part and not part.startswith("<"))


def visit_act(request: Request, region_id: int | None = None) -> VisitAct:
    route = cast(ResolverMatch, request.resolver_match).route
    return VisitAct(
        cast(str, request.method),
        resource_of(route),
        region_id,
        request_client_ip(request._request),
    )


def _visit(request: Request, tenant_id: int, region_id: int | None) -> Support:
    return Support(visit_in_progress(request._request, tenant_id), visit_act(request, region_id))


def _admit_visit(request: Request, policy: Policy, access: Support) -> None:
    # A visit acts as the workspace's administrator, for no one in person, and changes only while
    # its editing is on; the change itself checks the switch again under the visit's lock.
    if policy.access in {Access.PERSONAL, Access.DIRECT_ADMIN}:
        raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
    if request.method not in READ_METHODS and not support.is_editing(access.visit):
        raise ForbiddenError(ErrorCode.SUPPORT_READ_ONLY)


def _workspace_access(
    request: Request, policy: Policy, view: APIView
) -> tuple[WorkspaceAccess, bool]:
    tenant_id = view.kwargs["tenant_id"]
    if support.VISIT_HEADER in request.headers:
        visit = _visit(request, tenant_id, view.kwargs.get("region_id"))
        _admit_visit(request, policy, visit)
        return visit, True
    member = Member(cast(User, request.user))
    authority = authorize(
        member,
        tenant_id,
        role=WorkspaceRole.ADMIN if policy.access in {Access.ADMIN, Access.DIRECT_ADMIN} else None,
    )
    return member, authority.administrator


class RoutePolicy(BasePermission):
    def has_permission(self, request: Request, view: APIView) -> bool:
        policy = route_policy(request)
        if policy is None:
            return False
        if policy.access == Access.FEED:
            if support.VISIT_HEADER in request.headers:
                raise FeedAuthError(ErrorCode.FEED_AUTH_INVALID)
            grant = request.auth
            if not isinstance(grant, FeedGrant) or grant.tenant_id != view.kwargs.get("tenant_id"):
                raise FeedAuthError(ErrorCode.FEED_AUTH_INVALID)
            return True
        if not (policy.access == Access.PUBLIC or request.user.is_authenticated):
            return False
        if policy.access in {Access.PUBLIC, Access.ACCOUNT}:
            return True
        access, administrator = _workspace_access(request, policy, view)
        workspace_request = cast(WorkspaceRequest, request._request)
        workspace_request.workspace_access = access
        workspace_request.workspace_administrator = administrator
        bind_context(tenant_id=view.kwargs["tenant_id"])
        return True
