from django.contrib.auth.models import AnonymousUser
from drf_spectacular.authentication import SessionScheme
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework import authentication, exceptions
from rest_framework.request import Request

from pyracast.accounts.feed_tokens import (
    FEED_AUTH_REALM,
    FeedAuthError,
    FeedGrant,
    authenticate_feed_request,
)
from pyracast.errors import ErrorCode, ForbiddenError


class SessionAuthentication(authentication.SessionAuthentication):
    def authenticate_header(self, request: Request) -> str:
        return "Session"

    def enforce_csrf(self, request: Request) -> None:
        try:
            super().enforce_csrf(request)
        except exceptions.PermissionDenied as error:
            raise ForbiddenError(ErrorCode.CSRF_FAILED) from error


class FeedAuthentication(authentication.BaseAuthentication):
    def authenticate(self, request: Request) -> tuple[AnonymousUser, FeedGrant]:
        match = request._request.resolver_match
        tenant_id = match.kwargs.get("tenant_id") if match is not None else None
        if not isinstance(tenant_id, int):
            raise FeedAuthError(ErrorCode.FEED_AUTH_INVALID)
        grant = authenticate_feed_request(request._request, tenant_id=tenant_id)
        return AnonymousUser(), grant

    def authenticate_header(self, request: Request) -> str:
        return FEED_AUTH_REALM


# Creating the subclasses registers the schema extensions; `type()` keeps untyped hooks out of
# strict typing.
SessionAuthenticationScheme = type(
    "SessionAuthenticationScheme",
    (SessionScheme,),
    {"target_class": "pyracast.api.authentication.SessionAuthentication"},
)

FeedAuthenticationScheme = type(
    "FeedAuthenticationScheme",
    (OpenApiAuthenticationExtension,),
    {
        "target_class": "pyracast.api.authentication.FeedAuthentication",
        "name": ["feedBasicAuth", "feedBearerAuth"],
        "get_security_definition": lambda _self, _auto_schema: [
            {"type": "http", "scheme": "basic"},
            {"type": "http", "scheme": "bearer"},
        ],
        "get_security_requirement": lambda _self, _auto_schema: [
            {"feedBasicAuth": []},
            {"feedBearerAuth": []},
        ],
    },
)
