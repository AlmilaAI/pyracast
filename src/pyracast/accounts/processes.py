import json
import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
    EmailVerificationProcess,
)
from allauth.account.internal.flows.login import get_authentication_records
from allauth.account.internal.flows.password_reset_by_code import (
    PASSWORD_RESET_VERIFICATION_SESSION_KEY,
)
from allauth.account.internal.flows.reauthenticate_by_code import (
    REAUTHENTICATION_CODE_SESSION_KEY,
)
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY, clear_login
from allauth.account.internal.userkit import str_to_user_id
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse, ReauthenticationRequired
from allauth.headless.base.views import APIView
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import User
from django.contrib.sessions.exceptions import SessionInterrupted
from django.db import connection, transaction
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.utils.crypto import salted_hmac
from django.utils.http import base36_to_int

from pyracast.accounts.security import CONFIRMATION
from pyracast.accounts.session_cookie import persist, persist_early

PROVIDER_SIGNUP_SESSION_KEY = "socialaccount_sociallogin"
STAMP = "pyracast_authority"
# Names no row: a step started for an address without an account makes the reads of one that has it.
NO_ACCOUNT = 0
# The session's authority record: [account, credential state] as read under the account's locks
# when the session signed in or last recorded a reauthentication.
AUTHORITY = "pyracast_session_authority"
# Authenticator data allauth rewrites when a recovery code is used or the codes are shown; each
# code is checked against the current row when it is entered.
USE_MARKERS = frozenset({"used_mask", "viewed_at"})
# Two-key advisory lock space ("PYRG") serializing email ownership across registration writers.
REGISTRATION_LOCK_SPACE = 0x50595247
_identified: ContextVar[set[Any] | None] = ContextVar("pyracast_identified", default=None)
type StaleProcessDiscarder = Callable[[HttpRequest], None]
_stale_discarders: list[StaleProcessDiscarder] = []


def register_stale_discarder(discarder: StaleProcessDiscarder) -> None:
    if discarder not in _stale_discarders:
        _stale_discarders.append(discarder)


def lock_registration_email(email: str, *, exclusive: bool) -> None:
    normalized = email.strip().lower()
    statement = (
        "SELECT pg_advisory_xact_lock(%s, hashtext(%s))"
        if exclusive
        else "SELECT pg_advisory_xact_lock_shared(%s, hashtext(%s))"
    )
    with connection.cursor() as cursor:
        cursor.execute(statement, [REGISTRATION_LOCK_SPACE, normalized])


class AuthorityChangedError(Exception):
    pass


@dataclass(frozen=True)
class _AccountState:
    user: User
    digest: str


def _read_account_state(user_id: Any, *, lock: bool) -> _AccountState | None:
    # Acquire locks in address, provider identity, account, then authenticator order.
    addresses = EmailAddress.objects.filter(user_id=user_id).order_by("pk")
    identities = SocialAccount.objects.filter(user_id=user_id).order_by("pk")
    accounts = User.objects.filter(pk=user_id)
    authenticators = Authenticator.objects.filter(user_id=user_id).order_by("pk")
    if lock:
        addresses = addresses.select_for_update(no_key=True)
        identities = identities.select_for_update(no_key=True)
        accounts = accounts.select_for_update(no_key=True)
        authenticators = authenticators.select_for_update(no_key=True)
        if (identified := _identified.get()) is not None:
            identified.add(user_id)
    content: list[Any] = [
        list(addresses.values_list("pk", "email", "verified", "primary")),
        list(identities.values_list("pk", "provider", "uid")),
    ]
    try:
        user = accounts.get()
    except User.DoesNotExist:
        user = None
    factors = list(authenticators.values_list("pk", "type", "data"))
    if user is None:
        return None
    content.append(
        (user.pk, user.password, user.is_active, user.email, user.is_staff, user.is_superuser)
    )
    content.append(
        [
            (pk, kind, {key: value for key, value in data.items() if key not in USE_MARKERS})
            for pk, kind, data in factors
        ]
    )
    serialized = json.dumps(content, sort_keys=True, default=str)
    # Keep the account-state digest server-side and out of logs.
    digest = salted_hmac(
        "pyracast.accounts.account-state", serialized, algorithm="sha256"
    ).hexdigest()
    return _AccountState(user, digest)


def account_state(user_id: Any, *, lock: bool = False) -> str | None:
    state = _read_account_state(user_id, lock=lock)
    return None if state is None else state.digest


def lock_account(user_id: Any) -> None:
    account_state(user_id, lock=True)


def identifying() -> bool:
    return _identified.get() is not None


def identified_accounts() -> frozenset[Any]:
    return frozenset(_identified.get() or ())


def code_account(state: dict[str, Any]) -> Any:
    user_id = state.get("user_id")
    return None if user_id is None else str_to_user_id(user_id)


def login_account(stash: dict[str, Any]) -> Any:
    user_pk = stash.get("user_pk")
    return None if user_pk is None else base36_to_int(user_pk)


