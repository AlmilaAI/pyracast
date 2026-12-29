from typing import Any, cast
from urllib.parse import urlsplit

from allauth.account.internal.flows import reauthentication
from allauth.account.models import EmailAddress
from allauth.core import ratelimit
from allauth.core.exceptions import ImmediateHttpResponse, ReauthenticationRequired
from allauth.headless.base.response import (
    AuthenticationResponse,
    ConflictResponse,
    ForbiddenResponse,
)
from allauth.headless.base.views import APIView
from allauth.headless.internal.restkit.response import APIResponse, ErrorResponse
from allauth.headless.socialaccount.forms import RedirectToProviderForm
from allauth.headless.socialaccount.inputs import SignupInput
from allauth.headless.socialaccount.response import SocialAccountsResponse, _socialaccount_data
from allauth.headless.socialaccount.views import (
    ManageProvidersView as AllauthManageProvidersView,
)
from allauth.headless.socialaccount.views import (
    ProviderSignupView as AllauthProviderSignupView,
)
from allauth.headless.socialaccount.views import (
    RedirectToProviderView as AllauthRedirectToProviderView,
)
from allauth.socialaccount.adapter import get_adapter as get_social_adapter
from allauth.socialaccount.helpers import render_authentication_error
from allauth.socialaccount.internal.flows import login as login_flows
from allauth.socialaccount.internal.flows.signup import get_pending_signup
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialLogin
from allauth.socialaccount.providers import registry
from allauth.socialaccount.providers.base.constants import AuthError, AuthProcess
from allauth.socialaccount.providers.base.provider import (
    Provider,
    ProviderAccount,
    ProviderException,
)
from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
from allauth.socialaccount.providers.microsoft.views import MicrosoftGraphOAuth2Adapter
from allauth.socialaccount.providers.oauth2.client import OAuth2Error
from allauth.socialaccount.providers.oauth2.views import OAuth2Adapter, OAuth2CallbackView
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.sessions.exceptions import SessionInterrupted
from django.core.exceptions import ObjectNotUpdated, PermissionDenied, ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import QuerySet
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBase,
    HttpResponseRedirect,
)
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET
from requests import RequestException

from pyracast.accounts.inputs import PlainAddressInput
from pyracast.accounts.processes import (
    PROVIDER_SIGNUP_SESSION_KEY,
    credential_write,
    lock_account,
    lock_registration_email,
    starting,
)
from pyracast.accounts.provider_signup import (
    REGISTRATION_ID_FIELD,
    bind_pending_provider_signup,
    clear_deferred_provider_signup,
    discard_stale_deferred_provider_signup,
    ensure_pending_registration_id,
    matches_pending_provider_signup,
    start_deferred_provider_signup,
    with_registration_id,
)
from pyracast.accounts.session_lock import release_session
from pyracast.accounts.social import (
    IDENTITY_CONSTRAINT,
    connect_identity,
    is_vouched_provider_email,
    lock_identity,
    record_social_refusal,
    social_callback_url,
    store_verified_login,
    take_verified_login,
)
from pyracast.accounts.step_up import StepUpAnswers
from pyracast.db import violated_constraint
from pyracast.platform_admin.navigation import CONSOLE_RETURN, console_path

# A provider sign-up whose identity or vouched address another account claimed meanwhile answers
# like nothing pending.
CLAIMED_CONSTRAINTS = {IDENTITY_CONSTRAINT, "unique_verified_email"}


class RetiredProvider(Provider):
    # A linked identity of a provider this release does not install: listed, never signed in with.
    uses_apps = False
    account_class = ProviderAccount

    def __init__(self, request: HttpRequest, provider_id: str) -> None:
        super().__init__(request)
        self.id = self.name = provider_id


class CompanySocialSignupInput(PlainAddressInput, SignupInput):
    deferred_verification: bool = False

    def validate_unique_email(self, value: str) -> str:
        normalized = value.strip().lower()
        if not is_vouched_provider_email(self.sociallogin, normalized):
            # Unverified typed addresses defer account creation until email confirmation.
            self.deferred_verification = True
            self.account_already_exists = False
            return normalized
        self.deferred_verification = False
        lock_registration_email(normalized, exclusive=True)
        return super().validate_unique_email(value)

    def save(self, request: HttpRequest) -> User:
        # The immediate path keeps only an authoritative provider-vouched address matching the form.
        typed = str(self.cleaned_data["email"]).strip().lower()
        self.sociallogin.email_addresses = [
            address
            for address in self.sociallogin.email_addresses
            if address.verified and address.email.strip().lower() == typed
        ]
        with transaction.atomic():
            user = cast(User, super().save(request))
            if not EmailAddress.objects.filter(
                user=user, email__iexact=typed, verified=True, primary=True
            ).exists():
                raise EmailAddress.DoesNotExist
            lock_account(user.pk)
            return user


