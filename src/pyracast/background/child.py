import ctypes
import os
import resource
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ENVIRONMENT = {"OPENBLAS_NUM_THREADS": "1", "MALLOC_ARENA_MAX": "2"}
PARENT_PID_ENV = "PYRACAST_CHILD_PARENT_PID"
# Zero-allocation exit status when a child catches MemoryError under RLIMIT_AS.
LIMIT_EXIT = 65
_PR_SET_PDEATHSIG = 1
_OOM_SCORE_ADJ = Path("/proc/self/oom_score_adj")


def program(module: str) -> tuple[str, ...]:
    """Isolated invocation: neither the environment nor the working directory changes what runs."""
    return (sys.executable, "-I", "-m", module)


def _end_with_parent(parent_pid: int) -> None:
    ctypes.CDLL(None).prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
    if os.getppid() != parent_pid:
        os._exit(1)


def _raise_oom_score(score: int, path: Path = _OOM_SCORE_ADJ) -> None:
    try:
        current = int(path.read_text().strip())
        path.write_text(f"{max(current, score)}\n")
    except OSError:
        return


def limit_child(
    *,
    address_space_bytes: int,
    cpu_seconds: int,
    nice: bool = False,
    oom_score_adj: int | None = None,
) -> None:
    """Bound a reader child before it reads untrusted input."""
    if parent := os.environ.get(PARENT_PID_ENV):
        _end_with_parent(int(parent))
    if oom_score_adj is not None:
        _raise_oom_score(oom_score_adj)
    if nice:
        os.nice(19)
    for kind, limit in (
        (resource.RLIMIT_AS, (address_space_bytes, address_space_bytes)),
        # Soft below hard makes Linux deliver SIGXCPU rather than an indistinguishable SIGKILL.
        (resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 5)),
        (resource.RLIMIT_CORE, (0, 0)),
    ):
        resource.setrlimit(kind, limit)


def run_child(
    program_args: Sequence[str], payload: bytes, seconds: float
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 -- our own module; untrusted input goes over stdin.
        program_args,
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={**ENVIRONMENT, PARENT_PID_ENV: str(os.getpid())},
        timeout=seconds,
        check=False,
    )