def own_state(value: dict[str, Any]) -> dict[str, Any]:
    return value


def nested_state(value: dict[str, Any]) -> dict[str, Any]:
    state: dict[str, Any] = value.setdefault("state", {})
    return state


def forget(key: str) -> Callable[[HttpRequest, dict[str, Any]], None]:
    def discard(request: HttpRequest, _value: dict[str, Any]) -> None:
        request.session.pop(key, None)

    return discard


def abort_verification(request: HttpRequest, state: dict[str, Any]) -> None:
    EmailVerificationProcess(request=request, state=state).abort()


def abort_login(request: HttpRequest, _value: dict[str, Any]) -> None:
    clear_login(request)


@dataclass(frozen=True)
class PendingProcess:
    session_key: str
    holder: Callable[[dict[str, Any]], dict[str, Any]]
    account: Callable[[dict[str, Any]], Any]
    discard: Callable[[HttpRequest, dict[str, Any]], None]


# A process that names an account holds while the account's credential state equals the one its
# stamp recorded; any change of that state ends every such process of the account.
PROCESSES = (
    PendingProcess(
        PASSWORD_RESET_VERIFICATION_SESSION_KEY,
        own_state,
        code_account,
        forget(PASSWORD_RESET_VERIFICATION_SESSION_KEY),
    ),
    PendingProcess(
        EMAIL_VERIFICATION_CODE_SESSION_KEY, own_state, code_account, abort_verification
    ),
    PendingProcess(
        REAUTHENTICATION_CODE_SESSION_KEY,
        own_state,
        code_account,
        forget(REAUTHENTICATION_CODE_SESSION_KEY),
    ),
    PendingProcess(LOGIN_SESSION_KEY, nested_state, login_account, abort_login),
)
BY_KEY = {process.session_key: process for process in PROCESSES}


def pending(request: HttpRequest, process: PendingProcess) -> dict[str, Any] | None:
    value = request.session.get(process.session_key)
    return value if isinstance(value, dict) else None


def holds(process: PendingProcess, value: dict[str, Any], *, lock: bool = False) -> bool:
    account = process.account(value)
    if account is None:
        account_state(NO_ACCOUNT, lock=lock)
        return True
    state = account_state(account, lock=lock)
    return state is not None and process.holder(value).get(STAMP) == [account, state]


def stamp(request: HttpRequest, process: PendingProcess, value: dict[str, Any]) -> None:
    account = process.account(value)
    state = account_state(account, lock=True)
    if state is None:
        process.discard(request, value)
    else:
        process.holder(value)[STAMP] = [account, state]
        request.session.modified = True


def require_authority(request: HttpRequest, session_key: str) -> None:
    # Completions call this inside their transaction, after claiming the address row they verify:
    # it locks the account's rows, so a credential change of the account commits either before
    # the check or after the completion.
    process = BY_KEY[session_key]
    value = pending(request, process)
    if value is None or not holds(process, value, lock=True):
        raise AuthorityChangedError


def continuing(request: HttpRequest, *session_keys: str) -> None:
    # A completion that changed its account's state itself carries the steps it continues over.
    for key in session_keys:
        process = BY_KEY[key]
        if (value := pending(request, process)) is not None and process.account(value) is not None:
            stamp(request, process, value)


def match_account_reads(request: HttpRequest, *session_keys: str) -> None:
    # allauth reads the account a step names each time it resumes the step.
    for key in session_keys:
        process = BY_KEY[key]
        if (value := pending(request, process)) is not None and process.account(value) is None:
            User.objects.filter(pk=NO_ACCOUNT).first()


def discard_stale(request: HttpRequest) -> None:
    for process in PROCESSES:
        value = pending(request, process)
        if value is not None and not holds(process, value):
            process.discard(request, value)
    for discarder in _stale_discarders:
        discarder(request)


def stamp_started(request: HttpRequest, identified: set[Any]) -> None:
    # A process rests on the state of an account its starting request locked when it identified
    # it; one naming any other account never holds.
    for process in PROCESSES:
        value = pending(request, process)
        if value is None or STAMP in process.holder(value):
            continue
        account = process.account(value)
        if account is None:
            process.holder(value)[STAMP] = [None, account_state(NO_ACCOUNT, lock=True)]
            request.session.modified = True
        elif account in identified:
            stamp(request, process, value)
        else:
            process.discard(request, value)


def _refused[R](start: Callable[[], R]) -> R | ImmediateHttpResponse:
    try:
        return start()
    except ImmediateHttpResponse as refusal:
        return refusal


def starting[R](request: HttpRequest, start: Callable[[], R]) -> R:
    # Every request that starts a pending process runs in one transaction from before its input
    # is validated: the lookups that identify an account lock its rows, the processes it starts
    # are stamped from them, and the session that holds them is saved before the commit. Their
    # code mail is queued in that transaction, so it never names a code the session lost. A step
    # allauth refuses by raising still commits the work before it.
    identified: set[Any] = set()
    token = _identified.set(identified)
    try:
        with transaction.atomic():
            outcome = _refused(start)
            stamp_started(request, identified)
            persist(request)
    finally:
        _identified.reset(token)
    if isinstance(outcome, ImmediateHttpResponse):
        raise outcome
    return outcome


