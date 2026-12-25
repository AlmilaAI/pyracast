import json
from typing import TYPE_CHECKING, Any, cast

from allauth.core.exceptions import ReauthenticationRequired
from allauth.mfa.models import Authenticator
from allauth.mfa.webauthn.internal import auth
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, RequestDataTooBig, ValidationError
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.http.request import RawPostDataException, UnreadablePostError
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.accounts.console_proof import has_console_proof
from pyracast.accounts.operator_passkeys import (
    Removal,
    activate_passkey,
    begin_registration,
    operator_passkeys,
    remove_passkey,
    stage_passkey,
)
from pyracast.accounts.passkey_ceremony import consume_ceremony
from pyracast.accounts.passkey_views import (
    EnrollPasskeyInput,
    PasskeyAssertionInput,
    audit_passkey_mfa_failure,
    parse_passkey_assertion,
    replaced_assertion,
)
from pyracast.accounts.security import (
    CONFIRMATION,
    CONSOLE_PROOF,
    has_mfa_evidence,
    latest_passkey_proof,
)
from pyracast.accounts.session_cookie import persist

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


class OperatorPasskeyInput(EnrollPasskeyInput):
    def clean_name(self) -> str:
        name: str = self.cleaned_data["name"]
        return name


_REMOVAL_STATUS: dict[Removal | None, int] = {Removal.LAST_KEY: 400, Removal.NEEDS_KEPT_KEY: 403}


def _body(request: HttpRequest) -> dict[str, Any]:
    try:
        data = json.loads(request.body)
    except RecursionError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _enrollment_confirmation(request: HttpRequest, site: PlatformAdminSite) -> HttpResponse:
    return site.confirmation(
        request,
        None,
        reverse("admin:workspace_passkey_new"),
        status=403,
        refused=request.method == "POST",
        cancel=reverse("admin:workspace_passkeys") if has_console_proof(request) else None,
    )


@require_GET
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    keys = list(operator_passkeys(cast(User, request.user)).order_by("created_at", "pk"))
    return site.workspace_response(request, "passkeys", _("Passkeys"), {"keys": keys})


@require_http_methods(["GET", "POST"])
def new(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    user = cast(User, request.user)
    if request.method == "GET":
        if not (
            has_mfa_evidence(request, within=CONSOLE_PROOF)
            and has_mfa_evidence(request, within=CONFIRMATION)
        ):
            return _enrollment_confirmation(request, site)
        return site.workspace_response(
            request,
            "passkeys",
            _("Add a passkey"),
            {
                "options": json.dumps(begin_registration(request, user)),
                "passkey_owner": user.pk,
            },
            template="passkey_new",
        )

    with consume_ceremony(request.path) as state:
        if not has_mfa_evidence(request, within=CONFIRMATION):
            return _enrollment_confirmation(request, site)
        if state is None:
            return HttpResponse(status=409)
        form = OperatorPasskeyInput(_body(request), user=user)
        if not form.is_valid():
            return HttpResponse(status=400)
    options = stage_passkey(
        reverse("admin:workspace_passkey_verify"),
        name=form.cleaned_data["name"],
        registration=form.cleaned_data["credential"],
    )
    return JsonResponse({"options": options})


def _unknown_credential_id(user: User, credential: object) -> str | None:
    if not isinstance(credential, dict):
        return None
    assertion = parse_passkey_assertion(credential)
    if (
        assertion is None
        or not assertion.raw_id
        or credential.get("id") != assertion.id
        or credential.get("rawId") != assertion.id
        or auth.get_authenticator_by_credential_id(user, assertion.raw_id) is not None
    ):
        return None
    return assertion.id


def _refused_verification(request: HttpRequest, response: HttpResponse) -> HttpResponse:
    user = cast(User, request.user)
    audit_passkey_mfa_failure(request, user=user)
    try:
        credential = _body(request).get("credential")
    except RawPostDataException, RequestDataTooBig, UnreadablePostError:
        return response
    if credential_id := _unknown_credential_id(user, credential):
        response.headers["X-Unknown-Passkey"] = f"{user.pk} {credential_id}"
    return response


@require_POST
def verify(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    with transaction.atomic():
        with consume_ceremony(request.path) as state:
            if not has_mfa_evidence(request, within=CONFIRMATION):
                return _refused_verification(request, _enrollment_confirmation(request, site))
            if state is None:
                return _refused_verification(request, HttpResponse(status=409))
            form = PasskeyAssertionInput(_body(request))
            if not form.is_valid():
                return _refused_verification(request, HttpResponse(status=400))
            assertion = form.cleaned_data["credential"]
            if replaced_assertion(assertion, state):
                return _refused_verification(request, HttpResponse(status=409))
            try:
                activate_passkey(request, state, assertion)
            except ValidationError:
                return _refused_verification(request, HttpResponse(status=400))
            except ReauthenticationRequired:
                return _refused_verification(request, _enrollment_confirmation(request, site))
            except PermissionDenied:
                audit_passkey_mfa_failure(request, user=cast(User, request.user))
                raise
        persist(request)
    messages.success(request, _("Passkey added."))
    return HttpResponse(status=303, headers={"Location": reverse("admin:workspace_passkeys")})


@require_http_methods(["GET", "POST"])
def removal(
    request: HttpRequest, authenticator_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    if not has_mfa_evidence(request, within=CONSOLE_PROOF):
        return site.confirmation(
            request, None, request.path, status=403, refused=request.method == "POST"
        )
    keys = operator_passkeys(cast(User, request.user))
    try:
        key = keys.get(pk=authenticator_id)
        result = _apply_removal(request, authenticator_id)
    except Authenticator.DoesNotExist as error:
        raise Http404 from error

    if result is Removal.REMOVED:
        messages.success(request, _("Passkey removed."))
        return redirect("admin:workspace_passkeys")
    proof = latest_passkey_proof(request, within=CONFIRMATION)
    fresh_for = (
        0
        if proof is None or proof.authenticator_id == authenticator_id
        else proof.milliseconds_left
    )
    return site.workspace_response(
        request,
        "passkeys",
        _("Remove “%(name)s”?") % {"name": key.data["name"]},
        {
            "last_key": result is Removal.LAST_KEY or keys.count() == 1,
            "kept_key_needed": fresh_for == 0,
            "refused": result is Removal.NEEDS_KEPT_KEY,
            "fresh_for": fresh_for,
        },
        status=_REMOVAL_STATUS.get(result, 200),
        template="passkey_removal",
    )


def _apply_removal(request: HttpRequest, authenticator_id: int) -> Removal | None:
    if request.method != "POST":
        return None
    try:
        return remove_passkey(request, authenticator_id)
    except ReauthenticationRequired:
        return Removal.NEEDS_KEPT_KEY
