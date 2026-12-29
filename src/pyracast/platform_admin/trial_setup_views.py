from __future__ import annotations

import json
from collections.abc import Collection
from typing import Any, Final, cast

from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.translation import gettext as _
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
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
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


def _json(payload: dict[str, Any], *, status: int = 200) -> JsonResponse:
    return JsonResponse(
        payload,
        status=status,
        headers={"Cache-Control": "private, no-store"},
    )


def _error_response(error: DomainError | ForbiddenError) -> JsonResponse:
    if isinstance(error, ForbiddenError):
        return _json({"code": error.code.value, "message": str(error)}, status=error.status)
    body: dict[str, Any] = {"code": error.code.value, "message": error.messages[0]}
    if error.field is not None:
        body["field"] = error.field
    return _json(body, status=error.status)


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DomainError(ErrorCode.INVALID_REQUEST, _("Duplicate keys are not allowed."))
        result[key] = value
    return result


def _parse_json_body(request: HttpRequest, *, allowed_keys: Collection[str]) -> dict[str, Any]:
    if request.content_type != "application/json":
        raise DomainError(ErrorCode.UNSUPPORTED_MEDIA_TYPE, status=415)
    raw = request.body
    if len(raw) > MAX_JSON_BODY_BYTES:
        raise DomainError(ErrorCode.REQUEST_TOO_LARGE, status=400)
    try:
        decoded = raw.decode("utf-8")
        parsed = json.loads(decoded, object_pairs_hook=_unique_object_pairs)
    except DomainError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Enter valid JSON.")) from error
    if not isinstance(parsed, dict):
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Enter a JSON object."))
    unknown = set(parsed) - set(allowed_keys)
    if unknown:
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Unexpected fields in request."))
    if "expected_revision" not in parsed:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a valid revision."),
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
        return _error_response(error)


@require_http_methods(["GET", "POST"])
def workspace_call_record_view(request: HttpRequest, tenant_id: int) -> HttpResponse:
    access = _platform(request)
    try:
        if request.method == "GET":
            return _json(_serialize_call_record(workspace_call_record(access, tenant_id)))
        data = _parse_json_body(request, allowed_keys=_CALL_RECORD_KEYS)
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
        return _error_response(error)


@require_GET
def plant_trial_adoption_view(request: HttpRequest, tenant_id: int, plant_id: int) -> HttpResponse:
    access = _platform(request)
    try:
        report = trial_adoption(access, tenant_id, plant_id)
        return _json(report.as_dict())
    except (DomainError, ForbiddenError) as error:
        return _error_response(error)
