import json
from functools import partial
from typing import Any, cast

from allauth.account import signals as account_signals
from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.internal.flows.email_verification import login_on_verification
from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
    EmailVerificationProcess,
)
from allauth.account.internal.flows.password_reset_by_code import (
    PASSWORD_RESET_VERIFICATION_SESSION_KEY,
    PasswordResetVerificationProcess,
)
from allauth.account.internal.flows.reauthenticate_by_code import (
    REAUTHENTICATION_CODE_SESSION_KEY,
)
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY
from allauth.account.models import EmailAddress
from allauth.core import ratelimit
from allauth.core.internal.cryptokit import compare_user_code
from allauth.headless.account import views
from allauth.headless.account.inputs import AddEmailInput as AllauthAddEmailInput
from allauth.headless.base.response import AuthenticationResponse, ConflictResponse
from allauth.headless.base.views import APIView
from allauth.headless.internal.restkit import inputs as restkit_inputs
from allauth.headless.internal.restkit.response import ErrorResponse
from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, ObjectNotUpdated
from django.db import IntegrityError, OperationalError, transaction
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.utils import timezone
from psycopg.errors import DeadlockDetected

from pyracast.accounts import inputs
from pyracast.accounts.allauth_inputs import Input
from pyracast.accounts.login_limits import spent, throttled
from pyracast.accounts.processes import (
    AuthorityChangedError,
    StartingView,
    authorize_credential_write,
    confirmation,
    continuing,
    credential_write,
    lock_account,
    match_account_reads,
    require_authority,
)
from pyracast.accounts.provider_signup import (
    REGISTRATION_ID_FIELD,
    DeferredSignupUnavailableError,
    abort_deferred_provider_signup,
    active_deferred_provider_signup,
    active_registration_id,
    complete_deferred_provider_signup,
    has_deferred_provider_signup_marker,
    matches_deferred_provider_signup,
    resend_deferred_provider_signup,
    with_registration_id,
)
from pyracast.accounts.security import Factor, strongest_factor
from pyracast.accounts.session_cookie import persist
from pyracast.accounts.social import IDENTITY_CONSTRAINT
from pyracast.accounts.step_up import StepUpAnswers, StrongestFactor, require_recent_mfa
from pyracast.api.email_verification import complete_email_verification
from pyracast.db import violated_constraint
from pyracast.errors import DomainError, ErrorCode
from pyracast.notifications.unreachable_decisions import code_typed

COMPLETION_FAILURES = (
    AuthorityChangedError,
    ObjectDoesNotExist,
    ObjectNotUpdated,
    IntegrityError,
    OperationalError,
)
# The second name is the one Django generated for allauth's unique (user, email).
STALE_CONSTRAINTS = {"unique_verified_email", "account_emailaddress_user_id_email_987c8728_uniq"}
DEFERRED_COMPLETION_CONSTRAINTS = STALE_CONSTRAINTS | {IDENTITY_CONSTRAINT}


def failed_completion(error: Exception, *, constraints: set[str] = STALE_CONSTRAINTS) -> bool:
    if isinstance(error, IntegrityError):
        return violated_constraint(error) in constraints
    # Only a deadlock answers 409; a lock timeout reaches handler500, which answers 503 busy.
    if isinstance(error, OperationalError):
        return isinstance(error.__cause__, DeadlockDetected)
    return True


def _mailbox_was_read(address: str) -> None:
    """Forecast emails may have given the address up. Never undoes what the code was typed for."""
    transaction.on_commit(partial(code_typed, address, timezone.now()), robust=True)


class DeferredVerifyEmailInput(Input):
    key = restkit_inputs.CharField()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.process = kwargs.pop("process", None)
        super().__init__(*args, **kwargs)

    def clean_key(self) -> str:
        key = str(self.cleaned_data["key"])
        if self.process is None or not compare_user_code(actual=key, expected=self.process.code):
            raise get_account_adapter().validation_error("incorrect_code")
        return key


def claim(address: EmailAddress) -> None:
    # A conditional write of the row completion saves next: it matches only while the row is still
    # unverified and holds the cached owner and email, the fields completion writes back from the
    # cached object, and keeps the row unchanged by others until completion commits.
    claimed = EmailAddress.objects.filter(
        pk=address.pk, user_id=address.user_id, email=address.email, verified=False
    ).update(verified=False)
    if not claimed:
        raise EmailAddress.DoesNotExist


def claim_reset_address(process: PasswordResetVerificationProcess) -> None:
    user = cast(User, process.user)
    try:
        address = EmailAddress.objects.get_for_user(user, process.state["email"])
    except EmailAddress.DoesNotExist:
        addresses = []
    else:
        if not address.verified:
            claim(address)
        addresses = [address]
    # allauth's indirect verification reads the address from this cache and saves the claimed row.
    EmailAddress.objects.fill_cache_for_user(user, addresses)


