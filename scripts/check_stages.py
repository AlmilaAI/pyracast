import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from scripts.ci_summary import append_summary, literal_markdown
else:
    from ci_summary import append_summary, literal_markdown


@dataclass(frozen=True)
class Stage:
    name: str
    command: list[str]
    directory: Path = Path(".")
    requires: tuple[str, ...] = ()


def run_command(
    command: list[str],
    root: Path,
    environment: dict[str, str],
    *,
    capture: bool = False,
    timeout: float | None = None,
    encoding: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        command,
        cwd=root,
        env=environment,
        check=False,
        text=True,
        capture_output=capture,
        timeout=timeout,
        encoding=encoding,
    )


def run_stage(stage: Stage, root: Path, environment: dict[str, str]) -> int:
    command = " ".join(arg if "\n" not in arg else "<multiline argument>" for arg in stage.command)
    print(f"Running {stage.name}: {command}", flush=True)
    started = time.perf_counter()
    try:
        code = run_command(stage.command, root / stage.directory, environment).returncode
    except OSError as error:
        print(f"Could not start {stage.name}: {error}", file=sys.stderr, flush=True)
        code = 2
    elapsed = time.perf_counter() - started
    if code:
        print(f"Failed {stage.name} in {elapsed:.1f}s (exit {code})", flush=True)
    else:
        print(f"Finished {stage.name} in {elapsed:.1f}s", flush=True)
    return code


def run_stages(
    stages: list[Stage],
    root: Path,
    environment: dict[str, str],
    *,
    inputs: dict[str, str | None] | None = None,
) -> int:
    outcomes: dict[str, int | None] = {}
    details: list[str] = []
    for name, problem in (inputs or {}).items():
        outcomes[name] = 2 if problem else 0
        if problem:
            print(f"{name}: {problem}", flush=True)
            details.append(f"- {literal_markdown(name)}: {literal_markdown(problem)}")

    for stage in stages:
        missing = [name for name in stage.requires if outcomes.get(name) != 0]
        if missing:
            prerequisite = ", ".join(missing)
            print(f"{stage.name}: Not run: needs {prerequisite}", flush=True)
            details.append(
                f"- {literal_markdown(stage.name)}: Not run: needs {literal_markdown(prerequisite)}"
            )
            outcomes[stage.name] = None
        else:
            outcomes[stage.name] = run_stage(stage, root, environment)

    failures = {name: code for name, code in outcomes.items() if code}
    if failures:
        print(f"Failed stages: {', '.join(failures)}", flush=True)
        names = ", ".join(map(literal_markdown, failures))
        details[:0] = [f"Failed stages: {names}", ""]
    if details:
        append_summary(environment.get("GITHUB_STEP_SUMMARY"), "Quality checks", details)
    return next(iter(failures.values()), 2 if None in outcomes.values() else 0)
