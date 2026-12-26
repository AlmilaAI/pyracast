from django.http import HttpRequest, HttpResponse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.authorization import member_of
from pyracast.api.serializers import InputSerializer
from pyracast.errors import DomainError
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


@csrf_exempt
@require_POST
@sensitive_variables("token")
def one_click_stop(request: HttpRequest) -> HttpResponse:
    # RFC 8058 sends a form POST from the mailbox provider with no session or CSRF token.
    if request.POST.getlist("List-Unsubscribe") != ["One-Click"]:
        return HttpResponse(status=400)
    token = request.GET.get("token", "")
    try:
        stop_forecast_mail(token)
    except DomainError as error:
        return HttpResponse(status=error.status)
    return HttpResponse(status=204)
