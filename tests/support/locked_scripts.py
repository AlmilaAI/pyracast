import json
import os
import re
import runpy
import shlex
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "web"
CHECK_WEB = ROOT / "scripts" / "check_web.py"
LOCKED_SCRIPT_OPTIONS = ("--locked", "--no-build", "--no-config")
# PEP 723 reference pattern for an inline script metadata block.
INLINE_METADATA = re.compile(
    r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$"
)


def inline_script_metadata(path: Path) -> dict[str, Any]:
    (block,) = INLINE_METADATA.finditer(path.read_text(encoding="utf-8"))
    assert block["type"] == "script"
    lines = block["content"].splitlines(keepends=True)
    return tomllib.loads("".join(line.removeprefix("#").removeprefix(" ") for line in lines))


def assert_locked_script_run(
    command: Sequence[str], script: Path, arguments: Sequence[str], directory: Path = ROOT
) -> None:
    written = Path(os.path.relpath(script, directory)).as_posix()

    assert list(command[:2]) == ["uv", "run"]
    assert "--script" in command
    start = command.index("--script")
    assert sorted(command[2:start]) == sorted(LOCKED_SCRIPT_OPTIONS)
    assert list(command[start:]) == ["--script", written, *arguments]
    metadata = inline_script_metadata(script)
    assert set(metadata) == {"requires-python", "dependencies"}
    assert metadata["dependencies"] == []
    lock = tomllib.loads(script.with_name(f"{script.name}.lock").read_text(encoding="utf-8"))
    assert set(lock) == {"version", "revision", "requires-python"}


def web_package_scripts() -> dict[str, str]:
    scripts: dict[str, str] = json.loads((WEB / "package.json").read_text(encoding="utf-8"))[
        "scripts"
    ]
    return scripts


def run_web_check_script(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: Sequence[str] = ()
) -> None:
    command = shlex.split(web_package_scripts()[name])
    assert_locked_script_run(command, CHECK_WEB, command[-1:], WEB)
    script_run = command[command.index("--script") + 1 :]
    monkeypatch.chdir(WEB)
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.setattr(sys, "argv", [*script_run, *arguments])
    runpy.run_path(script_run[0], run_name="__main__")
