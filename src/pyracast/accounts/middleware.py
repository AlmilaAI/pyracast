import re
import time
from collections.abc import Callable

from django.conf import settings
from django.contrib.auth import logout
from django.http import HttpRequest, HttpResponse
from django.utils import translation
from django.utils.cache import patch_cache_control
from django.utils.html import format_html

from pyracast.accounts import session_lock
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.language import request_language
from pyracast.accounts.session_cookie import lapse
from pyracast.accounts.sessions import activity_refresh_due, expiry_reason, record_activity
from pyracast.api.error_pages import failure
from pyracast.api.errors import coded
from pyracast.errors import MESSAGES, ErrorCode


class SessionRequestSerialization:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        session_key = request.COOKIES.get(settings.SESSION_COOKIE_NAME, "")
        if re.fullmatch(r"[a-z0-9]{32}", session_key) is None:
            return self.get_response(request)
        try:
            with session_lock.serialize_session(session_key):
                return self.get_response(request)
        except session_lock.SessionBusyError:
            if request.path.startswith("/admin/") or (
                request.method == "GET"
                and request.headers.get("Sec-Fetch-Mode") == "navigate"
                and not request.path.startswith("/api/")
            ):
                return _busy_page(request)
            return failure(request, lambda: coded(ErrorCode.SESSION_BUSY, 429, retry_after=1))


def _busy_page(request: HttpRequest) -> HttpResponse:
    with translation.override(request_language(request, None)):
        page = format_html(
            '<!doctype html><html lang="{}"><title>Pyracast</title><p>{}</p></html>',
            translation.get_language(),
            MESSAGES[ErrorCode.SESSION_BUSY],
        )
    response = HttpResponse(page, status=503, headers={"Retry-After": "1"})
    # A write is never replayed: only a page read reloads by itself.
    if request.method == "GET" and "session_retry" not in request.GET:
        path = "/" + request.get_full_path().lstrip("/")
        # One automatic reload: the marker stops a refresh loop while the session stays busy.
        response["Refresh"] = f"1; url={path}{'&' if '?' in path else '?'}session_retry=1"
    patch_cache_control(response, private=True, no_store=True)
    return response


class SessionLifetime:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            now = time.time()
            if (reason := expiry_reason(request.session, now)) is not None:
                record_security_event(
                    SecurityEvent.SESSION_EXPIRED,
                    request=request,
                    user_id=request.user.pk,
                    reason=reason,
                )
                lapse(request)
                logout(request)
            elif activity_refresh_due(request.session, now):
                record_activity(request, now)
        return self.get_response(request)
