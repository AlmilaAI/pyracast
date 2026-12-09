import base64
import json
from collections.abc import Iterator, Sequence
from contextlib import suppress
from email.utils import parseaddr
from time import monotonic
from typing import Any
from urllib.parse import quote

import httpx
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.mail import EmailMessage
from django.core.mail.backends.base import BaseEmailBackend
from django.core.validators import validate_email

from pyracast.mail.errors import (
    DeliveryUncertainError,
    MailFailure,
    NotSentError,
    PermanentlyNotSentError,
)
from pyracast.mail.policy import wire_policy
from pyracast.mail.send import exchange_deadline

SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105
# The request body is sent in parts, and the deadline is checked before each.
UPLOAD_PART_BYTES = 16 * 1024


class _ContentIncompleteError(Exception):
    """The exchange's deadline passed before the whole request body was sent."""


class _AnswerLateError(Exception):
    """The exchange's deadline passed while the answer was read."""


def _upload(body: bytes, deadline: float) -> Iterator[bytes]:
    for start in range(0, len(body), UPLOAD_PART_BYTES):
        if monotonic() >= deadline:
            raise _ContentIncompleteError
        yield body[start : start + UPLOAD_PART_BYTES]


def _download(response: httpx.Response, deadline: float) -> bytes:
    answer = bytearray()
    for part in response.iter_bytes():
        answer += part
        if monotonic() >= deadline:
            raise _AnswerLateError
    return bytes(answer)


def _parsed(answer: bytes) -> object:
    try:
        return json.loads(answer)
    except ValueError:
        return None