class StartingView(APIView):
    def handle(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method != "POST":
            return super().handle(request, *args, **kwargs)
        return starting(request, lambda: super(StartingView, self).handle(request, *args, **kwargs))


def live_confirmations(request: HttpRequest, user: AbstractBaseUser) -> list[dict[str, Any]]:
    # The reauthentications allauth's gates can still accept: flagged and inside the window.
    now = time.time()
    return [
        record
        for record in get_authentication_records(request, user)
        if record.get("reauthenticated")
        and isinstance(at := record.get("at"), int | float)
        and math.isfinite(at)
        and now - at < CONFIRMATION.seconds()
    ]


def end_confirmations(request: HttpRequest, user: AbstractBaseUser, *, keep: object = None) -> None:
    # allauth's gates read only the flag; the records stay, so the session keeps its sign-in.
    for record in get_authentication_records(request, user):
        if record.get("reauthenticated") and record is not keep:
            record["reauthenticated"] = False
            request.session.modified = True


def record_authority(request: HttpRequest, user: AbstractBaseUser) -> None:
    # The only writer of the session's authority record: it runs when the session signs in and
    # when it records a reauthentication, inside their transaction. Reauthentications given under
    # an earlier state end.
    state = account_state(user.pk, lock=True)
    if state is None:
        end_confirmations(request, user)
        return
    if request.session.get(AUTHORITY) != [user.pk, state]:
        records = get_authentication_records(request, user)
        end_confirmations(request, user, keep=records[-1] if records else None)
    request.session[AUTHORITY] = [user.pk, state]


def holds_authority(request: HttpRequest) -> bool:
    # False once a credential of the account changed outside this session.
    user_id = request.user.pk
    recorded: object = request.session.get(AUTHORITY)
    return recorded == [user_id, account_state(user_id)]


def end_stale_reauthentication(request: HttpRequest) -> None:
    # Read unlocked as a request starts, so pages see a reauthentication only while the session's
    # record equals the account's state; the record stays.
    user = request.user
    if not user.is_authenticated or not live_confirmations(request, user):
        return
    if not holds_authority(request):
        end_confirmations(request, user)


def _authorized_credential_state(
    request: HttpRequest, *, require_locked_user: Callable[[User], None] | None = None
) -> _AccountState:
    # Revocation locks the account before deleting session rows.
    user = request.user
    if not user.is_authenticated:
        raise ReauthenticationRequired
    state = _read_account_state(user.pk, lock=True)
    key = request.session.session_key
    if key is None or not request.session.exists(key):
        raise SessionInterrupted("Another session of the account ended this one.")
    if state is not None and require_locked_user is not None:
        require_locked_user(state.user)
    if state is None or request.session.get(AUTHORITY) != [user.pk, state.digest]:
        end_confirmations(request, user)
        raise ReauthenticationRequired
    return state


def authorize_credential_write(request: HttpRequest) -> str:
    return _authorized_credential_state(request).digest


def renew_authority(request: HttpRequest, user_id: Any) -> None:
    # A session's own completed write keeps its authority: its record names the state the write
    # left, under the locks the write still holds, and its confirmations keep their window. No
    # other session's record changes, so theirs no longer matches.
    if not request.user.is_authenticated or request.user.pk != user_id:
        return
    record = [user_id, account_state(user_id)]
    if request.session.get(AUTHORITY) != record:
        request.session[AUTHORITY] = record
        persist_early(request)


@contextmanager
def _credential_write(
    request: HttpRequest, *, require_locked_user: Callable[[User], None] | None = None
) -> Iterator[_AccountState]:
    user_id = request.user.pk
    with transaction.atomic():
        yield _authorized_credential_state(request, require_locked_user=require_locked_user)
        renew_authority(request, user_id)


@contextmanager
def credential_write(request: HttpRequest) -> Iterator[str]:
    with _credential_write(request) as authorized:
        yield authorized.digest


@contextmanager
def credential_write_with_user(
    request: HttpRequest, *, require_locked_user: Callable[[User], None]
) -> Iterator[User]:
    with _credential_write(request, require_locked_user=require_locked_user) as authorized:
        yield authorized.user


@contextmanager
def confirmation(request: HttpRequest) -> Iterator[None]:
    # A confirmation checks its factor under the account's locks, in the transaction that records
    # the session's authority and rotates its key, so the record names the state the factor was
    # checked under and a confirmation that cannot rotate spends nothing.
    with transaction.atomic():
        lock_account(request.user.pk)
        yield


class PendingProcessAuthority:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.session.session_key is not None:
            discard_stale(request)
            end_stale_reauthentication(request)
        return self.get_response(request)
