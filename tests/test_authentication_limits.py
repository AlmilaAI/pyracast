import json
import logging
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import timedelta
from threading import Barrier, BrokenBarrierError, Event
from types import SimpleNamespace
from typing import Any

import pytest
from allauth.account.internal import stagekit
from allauth.account.models import EmailAddress
from allauth.core.internal import ratelimit
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import OperationalError, close_old_connections, connections, transaction
from django.http import HttpRequest
from django.test import Client, RequestFactory, override_settings
from django.utils import timezone

from pyracast.accounts import adapters, login_limits
from pyracast.accounts.adapters import AccountAdapter
from pyracast.accounts.audit import logger as security_logger
from pyracast.accounts.models import UserLanguagePreference
from tests.support.auth_lifecycle import (
    AUTH,
    LONGEST_ADDRESS,
    PASSWORD,
    Clock,
    mailed_code,
    member,
    submit,
    totp_code,
)
from tests.support.company_registration import signup
from tests.support.outbox import deliver_mail

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
WRONG = "wrong-" + PASSWORD


@pytest.fixture(autouse=True)
def local_mail() -> Iterator[None]:
    with override_settings(
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
    ):
        yield


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock(time.time())
    reading = clock.reading()
    monkeypatch.setattr(ratelimit, "time", reading)
    monkeypatch.setattr(login_limits, "time", reading)
    return clock


@pytest.fixture
def security_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> pytest.LogCaptureFixture:
    monkeypatch.setattr(security_logger, "handlers", [caplog.handler])
    monkeypatch.setattr(security_logger, "propagate", False)
    caplog.set_level(logging.INFO, logger="pyracast.security")
    return caplog


def security_events(log: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        json.loads(record.message) for record in log.records if record.name == "pyracast.security"
    ]


def login(client: Client, email: str, password: str) -> Any:
    return submit(client, "auth/login", {"email": email, "password": password})


def error_codes(response: Any) -> list[str]:
    assert response.status_code == 400
    return [error["code"] for error in response.json()["errors"]]


def guess_unknown_addresses(client: Client, first: int, count: int) -> None:
    for index in range(first, first + count):
        assert error_codes(login(client, f"absent-{index}@example.com", WRONG)) == [
            "email_password_mismatch"
        ]


def totp_member(
    monkeypatch: pytest.MonkeyPatch, now: float, user: User | None = None
) -> tuple[User, str]:
    user = user or member()
    secret = generate_totp_secret()
    TOTP.activate(user, secret)
    monkeypatch.setattr(totp_auth, "time", SimpleNamespace(time=lambda: now))
    return user, secret


def account(name: str) -> User:
    user = User.objects.create_user(username=name, email=f"{name}@example.com", password=PASSWORD)
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    return user


def pending_second_factor(
    monkeypatch: pytest.MonkeyPatch, now: float, name: str
) -> tuple[Client, str]:
    user, secret = totp_member(monkeypatch, now, account(name))
    client = Client(enforce_csrf_checks=True)
    assert login(client, user.email, PASSWORD).status_code == 401
    return client, secret


def in_parallel(requests: list[Callable[[], Any]]) -> list[Any]:
    start = Barrier(len(requests))

    def run(request: Callable[[], Any]) -> Any:
        close_old_connections()
        try:
            start.wait(timeout=10)
            return request()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(requests)) as executor:
        return list(executor.map(run, requests))


def hold_password_checks(
    monkeypatch: pytest.MonkeyPatch, parties: int, success_delay: float = 0.0
) -> None:
    # Every check that starts waits for the others, so all of them run inside one window; a
    # correct password answers after `success_delay` so the failures are handled first.
    checks = Barrier(parties)
    check_password = User.check_password

    def held(user: User, raw_password: str) -> bool:
        with suppress(BrokenBarrierError):
            checks.wait(timeout=2)
        correct = check_password(user, raw_password)
        if correct:
            time.sleep(success_delay)
        return correct

    monkeypatch.setattr(User, "check_password", held)


def hold_correct_password(
    monkeypatch: pytest.MonkeyPatch, password: str = PASSWORD
) -> tuple[Event, Event]:
    # A sign-in with `password` signals `held` once its slots are reserved and goes on to its
    # check only once `release` is set; the check runs under the account's locks, which the
    # attempts beside it would wait for.
    held, release = Event(), Event()
    pre_authenticate = AccountAdapter.pre_authenticate

    def reserved(adapter: AccountAdapter, request: HttpRequest, **credentials: Any) -> None:
        pre_authenticate(adapter, request, **credentials)
        if credentials.get("password") == password:
            held.set()
            release.wait(timeout=10)

    monkeypatch.setattr(AccountAdapter, "pre_authenticate", reserved)
    return held, release


def fail_daily(client: Client, email: str, failures: int, clock: Clock) -> None:
    for start in range(0, failures, 5):
        for _ in range(min(5, failures - start)):
            assert error_codes(login(client, email, WRONG)) == ["email_password_mismatch"]
        clock.advance(601)


