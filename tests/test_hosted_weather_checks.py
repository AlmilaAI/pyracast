import socket

import pytest
from django.core.checks import ERROR, Tags, run_checks
from django.test import override_settings

from tests.support.hosted_weather import refuse_socket
from tests.support.openmeteo import DEMO_KEY


@pytest.fixture(autouse=True)
def no_provider_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)


@pytest.mark.parametrize(
    ("debug", "key", "has_error"),
    [(False, "", True), (True, "", False), (False, DEMO_KEY, False), (False, "bad key", True)],
)
def test_deploy_checks_require_a_valid_paid_key_in_production(
    debug: bool, key: str, has_error: bool
) -> None:
    with override_settings(DEBUG=debug, PYRACAST_OPENMETEO_API_KEY=key):
        ordinary = run_checks(tags=[Tags.security])
        deploy = run_checks(tags=[Tags.security], include_deployment_checks=True)
    assert all(message.id != "hosted_weather.E001" for message in ordinary)
    errors = [message for message in deploy if message.id == "hosted_weather.E001"]
    assert len(errors) == int(has_error)
    assert all(message.level == ERROR for message in errors)
