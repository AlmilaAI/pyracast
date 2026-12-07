from collections.abc import Callable
from typing import Any, Literal, cast

from allauth.account.internal.flows.password_reset_by_code import PasswordResetVerificationProcess
from allauth.account.internal.flows.reauthentication import raise_if_reauthentication_required
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.headless.base.response import ConflictResponse, ForbiddenResponse
from allauth.headless.base.views import APIView
from allauth.headless.mfa import inputs, views
from allauth.headless.mfa.response import (
    AddWebAuthnResponse,
    AuthenticatorResponse,
)
from allauth.mfa import signals as mfa_signals
from allauth.mfa.models import Authenticator
from allauth.mfa.webauthn.internal import auth, flows
from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import RequestDataTooBig, ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.http.request import RawPostDataException, UnreadablePostError
from fido2.utils import websafe_decode
from fido2.webauthn import AuthenticationResponse, CollectedClientData

from pyracast.accounts.adapters import acting_on_judged_confirmation
from pyracast.accounts.allauth_inputs import Input
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.authorization import is_platform_admin, requires_admin_mfa
from pyracast.accounts.mfa_views import PendingFactorView, shown_once
from pyracast.accounts.passkey_ceremony import bind_ceremony, consume_ceremony, invalid_passkey
from pyracast.accounts.processes import (
    PROVIDER_SIGNUP_SESSION_KEY,
    StartingView,
    confirmation,
    credential_write,
    end_confirmations,
    lock_account,
)
from pyracast.accounts.security import Factor, strongest_factor
from pyracast.accounts.session_cookie import persist
from pyracast.accounts.sessions import revoke_other_sessions
from pyracast.accounts.step_up import StepUpAnswers, require_recent_mfa


def active_customer(user: User) -> bool:
    return User.objects.filter(
        pk=user.pk, is_active=True, is_staff=False, is_superuser=False
    ).exists()


def _client_data(credential: Any) -> CollectedClientData:
    # fido2 verifies the RP ID, signature, challenge and UV. Pyracast accepts credentials only
    # from its configured app origin, including its port, and only in a first-party context.
    try:
        data = CollectedClientData(websafe_decode(credential["response"]["clientDataJSON"]))
        if data.origin != settings.PYRACAST_PUBLIC_ORIGIN or data.cross_origin:
            raise invalid_passkey()
        if data.type == CollectedClientData.TYPE.CREATE:
            registration = auth.parse_registration_response(credential)
            if registration.response.attestation_object.auth_data.credential_data is None:
                raise invalid_passkey()
        else:
            auth.parse_authentication_response(credential)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise invalid_passkey() from error
    return data


def validate_passkey_origin(credential: Any) -> None:
    _client_data(credential)


def validate_passkey_assertion(credential: Any) -> None:
    if _client_data(credential).type != CollectedClientData.TYPE.GET:
        raise invalid_passkey()


def parse_passkey_assertion(credential: object) -> AuthenticationResponse | None:
    try:
        assertion: AuthenticationResponse = auth.parse_authentication_response(credential)
        data = assertion.response.client_data
    except AttributeError, KeyError, TypeError, ValidationError, ValueError:
        return None
    if (
        data.type != CollectedClientData.TYPE.GET
        or data.origin != settings.PYRACAST_PUBLIC_ORIGIN
        or data.cross_origin
    ):
        return None
    return assertion


def replaced_assertion(credential: Any, state: dict[str, Any]) -> bool:
    assertion = parse_passkey_assertion(credential)
    return assertion is not None and assertion.response.client_data.challenge != websafe_decode(
        state["challenge"]
    )


class PasskeyInput(forms.Form):
    credential = forms.JSONField(validators=[validate_passkey_origin])


class PasskeyAssertionInput(forms.Form):
    credential = forms.JSONField(validators=[validate_passkey_assertion])


class EnrollPasskeyInput(PasskeyInput, inputs.AddWebAuthnInput):
    name = forms.CharField(required=False, max_length=100)