def test_five_wrong_passwords_lock_the_address_for_ten_minutes(clock: Clock) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    for _ in range(5):
        assert error_codes(login(client, user.email, WRONG)) == ["email_password_mismatch"]
    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    clock.advance(601)
    assert login(client, user.email, PASSWORD).status_code == 200


def test_the_failures_of_an_address_count_together_on_every_host(clock: Clock) -> None:
    user = member()
    first, second = (
        Client(enforce_csrf_checks=True, HTTP_HOST=host) for host in ("testserver", "localhost")
    )
    for client in (first, first, first, second, second):
        assert error_codes(login(client, user.email, WRONG)) == ["email_password_mismatch"]
    for client in (first, second):
        assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]


def test_ten_failures_from_one_address_lock_every_login_from_it(clock: Clock) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    guess_unknown_addresses(client, 0, 10)
    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    other = Client(enforce_csrf_checks=True, REMOTE_ADDR="198.51.100.7")
    assert login(other, user.email, PASSWORD).status_code == 200


def test_wrong_second_factor_codes_count_towards_the_client_address(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    user, _ = totp_member(monkeypatch, now)
    own = Client(enforce_csrf_checks=True)
    assert login(own, user.email, PASSWORD).status_code == 401
    for _ in range(5):
        assert error_codes(submit(own, "auth/2fa/authenticate", {"code": "000000"})) == [
            "incorrect_code"
        ]
    guesses = Client(enforce_csrf_checks=True)
    guess_unknown_addresses(guesses, 0, 5)
    assert error_codes(login(guesses, "absent-5@example.com", WRONG)) == ["too_many_login_attempts"]


def test_wrong_second_factor_codes_for_several_accounts_share_the_client_allowance(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    signed_in, signed_in_secret = pending_second_factor(monkeypatch, now, "owner")
    assert (
        submit(signed_in, "auth/2fa/authenticate", {"code": totp_code(signed_in_secret, now)})
    ).status_code == 200
    pending = [pending_second_factor(monkeypatch, now, f"member{index}") for index in range(3)]
    codes = [
        error_codes(submit(client, "auth/2fa/authenticate", {"code": "000000"}))[0]
        for _ in range(4)
        for client, _ in pending
    ]
    assert codes == ["incorrect_code"] * 10 + ["too_many_login_attempts"] * 2
    client, secret = pending[0]
    assert error_codes(
        submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)})
    ) == ["too_many_login_attempts"]
    monkeypatch.setattr(totp_auth, "time", SimpleNamespace(time=lambda: now + 31))
    assert error_codes(
        submit(
            signed_in, "auth/2fa/reauthenticate", {"code": totp_code(signed_in_secret, now + 31)}
        )
    ) == ["too_many_login_attempts"]


def test_wrong_reauthentication_codes_count_towards_the_client_allowance(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    client, secret = pending_second_factor(monkeypatch, now, "member")
    assert (
        submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)}).status_code == 200
    )
    for _ in range(5):
        assert error_codes(submit(client, "auth/2fa/reauthenticate", {"code": "000000"})) == [
            "incorrect_code"
        ]
    guesses = Client(enforce_csrf_checks=True)
    guess_unknown_addresses(guesses, 0, 5)
    assert error_codes(login(guesses, "absent-5@example.com", WRONG)) == ["too_many_login_attempts"]


def test_five_wrong_second_factor_codes_lock_the_account_code_check(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    client, secret = pending_second_factor(monkeypatch, now, "member")
    for _ in range(5):
        assert error_codes(submit(client, "auth/2fa/authenticate", {"code": "000000"})) == [
            "incorrect_code"
        ]
    assert error_codes(
        submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)})
    ) == ["too_many_login_attempts"]