class ProviderSignupView(AllauthProviderSignupView):
    input_class = CompanySocialSignupInput

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method != "POST":
            return super().handle(request, *args, **kwargs)
        if get_pending_signup(request) is not None:
            data = self._parse_json(request)
            if not isinstance(data, dict) or not matches_pending_provider_signup(
                request, data.get(REGISTRATION_ID_FIELD)
            ):
                return ConflictResponse(request)
            limited = ratelimit.consume_or_429(request, action="signup")
            if limited:
                return limited
        pending = request.session.get(PROVIDER_SIGNUP_SESSION_KEY)
        try:
            return starting(
                request, lambda: super(ProviderSignupView, self).handle(request, *args, **kwargs)
            )
        except ImmediateHttpResponse:
            request.session[PROVIDER_SIGNUP_SESSION_KEY] = pending
            raise
        except EmailAddress.DoesNotExist:
            return ConflictResponse(request)
        except IntegrityError as error:
            if violated_constraint(error) not in CLAIMED_CONSTRAINTS:
                raise
            return ConflictResponse(request)

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        registration_id = ensure_pending_registration_id(request)
        response = super().get(request, *args, **kwargs)
        return with_registration_id(response, registration_id)

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        signup_input = cast(CompanySocialSignupInput, self.input)
        if signup_input.deferred_verification:
            return start_deferred_provider_signup(
                request,
                self.sociallogin,
                email=str(signup_input.cleaned_data["email"]),
                company_name=str(signup_input.cleaned_data.get("company_name") or "") or None,
                invitation=getattr(signup_input, "validated_invitation", None),
                invitation_token=str(signup_input.cleaned_data.get("invitation_token") or "")
                or None,
            )
        return super().post(request, *args, **kwargs)


class RedirectToProviderView(AllauthRedirectToProviderView):
    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        callback = social_callback_url()
        if request.POST.get("callback_url") != callback:
            return HttpResponseRedirect(f"{callback}&error=invalid_request")
        if request.POST.get("process") != "connect":
            return self.to_provider(request, callback)
        refused = HttpResponseRedirect(
            f"{callback}&error=reauthentication_required&error_process=connect"
        )
        if not request.user.is_authenticated:
            return refused
        # The pending connection is saved in the same transaction as the check before it.
        try:
            with credential_write(request):
                if reauthentication.is_reauthentication_required(
                    request, app="allauth.socialaccount"
                ):
                    return refused
                return self.to_provider(request, callback)
        except ReauthenticationRequired:
            return refused

    @staticmethod
    def state_data(request: HttpRequest, process: str) -> dict[str, Any]:
        # A sign-in started from a console link keeps that link, validated, with the state the
        # session holds for the round trip; the callback's own address is never read for it.
        if process == AuthProcess.CONNECT:
            return {"user_id": request.user.pk}
        target = console_path(request, request.POST.get("next"))
        return {} if target is None else {"console_return": target}

    def to_provider(self, request: HttpRequest, callback: str) -> HttpResponse:
        form = RedirectToProviderForm(request.POST)
        if not form.is_valid():
            return HttpResponseRedirect(f"{callback}&error=invalid_request")
        process = form.cleaned_data["process"]
        session = request.session
        try:
            response = cast(
                HttpResponse,
                form.cleaned_data["provider"].redirect(
                    request,
                    process,
                    next_url=callback,
                    data=self.state_data(request, process),
                    headless=True,
                ),
            )
        except SessionInterrupted as error:
            raise_failed_session_save(error)
            raise
        # allauth saved the session with the state and swapped in a store marked modified; a
        # browser that holds its key is sent nothing after the commit.
        if request.session is not session and request.session.session_key == request.COOKIES.get(
            settings.SESSION_COOKIE_NAME
        ):
            request.session.modified = False
        if not isinstance(response, HttpResponseRedirect) or urlsplit(response.url).netloc in {
            "",
            request.get_host(),
            urlsplit(settings.PYRACAST_PUBLIC_ORIGIN).netloc,
        }:
            return response
        continuation = HttpResponse(
            render_to_string(
                "accounts/provider_redirect.html", {"provider_url": response.url}, request
            ),
            headers={
                key: value
                for key, value in response.items()
                if key.lower() not in {"location", "content-type"}
            },
        )
        continuation.cookies = response.cookies
        continuation["Cache-Control"] = "no-store"
        continuation["Referrer-Policy"] = "no-referrer"
        return continuation


