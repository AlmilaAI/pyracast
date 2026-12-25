import hashlib
import io
import os
import re
import resource
import runpy
import sys
from collections.abc import Callable
from io import StringIO
from pathlib import Path

import numpy as np
import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.core.management.base import CommandError

from pyracast.chronos import child
from pyracast.chronos.child import ChronosError, Fault, ask
from pyracast.chronos.network import median_ahead
from pyracast.chronos.weights import Weights
from pyracast.method_forecasts.management.commands import time_chronos
from tests.support import chronos_model

SECONDS = 60


@pytest.fixture
def path(tmp_path: Path, settings: LazySettings) -> Path:
    path = chronos_model.write(tmp_path / "tiny.st", chronos_model.tensors())
    settings.PYRACAST_CHRONOS_WEIGHTS = str(path)
    return path


def _fault(series: chronos_model.Floats | None = None, seconds: float = SECONDS) -> Fault:
    with pytest.raises(ChronosError) as caught:
        ask(chronos_model.series() if series is None else series, seconds)
    return caught.value.fault


def _run_instead(program: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(child, "PROGRAM", (sys.executable, "-I", "-c", program))


def test_the_child_gives_the_answer_of_the_calculation(path: Path) -> None:
    series = chronos_model.series()

    answer = ask(series, SECONDS)

    assert answer.shape == (48,)
    assert answer == pytest.approx(median_ahead(Weights(path), series), abs=1e-6)


def _absent(path: Path) -> None:
    path.unlink()


def _shortened(path: Path) -> None:
    path.write_bytes(path.read_bytes()[:-1])


def _never_opening(path: Path) -> None:
    path.unlink()
    os.mkfifo(path)


def _spoilt(path: Path) -> None:
    held = chronos_model.tensors()
    held["encoder.final_layer_norm.weight"] = np.full(chronos_model.MODEL, np.nan, "<f2")
    chronos_model.write(path, held)


@pytest.mark.parametrize(
    ("damage", "seconds", "fault"),
    [
        (_absent, SECONDS, Fault.NO_WEIGHTS),
        (_shortened, SECONDS, Fault.NO_WEIGHTS),
        (_never_opening, 1, Fault.TOO_LATE),
        (_spoilt, SECONDS, Fault.NOT_FINITE),
    ],
)
def test_a_child_with_a_bad_file_ends_with_its_fault_and_the_next_one_answers(
    damage: Callable[[Path], None], seconds: float, fault: Fault, path: Path
) -> None:
    damage(path)

    assert _fault(seconds=seconds) == fault

    path.unlink(missing_ok=True)
    chronos_model.write(path, chronos_model.tensors())
    assert np.isfinite(ask(chronos_model.series(), SECONDS)).all()


@pytest.mark.parametrize(
    ("series", "reason"),
    [
        # Its attention alone would take a gigabyte.
        pytest.param(chronos_model.series(2668), "MemoryError", id="wants-too-much-memory"),
        pytest.param(chronos_model.series(3), "ValueError", id="too-few-hours"),
    ],
)
def test_a_child_that_cannot_calculate_is_lost_and_the_next_one_answers(
    series: chronos_model.Floats, reason: str, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert _fault(series) == Fault.LOST
    assert re.search(rf"chronos_failed fault=lost status=1 reason=\S*{reason}", caplog.text)

    assert np.isfinite(ask(chronos_model.series(), SECONDS)).all()


@pytest.mark.parametrize(
    ("program", "logged"),
    [
        ("import os; os.kill(os.getpid(), 9)", "status=-9"),
        ("print('few')", "reason=4 bytes"),
    ],
    ids=["killed", "too-few-numbers"],
)
def test_a_child_that_ends_without_its_answer_is_lost(
    program: str,
    logged: str,
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with monkeypatch.context() as patch:
        _run_instead(program, patch)
        assert _fault() == Fault.LOST
    assert logged in caplog.text

    assert np.isfinite(ask(chronos_model.series(), SECONDS)).all()


def test_a_child_that_cannot_start_is_lost(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(child, "PROGRAM", (str(path / "none"),))

    assert _fault() == Fault.LOST


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> dict[object, object]:
    """What the child would set for its own process, which here is that of the tests."""
    limits: dict[object, object] = {}
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limit: limits.update({kind: limit}))
    monkeypatch.setattr(Path, "write_text", lambda self, text: limits.update({str(self): text}))
    order = io.BytesIO()
    np.save(order, chronos_model.series())
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(order.getvalue())))
    return limits


def test_the_child_bounds_itself_so_that_no_fault_of_it_ends_the_worker(
    path: Path,
    limits: dict[object, object],
    monkeypatch: pytest.MonkeyPatch,
    capsysbinary: pytest.CaptureFixture[bytes],
) -> None:
    monkeypatch.setenv("PYRACAST_CHRONOS_WEIGHTS", str(path))

    runpy.run_module(child.__package__, run_name="__main__")

    assert len(capsysbinary.readouterr().out) == 48 * 4
    assert limits == {
        resource.RLIMIT_DATA: (300 * 1024 * 1024,) * 2,
        resource.RLIMIT_CORE: (0, 0),
        "/proc/self/oom_score_adj": "1000",
    }


def test_the_child_says_that_it_has_no_weights(
    tmp_path: Path, limits: dict[object, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYRACAST_CHRONOS_WEIGHTS", str(tmp_path / "none.st"))

    with pytest.raises(SystemExit) as ended:
        runpy.run_module(child.__package__, run_name="__main__")

    assert ended.value.code == child.NO_WEIGHTS_STATUS


def test_the_command_tells_the_file_the_seconds_and_the_memory(path: Path) -> None:
    out = StringIO()

    call_command("time_chronos", stdout=out)

    *children, memory, digest = out.getvalue().splitlines()
    assert digest == f"weights sha256 {hashlib.sha256(path.read_bytes()).hexdigest()}"
    assert len(children) == 5
    assert all(re.fullmatch(r"child [1-5]: \d+\.\d s", line) for line in children)
    assert re.fullmatch(r"most memory of a child: \d+ MB", memory)


def test_the_command_says_that_the_weights_are_missing(path: Path) -> None:
    path.unlink()

    with pytest.raises(CommandError, match=r"Child 1 gave no answer: no_weights\."):
        call_command("time_chronos", stdout=StringIO())


def test_the_command_reads_the_file_itself_only_after_the_children(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer_and_remove(series: chronos_model.Floats, seconds: float) -> None:
        path.unlink(missing_ok=True)

    monkeypatch.setattr(time_chronos, "ask", answer_and_remove)
    out = StringIO()

    with pytest.raises(FileNotFoundError):
        call_command("time_chronos", stdout=out)

    assert out.getvalue().count("child ") == 5
