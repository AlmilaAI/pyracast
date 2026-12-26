import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

from scripts import check
from scripts.check_stages import run_command
from scripts.check_web import web_static_stages
from tests.support.locked_scripts import run_web_check_script


@pytest.fixture(autouse=True)
def local_gate_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("PYRACAST_WEB_DEPENDENCIES", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def record_commands(
    monkeypatch: pytest.MonkeyPatch, physical_cores: int | None, logical_cores: int
) -> list[dict[str, str]]:
    environments: list[dict[str, str]] = []

    def record(
        command: Sequence[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        environments.append(env)
        return subprocess.CompletedProcess(command, 0)

    def cpu_count(logical: bool = True) -> int | None:
        return logical_cores if logical else physical_cores

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(psutil, "cpu_count", cpu_count)
    monkeypatch.setattr(os, "cpu_count", lambda: logical_cores)
    monkeypatch.setattr(check, "finish_shard", lambda output: None)
    return environments


@pytest.mark.parametrize("shard", [False, True], ids=["full", "shard"])
@pytest.mark.parametrize(
    ("physical_cores", "logical_cores", "explicit", "expected"),
    [
        (12, 16, None, "6"),
        (4, 8, None, "4"),
        (None, 2, None, "2"),
        (12, 16, "3", "3"),
    ],
)
def test_gate_caps_unset_xdist_workers_and_keeps_an_explicit_value(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    physical_cores: int | None,
    logical_cores: int,
    explicit: str | None,
    expected: str,
    shard: bool,
) -> None:
    environments = record_commands(monkeypatch, physical_cores, logical_cores)
    if explicit is None:
        monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", explicit)
    argv = ["--shard", "1/2", "--shard-output", str(tmp_path / "shard")] if shard else []

    assert check.main(argv) == 0

    assert environments
    assert {env.get("PYTEST_XDIST_AUTO_NUM_WORKERS") for env in environments} == {expected}
    assert f"pytest-xdist workers: {expected}" in capsys.readouterr().out


@pytest.mark.parametrize("explicit", ["auto", "four", "2.5"])
def test_gate_rejects_a_worker_count_that_xdist_would_ignore(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], explicit: str
) -> None:
    environments = record_commands(monkeypatch, 12, 16)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", explicit)

    assert check.main([]) == 2

    assert environments == []
    assert f"PYTEST_XDIST_AUTO_NUM_WORKERS must be an integer, got {explicit!r}" in (
        capsys.readouterr().err
    )


def record_runs(monkeypatch: pytest.MonkeyPatch, npm: str | None) -> list[list[str]]:
    commands: list[list[str]] = []

    def record(command: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(check, "web_npm", lambda root: npm)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    return commands


def test_web_stages_report_an_explicit_skip_without_node_modules(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = record_runs(monkeypatch, None)

    assert check.main([]) == 0

    assert not any("generate_api_schema.py" in " ".join(command) for command in commands)
    assert not any(command[0] == "npm" for command in commands)
    output = capsys.readouterr().out
    assert output.count("SKIPPED web:") == 1
    assert "npm --prefix web ci --ignore-scripts" in output


def test_static_only_runs_every_check_except_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = record_runs(monkeypatch, "npm")
    assert check.main([]) == 0
    full_run = list(commands)
    commands.clear()

    assert check.main(["--static-only"]) == 0

    assert full_run[-1][1:3] == ["-m", "pytest"]
    assert full_run[-2][1:] == ["scripts/translations.py"]
    assert commands == full_run[:-2]


def test_the_web_static_checks_left_out_are_those_of_their_own_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands = record_runs(monkeypatch, "npm")
    assert check.main(["--static-only"]) == 0
    whole = list(commands)
    commands.clear()

    assert check.main(["--static-only", "--without-web-static"]) == 0

    assert any("generate_api_schema.py" in " ".join(command) for command in commands)
    left_out = [command for command in whole if command not in commands]
    assert left_out == [stage.command for stage in web_static_stages("npm")]
    assert len(whole) == len(commands) + len(left_out)


def test_each_checkout_type_checks_with_its_own_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    environments = record_commands(monkeypatch, 4, 8)
    monkeypatch.setenv("MYPY_CACHE_DIR", "/shared/cache")

    check.main(["--static-only"])

    root = Path(check.__file__).resolve().parents[1]
    assert {env["MYPY_CACHE_DIR"] for env in environments} == {str(root / ".mypy_cache")}


def test_tests_only_compiles_the_catalogs_and_runs_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = record_runs(monkeypatch, "npm")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("PYRACAST_WEB_DEPENDENCIES", "failure")

    assert check.main(["--tests-only"]) == 0

    assert len(commands) == 2
    assert commands[0][1:] == ["scripts/translations.py"]
    assert commands[1][1:3] == ["-m", "pytest"]


@pytest.mark.parametrize("mode", ["full", "tests-only", "shard"])
def test_every_pytest_run_compiles_the_catalogs_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    commands = record_runs(monkeypatch, None)
    monkeypatch.setattr(check, "finish_shard", lambda output: None)
    argv = {
        "full": [],
        "tests-only": ["--tests-only"],
        "shard": ["--shard", "1/4", "--shard-output", str(tmp_path / "shard")],
    }[mode]

    assert check.main(argv) == 0

    assert commands[-2][1:] == ["scripts/translations.py"]
    assert commands[-1][1:3] == ["-m", "pytest"]
    assert [command[1:] for command in commands].count(["scripts/translations.py"]) == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["--", "-k", "shard and not real", "tests/test_quality_gate.py"],
        ["--tests-only", "--", "-k", "shard and not real", "tests/test_quality_gate.py"],
    ],
    ids=["full", "tests-only"],
)
def test_arguments_after_a_double_dash_reach_pytest(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    commands = record_runs(monkeypatch, None)

    assert check.main(argv) == 0

    assert commands[-1][1:3] == ["-m", "pytest"]
    assert commands[-1][-3:] == ["-k", "shard and not real", "tests/test_quality_gate.py"]
    assert all("tests/test_quality_gate.py" not in command for command in commands[:-1])


def test_shard_runs_receive_pytest_arguments_after_a_double_dash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = record_runs(monkeypatch, None)
    monkeypatch.setattr(check, "finish_shard", lambda output: None)

    argv = ["--shard", "1/2", "--shard-output", str(tmp_path / "shard"), "--", "-x"]
    assert check.main(argv) == 0

    assert commands[-1][-1] == "-x"
    assert "scripts.pytest_shard" in commands[-1]


@pytest.mark.parametrize(
    "argv",
    [
        ["--static-only", "--tests-only"],
        ["--without-web-static"],
        ["--static-only", "--", "-x"],
        ["--static-only", "--shard", "1/2", "--shard-output", "out"],
        ["--tests-only", "--combine-shards", "one"],
        ["--static-only", "--combine-shards", "one"],
        ["--combine-shards", "one", "--", "-x"],
    ],
)
def test_gate_rejects_contradictory_modes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    commands = record_runs(monkeypatch, "npm")

    with pytest.raises(SystemExit) as raised:
        check.main(argv)

    assert raised.value.code == 2
    assert commands == []
    assert "error:" in capsys.readouterr().err


def test_gate_reports_the_duration_of_every_stage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = record_runs(monkeypatch, "npm")

    assert check.main([]) == 0

    timings = re.findall(r"^Finished (.+) in \d+\.\ds$", capsys.readouterr().out, re.MULTILINE)
    assert len(timings) == len(commands)
    assert len(set(timings)) == len(timings)
    assert {"django check", "API schema", "web formatting", "web ESLint", "pytest"} <= set(timings)


CONSOLE_ESLINT = (
    "eslint",
    "--config",
    "web/eslint/console-scripts.config.mjs",
    "src/pyracast/regions/static/pyracast",
)


def record_stage_runs(
    monkeypatch: pytest.MonkeyPatch,
    failures: dict[tuple[str, ...], int | OSError],
) -> list[tuple[tuple[str, ...], Path]]:
    commands: list[tuple[tuple[str, ...], Path]] = []

    def record(
        command: Sequence[str], *, cwd: Path, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        parts = tuple(command)
        commands.append((parts, cwd))
        result = next((code for argv, code in failures.items() if parts[-len(argv) :] == argv), 0)
        if isinstance(result, OSError):
            raise result
        return subprocess.CompletedProcess(command, result)

    monkeypatch.setattr(subprocess, "run", record)
    return commands


def test_gate_reports_independent_failures_and_runs_every_eligible_stage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    root = Path(check.__file__).resolve().parents[1]
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    commands = record_stage_runs(
        monkeypatch,
        {
            ("ruff", "format", "--check", "."): 3,
            CONSOLE_ESLINT: 4,
            ("run", "build"): 5,
        },
    )
    monkeypatch.setattr(check, "web_npm", lambda root: "npm")

    assert check.main([]) == 3

    python_commands = [parts[1:] for parts, cwd in commands if cwd == root and parts[0] != "npm"]
    assert python_commands.count(("scripts/generate_api_schema.py", "--check")) == 1
    assert ("-m", "mypy") in python_commands
    assert ("scripts/translations.py", "--check") in python_commands
    assert ("-m", "django", "check", "--settings=pyracast.settings") in python_commands
    assert any(parts[2:3] == ("makemigrations",) for parts in python_commands)
    assert commands[-2][0][1:] == ("scripts/translations.py",)
    assert commands[-1][0][1:3] == ("-m", "pytest")
    web_commands = [(parts, cwd) for parts, cwd in commands if parts[0] == "npm"]
    expected = [
        (("run", "format:check"), root / "web"),
        (("eslint", "."), root / "web"),
        (CONSOLE_ESLINT, root),
        (("next", "typegen"), root / "web"),
        (("tsc", "--noEmit"), root / "web"),
        (("run", "knip"), root / "web"),
        (("run", "test:content"), root / "web"),
        (("run", "build"), root / "web"),
    ]
    assert len(web_commands) == len(expected)
    for (parts, cwd), (argv, directory) in zip(web_commands, expected, strict=True):
        assert parts[-len(argv) :] == argv
        assert cwd == directory
    output = capsys.readouterr().out
    assert len(re.findall(r"^(?:Finished|Failed) .+ in \d+\.\ds", output, re.M)) == len(commands)
    assert "Failed stages: ruff format, console ESLint, web build" in output
    assert "Not run: needs web build" in output
    contents = summary.read_text(encoding="utf-8")
    assert "Failed stages: ruff format, console ESLint, web build" in contents
    assert "Not run: needs web build" in contents


@pytest.mark.parametrize(
    "failure", [7, PermissionError("cannot start Next")], ids=["exit", "start"]
)
def test_gate_blocks_type_check_without_generated_types(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: int | OSError,
) -> None:
    commands = record_stage_runs(monkeypatch, {("next", "typegen"): failure})
    monkeypatch.setattr(check, "web_npm", lambda root: "npm")

    assert check.main(["--static-only"]) != 0

    observed = [parts[-2:] for parts, _ in commands]
    assert ("next", "typegen") in observed
    assert ("tsc", "--noEmit") not in observed
    assert ("run", "knip") in observed
    assert ("run", "build") in observed
    assert ("run", "budget") in observed
    output = capsys.readouterr()
    assert "Failed stages: Next type generation" in output.out
    assert "Not run: needs Next type generation" in output.out
    if isinstance(failure, OSError):
        assert "cannot start Next" in output.out + output.err


def test_web_stages_run_only_with_installed_dependencies_and_npm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")
    assert check.web_npm(tmp_path) is None

    (tmp_path / "web" / "node_modules").mkdir(parents=True)
    assert check.web_npm(tmp_path) == "/bin/npm"

    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(FileNotFoundError, match="npm is missing"):
        check.web_npm(tmp_path)


def test_gate_fails_when_web_dependencies_exist_without_npm(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = record_runs(monkeypatch, None)

    def missing_npm(root: Path) -> str:
        raise FileNotFoundError("web/node_modules exists but npm is missing from PATH")

    monkeypatch.setattr(check, "web_npm", missing_npm)

    assert check.main(["--static-only"]) == 2

    output = capsys.readouterr()
    assert any(command[1:] == ["-m", "mypy"] for command in commands)
    assert not any("scripts/generate_api_schema.py" in command for command in commands)
    assert "npm is missing" in output.out + output.err


@pytest.mark.parametrize(
    ("outcome", "modules", "npm"),
    [
        ("failure", True, "npm"),
        ("skipped", True, "npm"),
        ("cancelled", True, "npm"),
        (None, True, "npm"),
        ("unknown", True, "npm"),
        ("success", False, "npm"),
        ("success", True, None),
        ("success", True, "npm"),
    ],
)
def test_hosted_gate_requires_install_success_and_usable_web_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    outcome: str | None,
    modules: bool,
    npm: str | None,
) -> None:
    monkeypatch.setattr(check, "__file__", str(tmp_path / "scripts/check.py"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if outcome is not None:
        monkeypatch.setenv("PYRACAST_WEB_DEPENDENCIES", outcome)
    if modules:
        (tmp_path / "web/node_modules").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[tool.coverage.report]\nfail_under = 100\n")
    monkeypatch.setattr(shutil, "which", lambda name: npm if name == "npm" else None)
    commands = record_stage_runs(monkeypatch, {})

    result = check.main(["--static-only"])

    assert any(parts[1:] == ("-m", "mypy") for parts, _ in commands)
    schema = [parts for parts, _ in commands if "scripts/generate_api_schema.py" in parts]
    web = [parts for parts, _ in commands if parts[0] == "npm"]
    output = capsys.readouterr().out
    if outcome == "success" and modules and npm:
        assert result == 0
        assert len(schema) == 1
        assert len(web) == 9
    else:
        assert result != 0
        assert not schema
        assert not web
        for stage in (
            "API schema",
            "web formatting",
            "web ESLint",
            "console ESLint",
            "Next type generation",
            "web TypeScript",
            "web Knip",
            "content tool tests",
            "web build",
            "web bundle budget",
        ):
            assert any(stage in line and "Not run: needs" in line for line in output.splitlines())
        assert "SKIPPED web:" not in output


@pytest.mark.parametrize(
    ("script", "suite", "suite_exit", "lint_exit", "arguments"),
    [
        ("check:static", None, 0, 0, ()),
        ("check", "test", 0, 4, ()),
        ("check", "test", 0, 0, ("--grep", "creates a workspace")),
        ("check:coverage", "test:coverage", 5, 4, ("--shard=1/2",)),
        ("check:coverage", "test:coverage", 5, 0, ()),
    ],
    ids=[
        "static",
        "test-after-lint",
        "test-with-selection",
        "coverage-after-lint",
        "coverage-failure",
    ],
)
def test_local_npm_check_runs_its_selected_checks_and_keeps_the_first_exit(
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    suite: str | None,
    suite_exit: int,
    lint_exit: int,
    arguments: tuple[str, ...],
) -> None:
    suite_command: tuple[str, ...] = ()
    failures: dict[tuple[str, ...], int | OSError] = {("eslint", "."): lint_exit}
    if suite is not None:
        suite_command = ("run", suite, "--", *arguments) if arguments else ("run", suite)
        failures[suite_command] = suite_exit
    commands = record_stage_runs(monkeypatch, failures)
    monkeypatch.setattr(shutil, "which", lambda name: "npm" if name == "npm" else None)
    with pytest.raises(SystemExit) as result:
        run_web_check_script(monkeypatch, script, arguments)

    assert result.value.code == (lint_exit or suite_exit)
    observed = [parts[-2:] for parts, _ in commands]
    assert ("run", "format:check") in observed
    assert ("eslint", ".") in observed
    assert ("next", "typegen") in observed
    assert ("tsc", "--noEmit") in observed
    assert ("run", "budget") in observed
    suites = [
        parts[1:]
        for parts, _ in commands
        if parts[1:3] in (("run", "test"), ("run", "test:coverage"))
    ]
    assert suites == ([suite_command] if suite_command else [])


@pytest.mark.parametrize("typegen_exit", [0, 7], ids=["clean", "typegen-fails"])
def test_local_typecheck_runs_only_type_generation_and_its_consumer(
    monkeypatch: pytest.MonkeyPatch, typegen_exit: int
) -> None:
    commands = record_stage_runs(monkeypatch, {("next", "typegen"): typegen_exit})
    monkeypatch.setattr(shutil, "which", lambda name: "npm" if name == "npm" else None)

    with pytest.raises(SystemExit) as result:
        run_web_check_script(monkeypatch, "typecheck")

    assert result.value.code == typegen_exit
    assert [parts[-2:] for parts, _ in commands] == [
        ("next", "typegen"),
        *([] if typegen_exit else [("tsc", "--noEmit")]),
    ]


@pytest.mark.parametrize(
    ("arguments", "npm", "message"),
    [
        (("--grep", "creates a workspace"), "npm", "Only test modes take extra arguments"),
        ((), None, "npm is missing from PATH"),
    ],
    ids=["suite-arguments", "missing-npm"],
)
def test_local_static_entrypoint_rejects_invalid_inputs_before_starting_checks(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: tuple[str, ...],
    npm: str | None,
    message: str,
) -> None:
    commands = record_stage_runs(monkeypatch, {})
    monkeypatch.setattr(shutil, "which", lambda name: npm if name == "npm" else None)

    with pytest.raises(SystemExit) as result:
        run_web_check_script(monkeypatch, "check:static", arguments)

    assert result.value.code == 2
    assert commands == []
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("failing", "collections", "code", "manifest"),
    [
        (("scripts/translations.py",), [], 5, False),
        (("-m", "pytest"), [{"selected": ["a"]}, {"selected": ["a"]}], 5, True),
        ((), [{"selected": ["a"]}, {"selected": ["b"]}], 2, False),
    ],
    ids=["catalogs failed", "pytest failed after collecting", "workers disagree"],
)
def test_a_shard_is_finished_whenever_its_workers_collected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failing: tuple[str, ...],
    collections: list[dict[str, list[str]]],
    code: int,
    manifest: bool,
) -> None:
    commands: list[tuple[str, ...]] = []

    def record(
        argv: Sequence[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        observed = ("-m", "pytest") if argv[1:3] == ["-m", "pytest"] else tuple(argv[1:])
        commands.append(observed)
        if observed == ("-m", "pytest"):
            output = Path(env["PYRACAST_TEST_SHARD_OUTPUT"])
            for worker, collection in enumerate(collections):
                (output / f"collection-gw{worker}.json").write_text(
                    json.dumps(collection), encoding="utf-8"
                )
        return subprocess.CompletedProcess(argv, 5 if observed == failing else 0)

    monkeypatch.setattr(subprocess, "run", record)
    shard = tmp_path / "shard"

    assert check.main(["--tests-only", "--shard", "1/2", "--shard-output", str(shard)]) == code

    assert commands[0] == ("scripts/translations.py",)
    assert (("-m", "pytest") in commands) is (failing != ("scripts/translations.py",))
    assert (shard / "manifest.json").exists() is manifest
    disagreement = "Python part not finished: Test workers did not collect the same shard"
    assert (disagreement in capsys.readouterr().err) is (code == 2)


def test_changed_coverage_requires_a_test_selection(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        check.main(["--changed-coverage"])

    assert stopped.value.code == 2
    assert "--changed-coverage requires pytest arguments after --" in capsys.readouterr().err


def test_changed_coverage_refuses_a_git_option_as_a_base(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = Mock(side_effect=ValueError("Unexpected subprocess call"))
    monkeypatch.setattr(check, "run_command", command)

    result = check.main(
        ["--changed-coverage", "--base=--output=x", "--", "-n", "0", "tests/test_quality_gate.py"]
    )

    assert result == 2
    assert "The base must be a Git ref" in capsys.readouterr().err
    command.assert_not_called()


def git_for_coverage(root: Path, *args: str) -> None:
    result = run_command(
        ["git", "-c", "user.name=Coverage", "-c", "user.email=coverage@example.invalid", *args],
        root,
        os.environ.copy(),
        capture=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "case", ["unexecuted", "no changes", "explicit base", "Git failure", "line-only coverage"]
)
def test_changed_coverage_checks_the_actual_diff_and_coverage_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    case: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(check, "__file__", str(tmp_path / "scripts/check.py"))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    for name in tuple(os.environ):
        if name.startswith(("COV_CORE_", "COVERAGE_")):
            monkeypatch.delenv(name)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/translations.py").write_text("", encoding="utf-8")
    (tmp_path / "src/namespace").mkdir(parents=True)
    (tmp_path / "src/namespace/executed.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "test_sample.py").write_text(
        "from pathlib import Path\nfrom runpy import run_path\ndef test_sample():\n"
        "    source = Path(__file__).parent / 'src/namespace/executed.py'\n"
        "    assert run_path(str(source))['value'] in {1, 20}\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest]\n"
        'addopts = ["-p", "xdist.plugin", "-p", "pytest_cov", "--cov", "--cov-report=xml"]\n'
        '[tool.coverage.run]\nbranch = true\nrelative_files = true\nsource = ["src"]\n'
        "[tool.coverage.report]\nfail_under = 100\n",
        encoding="utf-8",
    )
    git_for_coverage(tmp_path, "init")
    git_for_coverage(tmp_path, "add", ".")
    git_for_coverage(tmp_path, "commit", "-m", "Add coverage sample")
    git_for_coverage(tmp_path, "branch", "sample-base")
    if case != "Git failure":
        git_for_coverage(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    if case in {"unexecuted", "explicit base"}:
        (tmp_path / "src/namespace/executed.py").write_text("value = 20\n", encoding="utf-8")
    if case == "unexecuted":
        (tmp_path / "src/namespace/unexecuted.py").write_text("value = 2\n", encoding="utf-8")
    if case == "explicit base":
        git_for_coverage(tmp_path, "update-ref", "-d", "refs/remotes/origin/main")
    base = ["--base", "sample-base"] if case == "explicit base" else []
    coverage_args = []
    if case == "line-only coverage":
        (tmp_path / "src/namespace/executed.py").write_text(
            "def sample(enabled):\n    value = 1\n    if enabled:\n"
            "        value = 20\n    return value\n\nvalue = sample(True)\n",
            encoding="utf-8",
        )
        (tmp_path / "line-only.ini").write_text(
            "[run]\nbranch = false\nrelative_files = true\nsource = src\n",
            encoding="utf-8",
        )
        coverage_args = ["--cov-config=line-only.ini"]

    result = check.main(
        ["--changed-coverage", *base, "--", "-n", "0", *coverage_args, "test_sample.py"]
    )
    captured = capfd.readouterr()
    assert not (tmp_path / "coverage.xml").exists()
    if case == "unexecuted":
        assert result == 1
        assert "unexecuted.py: 0%" in captured.out
        assert re.search(r"^TOTAL\s+2\s+1\s+0\s+0\s+50%", captured.out, re.M)
    elif case == "Git failure":
        assert result == 2
        assert "Could not determine changed Python files" in captured.err
    elif case == "line-only coverage":
        assert result != 0, captured.out + captured.err
        assert "Changed coverage requires branch coverage data" in captured.err
    else:
        assert result == 0, captured.out + captured.err
        expected = "No changed Python files" if case == "no changes" else "100%"
        assert expected in captured.out
        assert "pytest-xdist workers:" in captured.out


def test_changed_coverage_refuses_a_nonexistent_test_selection(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as stopped:
        check.main(["--changed-coverage", "--", "-n", "0", "tests/nonexistent.py"])
    assert stopped.value.code == 2
    assert "naming a test path" in capsys.readouterr().err