class LoginPasskeyInput(PasskeyInput, inputs.LoginWebAuthnInput):
    def clean_credential(self) -> Authenticator:
        verified = super().clean_credential()
        # Only a valid assertion identifies an account to lock. Re-read the credential and its
        # owner under those locks before issuing a session.
        lock_account(verified.user_id)
        current: Authenticator | None = (
            Authenticator.objects.select_related("user")
            .filter(
                pk=verified.pk,
                user_id=verified.user_id,
                type=Authenticator.Type.WEBAUTHN,
                data=verified.data,
                user__is_active=True,
            )
            .first()
        )
        if current is None:
            raise invalid_passkey()
        return current


class AuthenticatePasskeyInput(PasskeyInput, inputs.AuthenticateWebAuthnInput):
    pass


class ReauthenticatePasskeyInput(PasskeyInput, inputs.ReauthenticateWebAuthnInput):
    pass


PasskeyFailure = Literal[SecurityEvent.MFA_FAILED, SecurityEvent.REAUTHENTICATION_FAILED]


def _audit_passkey_reauthentication_failure(request: HttpRequest, user: User | None) -> None:
    record_security_event(
        SecurityEvent.REAUTHENTICATION_FAILED,
        request=request,
        user_id=None if user is None else user.pk,
        method="mfa",
        authenticator_type=Authenticator.Type.WEBAUTHN,
    )


def audit_passkey_mfa_failure(request: HttpRequest, *, user: User | None) -> None:
    record_security_event(
        SecurityEvent.MFA_FAILED,
        request=request,
        user_id=None if user is None else user.pk,
        authenticator_type=Authenticator.Type.WEBAUTHN,
    )


def _attempted_passkey(user: User, credential: object) -> Authenticator | None:
    assertion = parse_passkey_assertion(credential)
    if assertion is None:
        return None
    authenticator: Authenticator | None = auth.get_authenticator_by_credential_id(
        user, assertion.raw_id
    )
    return authenticator


def _credential_in_refused_body(
    request: HttpRequest, parse_json: Callable[[HttpRequest], dict[str, object] | None]
) -> object:
    try:
        data = parse_json(request)
    except ImmediateHttpResponse, RawPostDataException, RequestDataTooBig, UnreadablePostError:
        return None
    return (data or {}).get("credential")


class PasskeyCeremony(APIView):
    answer_input: type[
        AuthenticatePasskeyInput
        | EnrollPasskeyInput
        | LoginPasskeyInput
        | ReauthenticatePasskeyInput
    ]
    data: dict[str, Any] | None = None
    failure_event: PasskeyFailure | None = None

    def get_input_class(self) -> type[Input] | None:
        return self.answer_input if self.request.method == "POST" else super().get_input_class()

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method == "POST":
            with consume_ceremony(request.path) as state:
                if state is None:
                    self.audit_failure(request, unparsed_answer=True)
                    return ConflictResponse(request)
                response = (
                    ConflictResponse(request)
                    if self.replaced_answer(request, state)
                    else super().handle(request, *args, **kwargs)
                )
                if response.status_code in {400, 409, 429}:
                    self.audit_failure(request)
                return response
        response = super().handle(request, *args, **kwargs)
        if request.method == "GET" and response.status_code == 200:
            bind_ceremony(request.path, request.session[auth.STATE_SESSION_KEY])
        return response

    def replaced_answer(self, request: HttpRequest, state: dict[str, Any]) -> bool:
        return False

    def _parse_json(self, request: HttpRequest) -> Any:
        try:
            return super()._parse_json(request)
        except ImmediateHttpResponse:
            self.audit_failure(request)
            raise

    def audit_failure(self, request: HttpRequest, *, unparsed_answer: bool = False) -> None:
        if self.failure_event is None:
            return
        stage = getattr(self, "stage", None)
        actor = request.user if stage is None else stage.login.user
        user = cast(User, actor) if actor.is_authenticated else None
        if self.failure_event is SecurityEvent.REAUTHENTICATION_FAILED:
            _audit_passkey_reauthentication_failure(request, user)
            return
        if stage is not None:
            credential = (
                _credential_in_refused_body(request, super()._parse_json)
                if unparsed_answer
                else (self.data or {}).get("credential")
            )
            authenticator = _attempted_passkey(stage.login.user, credential)
            if authenticator is not None:
                mfa_signals.authentication_failed.send(
                    sender=Authenticator,
                    request=request,
                    user=stage.login.user,
                    authenticator=authenticator,
                    reauthentication=False,
                )
                return
        audit_passkey_mfa_failure(request, user=user)


