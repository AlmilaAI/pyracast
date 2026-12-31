from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts.addresses import plain_address
from pyracast.api.serializers import InputSerializer
from pyracast.outreach.refusals import RefusalPage, ShownAddress, refusal_page, refuse_by_link


class MailRefusalPreviewInput(InputSerializer):
    token = serializers.CharField(max_length=128)


class MailRefusalInput(InputSerializer):
    token = serializers.CharField(max_length=128)
    # That of an address in the answer of the preview; may be left out when there is one.
    choice = serializers.IntegerField(min_value=0, required=False, allow_null=True, default=None)
    address = serializers.EmailField(max_length=254, required=False, allow_blank=True, default="")

    def validate_address(self, value: str) -> str:
        cleaned = value.strip().lower()
        return plain_address(cleaned) if cleaned else ""


class ShownAddressOutput(serializers.Serializer[ShownAddress]):
    choice = serializers.IntegerField()
    # Masked.
    address = serializers.CharField()


class MailRefusalOutput(serializers.Serializer[RefusalPage]):
    # Of the preview the recipients in To and Cc; of a refusal the one chosen, none typed.
    addresses = ShownAddressOutput(many=True)
    # The first refusal of a mail's only address; of several the day of this press.
    refused_on = serializers.DateField(allow_null=True)


@sensitive_variables("data")
def _token(request: Request) -> str:
    raw = request.data.get("token", "") if isinstance(request.data, dict) else ""
    data = MailRefusalPreviewInput(data={"token": raw})
    # A malformed token is refused like every other unknown one.
    return str(data.validated_data["token"]) if data.is_valid() else ""


class MailRefusalPreviewView(APIView):
    @extend_schema(request=MailRefusalPreviewInput, responses=MailRefusalOutput)
    def post(self, request: Request) -> Response:
        return Response(MailRefusalOutput(refusal_page(_token(request))).data)


class MailRefusalView(APIView):
    @extend_schema(request=MailRefusalInput, responses=MailRefusalOutput)
    def post(self, request: Request) -> Response:
        # Check the token first so a missing or unknown link returns 404 before field validation.
        token = _token(request)
        refusal_page(token)
        data = MailRefusalInput(data=request.data)
        data.is_valid(raise_exception=True)
        page = refuse_by_link(
            token,
            data.validated_data["address"],
            timezone.now(),
            choice=data.validated_data["choice"],
        )
        return Response(MailRefusalOutput(page).data)