def can_disconnect(account: SocialAccount, accounts: QuerySet[SocialAccount]) -> bool:
    try:
        get_social_adapter().validate_disconnect(account, accounts)
    except ValidationError:
        return False
    return True


class ProviderAccountsResponse(SocialAccountsResponse):
    # Each identity says before any click whether it can be disconnected and signed in with; the
    # disconnection itself checks again.
    def __init__(self, request: HttpRequest, owned: QuerySet[SocialAccount]) -> None:
        APIResponse.__init__(
            self,
            request,
            data=[
                {
                    **_socialaccount_data(request, account),
                    "can_disconnect": can_disconnect(account, owned),
                    "sign_in_available": account.provider in settings.SOCIALACCOUNT_PROVIDERS,
                }
                for account in owned
            ],
        )


class ManageProvidersView(StepUpAnswers, AllauthManageProvidersView):
    @classmethod
    def respond_provider_accounts(cls, request: HttpRequest) -> SocialAccountsResponse:
        owned = SocialAccount.objects.filter(user=cast(User, request.user))
        for account in owned:
            if account.provider not in settings.SOCIALACCOUNT_PROVIDERS:
                cls.prepare_disabled_provider(request, account)
        return ProviderAccountsResponse(request, owned)

    @staticmethod
    def prepare_disabled_provider(request: HttpRequest, account: SocialAccount) -> None:
        registry.load()
        provider_class = registry.provider_map.get(account.provider)
        if provider_class is None:
            account._provider = RetiredProvider(request, account.provider)
            return
        provider = cast(Provider, provider_class(request, app=SocialApp(provider=account.provider)))
        provider.supports_redirect = False
        provider.supports_token_authentication = False
        account._provider = provider

    def delete(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        account = self.input.cleaned_data["account"]
        if account.provider not in settings.SOCIALACCOUNT_PROVIDERS:
            self.prepare_disabled_provider(request, account)
        return super().delete(request, *args, **kwargs)

    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method != "DELETE" or not request.user.is_authenticated:
            return super().handle(request, *args, **kwargs)
        with credential_write(request):
            return super().handle(request, *args, **kwargs)


class ProviderCallbackView(OAuth2CallbackView):
    # allauth contract: allauth 65.23.1's OAuth2CallbackView.dispatch up to the adapter's
    # complete_login (tests/test_provider_callback_contract.py pins those sources). The callback
    # only verifies: it takes its state while the session's requests are serialized, exchanges
    # with no lock and no transaction, and stores the verified login for the browser session that
    # started the round trip. POST auth/provider/complete signs in or connects.
    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        adapter: Any = self.adapter
        provider = adapter.get_provider()
        session = request.session
        state, response = self._get_state(request, provider)
        # allauth saved the session as it took the state, also an expired one, and swapped in a
        # store marked modified; nothing is saved or sent after that.
        if request.session is not session:
            request.session.modified = False
        if response:
            return cast(HttpResponseBase, response)
        release_session()
        if "error" in request.GET or "code" not in request.GET:
            cancelled = request.GET.get("error", None) == adapter.login_cancelled_error
            return cast(
                HttpResponseBase,
                render_authentication_error(
                    request,
                    provider,
                    error=AuthError.CANCELLED if cancelled else AuthError.UNKNOWN,
                    extra_context={"state": state, "callback_view": self},
                ),
            )
        app = provider.app
        client = adapter.get_client(self.request, app)
        try:
            access_token = adapter.get_access_token_data(
                request, app, client, pkce_code_verifier=state.get("pkce_code_verifier")
            )
            token = adapter.parse_token(access_token)
            login = adapter.complete_login(request, app, token, response=access_token)
        except (PermissionDenied, OAuth2Error, RequestException, ProviderException) as error:
            return cast(
                HttpResponseBase,
                render_authentication_error(
                    request, provider, exception=error, extra_context={"state": state}
                ),
            )
        # The SPA completion uses only the state issued for this session and round trip.
        login.state = state
        store_verified_login(cast(str, request.session.session_key), login)
        return HttpResponseRedirect(state["next"])


ADAPTERS: dict[str, type[OAuth2Adapter]] = {
    "google": GoogleOAuth2Adapter,
    "microsoft": MicrosoftGraphOAuth2Adapter,
}


def raise_failed_session_save(error: SessionInterrupted) -> None:
    # allauth 65.23.1 saves the session as it stashes or takes the provider state and wraps
    # UpdateError in SessionInterrupted; a session that ended before fails that save. Django
    # raises the same error for any failed save, such as a lock timeout, which leaves the
    # session and its state; that failure is answered as itself.
    cause = error.__cause__
    if not isinstance(cause, UpdateError):
        return
    failure = cause.__context__
    if isinstance(failure, DatabaseError) and not isinstance(failure, ObjectNotUpdated):
        raise failure from failure.__cause__


@require_GET
def provider_callback(request: HttpRequest, provider: str) -> HttpResponseBase:
    if provider not in settings.SOCIALACCOUNT_PROVIDERS:
        user = request.user if request.user.is_authenticated else None
        record_social_refusal(request, provider, "provider_disabled", user)
        callback = social_callback_url()
        return HttpResponseRedirect(f"{callback}&error=provider_unavailable")
    view = ProviderCallbackView()
    view.request = request
    view.adapter = ADAPTERS[provider](request)
    try:
        return view.dispatch(request)
    except SessionInterrupted as error:
        raise_failed_session_save(error)
        if not isinstance(error.__cause__, UpdateError):
            raise
        return nothing_pending(request, provider)


def nothing_pending(request: HttpRequest, provider: str) -> HttpResponseBase:
    # Nothing is pending for an ended session: answer as then, on an empty session that sends no
    # cookie.
    request.session = type(request.session)()
    social_provider = get_social_adapter(request).get_provider(request, provider)
    return cast(HttpResponseBase, render_authentication_error(request, social_provider))


class CompleteProviderLoginView(StepUpAnswers, APIView):
    def post(self, request: HttpRequest, *_args: Any, **_kwargs: Any) -> HttpResponseBase:
        login = take_verified_login(request)
        if login is None:
            return ConflictResponse(request)
        if login.state.get("process") == AuthProcess.CONNECT:
            return connect(request, login)
        return starting(request, lambda: sign_in(request, login))


def sign_in(request: HttpRequest, login: SocialLogin) -> HttpResponseBase:
    # The account the identity names is locked before allauth looks the identity up; a refused
    # sign-in still commits the profile that lookup refreshed.
    lock_identity(login.account.provider, login.account.uid)
    try:
        response = login_flows.complete_login(request, login, raises=True)
    except PermissionDenied:
        return ForbiddenResponse(request)
    target = (login.state.get("data") or {}).get("console_return")
    if isinstance(target, str):
        request.session[CONSOLE_RETURN] = target
    if not request.user.is_authenticated:
        if PROVIDER_SIGNUP_SESSION_KEY in request.session:
            clear_deferred_provider_signup(request)
            bind_pending_provider_signup(request)
        else:
            discard_stale_deferred_provider_signup(request)
        request.session.cycle_key()
    return AuthenticationResponse.from_response(request, response)


def connect(request: HttpRequest, login: SocialLogin) -> HttpResponseBase:
    # Without allauth's lookup, which writes the identity row of whichever account holds it and
    # drops the browser's pending provider sign-up.
    provider = login.account.provider
    initiator = (login.state.get("data") or {}).get("user_id")
    reason = (
        "reauthentication_required" if isinstance(initiator, int) else "initiating_user_missing"
    )
    if not request.user.is_authenticated:
        record_social_refusal(request, provider, reason)
        return AuthenticationResponse(request)
    user = request.user
    try:
        if user.pk != initiator:
            raise ReauthenticationRequired
        with credential_write(request):
            if reauthentication.is_reauthentication_required(request, app="allauth.socialaccount"):
                raise ReauthenticationRequired
            if not connect_identity(request, login, user):
                connected_other = get_social_adapter().validation_error("connected_other")
                return ErrorResponse(request, exception=connected_other)
            return ManageProvidersView.respond_provider_accounts(request)
    except ReauthenticationRequired:
        record_social_refusal(request, provider, reason, user)
        raise
