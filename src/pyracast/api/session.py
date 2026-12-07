from datetime import datetime
from typing import Any, assert_never

from django.contrib.auth.models import User
from django.http import HttpRequest
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts import support
from pyracast.accounts.audit import SecurityEvent, record_refusal
from pyracast.accounts.authorization import has_platform_admin_session, requires_admin_mfa
from pyracast.accounts.language import (
    save_user_language,
    set_language_cookie,
    user_language,
)
from pyracast.accounts.models import Language, SupportClosing, SupportVisit
from pyracast.accounts.security import Factor
from pyracast.accounts.session_tag import session_tag
from pyracast.accounts.sessions import absolute_end, idle_seconds
from pyracast.accounts.step_up import REFUSALS, step_up_answer
from pyracast.api.serializers import InputSerializer
from pyracast.errors import ErrorCode, ForbiddenError


class SessionUserOutput(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    username = serializers.CharField()
    email = serializers.EmailField(allow_blank=True)
    has_usable_password = serializers.BooleanField(read_only=True)
    can_admin = serializers.SerializerMethodField()
    mfa_required = serializers.SerializerMethodField()
    is_platform_account = serializers.SerializerMethodField()
    language_preference = serializers.SerializerMethodField()

    @staticmethod
    def get_language_preference(user: User) -> str | None:
        return user_language(user)

    @staticmethod
    def get_mfa_required(user: User) -> bool:
        return requires_admin_mfa(user)

    @staticmethod
    def get_is_platform_account(user: User) -> bool:
        return requires_admin_mfa(user)

    def get_can_admin(self, _user: User) -> bool:
        return has_platform_admin_session(self.context["request"])


class SessionSupportOutput(serializers.Serializer[Any]):
    visit_id = serializers.IntegerField(source="pk")
    tenant_id = serializers.IntegerField()
    workspace = serializers.CharField()
    ends_at = serializers.DateTimeField()
    editing = serializers.SerializerMethodField()

    @staticmethod
    def get_editing(visit: SupportVisit) -> bool:
        return support.is_editing(visit)


class SessionOutput(serializers.Serializer[Any]):
    user = SessionUserOutput(allow_null=True)
    csrf_token = serializers.CharField()
    language = serializers.ChoiceField(choices=Language.choices)
    expires_at = serializers.DateTimeField(allow_null=True)
    idle_seconds = serializers.IntegerField(allow_null=True)
    session_tag = serializers.CharField(allow_null=True)
    support = SessionSupportOutput(allow_null=True)


def _limits(request: Request) -> dict[str, datetime | int | None]:
    if not request.user.is_authenticated:
        return {"expires_at": None, "idle_seconds": None}
    # SessionLifetime has already ended a session without a valid start time.
    return {
        "expires_at": absolute_end(request.session),
        "idle_seconds": idle_seconds(),
    }


def http_request(request: Request) -> HttpRequest:
    """The Django request behind a DRF request: the language middleware reads its
    `LANGUAGE_CODE` after the view, and Django helpers expect it."""
    return request._request


def session_output(request: Request) -> dict[str, Any]:
    user = request.user
    django_request = http_request(request)
    tag = session_tag(django_request)
    visit = support.current_visit(django_request)
    return {
        "user": (
            SessionUserOutput(user, context={"request": django_request}).data
            if user.is_authenticated
            else None
        ),
        "csrf_token": get_token(django_request),
        "language": django_request.LANGUAGE_CODE,
        **_limits(request),
        "session_tag": tag,
        "support": SessionSupportOutput(visit).data if visit is not None else None,
    }


@extend_schema(auth=[])
@method_decorator(never_cache, name="dispatch")
class SessionView(APIView):
    @extend_schema(responses=SessionOutput)
    def get(self, request: Request) -> Response:
        return Response(session_output(request))


class LanguageInput(InputSerializer):
    language = serializers.ChoiceField(choices=Language.choices)


@method_decorator(never_cache, name="dispatch")
class SessionSupportEndView(APIView):
    @extend_schema(request=None, responses={204: None})
    def post(self, request: Request) -> Response:
        django_request = http_request(request)
        if visit := support.named_visit(django_request):
            support.close(visit, SupportClosing.LEFT, request=django_request)
        return Response(status=204)


class JsonBoolean(serializers.BooleanField):
    def to_internal_value(self, data: Any) -> bool:
        if not isinstance(data, bool):
            self.fail("invalid", input=data)
        return data


class SupportEditingInput(InputSerializer):
    editing = JsonBoolean()


@method_decorator(never_cache, name="dispatch")
class SessionSupportEditingView(APIView):
    @extend_schema(request=SupportEditingInput, responses=SessionOutput)
    def post(self, request: Request) -> Response:
        payload = SupportEditingInput(data=request.data)
        payload.is_valid(raise_exception=True)
        editing = payload.validated_data["editing"]
        django_request = http_request(request)
        visit = support.named_visit(django_request)
        if visit is None:
            raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
        match support.switch_editing(django_request, visit, editing):
            case support.Switch.DONE:
                return Response(session_output(request))
            case support.Switch.ENDED:
                raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
            case support.Switch.NO_PASSKEY:
                raise ForbiddenError(ErrorCode.PASSKEY_REQUIRED)
            case support.Switch.STALE_PROOF:
                record_refusal(
                    SecurityEvent.AUTHORIZATION_DENIED,
                    request=django_request,
                    user_id=visit.user_id,
                    view=type(self).__name__,
                    reason=REFUSALS[Factor.MFA][0],
                    tenant_id=visit.tenant_id,
                )
                return step_up_answer(django_request, Factor.MFA)
            case _ as unexpected:
                assert_never(unexpected)


@extend_schema(auth=[])
@method_decorator(never_cache, name="dispatch")
@method_decorator(csrf_protect, name="dispatch")
class SessionLanguageView(APIView):
    @extend_schema(request=LanguageInput, responses=SessionOutput)
    def post(self, request: Request) -> Response:
        payload = LanguageInput(data=request.data)
        payload.is_valid(raise_exception=True)
        language = payload.validated_data["language"]
        if request.user.is_authenticated:
            save_user_language(request.user, language)
        http_request(request).LANGUAGE_CODE = language
        response = Response(session_output(request))
        set_language_cookie(response, language)
        return response
