import getpass
import json
from pathlib import Path
from runpy import run_path

import httpx
import pytest
from django.test import override_settings

from deploy import host_contract, host_secrets
from pyracast import settings as project_settings
from pyracast.openmeteo.access import Mode, access_for, configured_access, paid_mode_problem
from pyracast.openmeteo.client import HOSTS, Endpoint, OpenMeteoError
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model, Point
from tests.support.openmeteo import (
    DEMO_KEY,
    FORECAST_END,
    FORECAST_START,
    KEY_SETTING,
    MALFORMED_KEY_CHARACTERS,
    clock,
    recorder,
)

PAID_MESSAGE = "PYRACAST_OPENMETEO_API_KEY is required in production."


@pytest.mark.parametrize(
    ("key", "production", "mode", "prefix"),
    [
        (f" {DEMO_KEY} ", True, Mode.PAID, "customer-"),
        (DEMO_KEY, False, Mode.PAID, "customer-"),
        ("", False, Mode.FREE, ""),
        (" \t ", False, Mode.FREE, ""),
    ],
)
def test_configuration_selects_the_mode_and_hosts(
    key: str, production: bool, mode: Mode, prefix: str
) -> None:
    access = access_for(key, production=production)
    assert access.mode == mode
    assert access.key == key.strip()
    assert paid_mode_problem(key=key, production=production) is None
    assert HOSTS[access.road, Endpoint.FORECAST] == f"{prefix}api.open-meteo.com"
    assert HOSTS[access.road, Endpoint.PREVIOUS_RUNS] == f"{prefix}previous-runs-api.open-meteo.com"
    assert HOSTS[access.road, Endpoint.SINGLE_RUNS] == f"{prefix}single-runs-api.open-meteo.com"
    assert DEMO_KEY not in repr(access)
    assert DEMO_KEY not in str(access)


@pytest.mark.parametrize("key", ["", " \t "])
def test_production_refuses_to_fetch_without_a_key(key: str) -> None:
    requests: list[httpx.Request] = []
    with pytest.raises(OpenMeteoError) as caught:
        fetch_run(
            access_for(key, production=True),
            Model.ICON_GLOBAL,
            Point(39, 35),
            FORECAST_START,
            HourWindow(FORECAST_START, FORECAST_END),
            now=clock,
            transport=recorder(requests),
        )
    error = caught.value
    assert error.code == "paid_mode_required"
    assert error.retryable is False
    assert error.status_code is None
    assert error.retry_after_seconds is None
    assert not requests
    assert paid_mode_problem(key=key, production=True) == PAID_MESSAGE


def test_django_configuration_requires_the_key_when_debug_is_off() -> None:
    with (
        override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=""),
        pytest.raises(OpenMeteoError, match=r"^paid_mode_required$"),
    ):
        configured_access()
    with override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""):
        assert configured_access().mode == Mode.FREE
    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=DEMO_KEY):
        assert configured_access().mode == Mode.PAID


@pytest.mark.parametrize("production", [False, True])
@pytest.mark.parametrize("character", MALFORMED_KEY_CHARACTERS)
def test_paid_mode_problem_reports_invalid_key_format(character: str, production: bool) -> None:
    key = f"{DEMO_KEY}{character}tail"
    assert paid_mode_problem(key=key, production=production) == (
        "PYRACAST_OPENMETEO_API_KEY must contain only unreserved URL characters "
        "(A-Z a-z 0-9 - . _ ~)."
    )


def test_the_runtime_store_accepts_the_paid_weather_key_without_printing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = tmp_path / "runtime.json"
    runtime.write_text('{"PGUSER":"pyracast_app"}', encoding="utf-8")
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: DEMO_KEY)

    host_secrets.store(tmp_path, KEY_SETTING)

    assert KEY_SETTING in host_contract.RUNTIME_REQUIRED
    assert json.loads(runtime.read_bytes()) == {"PGUSER": "pyracast_app", KEY_SETTING: DEMO_KEY}
    assert capsys.readouterr().out == f"Stored {KEY_SETTING} in runtime.json.\n"


@pytest.mark.parametrize(("value", "expected"), [(None, ""), (f" {DEMO_KEY} ", DEMO_KEY)])
def test_the_runtime_setting_defaults_to_empty_and_strips_surrounding_space(
    value: str | None, expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    if value is None:
        monkeypatch.delenv(KEY_SETTING, raising=False)
    else:
        monkeypatch.setenv(KEY_SETTING, value)
    assert run_path(project_settings.__file__)[KEY_SETTING] == expected
