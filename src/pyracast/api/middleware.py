from collections.abc import Callable

from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, HttpResponseNotAllowed
from django.utils.cache import patch_cache_control

from pyracast.accounts import support
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.authorization import Support
from pyracast.api.errors import (
    coded,
    error_json,
    log_server_error,
    record_refused,
    refuse_in_place,
    with_error_contract,
)
from pyracast.errors import ErrorCode


class PrivateAPIResponses:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if not request.path.startswith("/api/"):
            return response
        access = getattr(request, "workspace_access", None)
        if isinstance(access, Support):
            support.close_if_expired(access.visit, request=request)
        if (
            request.method == "GET"
            and 200 <= response.status_code < 300
            and isinstance(access, Support)
        ):
            try:
                recorded = support.record_read(request)
            except Exception as failure:
                request_id = log_server_error(request, "support_read", failure)
                return error_json(
                    request, lambda: coded(ErrorCode.SERVER_ERROR, 500, request_id=request_id)
                )
            if not recorded:
                record_refused(
                    request, ErrorCode.SUPPORT_ENDED, "support_read", access.visit.tenant_id
                )
                return error_json(request, lambda: coded(ErrorCode.SUPPORT_ENDED, 403))
        if isinstance(response, HttpResponseNotAllowed):
            # Django method guards and allauth views refuse without a body.
            response = refuse_in_place(request, response, ErrorCode.METHOD_NOT_ALLOWED)
        elif isinstance(response, HttpResponseBadRequest) and not response.content:
            # allauth refuses a malformed or non-object JSON body without one.
            response = refuse_in_place(request, response, ErrorCode.BAD_REQUEST)
        response = with_error_contract(request, response)
        patch_cache_control(response, private=True, no_store=True)
        if request.path.startswith("/api/auth/") and response.status_code == 429:
            record_security_event(SecurityEvent.AUTHENTICATION_REQUEST_THROTTLED, request=request)
        return response
