from __future__ import annotations

from collections.abc import Callable
from typing import cast

from allauth.core.exceptions import ReauthenticationRequired
from django.contrib.auth.models import User
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts.audit import SecurityEvent, record_refusal
from pyracast.accounts.authorization import member_of
from pyracast.accounts.feed_tokens import (
    list_feed_tokens,
    mint_feed_token,
    revoke_feed_token,
    rotate_feed_token,
)
from pyracast.accounts.models import PortfolioFeedToken
from pyracast.accounts.processes import credential_write
from pyracast.accounts.security import has_strongest_confirmation, strongest_factor
from pyracast.accounts.step_up import REFUSALS, step_up_answer
from pyracast.api.serializers import InputSerializer


class FeedTokenInput(InputSerializer):
    name = serializers.CharField(max_length=80)


class FeedTokenRotateInput(InputSerializer):
    expected_generation = serializers.IntegerField(min_value=1)


class FeedTokenOutput(serializers.Serializer[PortfolioFeedToken]):
    id = serializers.IntegerField(read_only=True)
    name = serializers.CharField(source="label", read_only=True)
    generation = serializers.IntegerField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    rotated_at = serializers.DateTimeField(allow_null=True, read_only=True)
    expires_at = serializers.DateTimeField(read_only=True)
    last_used_at = serializers.DateTimeField(allow_null=True, read_only=True)
    revoked_at = serializers.DateTimeField(allow_null=True, read_only=True)


class FeedTokenSecretOutput(FeedTokenOutput):
    token = serializers.CharField(read_only=True)


class FeedTokensOutput(serializers.Serializer[dict[str, object]]):
    tokens = FeedTokenOutput(many=True)


def _with_secret(token: PortfolioFeedToken, secret: str) -> dict[str, object]:
    return {**dict(FeedTokenOutput(token).data), "token": secret}


def _with_step_up(
    request: Request,
    tenant_id: int,
    view_name: str,
    action: Callable[[], Response],
) -> Response:
    django_request = request._request
    try:
        with credential_write(django_request):
            if not has_strongest_confirmation(django_request):
                raise ReauthenticationRequired
            return action()
    except ReauthenticationRequired:
        user = cast(User, django_request.user)
        factor = strongest_factor(user)
        record_refusal(
            SecurityEvent.AUTHORIZATION_DENIED,
            request=django_request,
            user_id=user.pk,
            view=view_name,
            reason=REFUSALS[factor][0],
            tenant_id=tenant_id,
        )
        return step_up_answer(django_request, factor)


@method_decorator(never_cache, name="dispatch")
class WorkspaceFeedTokensView(APIView):
    @extend_schema(responses=FeedTokensOutput)
    def get(self, request: Request, tenant_id: int) -> Response:
        tokens = list_feed_tokens(member_of(request._request), tenant_id)
        return Response(FeedTokensOutput({"tokens": tokens}).data)

    @extend_schema(request=FeedTokenInput, responses={201: FeedTokenSecretOutput})
    def post(self, request: Request, tenant_id: int) -> Response:
        data = FeedTokenInput(data=request.data)
        data.is_valid(raise_exception=True)

        def _mint() -> Response:
            token, secret = mint_feed_token(
                member_of(request._request),
                tenant_id,
                label=data.validated_data["name"],
                request=request._request,
            )
            return Response(_with_secret(token, secret), status=201)

        return _with_step_up(request, tenant_id, type(self).__name__, _mint)


@method_decorator(never_cache, name="dispatch")
class WorkspaceFeedTokenView(APIView):
    @extend_schema(responses={204: None})
    def delete(self, request: Request, tenant_id: int, token_id: int) -> Response:
        def _revoke() -> Response:
            revoke_feed_token(
                member_of(request._request),
                tenant_id,
                token_id,
                request=request._request,
            )
            return Response(status=204)

        return _with_step_up(request, tenant_id, type(self).__name__, _revoke)


@method_decorator(never_cache, name="dispatch")
class WorkspaceFeedTokenRotateView(APIView):
    @extend_schema(
        request=FeedTokenRotateInput,
        responses={
            200: FeedTokenSecretOutput,
            409: {"$ref": "#/components/schemas/Error"},
        },
    )
    def post(self, request: Request, tenant_id: int, token_id: int) -> Response:
        data = FeedTokenRotateInput(data=request.data)
        data.is_valid(raise_exception=True)

        def _rotate() -> Response:
            token, secret = rotate_feed_token(
                member_of(request._request),
                tenant_id,
                token_id,
                expected_generation=data.validated_data["expected_generation"],
                request=request._request,
            )
            return Response(_with_secret(token, secret))

        return _with_step_up(request, tenant_id, type(self).__name__, _rotate)
