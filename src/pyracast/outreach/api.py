from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.api.serializers import InputSerializer
from pyracast.outreach.refusals import refusal_preview, refuse_by_link


class MailRefusalInput(InputSerializer):
    token = serializers.CharField(max_length=128)


class MailRefusalOutput(serializers.Serializer[dict[str, object]]):
    # Masked: the link may be opened by someone the mail was passed on to.
    address = serializers.CharField()
    refused = serializers.BooleanField()


@sensitive_variables("data")
def _token(request: Request) -> str:
    data = MailRefusalInput(data=request.data)
    # A malformed token is refused like every other unknown one.
    return str(data.validated_data["token"]) if data.is_valid() else ""


class MailRefusalPreviewView(APIView):
    @extend_schema(request=MailRefusalInput, responses=MailRefusalOutput)
    def post(self, request: Request) -> Response:
        address, refused = refusal_preview(_token(request))
        return Response(MailRefusalOutput({"address": address, "refused": refused}).data)


class MailRefusalView(APIView):
    @extend_schema(request=MailRefusalInput, responses=MailRefusalOutput)
    def post(self, request: Request) -> Response:
        address = refuse_by_link(_token(request), timezone.now())
        return Response(MailRefusalOutput({"address": address, "refused": True}).data)
