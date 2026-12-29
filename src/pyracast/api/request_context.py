from collections.abc import Callable
from typing import Any
from uuid import uuid4

from django.core.signals import request_finished
from django.http import HttpRequest, HttpResponse

from pyracast.log_context import bind_context, clear_context


def _clear_request_context(**_kwargs: Any) -> None:
    clear_context()


request_finished.connect(
    _clear_request_context,
    dispatch_uid="pyracast.api.request_context.clear",
)


class RequestContextMiddleware:
    """Mint and bind a server-side request_id for the full request lifecycle.

    Stale context is cleared on entry; exit cleanup happens in `request_finished`
    (after Gunicorn's access log) and in Gunicorn's `post_request` hook so that
    post-middleware `django.request` and `gunicorn.access` records keep `request_id`.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        clear_context()
        request_id = uuid4().hex
        request.request_id = request_id  # type: ignore[attr-defined]
        bind_context(request_id=request_id)
        try:
            return self.get_response(request)
        except BaseException:
            clear_context()
            raise