AUTOFILL_STATE = "pyracast.passkey_autofill"


class LoginCeremony(PasskeyCeremony):
    failure_event = SecurityEvent.MFA_FAILED

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.user.is_authenticated or LOGIN_SESSION_KEY in request.session:
            return ConflictResponse(request)
        if "autofill" not in request.GET:
            return super().handle(request, *args, **kwargs)
        if (
            PROVIDER_SIGNUP_SESSION_KEY in request.session
            or PasswordResetVerificationProcess.resume(request)
        ):
            return ConflictResponse(request)

        # A passive tab can replace another passive request, but cannot disturb a modal
        # ceremony. Only the newest passive answer may consume the passive slot.
        saved = auth.get_state()
        if request.method == "POST":
            state = request.session.get(AUTOFILL_STATE)
            if state is None or state["challenge"] != request.GET["autofill"]:
                self.audit_failure(request)
                return ConflictResponse(request)
            auth.set_state(request.session.pop(AUTOFILL_STATE))
        try:
            response = super().handle(request, *args, **kwargs)
            if request.method == "GET" and response.status_code == 200:
                request.session[AUTOFILL_STATE] = request.session[auth.STATE_SESSION_KEY]
            return response
        finally:
            if (
                saved
                and not request.user.is_authenticated
                and LOGIN_SESSION_KEY not in request.session
            ):
                auth.set_state(saved)
            else:
                auth.clear_state()


class LoginView(StartingView, LoginCeremony, views.LoginWebAuthnView):
    answer_input = LoginPasskeyInput


class AuthenticateView(PendingFactorView, views.AuthenticateWebAuthnView, PasskeyCeremony):
    answer_input = AuthenticatePasskeyInput
    failure_event = SecurityEvent.MFA_FAILED


class ReauthenticateView(PasskeyCeremony, views.ReauthenticateWebAuthnView):
    answer_input = ReauthenticatePasskeyInput
    failure_event = SecurityEvent.REAUTHENTICATION_FAILED

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        with confirmation(request):
            user = User.objects.filter(pk=cast(User, request.user).pk, is_active=True).first()
            if user is None or (
                strongest_factor(user) is not Factor.MFA
                and not (request.method == "POST" and requires_admin_mfa(user))
            ):
                return ForbiddenResponse(request)
            response = super().handle(request, *args, **kwargs)
            if request.method == "POST" and response.status_code == 200 and is_platform_admin(user):
                persist(request)
            return response

    def replaced_answer(self, request: HttpRequest, state: dict[str, Any]) -> bool:
        if not requires_admin_mfa(request.user):
            return False
        data = self._parse_json(request)
        return isinstance(data, dict) and replaced_assertion(data.get("credential"), state)


class ManageView(StepUpAnswers, PasskeyCeremony, views.ManageWebAuthnView):
    answer_input = EnrollPasskeyInput

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        with credential_write(request):
            user = cast(User, request.user)
            if not active_customer(user):
                return ForbiddenResponse(request)
            if request.method == "DELETE" and (refused := require_recent_mfa(request)) is not None:
                return refused
            if (
                request.method in {"GET", "POST"}
                and not EmailAddress.objects.filter(user=user, verified=True, primary=True).exists()
            ):
                return ForbiddenResponse(request)
            raise_if_reauthentication_required(request, app="allauth.mfa")
            with acting_on_judged_confirmation():
                return super().handle(request, *args, **kwargs)

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        options = flows.begin_registration(request, request.user, passwordless=True)
        return AddWebAuthnResponse(request, options)

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        authenticator, generated = flows.add_authenticator(
            request,
            name=self.input.cleaned_data["name"],
            credential=self.input.cleaned_data["credential"],
        )
        user = cast(User, request.user)
        revoke_other_sessions(request, user, "mfa_added")
        end_confirmations(request, user)
        meta = None if generated is None else {"recovery_codes": shown_once(generated)}
        return AuthenticatorResponse(request, authenticator, meta=meta)

    def delete(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        response = super().delete(request, *args, **kwargs)
        end_confirmations(request, cast(User, request.user))
        return response
