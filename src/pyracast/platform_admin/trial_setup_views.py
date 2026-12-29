from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, cast

from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET, require_http_methods

from pyracast.accounts.authorization import Platform
from pyracast.accounts.trial_roles import (
    UNSET as ROLES_UNSET,
)
from pyracast.accounts.trial_roles import (
    TrialRoles,
    TrialRolesChange,
    change_workspace_trial_roles,
    workspace_trial_roles,
)
from pyracast.errors import MESSAGES, UNEXPECTED, DomainError, ErrorCode, ForbiddenError
from pyracast.outreach.call_records import (
    UNSET as RECORD_UNSET,
)
from pyracast.outreach.call_records import (
    CallRecord,
    CallRecordChange,
    change_workspace_call_record,
    workspace_call_record,
)
from pyracast.platform_admin.trial_adoption import trial_adoption

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise, StrPromise

MAX_JSON_BODY_BYTES: Final[int] = 16_384
_TRIAL_ROLES_KEYS: Final[frozenset[str]] = frozenset(
    {
        "expected_revision",
        "error_cost_bearer",
        "kgup_filer_label",
        "outage_reporter_label",
    }
)
_CALL_RECORD_KEYS: Final[frozenset[str]] = frozenset(
    {
        "expected_revision",
        "call_note",
        "do_not_call",
    }
)


class _Endpoint(StrEnum):
    TRIAL_ROLES = "trial_roles"
    CALL_RECORD = "call_record"
    TRIAL_ADOPTION = "trial_adoption"


class _DuplicateKeyError(Exception):
    pass


_ALLOWED_CODES: Final[Mapping[ErrorCode, ErrorCode]] = {code: code for code in ErrorCode}
_ALLOWED_STATUSES: Final[Mapping[int, int]] = {
    400: 400,
    403: 403,
    404: 404,
    409: 409,
    415: 415,
    503: 503,
}
_ALLOWED_FIELDS: Final[Mapping[_Endpoint, Mapping[str, str]]] = {
    _Endpoint.TRIAL_ROLES: {key: key for key in _TRIAL_ROLES_KEYS},
    _Endpoint.CALL_RECORD: {key: key for key in _CALL_RECORD_KEYS},
    _Endpoint.TRIAL_ADOPTION: {},
}
_ROLE_LABEL_MESSAGE: Final[StrPromise] = _(
    "Enter a role or team name on one line without contact details or links."
)
_REVISION_MESSAGE: Final[StrPromise] = _("Enter a valid revision.")
_DOMAIN_MESSAGES: Final[Mapping[tuple[_Endpoint, ErrorCode, int, str | None], StrPromise]] = {
    (_Endpoint.TRIAL_ROLES, ErrorCode.INVALID_REQUEST, 400, "error_cost_bearer"): _(
        "Choose who bears error cost."
    ),
    (_Endpoint.TRIAL_ROLES, ErrorCode.INVALID_REQUEST, 400, "kgup_filer_label"): (
        _ROLE_LABEL_MESSAGE
    ),
    (_Endpoint.TRIAL_ROLES, ErrorCode.INVALID_REQUEST, 400, "outage_reporter_label"): (
        _ROLE_LABEL_MESSAGE
    ),
    (_Endpoint.TRIAL_ROLES, ErrorCode.INVALID_REQUEST, 400, "expected_revision"): (
        _REVISION_MESSAGE
    ),
    (_Endpoint.TRIAL_ROLES, ErrorCode.CONFLICT, 409, None): _(
        "Trial roles have changed. Refresh the page and try again."
    ),
    (_Endpoint.CALL_RECORD, ErrorCode.INVALID_REQUEST, 400, "call_note"): _(
        "Save email addresses and phone numbers in Contacts. Remove them from the call note."
    ),
    (_Endpoint.CALL_RECORD, ErrorCode.INVALID_REQUEST, 400, "do_not_call"): _(
        "Choose true or false for do_not_call."
    ),
    (_Endpoint.CALL_RECORD, ErrorCode.INVALID_REQUEST, 400, "expected_revision"): (
        _REVISION_MESSAGE
    ),
    (_Endpoint.CALL_RECORD, ErrorCode.SUPPORT_READ_ONLY, 403, None): _(
        "End the support visit before editing the call record."
    ),
    (_Endpoint.CALL_RECORD, ErrorCode.CONFLICT, 409, None): _(
        "The call record has changed. Refresh the page and try again."
    ),
    (_Endpoint.TRIAL_ADOPTION, ErrorCode.INVALID_REQUEST, 503, None): _(
        "Reading this plant took too long. Try again."
    ),
}


def _json(payload: dict[str, Any], *, status: int = 200) -> JsonResponse:
    return JsonResponse(
        payload,
        status=status,
        headers={"Cache-Control": "private, no-store"},
    )


def _error_json(
    code: ErrorCode,
    message: StrOrPromise,
    *,
    status: int,
    field: str | None = None,
) -> JsonResponse:
    body: dict[str, Any] = {"code": code.value, "message": str(message)}
    if field is not None:
        body["field"] = field
    return _json(body, status=status)