class EmailBackend(BaseEmailBackend):
    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        timeout: float = 15,
        fail_silently: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.fail_silently = fail_silently
        self.client_id, self.client_secret, self.refresh_token = (
            client_id,
            client_secret,
            refresh_token,
        )
        self.sender = parseaddr(settings.DEFAULT_FROM_EMAIL)[1]
        try:
            validate_email(self.sender)
        except ValidationError:
            raise ImproperlyConfigured(
                "Gmail requires a valid authorized sender mailbox."
            ) from None
        if not all((client_id, client_secret, refresh_token)) or timeout <= 0:
            raise ImproperlyConfigured(
                "Gmail requires OAuth client credentials and a positive timeout."
            )
        self.timeout = timeout
        self._client: httpx.Client | None = None
        self._access_token = ""

    def open(self) -> bool:
        if self._client is not None:
            return False
        client = httpx.Client(timeout=self.timeout, trust_env=False, follow_redirects=False)
        try:
            access_token = self._refresh(client)
        except NotSentError:
            with suppress(httpx.HTTPError, OSError):
                client.close()
            if not self.fail_silently:
                raise
            return False
        self._client, self._access_token = client, access_token
        return True

    def _refresh(self, client: httpx.Client) -> str:
        try:
            response = client.post(
                TOKEN_URL,
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": self.refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        except httpx.HTTPError:
            raise NotSentError("The Gmail OAuth token endpoint could not be reached.") from None
        if response.status_code == 429:
            raise NotSentError(
                "The Gmail OAuth token endpoint rejected the request due to quota.",
                code=MailFailure.RATE_LIMITED,
            )
        if 500 <= response.status_code < 600:
            raise NotSentError("The Gmail OAuth token endpoint is temporarily unavailable.")
        try:
            token = response.json()
        except ValueError:
            token = None
        if (
            response.status_code == 400
            and isinstance(token, dict)
            and token.get("error") == "invalid_grant"
        ):
            # Google answers invalid_grant for a revoked, expired or rotated refresh token.
            raise PermanentlyNotSentError(
                "Gmail OAuth authorization was revoked; authorize the sender again.",
                code=MailFailure.AUTHORIZATION_REVOKED,
            )
        if (
            response.status_code != 200
            or not isinstance(token, dict)
            or not isinstance(token.get("access_token"), str)
            or not token["access_token"]
            or not isinstance(token.get("token_type"), str)
            or token["token_type"].lower() != "bearer"
            or not isinstance(token.get("scope"), str)
            or set(token["scope"].split()) != {SEND_SCOPE}
        ):
            raise NotSentError(
                "Gmail OAuth authentication failed before transmission.",
                code=MailFailure.CREDENTIALS_REJECTED,
            )
        return str(token["access_token"])

    def close(self) -> None:
        client, self._client = self._client, None
        self._access_token = ""
        if client is not None:
            with suppress(httpx.HTTPError, OSError):
                client.close()

    def send_messages(self, email_messages: Sequence[EmailMessage] | None) -> int:
        if not email_messages:
            return 0
        created = self.open()
        if self._client is None:
            return 0
        count = 0
        try:
            for message in email_messages:
                if not message.recipients():
                    continue
                try:
                    self._send(message)
                except NotSentError, DeliveryUncertainError:
                    if not self.fail_silently:
                        raise
                else:
                    count += 1
        finally:
            if created:
                self.close()
        return count

    def _send(self, message: EmailMessage) -> None:
        deadline = exchange_deadline()
        try:
            mime = message.message(policy=wire_policy(eight_bit=True))
            if parseaddr(str(mime["From"]))[1].casefold() != self.sender.casefold():
                raise ValueError
            # Gmail routes using MIME headers; Django normally omits envelope-only Bcc recipients.
            if message.bcc:
                mime["Bcc"] = ", ".join(message.bcc)
            raw = base64.urlsafe_b64encode(mime.as_bytes()).decode("ascii")
        except ValueError, TypeError:
            raise PermanentlyNotSentError("Gmail message headers or content are invalid.") from None
        status, answer = self._post(json.dumps({"raw": raw}).encode(), deadline)
        self._judge(status, answer)

    def _post(self, body: bytes, deadline: float) -> tuple[int, object]:
        assert self._client is not None  # noqa: S101 -- open() precedes every transmission.
        try:
            with self._client.stream(
                "POST",
                "https://gmail.googleapis.com/gmail/v1/users/"
                f"{quote(self.sender, safe='')}/messages/send",
                headers={
                    "Authorization": f"Bearer {self._access_token}",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                },
                content=_upload(body, deadline),
            ) as response:
                return response.status_code, _parsed(_download(response, deadline))
        except (
            _ContentIncompleteError,
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
        ):
            raise NotSentError("The Gmail request ended before its content was sent.") from None
        except _AnswerLateError, httpx.HTTPError:
            raise DeliveryUncertainError("Gmail acceptance could not be confirmed.") from None

    @staticmethod
    def _judge(status: int, answer: object) -> None:
        if status == 401:
            raise NotSentError(
                "Gmail rejected authentication.", code=MailFailure.CREDENTIALS_REJECTED
            )
        if status == 429 or (status == 403 and _quota_rejection(answer)):
            raise NotSentError(
                "Gmail rejected the request due to quota.", code=MailFailure.RATE_LIMITED
            )
        if status == 403:
            raise PermanentlyNotSentError(
                "Gmail does not permit this sender.", code=MailFailure.SENDER_FORBIDDEN
            )
        if 400 <= status < 500 and status != 408:
            raise PermanentlyNotSentError("Gmail rejected the message.")
        if (
            status != 200
            or not isinstance(answer, dict)
            or not isinstance(answer.get("id"), str)
            or not answer["id"]
        ):
            raise DeliveryUncertainError("Gmail acceptance could not be confirmed.")


def _quota_rejection(answer: object) -> bool:
    error = answer.get("error") if isinstance(answer, dict) else None
    errors: Any = error.get("errors") if isinstance(error, dict) else None
    try:
        reasons = {item["reason"] for item in errors}
    except KeyError, TypeError:
        return False
    return bool(reasons) and reasons <= {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "dailyLimitExceeded",
    }
