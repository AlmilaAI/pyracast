from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_variables
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.authorization import member_of
from pyracast.api.serializers import InputSerializer
from pyracast.notifications.stops import resume_forecast_mail, stop_forecast_mail, stop_preview


class ForecastStopToken(InputSerializer):
    token = serializers.CharField(max_length=128)


class ForecastStopInput(ForecastStopToken):
    address = serializers.EmailField(max_length=254, required=False, allow_blank=True, default="")

    @staticmethod
    def validate_address(value: str) -> str:
        return plain_address(value) if value else ""


class ForecastStopPreview(serializers.Serializer[object]):
    needs_address = serializers.BooleanField()


class ResumeForecastMailInput(InputSerializer):
    address = serializers.EmailField(max_length=254)

    @staticmethod
    def validate_address(value: str) -> str:
        return plain_address(value)


@method_decorator(csrf_protect, name="dispatch")
class ForecastMailStopPreviewView(APIView):
    @extend_schema(request=ForecastStopToken, responses=ForecastStopPreview)
    def post(self, request: Request) -> Response:
        data = ForecastStopToken(data=request.data)
        data.is_valid(raise_exception=True)
        return Response({"needs_address": stop_preview(data.validated_data["token"])})


@method_decorator(csrf_protect, name="dispatch")
class ForecastMailStopView(APIView):
    @extend_schema(request=ForecastStopInput, responses={204: None})
    def post(self, request: Request) -> Response:
        data = ForecastStopInput(data=request.data)
        data.is_valid(raise_exception=True)
        stop_forecast_mail(data.validated_data["token"], data.validated_data["address"])
        return Response(status=204)


class ResumeForecastMailView(APIView):
    @extend_schema(request=ResumeForecastMailInput, responses={204: None})
    def post(self, request: Request, tenant_id: int, region_id: int) -> Response:
        access = member_of(request._request)
        data = ResumeForecastMailInput(data=request.data)
        data.is_valid(raise_exception=True)
        resume_forecast_mail(access, tenant_id, region_id, data.validated_data["address"])
        return Response(status=204)


class OneClickStopView(APIView):
    # The signed URL authorizes a mailbox provider's POST without a session.
    authentication_classes = ()
    parser_classes = (FormParser, MultiPartParser)
    schema = None

    @sensitive_variables("token")
    def post(self, request: Request, token: str) -> Response:
        if request.POST.getlist("List-Unsubscribe") != ["One-Click"]:
            raise serializers.ValidationError({"List-Unsubscribe": "invalid"})
        stop_forecast_mail(token)
        return Response(status=204)