class LoginView(StartingView, views.LoginView):
    input_class = inputs.LoginInput

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method == "POST" and request.user.is_authenticated:
            return ConflictResponse(request)
        return super().handle(request, *args, **kwargs)


class RequestPasswordResetView(StartingView, views.RequestPasswordResetView):
    input_class = inputs.RequestPasswordResetInput


class RequestReauthenticationCodeView(
    StrongestFactor, StartingView, views.RequestReauthenticationCodeView
):
    factor = Factor.CODE

    def handle_input(self, data: Any) -> ErrorResponse | None:
        # With the code budget of the typed address spent, the input reads the account unlocked
        # and allauth refuses it there; one it admits after all (a use expired meanwhile) read
        # its recipient unlocked and starts nothing.
        email = data.get("email") if isinstance(data, dict) else None
        budget_spent = isinstance(email, str) and spent(
            self.request, "request_login_code", key=email.strip().lower()
        )
        if not budget_spent:
            lock_account(self.request.user.pk)
        refused = super().handle_input(data)
        if budget_spent and refused is None:
            raise throttled(self.request)
        return refused


class ResumesSteps(APIView):
    resumed: tuple[str, ...]

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        match_account_reads(request, *self.resumed)
        return super().handle(request, *args, **kwargs)


class SessionView(ResumesSteps, views.SessionView):
    resumed = (LOGIN_SESSION_KEY, PASSWORD_RESET_VERIFICATION_SESSION_KEY)

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        response = super().get(request, *args, **kwargs)
        return with_registration_id(response, active_registration_id(request))


class ResetPasswordView(ResumesSteps, views.ResetPasswordView):
    resumed = (PASSWORD_RESET_VERIFICATION_SESSION_KEY,)
    input_class = inputs.ResetPasswordInput

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        process = cast(PasswordResetVerificationProcess, self.process)
        try:
            with transaction.atomic():
                claim_reset_address(process)
                require_authority(request, PASSWORD_RESET_VERIFICATION_SESSION_KEY)
                _mailbox_was_read(process.state["email"])
                return super().post(request, *args, **kwargs)
        except COMPLETION_FAILURES as error:
            if not failed_completion(error):
                raise
            process.abort()
            return ConflictResponse(request)


class VerifyEmailView(ResumesSteps, StepUpAnswers, views.VerifyEmailView):
    resumed = (LOGIN_SESSION_KEY, EMAIL_VERIFICATION_CODE_SESSION_KEY)
    deferred_signup: bool = False

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        self.deferred_signup = False
        if has_deferred_provider_signup_marker(request):
            if active_deferred_provider_signup(request) is None:
                abort_deferred_provider_signup(request)
                return ConflictResponse(request)
            self.deferred_signup = True
        data = self._parse_json(request)
        if self.deferred_signup:
            if not isinstance(data, dict) or not matches_deferred_provider_signup(
                request, data.get(REGISTRATION_ID_FIELD)
            ):
                return ConflictResponse(request)
        elif isinstance(data, dict) and REGISTRATION_ID_FIELD in data:
            return ConflictResponse(request)
        return super().handle(request, *args, **kwargs)

    def get_input_class(self) -> type[Input] | None:
        if self.deferred_signup:
            return DeferredVerifyEmailInput
        return super().get_input_class()

    def handle_invalid_input(self, input: Any) -> ErrorResponse:
        if (
            self.deferred_signup
            and self.process is not None
            and (deferred := active_deferred_provider_signup(self.request)) is not None
        ):
            failed = int(self.process.state.get("failed_attempts", 0)) + 1
            account_signals.email_verification_code_rejected.send(
                sender=EmailVerificationProcess,
                request=self.request,
                user=None,
                last_attempt=failed >= self.process.max_attempts,
                provider=deferred.provider,
            )
        return super().handle_invalid_input(input)

    def _complete_deferred(
        self, request: HttpRequest, process: EmailVerificationProcess
    ) -> HttpResponse:
        try:
            with transaction.atomic():
                response = complete_deferred_provider_signup(request, process)
                persist(request)
                _mailbox_was_read(process.email)
        except DeferredSignupUnavailableError:
            abort_deferred_provider_signup(request)
            return ConflictResponse(request)
        except DomainError as error:
            if error.code != ErrorCode.INVITATION_UNAVAILABLE:
                raise
            abort_deferred_provider_signup(request)
            return ConflictResponse(request)
        except COMPLETION_FAILURES as error:
            if not failed_completion(error, constraints=DEFERRED_COMPLETION_CONSTRAINTS):
                raise
            abort_deferred_provider_signup(request)
            return ConflictResponse(request)
        return AuthenticationResponse.from_response(request, response)

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        process = cast(EmailVerificationProcess, self.process)
        if self.deferred_signup:
            return self._complete_deferred(request, process)
        try:
            with transaction.atomic():
                if process.email_address.pk:
                    claim(process.email_address)
                email_address = complete_email_verification(
                    request, process, signing_in=bool(self.stage)
                )
                response = None
                if self.stage:
                    # The sign-in rests on the state checked above, so it commits under its locks.
                    response = login_on_verification(request, email_address)
                    continuing(request, LOGIN_SESSION_KEY)
                _mailbox_was_read(process.email)
        except COMPLETION_FAILURES as error:
            if not failed_completion(error):
                raise
            process.abort()
            return ConflictResponse(request)
        return AuthenticationResponse.from_response(request, response)


