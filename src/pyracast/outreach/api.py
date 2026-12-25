from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts.addresses import plain_address
from pyracast.api.serializers import InputSerializer
from pyracast.outreach.refusals import refusal_preview, refuse_by_link


class MailRefusalPreviewInput(InputSerializer):
    token = serializers.CharField(max_length=128)


class MailRefusalInput(InputSerializer):
    token = serializers.CharField(max_length=128)
    address = serializers.EmailField(max_length=254)

    def validate_address(self, value: str) -> str:
        return plain_address(value.strip().lower())


class MailRefusalPreviewOutput(serializers.Serializer[dict[str, object]]):
    valid = serializers.BooleanField()


class MailRefusalOutput(serializers.Serializer[dict[str, object]]):
    # Neutral confirmation: never reveals whether the typed address stood in the mail.
    received = serializers.BooleanField()


@sensitive_variables("data")
def _token(request: Request) -> str:
    raw = request.data.get("token", "") if isinstance(request.data, dict) else ""
    data = MailRefusalPreviewInput(data={"token": raw})
    # A malformed token is refused like every other unknown one.
    return str(data.validated_data["token"]) if data.is_valid() else ""


class MailRefusalPreviewView(APIView):
    @extend_schema(request=MailRefusalPreviewInput, responses=MailRefusalPreviewOutput)
    def post(self, request: Request) -> Response:
        refusal_preview(_token(request))
        return Response(MailRefusalPreviewOutput({"valid": True}).data)


class MailRefusalView(APIView):
    @extend_schema(request=MailRefusalInput, responses=MailRefusalOutput)
    def post(self, request: Request) -> Response:
        # Check the token first so a missing or unknown link returns 404 before field validation.
        token = _token(request)
        refusal_preview(token)
        data = MailRefusalInput(data=request.data)
        data.is_valid(raise_exception=True)
        refuse_by_link(token, str(data.validated_data["address"]), timezone.now())
        return Response(MailRefusalOutput({"received": True}).data)
