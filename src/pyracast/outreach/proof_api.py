import json
import unicodedata
from datetime import date
from decimal import Decimal
from typing import Any

from django.http import HttpResponse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ParseError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.audit import request_client_ip
from pyracast.accounts.forms import WORKSPACE_NAME_INVISIBLE_CHARACTER
from pyracast.accounts.models import Language
from pyracast.api.serializers import InputSerializer
from pyracast.eic import RefusedEic, check_eic
from pyracast.epias import TIMEZONE
from pyracast.errors import ENTER_A_VALUE
from pyracast.metering.plant_codes import EIC_REFUSALS

from .customer_proof_render import render_customer_proof_html
from .models import RequesterRole
from .proof_access import ReleasedProof, load_proof_by_token
from .proof_intake import FIRST_PROOF_NOTICE_DATE, submit_proof_request

_ERROR = {"$ref": "#/components/schemas/Error"}
_RECEIVED = {
    Language.TR: (
        "Önce santral adına yetkinizi ve uzlaştırma verisini kontrol ederiz. "  # noqa: RUF001 -- Turkish copy.
        "Karşılaştırma hazırlanırsa bağlantısını iş e-postanıza göndeririz."  # noqa: RUF001 -- Turkish copy.
    ),
    Language.EN: (
        "We first check your authority for the plant and its settled data. "
        "If a comparison is prepared, we send its link to your work email."
    ),
}


class _Name(serializers.CharField):
    def run_validation(self, data: Any = serializers.empty) -> Any:
        if isinstance(data, str):
            if any(unicodedata.category(c) in {"Cc", "Cf"} for c in data):
                raise serializers.ValidationError(WORKSPACE_NAME_INVISIBLE_CHARACTER)
            data = " ".join(data.split())
        elif data is not serializers.empty:
            self.fail("invalid")
        return super().run_validation(data)


class ProofRequestCreateInput(InputSerializer):
    plant_name = _Name(min_length=2, max_length=200)
    plant_eic = serializers.CharField(allow_blank=True, default="")
    province = _Name(max_length=80, allow_blank=True, default="")
    capacity_mw = serializers.DecimalField(
        max_digits=7,
        decimal_places=3,
        min_value=Decimal("0.050"),
        max_value=Decimal("5000.000"),
        allow_null=True,
        default=None,
    )
    email = serializers.EmailField(max_length=254)
    role = serializers.ChoiceField(choices=RequesterRole.choices)
    company_name = _Name(max_length=120, allow_blank=True, default="")
    kvkk_acknowledged = serializers.BooleanField()
    kvkk_notice_version = serializers.DateField()
    language = serializers.ChoiceField(choices=Language.choices, required=False)
    website = serializers.CharField(max_length=200, allow_blank=True, default="")

    def validate_email(self, value: str) -> str:
        return plain_address(value.lower())

    def validate_plant_eic(self, value: str) -> str:
        if not value:
            return ""
        checked = check_eic(value)
        if isinstance(checked, RefusedEic):
            raise serializers.ValidationError(EIC_REFUSALS[checked.reason])
        return checked.code

    def validate_kvkk_notice_version(self, value: date) -> date:
        today = timezone.localdate(timezone=TIMEZONE)
        seen = self.initial_data["kvkk_notice_version"]
        if seen != value.isoformat() or not FIRST_PROOF_NOTICE_DATE <= value <= today:
            raise serializers.ValidationError(_("Check the privacy notice date."))
        return value

    def validate_kvkk_acknowledged(self, value: bool) -> bool:
        if self.initial_data["kvkk_acknowledged"] is not True:
            raise serializers.ValidationError(_("Confirm that you have read the privacy notice."))
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs["plant_eic"] and len(attrs["province"]) < 2:
            raise serializers.ValidationError({"province": ENTER_A_VALUE})
        return attrs


class ProofRequestCreatedOutput(serializers.Serializer[dict[str, str]]):
    status = serializers.CharField()
    message = serializers.CharField()


class ProofTokenInput(InputSerializer):
    token = serializers.CharField(max_length=128, trim_whitespace=False)


class ProofExportInput(ProofTokenInput):
    format = serializers.ChoiceField(choices=("html", "json"))


class ProofOutput(serializers.Serializer[dict[str, object]]):
    expires_at = serializers.DateTimeField()
    proof = serializers.DictField()
    html = serializers.CharField()


class _ProofAPIView(APIView):
    @property
    def default_response_headers(self) -> dict[str, str]:
        return {
            **super().default_response_headers,
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff",
        }


class ProofRequestCreateView(_ProofAPIView):
    @extend_schema(
        auth=[], request=ProofRequestCreateInput, responses={202: ProofRequestCreatedOutput}
    )
    def post(self, request: Request) -> Response:
        form = ProofRequestCreateInput(data=request.data)
        form.is_valid(raise_exception=True)
        values = form.validated_data
        language = Language(values.get("language", request._request.LANGUAGE_CODE))
        submit_proof_request(
            client_ip=request_client_ip(request._request),
            email=values["email"],
            role=values["role"],
            company_name=values["company_name"],
            plant_name=values["plant_name"],
            plant_eic=values["plant_eic"],
            province=values["province"],
            capacity_mw=values["capacity_mw"],
            language=language,
            notice_version=values["kvkk_notice_version"],
            website=values["website"],
        )
        output = ProofRequestCreatedOutput({"status": "received", "message": _RECEIVED[language]})
        return Response(output.data, status=202)


def _token_form[T: ProofTokenInput](request: Request, serializer: type[T]) -> T:
    try:
        return serializer(data=request.data)
    except ParseError:
        return serializer(data={})


@sensitive_variables("form")
def _load(request: Request, form: ProofTokenInput, *, record_view: bool) -> ReleasedProof:
    valid = form.is_valid() and not any(
        key.lower() in {"token", "key", "proof_token"} for key in request.query_params
    )
    return load_proof_by_token(
        form.validated_data["token"] if valid else None,
        client_ip=request_client_ip(request._request),
        record_view=record_view,
    )


class ProofViewAPIView(_ProofAPIView):
    @extend_schema(auth=[], request=ProofTokenInput, responses={200: ProofOutput, 404: _ERROR})
    def post(self, request: Request) -> Response:
        proof = _load(request, _token_form(request, ProofTokenInput), record_view=True)
        output = ProofOutput(
            {
                "expires_at": proof.expires_at,
                "proof": proof.payload,
                "html": render_customer_proof_html(proof.payload),
            }
        )
        return Response(output.data)


class ProofExportAPIView(_ProofAPIView):
    @extend_schema(
        auth=[],
        request=ProofExportInput,
        responses={
            (200, "text/html"): OpenApiTypes.BINARY,
            (200, "application/json"): OpenApiTypes.OBJECT,
            404: _ERROR,
        },
    )
    @sensitive_variables("form")
    def post(self, request: Request) -> HttpResponse:
        form = _token_form(request, ProofExportInput)
        payload = _load(request, form, record_view=False).payload
        extension = form.validated_data["format"]
        period = payload["period"]
        span = f"{period['first_day']}_{period['last_day']}"
        name = f"pyracast-karsilastirma-{span}.{extension}"
        headers = {"Content-Disposition": f'attachment; filename="{name}"'}
        if extension == "html":
            headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'"
            )
            return HttpResponse(
                render_customer_proof_html(payload),
                content_type="text/html; charset=utf-8",
                headers=headers,
            )
        return HttpResponse(
            json.dumps(payload, ensure_ascii=False, indent=2),
            content_type="application/json; charset=utf-8",
            headers=headers,
        )
