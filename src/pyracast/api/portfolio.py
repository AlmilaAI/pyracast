from __future__ import annotations

import re
from io import BytesIO
from typing import Literal, cast

from django.http import HttpResponse
from django.utils import timezone, translation
from django.utils.http import content_disposition_header
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import Throttled
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.request import Request
from rest_framework.views import APIView

from pyracast.accounts.authorization import Support, WorkspaceAccess, access_of
from pyracast.accounts.feed_tokens import (
    FeedAuthError,
    FeedGrant,
    feed_grant_is_active,
    touch_feed_token_last_used,
)
from pyracast.accounts.session_cookie import finish_with_session
from pyracast.api.authentication import FeedAuthentication
from pyracast.api.export_lock import HEAVY_EXPORT_LOCK, HEAVY_EXPORT_RETRY_SECONDS
from pyracast.api.serializers import InputSerializer
from pyracast.errors import ErrorCode
from pyracast.orchestration.portfolio import load_portfolio_day, portfolio_http_etag
from pyracast.plants.portfolio_csv import (
    CSV_MIME,
    portfolio_csv_filename,
    render_portfolio_csv,
)
from pyracast.plants.portfolio_workbook import (
    portfolio_workbook_filename,
    write_portfolio_workbook,
)
from pyracast.xlsx import XLSX_MIME

_ETAG_TOKEN = re.compile(r'(?:W/)?"[^"]*"|\*')
_DOWNLOAD_TYPES = frozenset({XLSX_MIME, "text/csv"})


class FileDownloadNegotiation(DefaultContentNegotiation):
    def get_accept_list(self, request: Request) -> list[str]:
        return [
            "application/json"
            if media_type.partition(";")[0].strip() in _DOWNLOAD_TYPES
            else media_type
            for media_type in super().get_accept_list(request)
        ]


class PortfolioQuery(InputSerializer):
    date = serializers.DateField(required=False)


def _strip_weak(tag: str) -> str:
    return tag[2:] if tag.startswith("W/") else tag


def _if_none_match_hit(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = _strip_weak(etag)
    for candidate in _ETAG_TOKEN.findall(header):
        if candidate == "*" or _strip_weak(candidate) == target:
            return True
    return False


def _serve_portfolio(
    request: Request,
    tenant_id: int,
    *,
    access: WorkspaceAccess | FeedGrant,
    fmt: Literal["xlsx", "csv"],
) -> HttpResponse:
    query = PortfolioQuery(data=request.query_params)
    query.is_valid(raise_exception=True)
    target_date = query.validated_data.get("date")

    if not HEAVY_EXPORT_LOCK.acquire(blocking=False):
        raise Throttled(wait=HEAVY_EXPORT_RETRY_SECONDS)
    try:
        if not isinstance(access, FeedGrant):
            finish_with_session(request._request)
        portfolio = load_portfolio_day(access, tenant_id, target_date=target_date)
        language = translation.get_language() if fmt == "xlsx" else None
        etag = portfolio_http_etag(portfolio, fmt=fmt, language=language)
        vary = (
            "Authorization, Accept-Language"
            if isinstance(access, FeedGrant) and fmt == "xlsx"
            else "Authorization"
            if isinstance(access, FeedGrant)
            else "Accept-Language"
            if fmt == "xlsx"
            else None
        )
        headers: dict[str, str] = {
            "ETag": etag,
            "Cache-Control": "private, no-store",
        }
        if vary is not None:
            headers["Vary"] = vary

        # Support visits always get a full 200 so SupportRead records every read deterministically.
        if not isinstance(access, Support) and _if_none_match_hit(
            request.headers.get("If-None-Match"), etag
        ):
            if isinstance(access, FeedGrant):
                now = timezone.now()
                if not feed_grant_is_active(access, now):
                    raise FeedAuthError(ErrorCode.FEED_AUTH_INVALID)
                touch_feed_token_last_used(access, now)
            return HttpResponse(status=304, headers=headers)

        if fmt == "xlsx":
            output = BytesIO()
            write_portfolio_workbook(portfolio, output)
            content = output.getvalue()
            filename = portfolio_workbook_filename(portfolio)
            content_type = XLSX_MIME
        else:
            content = render_portfolio_csv(portfolio)
            filename = portfolio_csv_filename(portfolio)
            content_type = CSV_MIME

        if isinstance(access, FeedGrant):
            now = timezone.now()
            if not feed_grant_is_active(access, now):
                raise FeedAuthError(ErrorCode.FEED_AUTH_INVALID)
            touch_feed_token_last_used(access, now)
    finally:
        HEAVY_EXPORT_LOCK.release()

    headers["Content-Disposition"] = content_disposition_header(True, filename)
    return HttpResponse(content, content_type=content_type, headers=headers)


class WorkspacePortfolioWorkbookView(APIView):
    content_negotiation_class = FileDownloadNegotiation

    @extend_schema(
        parameters=[PortfolioQuery],
        responses={
            (200, XLSX_MIME): OpenApiTypes.BINARY,
            304: None,
        },
    )
    def get(self, request: Request, tenant_id: int) -> HttpResponse:
        return _serve_portfolio(request, tenant_id, access=access_of(request._request), fmt="xlsx")


class WorkspacePortfolioCsvView(APIView):
    content_negotiation_class = FileDownloadNegotiation

    @extend_schema(
        parameters=[PortfolioQuery],
        responses={
            (200, CSV_MIME): OpenApiTypes.STR,
            304: None,
        },
    )
    def get(self, request: Request, tenant_id: int) -> HttpResponse:
        return _serve_portfolio(request, tenant_id, access=access_of(request._request), fmt="csv")


class FeedPortfolioWorkbookView(APIView):
    authentication_classes = (FeedAuthentication,)
    content_negotiation_class = FileDownloadNegotiation

    @extend_schema(
        parameters=[PortfolioQuery],
        responses={
            (200, XLSX_MIME): OpenApiTypes.BINARY,
            304: None,
        },
    )
    def get(self, request: Request, tenant_id: int) -> HttpResponse:
        return _serve_portfolio(
            request, tenant_id, access=cast(FeedGrant, request.auth), fmt="xlsx"
        )


class FeedPortfolioCsvView(APIView):
    authentication_classes = (FeedAuthentication,)
    content_negotiation_class = FileDownloadNegotiation

    @extend_schema(
        parameters=[PortfolioQuery],
        responses={
            (200, CSV_MIME): OpenApiTypes.STR,
            304: None,
        },
    )
    def get(self, request: Request, tenant_id: int) -> HttpResponse:
        return _serve_portfolio(request, tenant_id, access=cast(FeedGrant, request.auth), fmt="csv")
