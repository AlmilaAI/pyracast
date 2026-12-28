from datetime import time
from pathlib import Path
from runpy import run_path

import pytest
from django.core.exceptions import ImproperlyConfigured


@pytest.mark.parametrize("value", ["1:30", "24:00", "16:60", "16:00:00", ""])
def test_invalid_cutoff_environment_is_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PYRACAST_CUTOFF_LOCAL", value)
    with pytest.raises(ImproperlyConfigured, match="PYRACAST_CUTOFF_LOCAL"):
        run_path(str(Path("src/pyracast/settings.py")))


def test_an_unknown_use_of_the_kept_past_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYRACAST_KEPT_PAST", "yes")
    with pytest.raises(ImproperlyConfigured, match="PYRACAST_KEPT_PAST"):
        run_path(str(Path("src/pyracast/settings.py")))


def test_cutoff_environment_parses_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYRACAST_CUTOFF_LOCAL", "07:45")
    assert run_path(str(Path("src/pyracast/settings.py")))["PYRACAST_CUTOFF_LOCAL"] == time(7, 45)
