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
    address = serializers.EmailField(max_length=254, required=False, allow_blank=True, default="")

    def validate_address(self, value: str) -> str:
        cleaned = value.strip().lower()
        return plain_address(cleaned) if cleaned else ""


class MailRefusalOutput(serializers.Serializer[dict[str, object]]):
    # Masked when a single visible company recipient (To/Cc) stood on the mail; null otherwise.
    address = serializers.CharField(allow_null=True)
    refused = serializers.BooleanField()


@sensitive_variables("data")
def _token(request: Request) -> str:
    raw = request.data.get("token", "") if isinstance(request.data, dict) else ""
    data = MailRefusalPreviewInput(data={"token": raw})
    # A malformed token is refused like every other unknown one.
    return str(data.validated_data["token"]) if data.is_valid() else ""


class MailRefusalPreviewView(APIView):
    @extend_schema(request=MailRefusalPreviewInput, responses=MailRefusalOutput)
    def post(self, request: Request) -> Response:
        address, already_refused = refusal_preview(_token(request))
        return Response(MailRefusalOutput({"address": address, "refused": already_refused}).data)


class MailRefusalView(APIView):
    @extend_schema(request=MailRefusalInput, responses=MailRefusalOutput)
    def post(self, request: Request) -> Response:
        # Check the token first so a missing or unknown link returns 404 before field validation.
        token = _token(request)
        refusal_preview(token)
        data = MailRefusalInput(data=request.data)
        data.is_valid(raise_exception=True)
        address, is_refused = refuse_by_link(
            token, str(data.validated_data.get("address", "")), timezone.now()
        )
        return Response(MailRefusalOutput({"address": address, "refused": is_refused}).data)