def test_a_pending_second_factor_whose_authenticator_is_removed_answers_like_nothing_pending(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    client, secret = pending_second_factor(monkeypatch, now, "member")
    Authenticator.objects.all().delete()
    code = {"code": totp_code(secret, now)}
    expected = submit(Client(enforce_csrf_checks=True), "auth/2fa/authenticate", code)

    response = submit(client, "auth/2fa/authenticate", code)

    assert (response.status_code, response.json()) == (expected.status_code, expected.json())
    assert client.get("/api/session/").json()["user"] is None


def test_an_authenticator_refusal_releases_only_its_own_failure_reservations(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = pending_second_factor(monkeypatch, time.time(), "member")
    guess_unknown_addresses(client, 0, 5)
    for _ in range(4):
        assert error_codes(submit(client, "auth/2fa/authenticate", {"code": "000000"})) == [
            "incorrect_code"
        ]

    def unavailable(authenticator: TOTP, code: str) -> bool:
        raise ValidationError("The authenticator is temporarily unavailable.", code="rate_limited")

    with monkeypatch.context() as validation:
        validation.setattr(TOTP, "validate_code", unavailable)
        assert error_codes(submit(client, "auth/2fa/authenticate", {"code": "000000"})) == [
            "rate_limited"
        ]

    assert error_codes(submit(client, "auth/2fa/authenticate", {"code": "000000"})) == [
        "incorrect_code"
    ]
    assert error_codes(login(client, "absent-5@example.com", WRONG)) == ["too_many_login_attempts"]
    client.defaults["REMOTE_ADDR"] = "198.51.100.7"
    assert error_codes(submit(client, "auth/2fa/authenticate", {"code": "000000"})) == [
        "too_many_login_attempts"
    ]


def refuse_codes_before_the_first_daily_failures_expire(
    client: Client, path: str, refusal: str, clock: Clock
) -> None:
    # 100 wrong codes spread over 10-minute windows, then five attempts refused a minute before
    # the oldest of them leaves the day; on return the daily allowance has room again.
    start = clock.now
    for _ in range(20):
        for _ in range(5):
            assert error_codes(submit(client, path, {"code": "000000"})) == ["incorrect_code"]
        clock.advance(601)
    clock.advance(start + 24 * 3600 - 60 - clock.now)
    for _ in range(5):
        assert error_codes(submit(client, path, {"code": "000000"})) == [refusal]
    clock.advance(61)


@pytest.mark.parametrize("path", ["auth/2fa/authenticate", "auth/2fa/reauthenticate"])
def test_refused_codes_just_before_daily_failures_expire_leave_the_short_window_free(
    path: str, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    client, secret = pending_second_factor(monkeypatch, now, "member")
    code_time = now
    if path == "auth/2fa/reauthenticate":
        assert (
            submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)}).status_code
            == 200
        )
        code_time = now + 31
        monkeypatch.setattr(totp_auth, "time", SimpleNamespace(time=lambda: code_time))
    refuse_codes_before_the_first_daily_failures_expire(
        client, path, "too_many_login_attempts", clock
    )
    assert submit(client, path, {"code": totp_code(secret, code_time)}).status_code == 200


def test_refused_enrollment_codes_just_before_daily_failures_expire_leave_the_short_window_free(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    monkeypatch.setattr(totp_auth, "time", SimpleNamespace(time=lambda: now))
    user = member()
    client = Client(enforce_csrf_checks=True)
    assert login(client, user.email, PASSWORD).status_code == 200
    assert submit(client, "auth/reauthenticate", {"password": PASSWORD}).status_code == 200
    secret = client.get(AUTH + "account/authenticators/totp").json()["meta"]["secret"]
    refuse_codes_before_the_first_daily_failures_expire(
        client, "account/authenticators/totp", "rate_limited", clock
    )
    response = submit(client, "account/authenticators/totp", {"code": totp_code(secret, now)})
    assert response.status_code == 200


@pytest.mark.parametrize(("elapsed", "status"), [(899, 200), (901, 401)])
def test_a_pending_second_factor_stage_expires_after_fifteen_minutes(
    elapsed: int, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    client, secret = pending_second_factor(monkeypatch, now, "member")
    monkeypatch.setattr(stagekit, "time", SimpleNamespace(time=lambda: now + elapsed))
    response = submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)})
    assert response.status_code == status


def test_an_administrators_unverified_address_is_verified_before_the_second_factor_is_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    user = User.objects.create_superuser(
        username="member", email="member@example.com", password=PASSWORD
    )
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=False)
    _, secret = totp_member(monkeypatch, now, user)
    client = Client(enforce_csrf_checks=True)

    def pending_flows(response: Any) -> list[str]:
        assert response.status_code == 401
        return [flow["id"] for flow in response.json()["data"]["flows"] if flow.get("is_pending")]

    assert pending_flows(login(client, user.email, PASSWORD)) == ["verify_email"]
    verified = submit(client, "auth/email/verify", {"key": mailed_code()})
    assert pending_flows(verified) == ["mfa_authenticate"]
    response = submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)})
    assert response.status_code == 200


