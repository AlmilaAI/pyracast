import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from allauth.account.utils import user_pk_to_url_str
from allauth.mfa.models import Authenticator
from allauth.mfa.signals import authentication_failed
from allauth.mfa.webauthn.internal.auth import WebAuthn
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.models import User
from django.test import Client
from fido2.cose import CoseKey
from fido2.utils import sha256, websafe_decode, websafe_encode
from fido2.webauthn import (
    Aaguid,
    AttestationObject,
    AttestedCredentialData,
    AuthenticationResponse,
    AuthenticatorAssertionResponse,
    AuthenticatorAttestationResponse,
    AuthenticatorData,
    CollectedClientData,
    RegistrationResponse,
)

from tests.support.auth_lifecycle import AUTH, submit

MANAGE = "account/authenticators/webauthn"
LOGIN = "auth/webauthn/login"
SECOND = "auth/webauthn/authenticate"
CONFIRM = "auth/webauthn/reauthenticate"
ORIGIN = "https://testserver"


@contextmanager
def receive_mfa_failure_signals(receiver: Callable[..., None]) -> Iterator[None]:
    authentication_failed.connect(receiver, weak=False)
    try:
        yield
    finally:
        authentication_failed.disconnect(receiver)


@contextmanager
def capture_mfa_failure_signals() -> Iterator[list[dict[str, object]]]:
    signals: list[dict[str, object]] = []

    def receive(sender: object, **arguments: object) -> None:
        signals.append({"sender": sender, **arguments})

    with receive_mfa_failure_signals(receive):
        yield signals


def assert_only_passkey_failure(events: list[dict[str, Any]], user_id: int | None) -> None:
    assert [
        (line["event"], line["user_id"], line.get("authenticator_type")) for line in events
    ] == [("mfa_failed", user_id, "webauthn")]


class PasskeyDevice:
    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.identifier = secrets.token_bytes(32)
        self.user_handle = b""

    def enroll(self, client: Client) -> Any:
        options = client.get(AUTH + MANAGE).json()["data"]["creation_options"]["publicKey"]
        assert options["authenticatorSelection"]["residentKey"] == "required"
        assert options["authenticatorSelection"]["userVerification"] == "required"
        return submit(
            client, MANAGE, {"name": "My phone", "credential": self.registration(options)}
        )

    def registration(
        self,
        options: dict[str, Any],
        *,
        flags: AuthenticatorData.FLAG = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.UV,
        include_credential_data: bool = True,
    ) -> dict[str, Any]:
        self.user_handle = websafe_decode(options["user"]["id"])
        attested = b""
        if include_credential_data:
            public_key = CoseKey.for_name("ES256").from_cryptography_key(self.key.public_key())
            flags |= AuthenticatorData.FLAG.AT
            attested = AttestedCredentialData.create(Aaguid.NONE, self.identifier, public_key)
        data = AuthenticatorData.create(
            sha256(options["rp"]["id"].encode()),
            flags,
            0,
            attested,
        )
        credential = RegistrationResponse(
            raw_id=self.identifier,
            response=AuthenticatorAttestationResponse(
                client_data=CollectedClientData.create(
                    "webauthn.create", options["challenge"], ORIGIN
                ),
                attestation_object=AttestationObject.create("none", data, {}),
            ),
        )
        return dict(credential)

    def verify(self, client: Client, path: str) -> Any:
        options = client.get(AUTH + path).json()["data"]["request_options"]["publicKey"]
        return submit(client, path, {"credential": self.assertion(options)})

    def assertion(
        self,
        options: dict[str, Any],
        *,
        flags: AuthenticatorData.FLAG = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.UV,
        origin: str = ORIGIN,
        rp_id: str | None = None,
        cross_origin: bool = False,
    ) -> dict[str, Any]:
        assert options["userVerification"] == "required"
        client_data = CollectedClientData.create(
            "webauthn.get", options["challenge"], origin, cross_origin=cross_origin
        )
        data = AuthenticatorData.create(
            sha256((rp_id or options["rpId"]).encode()),
            flags,
            0,
        )
        credential = AuthenticationResponse(
            raw_id=self.identifier,
            response=AuthenticatorAssertionResponse(
                client_data=client_data,
                authenticator_data=data,
                user_handle=self.user_handle,
                signature=self.key.sign(data + client_data.hash, ec.ECDSA(hashes.SHA256())),
            ),
        )
        return dict(credential)

    def seed(self, user: User, name: str) -> Authenticator:
        handle = user_pk_to_url_str(user).encode()
        options = {
            "user": {"id": websafe_encode(handle)},
            "rp": {"id": "testserver"},
            "challenge": websafe_encode(secrets.token_bytes(32)),
        }
        authenticator: Authenticator = WebAuthn.add(user, name, self.registration(options)).instance
        return authenticator