def _error_response(
    error: DomainError | ForbiddenError,
    *,
    endpoint: _Endpoint,
) -> JsonResponse:
    # Map every response attribute through static catalogues so exception text never reaches JSON.
    if isinstance(error, ForbiddenError):
        code = _ALLOWED_CODES.get(error.code, ErrorCode.PERMISSION_DENIED)
        return _error_json(code, MESSAGES.get(code, UNEXPECTED), status=403)
    code = _ALLOWED_CODES.get(error.code, ErrorCode.INVALID_REQUEST)
    status = _ALLOWED_STATUSES.get(error.status, 400)
    field = _ALLOWED_FIELDS[endpoint].get(error.field) if error.field is not None else None
    message = _DOMAIN_MESSAGES.get((endpoint, code, status, field))
    if message is None:
        message = MESSAGES.get(code, UNEXPECTED)
    return _error_json(code, message, status=status, field=field)


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError
        result[key] = value
    return result


def _parse_json_body(
    request: HttpRequest, *, allowed_keys: Collection[str]
) -> dict[str, Any] | JsonResponse:
    if request.content_type != "application/json":
        return _error_json(
            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            MESSAGES[ErrorCode.UNSUPPORTED_MEDIA_TYPE],
            status=415,
        )
    raw = request.body
    if len(raw) > MAX_JSON_BODY_BYTES:
        return _error_json(
            ErrorCode.REQUEST_TOO_LARGE,
            MESSAGES[ErrorCode.REQUEST_TOO_LARGE],
            status=400,
        )
    try:
        decoded = raw.decode("utf-8")
        parsed = json.loads(decoded, object_pairs_hook=_unique_object_pairs)
    except _DuplicateKeyError:
        return _error_json(
            ErrorCode.INVALID_REQUEST,
            _("Duplicate keys are not allowed."),
            status=400,
        )
    except UnicodeDecodeError, ValueError, RecursionError:
        return _error_json(
            ErrorCode.INVALID_REQUEST,
            _("Enter valid JSON."),
            status=400,
        )
    if not isinstance(parsed, dict):
        return _error_json(
            ErrorCode.INVALID_REQUEST,
            _("Enter a JSON object."),
            status=400,
        )
    if set(parsed) - set(allowed_keys):
        return _error_json(
            ErrorCode.INVALID_REQUEST,
            _("Unexpected fields in request."),
            status=400,
        )
    if "expected_revision" not in parsed:
        return _error_json(
            ErrorCode.INVALID_REQUEST,
            _REVISION_MESSAGE,
            status=400,
            field="expected_revision",
        )
    return parsed


def _platform(request: HttpRequest) -> Platform:
    return Platform(cast(User, request.user))


def _serialize_trial_roles(roles: TrialRoles) -> dict[str, Any]:
    return {
        "revision": roles.revision,
        "error_cost_bearer": roles.error_cost_bearer,
        "kgup_filer_label": roles.kgup_filer_label,
        "outage_reporter_label": roles.outage_reporter_label,
    }


def _serialize_call_record(record: CallRecord) -> dict[str, Any]:
    return {
        "revision": record.revision,
        "call_note": record.call_note,
        "do_not_call": record.do_not_call,
    }


@require_http_methods(["GET", "POST"])
def workspace_trial_roles_view(request: HttpRequest, tenant_id: int) -> HttpResponse:
    access = _platform(request)
    try:
        if request.method == "GET":
            return _json(_serialize_trial_roles(workspace_trial_roles(access, tenant_id)))
        data = _parse_json_body(request, allowed_keys=_TRIAL_ROLES_KEYS)
        if isinstance(data, JsonResponse):
            return data
        change = TrialRolesChange(
            error_cost_bearer=data.get("error_cost_bearer", ROLES_UNSET),
            kgup_filer_label=data.get("kgup_filer_label", ROLES_UNSET),
            outage_reporter_label=data.get("outage_reporter_label", ROLES_UNSET),
        )
        updated = change_workspace_trial_roles(
            access,
            tenant_id,
            change=change,
            expected_revision=data["expected_revision"],
        )
        return _json(_serialize_trial_roles(updated))
    except (DomainError, ForbiddenError) as error:
        return _error_response(error, endpoint=_Endpoint.TRIAL_ROLES)


@require_http_methods(["GET", "POST"])
def workspace_call_record_view(request: HttpRequest, tenant_id: int) -> HttpResponse:
    access = _platform(request)
    try:
        if request.method == "GET":
            return _json(_serialize_call_record(workspace_call_record(access, tenant_id)))
        data = _parse_json_body(request, allowed_keys=_CALL_RECORD_KEYS)
        if isinstance(data, JsonResponse):
            return data
        change = CallRecordChange(
            call_note=data.get("call_note", RECORD_UNSET),
            do_not_call=data.get("do_not_call", RECORD_UNSET),
        )
        updated = change_workspace_call_record(
            access,
            tenant_id,
            change=change,
            expected_revision=data["expected_revision"],
        )
        return _json(_serialize_call_record(updated))
    except (DomainError, ForbiddenError) as error:
        return _error_response(error, endpoint=_Endpoint.CALL_RECORD)


@require_GET
def plant_trial_adoption_view(request: HttpRequest, tenant_id: int, plant_id: int) -> HttpResponse:
    access = _platform(request)
    try:
        report = trial_adoption(access, tenant_id, plant_id)
        return _json(report.as_dict())
    except (DomainError, ForbiddenError) as error:
        return _error_response(error, endpoint=_Endpoint.TRIAL_ADOPTION)