class ResendEmailVerificationCodeView(views.ResendEmailVerificationCodeView):
    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        is_deferred = has_deferred_provider_signup_marker(request)
        data = self._parse_json(request) if request.body else None
        if is_deferred:
            if active_deferred_provider_signup(request) is None:
                abort_deferred_provider_signup(request)
                return ConflictResponse(request)
            if not isinstance(data, dict) or not matches_deferred_provider_signup(
                request, data.get(REGISTRATION_ID_FIELD)
            ):
                return ConflictResponse(request)
            with transaction.atomic():
                return resend_deferred_provider_signup(request)
        if isinstance(data, dict) and REGISTRATION_ID_FIELD in data:
            return ConflictResponse(request)
        try:
            with transaction.atomic():
                response = super().post(request, *args, **kwargs)
                require_authority(request, EMAIL_VERIFICATION_CODE_SESSION_KEY)
                # The rotated code is saved before the commit, so the mail never names a code the
                # session lost.
                persist(request)
        except AuthorityChangedError:
            if (process := EmailVerificationProcess.resume(request)) is not None:
                process.abort()
            return ConflictResponse(request)
        return response


class ConfirmReauthenticationCodeView(StrongestFactor, views.ConfirmReauthenticationCodeView):
    factor = Factor.CODE

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            with transaction.atomic():
                require_authority(request, REAUTHENTICATION_CODE_SESSION_KEY)
                _mailbox_was_read(self.process.state["email"])
                return super().post(request, *args, **kwargs)
        except AuthorityChangedError:
            self.process.abort()
            return ConflictResponse(request)


class ChangePasswordView(StepUpAnswers, views.ChangePasswordView):
    input_class = inputs.ChangePasswordInput

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        user = request.user
        if request.method != "POST" or not user.is_authenticated:
            return super().handle(request, *args, **kwargs)
        with credential_write(request):
            # The current password is checked against the password as locked here.
            request.user = User.objects.get(pk=user.pk)
            # allauth asks an account without a password for a confirmation before it reads the
            # input; a password it would refuse anyway is refused first.
            if not request.user.has_usable_password():
                invalid = self.handle_input(self._parse_json(request))
                if invalid is not None:
                    return invalid
            # The current password proves only the password; an account with an authenticator
            # also proves the authenticator.
            if strongest_factor(request.user) is Factor.MFA:
                refused = require_recent_mfa(request)
                if refused is not None:
                    return refused
            return super().handle(request, *args, **kwargs)

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        response: HttpResponse = super().post(request, *args, **kwargs)
        payload = json.loads(response.content)
        payload.setdefault("meta", {})["password_changed"] = True
        response.content = json.dumps(payload)
        return response


class ReauthenticateView(StrongestFactor, views.ReauthenticateView):
    factor = Factor.PASSWORD
    input_class = inputs.ReauthenticateInput

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method != "POST" or not request.user.is_authenticated:
            return super().handle(request, *args, **kwargs)
        with confirmation(request):
            return super().handle(request, *args, **kwargs)


class ManageEmailView(StepUpAnswers, StartingView, views.ManageEmailView):
    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        # A POST runs in `starting`'s transaction, and handle_input checks first in it.
        if not request.user.is_authenticated or request.method != "DELETE":
            return super().handle(request, *args, **kwargs)
        with credential_write(request):
            return super().handle(request, *args, **kwargs)

    def get_input_class(self) -> type[Input] | None:
        input_class = super().get_input_class()
        if input_class is AllauthAddEmailInput:
            return inputs.AddEmailInput
        return input_class

    def handle_input(self, data: Any) -> ErrorResponse | None:
        if self.request.method == "POST":
            if spent(self.request, "request_email_change", user=self.user):
                raise throttled(self.request)
            if self.request.user.is_authenticated:
                authorize_credential_write(self.request)
            else:
                lock_account(self.user.pk)
        return super().handle_input(data)

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        # Changing the address a sign-up verifies continues its code and its sign-in step.
        stage = self.verification_stage_process
        if stage is not None:
            try:
                require_authority(request, EMAIL_VERIFICATION_CODE_SESSION_KEY)
                require_authority(request, LOGIN_SESSION_KEY)
            except AuthorityChangedError:
                stage.abort()
                return ConflictResponse(request)
        limited = ratelimit.consume_or_429(request, action="request_email_change", user=self.user)
        if limited is not None:
            return limited
        response = super().post(request, *args, **kwargs)
        if stage is not None:
            continuing(request, EMAIL_VERIFICATION_CODE_SESSION_KEY, LOGIN_SESSION_KEY)
        return response
