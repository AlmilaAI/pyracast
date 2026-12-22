import base64
import hmac
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from tests.support.outbox import deliver_mail

AUTH = "/api/auth/browser/v1/"


PASSWORD = "test-only-" + "falcon-cloud-79!"
# The longest address the sign-in and reset inputs accept (Django's `EmailValidator` allows 320
# characters); no account holds one, because the account address columns keep 254.
LONGEST_ADDRESS = "a" * 64 + "@" + ".".join(["b" * 63] * 3 + ["c" * 59, "com"])
LONGEST_ACCOUNT_ADDRESS = "a" * 63 + "@" + ".".join(["b" * 63] * 2 + ["c" * 58, "com"])
OVERLONG_ACCOUNT_ADDRESS = "a" + LONGEST_ACCOUNT_ADDRESS


@dataclass
class Clock:
    now: float
    # allauth rolls a hit back by its timestamp, so readings are distinct unless a test stops it.
    step: float = 1e-6

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def read(self) -> float:
        self.now += self.step
        return self.now

    def reading(self) -> SimpleNamespace:
        """A stand-in for the `time` module of allauth's rate limits."""
        return SimpleNamespace(time=self.read, monotonic=time.monotonic, sleep=time.sleep)


def member() -> User:
    user = User.objects.create_user(
        username="member", email="member@example.com", password=PASSWORD
    )
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    return user


def submit(client: Client, path: str, data: dict[str, Any]) -> Any:
    token = client.get("/api/session/").json()["csrf_token"]
    return client.post(AUTH + path, data, content_type="application/json", HTTP_X_CSRFTOKEN=token)


def _measured(send: Callable[[], Any]) -> tuple[int, Any, int]:
    with CaptureQueriesContext(connection) as statements:
        response = send()
    return response.status_code, response.json(), len(statements)


def measured(client: Client, path: str, data: dict[str, Any]) -> tuple[int, Any, int]:
    """The answer's status and body, and the database statements the request took."""
    return _measured(lambda: submit(client, path, data))


def measured_session(client: Client) -> tuple[int, Any, int]:
    return _measured(lambda: client.get(AUTH + "auth/session"))


def mailed_code() -> str:
    deliver_mail()
    for message in reversed(mail.outbox):
        for line in str(message.body).splitlines():
            if re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", line.strip()):
                return line.strip()
    raise AssertionError("No authentication code was delivered.")


def totp_code(secret: str, now: float) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.digest(key, (int(now) // 30).to_bytes(8), "sha1")
    offset = digest[-1] & 15
    value = int.from_bytes(digest[offset : offset + 4]) & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"