def test_concurrent_password_checks_from_one_client_stay_within_its_allowance(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = member()
    guess_unknown_addresses(Client(enforce_csrf_checks=True), 0, 9)
    hold_password_checks(monkeypatch, 4)
    responses = in_parallel(
        [lambda: login(Client(enforce_csrf_checks=True), user.email, WRONG)] * 4
    )
    assert (
        sorted(error_codes(response)[0] for response in responses)
        == ["email_password_mismatch"] + ["too_many_login_attempts"] * 3
    )


@pytest.mark.parametrize("success", ["totp_login", "totp_reauthentication", "password_reset"])
def test_a_successful_sign_in_step_keeps_the_failures_counted_for_the_client_address(
    success: str, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    user, secret = totp_member(monkeypatch, now)
    guesses = Client(enforce_csrf_checks=True)
    own = Client(enforce_csrf_checks=True)
    if success == "totp_login":
        guess_unknown_addresses(guesses, 0, 9)
    assert login(own, user.email, PASSWORD).status_code == 401
    assert submit(own, "auth/2fa/authenticate", {"code": totp_code(secret, now)}).status_code == 200
    if success == "totp_reauthentication":
        guess_unknown_addresses(guesses, 0, 9)
        monkeypatch.setattr(totp_auth, "time", SimpleNamespace(time=lambda: now + 31))
        assert (
            submit(
                own, "auth/2fa/reauthenticate", {"code": totp_code(secret, now + 31)}
            ).status_code
            == 200
        )
    if success == "password_reset":
        guess_unknown_addresses(guesses, 0, 9)
        reset = Client(enforce_csrf_checks=True)
        assert submit(reset, "auth/password/request", {"email": user.email}).status_code == 401
        assert (
            submit(
                reset, "auth/password/reset", {"key": mailed_code(), "password": PASSWORD + "new"}
            ).status_code
            == 401
        )
    guess_unknown_addresses(guesses, 9, 1)
    assert error_codes(login(guesses, "absent-10@example.com", WRONG)) == [
        "too_many_login_attempts"
    ]


@pytest.mark.parametrize("refusal", ["staff_without_totp", "inactive"])
def test_a_correct_password_of_a_refused_account_answers_and_counts_as_a_failure(
    refusal: str, clock: Clock
) -> None:
    user = member()
    if refusal == "staff_without_totp":
        user.is_staff = True
    else:
        user.is_active = False
    user.save(update_fields=["is_staff", "is_active"])
    client = Client(enforce_csrf_checks=True)
    for _ in range(5):
        assert error_codes(login(client, user.email, PASSWORD)) == ["email_password_mismatch"]
    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    assert client.get("/api/session/").json()["user"] is None


def test_a_refused_login_records_one_login_locked_event_without_the_address(
    clock: Clock, security_log: pytest.LogCaptureFixture
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    for _ in range(5):
        assert error_codes(login(client, user.email, WRONG)) == ["email_password_mismatch"]
    security_log.clear()
    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    [line] = security_events(security_log)
    assert len(line.pop("subject")) == 16
    assert line == {"event": "login_locked", "user_id": None, "client_ip": "127.0.0.1"}
    assert user.email not in security_log.text


def test_a_locked_second_factor_check_is_recorded(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, security_log: pytest.LogCaptureFixture
) -> None:
    client, _ = pending_second_factor(monkeypatch, time.time(), "member")
    user = User.objects.get(username="member")
    for _ in range(5):
        assert error_codes(submit(client, "auth/2fa/authenticate", {"code": "000000"})) == [
            "incorrect_code"
        ]
    security_log.clear()
    assert error_codes(submit(client, "auth/2fa/authenticate", {"code": "000000"})) == [
        "too_many_login_attempts"
    ]
    assert security_events(security_log) == [
        {"event": "second_factor_locked", "user_id": user.pk, "client_ip": "127.0.0.1"}
    ]


def test_a_hundred_failures_in_a_day_lock_the_address_until_a_password_reset(
    clock: Clock,
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, user.email, 100, clock)
    for _ in range(2):
        assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    assert not mail.outbox
    reset = Client(enforce_csrf_checks=True)
    assert submit(reset, "auth/password/request", {"email": user.email}).status_code == 401
    assert (
        submit(
            reset, "auth/password/reset", {"key": mailed_code(), "password": PASSWORD + "new"}
        ).status_code
        == 401
    )
    assert login(client, user.email, PASSWORD + "new").status_code == 200


def test_a_success_beside_the_last_daily_failure_does_not_lock(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = member()
    fail_daily(Client(enforce_csrf_checks=True), user.email, 98, clock)
    hold_password_checks(monkeypatch, 2, success_delay=1.0)
    statuses = in_parallel(
        [
            lambda: login(Client(enforce_csrf_checks=True), user.email, WRONG).status_code,
            lambda: login(Client(enforce_csrf_checks=True), user.email, PASSWORD).status_code,
        ]
    )
    assert statuses == [400, 200]
    assert login(Client(enforce_csrf_checks=True), user.email, PASSWORD).status_code == 200


def test_a_refusal_beside_a_pending_correct_password_leaves_the_quota_as_it_was(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = member()
    fail_daily(Client(enforce_csrf_checks=True), user.email, 98, clock)
    held, release = hold_correct_password(monkeypatch)

    def beside_the_held_check() -> list[list[str]]:
        assert held.wait(timeout=10)
        try:
            return [
                error_codes(login(Client(enforce_csrf_checks=True), user.email, WRONG))
                for _ in range(2)
            ]
        finally:
            release.set()

    success, codes = in_parallel(
        [
            lambda: login(Client(enforce_csrf_checks=True), user.email, PASSWORD).status_code,
            beside_the_held_check,
        ]
    )
    assert success == 200
    assert codes == [["email_password_mismatch"], ["too_many_login_attempts"]]
    client = Client(enforce_csrf_checks=True)
    assert error_codes(login(client, user.email, WRONG)) == ["email_password_mismatch"]
    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]


def test_refusals_just_before_daily_failures_expire_leave_the_short_window_free(
    clock: Clock,
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    start = clock.now
    fail_daily(client, user.email, 100, clock)
    clock.advance(start + 24 * 3600 - 60 - clock.now)
    for _ in range(5):
        assert error_codes(login(client, user.email, WRONG)) == ["too_many_login_attempts"]
    clock.advance(61)
    assert login(client, user.email, PASSWORD).status_code == 200


def test_an_unknown_address_is_locked_after_a_hundred_failures_in_a_day(clock: Clock) -> None:
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, "absent@example.com", 100, clock)
    assert error_codes(login(client, "absent@example.com", WRONG)) == ["too_many_login_attempts"]
    deliver_mail()
    assert not mail.outbox


def test_a_signed_in_client_is_refused_before_its_login_input_is_checked(clock: Clock) -> None:
    user = member()
    other = User.objects.create_user(username="other", email="other@example.com", password=PASSWORD)
    EmailAddress.objects.create(user=other, email=other.email, primary=True, verified=True)
    client = Client(enforce_csrf_checks=True)
    assert login(client, user.email, PASSWORD).status_code == 200
    for _ in range(6):
        assert login(client, other.email, WRONG).status_code == 409
    assert login(Client(enforce_csrf_checks=True), other.email, PASSWORD).status_code == 200


def visitor(index: int) -> Client:
    return Client(enforce_csrf_checks=True, REMOTE_ADDR=f"198.51.100.{index + 1}")


def company(index: int) -> dict[str, str]:
    return {"company_name": f"Sunfield Energy {index}"}


def test_an_address_receives_one_verification_mail_per_minute(clock: Clock) -> None:
    assert signup(visitor(0), company(0)).status_code == 401
    clock.advance(59)
    assert signup(visitor(1), company(1)).status_code == 401
    clock.advance(2)
    assert signup(visitor(2), company(2)).status_code == 401
    deliver_mail()
    assert len(mail.outbox) == 2


def test_an_address_receives_at_most_six_verification_mails_an_hour(clock: Clock) -> None:
    statuses = []
    for index in range(7):
        statuses.append(signup(visitor(index), company(index)).status_code)
        clock.advance(181)
    assert statuses == [401] * 7
    deliver_mail()
    assert len(mail.outbox) == 6


def test_wrong_current_passwords_are_limited_per_ten_minutes_and_recorded(
    clock: Clock, security_log: pytest.LogCaptureFixture
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    assert (
        submit(client, "auth/login", {"email": user.email, "password": PASSWORD}).status_code == 200
    )
    security_log.clear()
    change = {"current_password": "wrong-" + PASSWORD, "new_password": PASSWORD + "new"}
    for _ in range(5):
        assert submit(client, "account/password/change", change).status_code == 400
        clock.advance(61)
    assert submit(client, "account/password/change", change).status_code == 429
    assert security_events(security_log) == [
        {"event": "password_change_failed", "user_id": user.pk, "client_ip": "127.0.0.1"}
    ] * 5 + [
        {"event": "authentication_request_throttled", "user_id": None, "client_ip": "127.0.0.1"}
    ]
    user.refresh_from_db()
    assert user.check_password(PASSWORD)


@pytest.mark.parametrize(("elapsed", "status"), [(599, 429), (601, 400)])
def test_password_change_allowance_reopens_after_ten_minutes(
    elapsed: int, status: int, clock: Clock
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    assert login(client, user.email, PASSWORD).status_code == 200
    change = {"current_password": WRONG, "new_password": PASSWORD + "new"}
    for _ in range(5):
        assert submit(client, "account/password/change", change).status_code == 400

    clock.advance(elapsed)
    assert submit(client, "account/password/change", change).status_code == status
    user.refresh_from_db()
    assert user.check_password(PASSWORD)


def test_provider_signup_without_a_pending_signup_leaves_the_signup_quota(clock: Clock) -> None:
    client = Client(enforce_csrf_checks=True)
    for _ in range(5):
        assert submit(client, "auth/provider/signup", {}).status_code == 409
    assert signup(client).status_code == 401


def lock_notices() -> list[tuple[str, str]]:
    from pyracast.accounts.models import OutboundMail

    return list(
        OutboundMail.objects.filter(kind="account/email/login_locked")
        .order_by("pk")
        .values_list("recipient", "status")
    )


def test_a_full_day_of_failed_passwords_mails_the_account_owner_once(clock: Clock) -> None:
    owner = account("owner")
    EmailAddress.objects.create(user=owner, email="alias@example.com", verified=True)
    UserLanguagePreference.objects.create(user=owner, language="tr")
    client = Client(enforce_csrf_checks=True)

    fail_daily(client, "alias@example.com", 100, clock)
    for _ in range(3):
        assert error_codes(login(client, "alias@example.com", WRONG)) == ["too_many_login_attempts"]

    assert mail.outbox == []
    assert lock_notices() == [("alias@example.com", "pending")]
    assert deliver_mail() == 1
    (notice,) = mail.outbox
    assert notice.to == ["owner@example.com"]
    assert notice.subject == "Şifreyle giriş duraklat\u0131ld\u0131"
    assert lock_notices() == [("alias@example.com", "sent")]


@pytest.mark.parametrize(
    "address", ["absent@example.com", LONGEST_ADDRESS], ids=["short", "longest"]
)
def test_the_daily_lock_of_an_unknown_address_writes_the_same_intent_and_mails_nobody(
    clock: Clock, address: str
) -> None:
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, address, 100, clock)
    assert error_codes(login(client, address, WRONG)) == ["too_many_login_attempts"]

    assert lock_notices() == [(address, "pending")]
    assert deliver_mail() == 0
    assert mail.outbox == []
    assert lock_notices() == [(address, "skipped")]


def test_a_check_still_in_flight_does_not_announce_a_lock(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = member()
    fail_daily(Client(enforce_csrf_checks=True), user.email, 99, clock)
    held, release = hold_correct_password(monkeypatch)

    def beside_the_held_check() -> list[str]:
        assert held.wait(timeout=10)
        try:
            return error_codes(login(Client(enforce_csrf_checks=True), user.email, WRONG))
        finally:
            release.set()

    success, refusal = in_parallel(
        [
            lambda: login(Client(enforce_csrf_checks=True), user.email, PASSWORD).status_code,
            beside_the_held_check,
        ]
    )

    assert (success, refusal) == (200, ["too_many_login_attempts"])
    assert lock_notices() == []


@pytest.mark.parametrize(
    ("elapsed", "notices"),
    [(timedelta(hours=24) - timedelta(microseconds=1), 1), (timedelta(hours=24), 2)],
)
def test_a_new_lock_after_a_password_reset_is_announced_a_day_after_the_last_notice(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, elapsed: timedelta, notices: int
) -> None:
    noticed = timezone.now()
    moment = [noticed]
    monkeypatch.setattr(timezone, "now", lambda: moment[0])
    user = member()
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, user.email, 100, clock)
    deliver_mail()
    reset = Client(enforce_csrf_checks=True)
    assert submit(reset, "auth/password/request", {"email": user.email}).status_code == 401
    deliver_mail()
    password = PASSWORD + "new"
    assert (
        submit(
            reset, "auth/password/reset", {"key": mailed_code(), "password": password}
        ).status_code
        == 401
    )
    clock.advance(3600)
    moment[0] = noticed + elapsed

    fail_daily(client, user.email, 99, clock)
    assert len(lock_notices()) == 1
    fail_daily(client, user.email, 1, clock)

    assert error_codes(login(client, user.email, password)) == ["too_many_login_attempts"]
    assert lock_notices() == [
        ("member@example.com", "sent"),
        *[("member@example.com", "pending")] * (notices - 1),
    ]


class Interrupted(BaseException):
    pass


def test_the_last_two_failures_of_a_known_address_at_once_store_one_notice(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, user.email, 98, clock)
    hold_password_checks(monkeypatch, 2)

    last = in_parallel(
        [lambda: error_codes(login(Client(enforce_csrf_checks=True), user.email, WRONG))] * 2
    )

    assert last == [["email_password_mismatch"]] * 2
    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    assert lock_notices() == [("member@example.com", "pending")]


def test_a_failure_without_a_reservation_or_a_full_allowance_locks_nothing(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    from pyracast.accounts.login_limits import finish_failure, locked_on_finished_failures

    assert finish_failure(ratelimit.RateLimitUsage(usage=[])) is None
    slot = ratelimit.SingleRateLimitUsage(cache_key="daily", cache_duration=86400, timestamp=1.0)

    history = finish_failure(ratelimit.RateLimitUsage(usage=[slot]))

    assert history == "daily"
    assert not locked_on_finished_failures(history)
    assert pyracast_logs.records == []


def test_a_sign_in_that_fails_after_its_lock_decision_keeps_the_lock_notice(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, user.email, 99, clock)
    decide = AccountAdapter.authentication_failed

    def decided_then_failed(
        adapter: AccountAdapter, request: HttpRequest, **credentials: Any
    ) -> None:
        decide(adapter, request, **credentials)
        raise Interrupted

    monkeypatch.setattr(AccountAdapter, "authentication_failed", decided_then_failed)
    with pytest.raises(Interrupted):
        login(client, user.email, WRONG)
    monkeypatch.setattr(AccountAdapter, "authentication_failed", decide)

    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    assert lock_notices() == [("member@example.com", "pending")]


def test_an_address_gets_one_lock_notice_a_day_however_often_it_is_locked_again(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    noticed = timezone.now()
    moment = [noticed]
    monkeypatch.setattr(timezone, "now", lambda: moment[0])
    user = member()
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, user.email, 100, clock)
    assert lock_notices() == [("member@example.com", "pending")]
    # The first five failures leave the daily window, so five more lock the address again; each
    # later block of five leaves it as the next five are made.
    clock.advance(86400 - 20 * 601 + 1)

    moment[0] = noticed + timedelta(hours=24) - timedelta(microseconds=1)
    fail_daily(client, user.email, 5, clock)
    assert lock_notices() == [("member@example.com", "pending")]

    moment[0] = noticed + timedelta(hours=24)
    fail_daily(client, user.email, 5, clock)
    assert lock_notices() == [("member@example.com", "pending")] * 2


def advisory_waiters(space: int, expected: int) -> int:
    with connections["default"].cursor() as cursor:
        for _ in range(200):
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                " AND classid = %s::oid AND objsubid = 2 AND database ="
                " (SELECT oid FROM pg_database WHERE datname = current_database())",
                [space],
            )
            (waiting,) = cursor.fetchone()
            if waiting >= expected:
                break
            time.sleep(0.05)
    return int(waiting)


def test_two_failures_that_finish_a_lock_at_once_store_one_notice(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.mail_intents import LOCK_NOTICE_LOCK_SPACE

    address = "absent@example.com"
    fail_daily(Client(enforce_csrf_checks=True), address, 98, clock)
    both_finished = Barrier(2)

    def add_then_wait(key: str, value: Any, timeout: Any = None) -> bool:
        added = cache.add(key, value, timeout)
        if ":finished:" in key:
            both_finished.wait(timeout=10)
        return added

    monkeypatch.setattr(
        login_limits,
        "cache",
        SimpleNamespace(get=cache.get, get_many=cache.get_many, set=cache.set, add=add_then_wait),
    )

    def failed_login() -> list[str]:
        close_old_connections()
        try:
            return error_codes(login(Client(enforce_csrf_checks=True), address, WRONG))
        finally:
            connections.close_all()

    lock: tuple[int, str] = (LOCK_NOTICE_LOCK_SPACE, address)
    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s, hashtext(%s))", lock)
        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                failures = [executor.submit(failed_login) for _ in range(2)]
                waiting = advisory_waiters(LOCK_NOTICE_LOCK_SPACE, 2)
                cursor.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", lock)
                results = [failure.result(timeout=30) for failure in failures]
        finally:
            cursor.execute("SELECT pg_advisory_unlock_all()")

    assert waiting == 2
    assert results == [["email_password_mismatch"]] * 2
    assert lock_notices() == [(address, "pending")]


@contextmanager
def account_row_held_past_the_lock_timeout(user: User) -> Iterator[None]:
    # Another connection holds the account row, and the requests of the test client, which run
    # on this connection, wait for it only briefly, so a sign-in ends in a lock timeout.
    held, release = Event(), Event()

    def hold() -> bool:
        try:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=user.pk)
                held.set()
                return release.wait(timeout=10)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        holder = executor.submit(hold)
        assert held.wait(timeout=10)
        with connections["default"].cursor() as cursor:
            cursor.execute("SET lock_timeout = '100ms'")
        try:
            yield
        finally:
            with connections["default"].cursor() as cursor:
                cursor.execute("RESET lock_timeout")
            release.set()
            assert holder.result(timeout=10)


def errored_sign_in(client: Client, user: User) -> None:
    with account_row_held_past_the_lock_timeout(user), pytest.raises(OperationalError):
        login(client, user.email, WRONG)


def test_a_sign_in_that_errors_on_its_hundredth_try_leaves_no_lock_and_no_orphan(
    clock: Clock,
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, user.email, 99, clock)

    errored_sign_in(client, user)

    assert login(Client(enforce_csrf_checks=True), user.email, PASSWORD).status_code == 200
    assert lock_notices() == []
    assert error_codes(login(client, user.email, WRONG)) == ["email_password_mismatch"]
    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    assert lock_notices() == [("member@example.com", "pending")]


def test_ninety_nine_failures_after_an_errored_sign_in_do_not_lock(clock: Clock) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    errored_sign_in(client, user)

    # The first five failures share the errored attempt's ten-minute window, which keeps any
    # reservation it left; only the daily history forgets one after the request ceiling.
    fail_daily(client, user.email, 99, clock)

    assert login(client, user.email, PASSWORD).status_code == 200
    assert lock_notices() == []


def reserve_without_finishing(email: str) -> None:
    # The process of a sign-in dies once its slots are reserved: nothing finishes or releases them.
    request = RequestFactory().post("/")
    AccountAdapter(request).pre_authenticate(request, email=email, password=WRONG)


@pytest.mark.parametrize(("past_the_ceiling", "status"), [(-0.001, 400), (0.001, 200)])
def test_a_reservation_that_never_finished_stops_counting_once_older_than_any_request(
    clock: Clock, past_the_ceiling: float, status: int
) -> None:
    from pyracast.accounts.login_limits import REQUEST_CEILING_SECONDS

    user = member()
    fail_daily(Client(enforce_csrf_checks=True), user.email, 99, clock)
    reserve_without_finishing(user.email)
    clock.advance(REQUEST_CEILING_SECONDS + past_the_ceiling)

    response = login(Client(enforce_csrf_checks=True), user.email, PASSWORD)

    assert response.status_code == status
    assert lock_notices() == []


def test_a_lock_whose_notice_was_not_stored_gets_it_at_the_next_refusal(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.mail_intents import enqueue_lock_notice as store

    user = member()
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, user.email, 99, clock)

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("notice store unavailable")

    monkeypatch.setattr(adapters, "enqueue_lock_notice", unavailable)
    with pytest.raises(OperationalError):
        login(client, user.email, WRONG)
    monkeypatch.setattr(adapters, "enqueue_lock_notice", store)
    assert lock_notices() == []

    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    assert lock_notices() == [("member@example.com", "pending")]


def test_two_failures_recorded_at_one_time_count_as_two_and_lock_with_one_notice(
    clock: Clock,
) -> None:
    user = member()
    client = Client(enforce_csrf_checks=True)
    fail_daily(client, user.email, 98, clock)
    clock.step = 0.0
    fail_daily(client, user.email, 2, clock)
    clock.step = 1e-6

    assert error_codes(login(client, user.email, PASSWORD)) == ["too_many_login_attempts"]
    assert lock_notices() == [("member@example.com", "pending")]


def test_a_check_in_flight_recorded_at_the_time_of_a_finished_failure_does_not_count(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = member()
    fail_daily(Client(enforce_csrf_checks=True), user.email, 98, clock)
    clock.step = 0.0
    assert error_codes(login(Client(enforce_csrf_checks=True), user.email, WRONG)) == [
        "email_password_mismatch"
    ]
    held, release = hold_correct_password(monkeypatch)

    def beside_the_held_check() -> tuple[list[str], list[tuple[str, str]]]:
        assert held.wait(timeout=10)
        try:
            refusal = error_codes(login(Client(enforce_csrf_checks=True), user.email, WRONG))
            return refusal, lock_notices()
        finally:
            release.set()

    success, beside = in_parallel(
        [
            lambda: login(Client(enforce_csrf_checks=True), user.email, PASSWORD).status_code,
            beside_the_held_check,
        ]
    )

    assert beside == (["too_many_login_attempts"], [])
    assert success == 200
    assert lock_notices() == []


def test_a_failure_in_flight_beside_a_refusal_announces_the_lock_once_it_finishes(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = member()
    fail_daily(Client(enforce_csrf_checks=True), user.email, 99, clock)
    held, release = hold_correct_password(monkeypatch, WRONG)

    def beside_the_held_check() -> tuple[list[str], list[tuple[str, str]]]:
        assert held.wait(timeout=10)
        try:
            refusal = error_codes(login(Client(enforce_csrf_checks=True), user.email, WRONG))
            return refusal, lock_notices()
        finally:
            release.set()

    failure, beside = in_parallel(
        [
            lambda: error_codes(login(Client(enforce_csrf_checks=True), user.email, WRONG)),
            beside_the_held_check,
        ]
    )

    assert failure == ["email_password_mismatch"]
    assert beside == (["too_many_login_attempts"], [])
    assert lock_notices() == [("member@example.com", "pending")]


def test_a_lock_notice_is_stamped_once_its_address_lock_is_granted(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.mail_intents import LOCK_NOTICE_LOCK_SPACE
    from pyracast.accounts.models import OutboundMail

    asked = timezone.now()
    moment = [asked]
    monkeypatch.setattr(timezone, "now", lambda: moment[0])
    address = "absent@example.com"
    fail_daily(Client(enforce_csrf_checks=True), address, 99, clock)

    def failed_login() -> list[str]:
        close_old_connections()
        try:
            return error_codes(login(Client(enforce_csrf_checks=True), address, WRONG))
        finally:
            connections.close_all()

    lock: tuple[int, str] = (LOCK_NOTICE_LOCK_SPACE, address)
    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s, hashtext(%s))", lock)
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                failure = executor.submit(failed_login)
                waiting = advisory_waiters(LOCK_NOTICE_LOCK_SPACE, 1)
                moment[0] = asked + timedelta(seconds=4)
                cursor.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", lock)
                result = failure.result(timeout=30)
        finally:
            cursor.execute("SELECT pg_advisory_unlock_all()")

    assert (waiting, result) == (1, ["email_password_mismatch"])
    notice = OutboundMail.objects.get(kind="account/email/login_locked")
    granted = asked + timedelta(seconds=4)
    assert (notice.created_at, notice.expires_at) == (granted, granted + timedelta(hours=24))


def test_without_a_daily_allowance_nothing_is_reserved_forgotten_or_locked() -> None:
    request = RequestFactory().post("/")

    with override_settings(ACCOUNT_RATE_LIMITS={"login_failed": ""}):
        reservation = login_limits.reserve_address_failure(request, "member@example.com")

        assert reservation is not None
        assert reservation.usage == []
        assert not login_limits.locked_on_finished_failures("daily")


def test_an_unfinished_check_that_another_worker_already_forgot_leaves_the_history_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = RequestFactory().post("/")
    history = login_limits.failure_history(request, "member@example.com")
    assert history is not None
    cache.set(history, [time.time() - login_limits.REQUEST_CEILING_SECONDS - 10], 86400)
    cache_lock = ratelimit.cache_lock

    @contextmanager
    def lock_after_another_worker(cache_key: str) -> Iterator[bool]:
        with cache_lock(cache_key) as locked:
            cache.set(cache_key, [], 86400)
            yield locked

    monkeypatch.setattr(ratelimit, "cache_lock", lock_after_another_worker)

    login_limits.reserve_address_failure(request, "member@example.com")

    assert len(cache.get(history)) == 1


def test_a_failure_without_an_address_that_locks_queues_no_lock_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapters, "locked_on_finished_failures", lambda history: True)
    slot = ratelimit.SingleRateLimitUsage(cache_key="daily", cache_duration=86400, timestamp=1.0)
    adapter = AccountAdapter()
    adapter._login_failed_rl_usage = ratelimit.RateLimitUsage(usage=[slot])

    adapter.authentication_failed(RequestFactory().post("/"), password=WRONG)

    assert lock_notices() == []
