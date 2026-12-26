import ast
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCAL_PACKAGES = ("deploy", "scripts")
SYSTEM_PYTHON_RUN = re.compile(
    r"(?<![\w.-])(?:/[\w/.-]*/)?python3(?:\s+-[A-Za-z]+)*?\s+"
    r"(?:-m\s+(?P<package>deploy|scripts)\.(?P<module>\w+)\b"
    r"|[\"']?[^\s\"']*?\b(?P<directory>deploy|scripts)/(?P<script>\w+)\.py\b)"
)


def python_312_targets() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    targets: dict[str, str] = project["tool"]["ruff"]["per-file-target-version"]
    return {path for path, target in targets.items() if target == "py312"}


def system_python_callers(root: Path) -> list[Path]:
    found = [
        *(root / ".github" / "workflows").glob("*.yml"),
        *(path for path in (root / "deploy").rglob("*") if path.suffix not in {".py", ".pyc"}),
        *(root / "infra" / "terraform" / "templates").glob("*"),
    ]
    return [*(path for path in found if path.is_file()), root / "docs" / "DEPLOYMENT.md"]


def local_module(root: Path, module: str, importer: Path) -> Path | None:
    match module.split("."):
        case [package, name] if package in LOCAL_PACKAGES:
            candidate = root / package / f"{name}.py"
        case [name] if importer.parent.name in LOCAL_PACKAGES:
            candidate = importer.parent / f"{name}.py"
        case _:
            return None
    return candidate if candidate.is_file() else None


def imported_modules(path: Path) -> Iterator[str]:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def system_python_files(root: Path = ROOT) -> set[str]:
    pending = [
        root / (run["package"] or run["directory"]) / f"{run['module'] or run['script']}.py"
        for caller in system_python_callers(root)
        for run in SYSTEM_PYTHON_RUN.finditer(caller.read_text(encoding="utf-8"))
    ]
    reached: set[Path] = set()
    while pending:
        path = pending.pop()
        if path not in reached:
            reached.add(path)
            pending.extend(
                found
                for module in imported_modules(path)
                if (found := local_module(root, module, path)) is not None
            )
    return {path.relative_to(root).as_posix() for path in reached}


def test_the_python_312_target_list_is_exactly_what_a_system_python_runs() -> None:
    targets = python_312_targets()
    run = system_python_files()

    assert (sorted(run - targets), sorted(targets - run)) == ([], []), (
        "(missing a py312 target, py312 target that no system Python runs)"
    )


def test_the_system_python_derivation_follows_every_call_form_and_import(
    tmp_path: Path,
) -> None:
    files = {
        "deploy/install.sh": "python3 -m scripts.c\n",
        "deploy/systemd/unit.service": "ExecStart=/usr/bin/python3 /opt/x/deploy/g.py sync\n",
        "docs/DEPLOYMENT.md": "Run `/usr/bin/python3 /opt/x/deploy/d.py host.json`.\n",
        "deploy/d.py": "from deploy import (\n    a,\n)\nimport deploy.b\n",
        "deploy/a.py": "",
        "deploy/b.py": "import json\n",
        "scripts/c.py": "try:\n    from scripts import e\nexcept ImportError:\n    import e\n",
        "scripts/e.py": "",
        "scripts/unused.py": "",
        "deploy/f.py": "",
        "deploy/g.py": "",
        "infra/terraform/templates/startup.sh.tftpl": "python3 /opt/x/deploy/f.py\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    (tmp_path / "infra" / "terraform" / "templates" / "modules").mkdir()

    assert system_python_files(tmp_path) == {
        "deploy/a.py",
        "deploy/b.py",
        "deploy/d.py",
        "deploy/f.py",
        "deploy/g.py",
        "scripts/c.py",
        "scripts/e.py",
    }


@pytest.mark.parametrize("path", sorted(python_312_targets()))
def test_files_a_system_python_runs_accept_ubuntu_python_312_syntax(path: str) -> None:
    source = ROOT / path
    ast.parse(source.read_text(encoding="utf-8"), filename=str(source), feature_version=(3, 12))


@pytest.mark.parametrize(
    "helper",
    [
        "bootstrap_database.py",
        "backup.py",
        "content_sync.py",
        "operations_events.py",
        "rehearsal.py",
        "release_state.py",
        "reset_database.py",
    ],
)
def test_smoke_helpers_run_without_application_dependencies_or_project_working_directory(
    tmp_path: Path,
    helper: str,
) -> None:
    result = subprocess.run(  # noqa: S603 -- The interpreter and helper path are repository controlled.
        [sys.executable, "-I", "-S", str(ROOT / "deploy" / helper), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "usage:" in result.stdout
    assert result.stderr == ""


def test_the_installers_recovery_reader_runs_as_a_host_script(tmp_path: Path) -> None:
    config = tmp_path / "host.json"
    config.write_text('{"backup_bucket": "pyracast-backups", "runtime_secret_version": "1"}')
    result = subprocess.run(  # noqa: S603 -- The interpreter and helper path are repository controlled.
        [
            sys.executable,
            "-I",
            "-S",
            str(ROOT / "deploy/release_recovery.py"),
            str(config),
            "advice",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "run neither abort nor restore" in result.stdout
    assert result.stderr == ""
