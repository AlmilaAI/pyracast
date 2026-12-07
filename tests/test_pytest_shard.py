import json
import os
import re
import subprocess
import sys
from html import unescape
from pathlib import Path
from typing import Literal
from unittest.mock import Mock

import pytest
from coverage import CoverageData

from scripts import check
from scripts.check_stages import run_command
from scripts.ci_summary import plain_text
from scripts.pytest_shard import (
    DURATIONS,
    finish_shard,
    parse_shard,
    part_coverage,
    pytest_configure,
    read_manifest,
    run_identity,
    selected_nodes,
    validate_shards,
)


@pytest.fixture(autouse=True)
def isolate_step_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def test_coverage_xml_resolves_each_package_initializer_to_one_source(tmp_path: Path) -> None:
    configuration = Path(__file__).resolve().parents[1] / "pyproject.toml"
    files = ["src/pyracast/__init__.py", "deploy/__init__.py"]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.write_text("ready = True\n", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os\nfrom coverage import Coverage\n"
            "measurement = Coverage(config_file=os.environ['PYRACAST_COVERAGE_CONFIG'], "
            "data_file=None)\n"
            "data = measurement.get_data()\n"
            "try:\n"
            "    data.add_lines({'src/pyracast/__init__.py': {1}, 'deploy/__init__.py': {1}})\n"
            "    measurement.xml_report(outfile='coverage.xml')\n"
            "finally:\n"
            "    data.close(force=True)\n",
        ],
        cwd=tmp_path,
        env=os.environ | {"PYRACAST_COVERAGE_CONFIG": str(configuration)},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    xml = (tmp_path / "coverage.xml").read_text(encoding="utf-8")
    filenames = re.findall(r'filename="([^"]+)"', xml)
    roots = [tmp_path / unescape(source) for source in re.findall(r"<source>([^<]+)</source>", xml)]
    resolved = [
        {(root / name).resolve() for root in roots if (root / name).is_file()} for name in filenames
    ]
    assert len(filenames) == len(files)
    assert all(len(paths) == 1 for paths in resolved)
    assert set.union(*resolved) == {(tmp_path / name).resolve() for name in files}


@pytest.mark.parametrize("value", ["0/2", "3/2", "1/1", "one/two", "1/2/3"])
def test_invalid_shard_configuration_is_rejected(value: str) -> None:
    with pytest.raises(ValueError, match=r"shard|literal|unpack"):
        parse_shard(value)


def test_partition_is_complete_deterministic_and_keeps_modules_together(tmp_path: Path) -> None:
    nodes = [f"tests/{file}.py::test_{index}" for file in "abcd" for index in range(3)]
    durations = tmp_path / DURATIONS
    first = selected_nodes(nodes, 1, 2, durations=durations)
    second = selected_nodes(list(reversed(nodes)), 2, 2, durations=durations)
    assert not set(first) & set(second)
    assert sorted(first + second) == sorted(nodes)
    assert first == selected_nodes(list(reversed(nodes)), 1, 2, durations=durations)
    assert len(first) == len(second)
    for file in "abcd":
        assert (
            sum(
                any(node.startswith(f"tests/{file}.py::") for node in shard)
                for shard in (first, second)
            )
            == 1
        )


def test_tracked_durations_contain_only_module_weights() -> None:
    root = Path(__file__).resolve().parents[1]
    durations = read_manifest(root / DURATIONS)

    assert durations
    assert all(name.startswith("tests/") and name.endswith(".py") for name in durations)
    assert all(type(seconds) in {int, float} for seconds in durations.values())


def test_shard_inventory_excludes_browser_modules(tmp_path: Path) -> None:
    project = Path(__file__).resolve().parents[1]
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = browser\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n"
        "    for item in items:\n"
        '        if item.path.stem == "test_browser":\n'
        '            item.add_marker("browser")\n',
        encoding="utf-8",
    )
    for name in ("alpha", "beta", "browser"):
        (tmp_path / f"test_{name}.py").write_text("def test_example(): pass\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "scripts.pytest_shard",
            "-m",
            "not browser",
            "-q",
        ],
        cwd=tmp_path,
        env=os.environ
        | {
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "PYTHONPATH": str(project),
            "PYRACAST_TEST_SHARD": "1/2",
            "PYRACAST_TEST_SHARD_OUTPUT": str(tmp_path),
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    finish_shard(tmp_path)
    assert read_manifest(tmp_path / "manifest.json")["collected"] == [
        "test_alpha.py::test_example",
        "test_beta.py::test_example",
    ]


def test_partition_balances_file_durations_and_estimates_unmeasured_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    DURATIONS.parent.mkdir(parents=True)
    durations = {"tests/a.py": 90, "tests/b.py": 55, "tests/c.py": 35, "tests/d.py": 20}
    DURATIONS.write_text(json.dumps(durations), encoding="utf-8")
    nodes = [f"tests/{file}.py::test_{index}" for file in "abcd" for index in range(2)]
    nodes += [f"tests/e.py::test_{index}" for index in range(4)]

    parts = [selected_nodes(nodes, index, 2) for index in (1, 2)]

    assert sorted(parts[0] + parts[1]) == nodes
    assert parts == [selected_nodes(nodes[::-1], index, 2) for index in (1, 2)]
    files = [{node.split("::", 1)[0] for node in part} for part in parts]
    assert files == [{"tests/c.py", "tests/d.py", "tests/e.py"}, {"tests/a.py", "tests/b.py"}]
    estimate = 4 * sum(durations.values()) / 8
    loads = [sum(durations.get(file, estimate) for file in part) for part in files]
    assert loads == [155, 145]
    assert abs(loads[0] - loads[1]) <= max(*durations.values(), estimate)


def write_shard(root: Path, index: int, nodes: list[str]) -> Path:
    output = root / f"python-part-{index}"
    output.mkdir()
    manifest = {
        "index": index,
        "count": 2,
        "identity": run_identity(),
        "collected": nodes,
        "selected": selected_nodes(nodes, index, 2, durations=root / DURATIONS),
    }
    (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (output / "results.json").write_text(
        json.dumps(
            {
                node: {"outcome": "passed", "reason": None, "seconds": 1.0}
                for node in selected_nodes(nodes, index, 2, durations=root / DURATIONS)
            }
        ),
        encoding="utf-8",
    )
    data = CoverageData(basename=str(output / "coverage.dat"))
    data.add_arcs({"sample.py": [(-1, 1), (1, -1)]})
    data.write()
    data.close(force=True)
    return output


def test_combining_checks_each_executed_test_against_its_selection(tmp_path: Path) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    passed = {"outcome": "passed", "reason": None, "seconds": 1.0}
    skipped = {"outcome": "skipped", "reason": "environment unavailable", "seconds": 0.1}
    (outputs[0] / "results.json").write_text(json.dumps({nodes[0]: passed}), encoding="utf-8")
    second = outputs[1] / "results.json"
    second.write_text(json.dumps({nodes[1]: skipped}), encoding="utf-8")

    assert validate_shards(outputs, durations=tmp_path / DURATIONS).files == [
        output / "coverage.dat" for output in outputs
    ]


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "foreign", "failed", "errored", "missing results"]
)
def test_combining_rejects_an_incomplete_or_unsuccessful_execution(
    tmp_path: Path, defect: str
) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    passed = {"outcome": "passed", "reason": None, "seconds": 1.0}
    (outputs[0] / "results.json").write_text(json.dumps({nodes[0]: passed}), encoding="utf-8")
    results = {
        "missing": {},
        "duplicate": {nodes[0]: passed, nodes[1]: passed},
        "foreign": {"tests/c.py::test_foreign": passed},
        "failed": {nodes[1]: {"outcome": "failed", "reason": None}},
        "errored": {nodes[1]: {"outcome": "error", "reason": None}},
    }
    path = outputs[1] / "results.json"
    if defect == "missing results":
        path.unlink()
        with pytest.raises(FileNotFoundError, match=r"results\.json"):
            validate_shards(outputs, durations=tmp_path / DURATIONS)
    else:
        path.write_text(json.dumps(results[defect]), encoding="utf-8")
        expected = {
            "missing": "Not run:.*test_second",
            "duplicate": "Run twice:.*test_first",
            "foreign": "Unexpected:.*test_foreign",
            "failed": "unsuccessful test execution",
            "errored": "unsuccessful test execution",
        }
        with pytest.raises(ValueError, match=expected[defect]):
            validate_shards(outputs, durations=tmp_path / DURATIONS)


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "overlap", "inventory", "identity", "run", "coverage"]
)
def test_aggregate_rejects_incomplete_or_unrelated_shards(tmp_path: Path, defect: str) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    manifest = read_manifest(outputs[1] / "manifest.json")
    if defect == "missing":
        outputs.pop()
    elif defect == "duplicate":
        outputs[1] = outputs[0]
    elif defect == "overlap":
        manifest["selected"] = nodes
    elif defect == "inventory":
        manifest["collected"] = ["tests/c.py::test_unexpected"]
    elif defect == "identity":
        manifest["identity"] = {**run_identity(), "sha": "another-commit"}
    elif defect == "run":
        manifest["identity"] = {**run_identity(), "run_id": "another-run"}
    else:
        (outputs[1] / "coverage.dat").unlink()
    if defect not in {"missing", "duplicate"}:
        (outputs[1] / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=r"shard|inventory"):
        validate_shards(outputs, durations=tmp_path / DURATIONS)


def test_shards_from_different_attempts_of_one_run_combine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("GITHUB_RUN_ID", "7001")
    outputs = []
    for index, attempt in ((1, "1"), (2, "2")):
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", attempt)
        outputs.append(write_shard(tmp_path, index, nodes))

    assert validate_shards(outputs, durations=tmp_path / DURATIONS).files == [
        output / "coverage.dat" for output in outputs
    ]


@pytest.mark.parametrize(
    "defect",
    [
        "missing part",
        "missing coverage",
        "different inventory",
        "malformed",
        "mismatch",
        "failed collection",
        "failed combination",
        "failed floor",
        None,
    ],
)
def test_downloaded_shards_require_complete_independently_collected_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    defect: str | None,
) -> None:
    nodes = ["tests/a.py::test_first", "tests/a.py::test_other", "tests/b.py::test_second"]
    parts = tmp_path / "parts"
    parts.mkdir()
    first, second = (write_shard(parts, index, nodes) for index in (1, 2))
    monkeypatch.setattr(check, "__file__", str(tmp_path / "scripts/check.py"))
    (tmp_path / "pyproject.toml").write_text("[tool.coverage.report]\nfail_under = 100\n")
    (first / "results.json").write_text(
        json.dumps(
            {
                nodes[0]: {"outcome": "passed", "reason": None, "seconds": 0.1234},
                nodes[1]: {"outcome": "skipped", "reason": "fixture", "seconds": 0.2345},
            }
        ),
        encoding="utf-8",
    )
    expected = [*nodes, "tests/c.py::test_third"] if defect == "different inventory" else nodes
    if defect == "missing part":
        second.rename(tmp_path / "undelivered")
    elif defect == "missing coverage":
        (second / "coverage.dat").unlink()
    elif defect == "malformed":
        second.rename(parts / "python-part-2-1")
    elif defect == "mismatch":
        second.rename(parts / "python-part-3")
    commands: list[list[str]] = []

    def record(
        command: list[str], *, cwd: Path, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert cwd == tmp_path
        commands.append(command)
        if "--collect-only" in command:
            path = env["PYRACAST_TEST_INVENTORY"]
            Path(path).write_text(json.dumps(expected), encoding="utf-8")
        failure = {
            "failed collection": "--collect-only",
            "failed combination": "combine",
            "failed floor": "report",
        }.get(defect or "")
        return subprocess.CompletedProcess(command, 2 if failure in command else 0)

    monkeypatch.setattr(subprocess, "run", record)
    code = check.main(["--combine-shards", str(parts)])

    if defect is None:
        assert code == 0
        assert "--collect-only" in commands[1]
        assert "--no-cov" in commands[1]
        assert commands[2][-2:] == [str(first / "coverage.dat"), str(second / "coverage.dat")]
        assert set(read_manifest(tmp_path / "test-results.json")) == set(nodes)
        assert list(read_manifest(tmp_path / "test-durations.json").items()) == [
            ("tests/a.py", 0.358),
            ("tests/b.py", 1),
        ]
    elif defect in {"failed collection", "failed combination", "failed floor"}:
        assert code == 2
        assert not any("xml" in command for command in commands)
        if defect == "failed collection":
            assert not any("combine" in command for command in commands)
        if defect == "failed combination":
            assert not any("report" in command for command in commands)
        assert not (tmp_path / "test-results.json").exists()
        assert not (tmp_path / "test-durations.json").exists()
    else:
        assert code == 2
        assert not any("combine" in command for command in commands)
        expected_message = {
            "missing part": "part 2",
            "missing coverage": "no coverage data",
            "different inventory": "tests/c.py::test_third",
            "malformed": "Invalid test part artifact",
            "mismatch": "Unexpected identity in Python part 3",
        }[defect]
        assert expected_message in capsys.readouterr().err


def test_workers_with_different_collections_cannot_publish_a_manifest(tmp_path: Path) -> None:
    (tmp_path / "collection-gw0.json").write_text('{"selected": ["a"]}', encoding="utf-8")
    (tmp_path / "collection-gw1.json").write_text('{"selected": ["b"]}', encoding="utf-8")
    with pytest.raises(ValueError, match="same shard"):
        finish_shard(tmp_path)
    assert not (tmp_path / "manifest.json").exists()


@pytest.mark.parametrize(
    ("phases", "outcome", "reason"),
    [
        ([("setup", "failed"), ("teardown", "passed")], "error", None),
        ([("setup", "passed"), ("call", "failed"), ("teardown", "passed")], "failed", None),
        ([("setup", "passed"), ("call", "passed"), ("teardown", "failed")], "error", None),
        ([("setup", "skipped"), ("teardown", "passed")], "skipped", "Skipped: fixture"),
        (
            [("setup", "passed"), ("call", "skipped"), ("teardown", "passed")],
            "skipped",
            "Skipped: fixture",
        ),
        (
            [("setup", "passed"), ("call", "passed"), ("teardown", "skipped")],
            "skipped",
            "Skipped: fixture",
        ),
        ([("setup", "passed"), ("call", "passed"), ("teardown", "passed")], "passed", None),
        ([("setup", "passed"), ("call", "passed")], "awaiting teardown", None),
        (
            [("setup", "passed"), ("call", "passed"), ("teardown", "passed"), ("setup", "passed")],
            "duplicate",
            None,
        ),
    ],
)
def test_recorder_reports_failures_immediately_and_writes_final_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phases: list[
        tuple[Literal["setup", "call", "teardown"], Literal["passed", "failed", "skipped"]]
    ],
    outcome: str,
    reason: str | None,
) -> None:
    monkeypatch.setenv("PYRACAST_TEST_SHARD", "1/2")
    monkeypatch.setenv("PYRACAST_TEST_SHARD_OUTPUT", str(tmp_path))
    manager = pytest.PytestPluginManager()
    pytest_configure(Mock(spec=pytest.Config, pluginmanager=manager))
    node = "tests/test_example.py::test_example"
    location = ("tests/test_example.py", 1, "test_example")
    with pytest.raises(AssertionError, match="Unexpected sample") as failure:
        raise AssertionError("Unexpected sample\nFull comparison details")
    for phase, result in phases:
        crash = (
            failure.getrepr(style="short")
            if phase == "call"
            else "AssertionError: Unexpected sample\nFull comparison details"
        )
        longrepr = (
            crash
            if result == "failed"
            else (*location[:2], "Skipped: fixture")
            if result == "skipped"
            else None
        )
        manager.hook.pytest_runtest_logreport(
            report=pytest.TestReport(
                nodeid=node,
                location=location,
                keywords={},
                outcome=result,
                longrepr=longrepr,
                when=phase,
                sections=[],
                duration=0.25,
                start=0,
                stop=0.25,
                user_properties=[],
            )
        )
        expected = f"Python shard failed [{phase}] {node}: AssertionError: Unexpected sample"
        assert capsys.readouterr().out.strip() == (expected if result == "failed" else "")
    assert not (tmp_path / "results.json").exists()
    manager.hook.pytest_sessionfinish(
        session=Mock(spec=pytest.Session), exitstatus=pytest.ExitCode.OK
    )
    assert read_manifest(tmp_path / "results.json") == {
        node: {"outcome": outcome, "reason": reason, "seconds": 0.25 * len(phases)}
    }


def test_check_script_keeps_its_direct_entrypoint() -> None:
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "scripts/check.py", "--help"],
        cwd=project,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--combine-shards" in result.stdout


@pytest.mark.parametrize("remaining", [180, 0], ids=["pointer-fits", "no-space"])
def test_runner_error_uses_the_log_when_the_step_summary_is_full(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remaining: int,
) -> None:
    summary = tmp_path / "summary.md"
    before = b"\n" * (1024 * 1024 - remaining)
    summary.write_bytes(before)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.delenv("PYRACAST_TEST_SHARD", raising=False)
    manager = pytest.PytestPluginManager()
    pytest_configure(Mock(spec=pytest.Config, pluginmanager=manager))
    node = "tests/e2e/test_worker.py::test_crash"
    error = "Worker crashed: " + "x" * 200
    manager.hook.pytest_runtest_logreport(
        report=Mock(spec=pytest.TestReport, failed=True, when="???", nodeid=node, longrepr=error)
    )
    manager.hook.pytest_sessionfinish(
        session=Mock(spec=pytest.Session), exitstatus=pytest.ExitCode.TESTS_FAILED
    )

    body = summary.read_bytes()
    assert body.startswith(before)
    assert len(body) <= 1024 * 1024
    details = unescape(body[len(before) :].decode("utf-8"))
    if remaining:
        assert "See Browser scenarios details (1 line) in this step's log." in details
    else:
        assert details == ""
    log = unescape(capsys.readouterr().out)
    assert f"Runner error: {node} — {error}" in log
    assert log.count(error) == 2
    assert "Failed tests" not in log + details
    assert "[???]" not in log + details


@pytest.mark.parametrize(
    ("representation", "line"),
    [
        ("\r\n\x1b[31m\x1b[0m\nUnicode sample ç\nLater detail", "Unicode sample ç"),
        (" \n\x1b[31m\x1b[0m\n\t", "See the full pytest report in this step's log."),
    ],
    ids=["first-visible-line", "empty-report"],
)
def test_failure_without_crash_metadata_reports_a_meaningful_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    representation: str,
    line: str,
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.delenv("PYRACAST_TEST_SHARD", raising=False)
    manager = pytest.PytestPluginManager()
    pytest_configure(Mock(spec=pytest.Config, pluginmanager=manager))
    node = "tests/e2e/test_report.py::test_sample"

    manager.hook.pytest_runtest_logreport(
        report=Mock(
            spec=pytest.TestReport, failed=True, when="call", nodeid=node, longrepr=representation
        )
    )
    assert capsys.readouterr().out.strip() == f"Browser scenario failed [call] {node}: {line}"
    manager.hook.pytest_sessionfinish(
        session=Mock(spec=pytest.Session), exitstatus=pytest.ExitCode.TESTS_FAILED
    )
    contents = unescape(summary.read_text(encoding="utf-8"))
    assert f"- {node} [call]: {line}\n" in contents
    assert "Later detail" not in contents
    assert "\x1b" not in contents


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("\x1b[1;31mred\x1b[0m \x1b[?25h\x1b[0 qplain", "red plain"),
        ("\x1b]0;window title\x07visible", "visible"),
        ("\x1b]8;;https://example.test\x1b\\link\x1b]8;;\x1b\\", "link"),
        ("\x1bMkept\x1b_", "kept"),
        ("\x1b[31", "31"),
        ("\x1b]0;unterminated", "0;unterminated"),
        ("\x1b]0;title\x1bMrest", "0;titlerest"),
        ("lone\x1b=", "lone ="),
    ],
    ids=[
        "control-sequence",
        "command-ended-by-bel",
        "command-ended-by-string-terminator",
        "two-character-escape",
        "unfinished-control-sequence",
        "unterminated-command",
        "command-interrupted-by-escape",
        "unknown-escape",
    ],
)
def test_terminal_escapes_are_removed_from_plain_text(value: str, text: str) -> None:
    assert plain_text(value) == text


@pytest.mark.parametrize("workers", [[], ["-p", "xdist.plugin", "-n", "1"]], ids=["local", "xdist"])
def test_failures_without_a_crash_entry_report_the_first_rendered_line(
    tmp_path: Path, workers: list[str]
) -> None:
    project = Path(__file__).resolve().parents[1]
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    suite = tmp_path / "tests"
    suite.mkdir()
    (suite / "test_fixture.py").write_text(
        "def test_needs(absent_fixture):\n    pass\n", encoding="utf-8"
    )
    (suite / "test_import.py").write_text("import absent_module_for_report\n", encoding="utf-8")
    summary = tmp_path / "summary.md"
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("COV_CORE_", "COVERAGE_", "PYRACAST_TEST_SHARD"))
    } | {
        "GITHUB_STEP_SUMMARY": str(summary),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "PYTEST_PLUGINS": "",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(project),
    }

    result = run_command(
        [
            sys.executable,
            "-m",
            "pytest",
            *workers,
            "-p",
            "scripts.pytest_shard",
            "--continue-on-collection-errors",
            "--color=no",
            "-q",
        ],
        tmp_path,
        environment,
        capture=True,
        encoding="utf-8",
        timeout=30,
    )
    log = result.stdout + result.stderr
    assert "2 errors" in log, log
    details = unescape(summary.read_text(encoding="utf-8"))
    fixture = re.search(r"^- tests/test_fixture\.py::test_needs \[setup\]: (.*)$", details, re.M)
    assert fixture, details
    assert re.fullmatch(r"file .*test_fixture\.py, line 1", fixture[1])
    collection = re.search(r"^- Collection error: tests/test_import\.py — (.*)$", details, re.M)
    assert collection, details
    assert re.fullmatch(
        r"ImportError while importing test module '.*test_import\.py'\.", collection[1]
    )


@pytest.mark.parametrize("browser", [False, True], ids=["regular-part", "browser"])
def test_controller_reports_failures_and_runs_surviving_cases_after_collection_error(
    tmp_path: Path, browser: bool
) -> None:
    project = Path(__file__).resolve().parents[1]
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers = browser: browser scenario\ntestpaths = tests\n",
        encoding="utf-8",
    )
    suite = "tests/e2e" if browser else "tests"
    source = tmp_path / suite
    source.mkdir(parents=True)
    (source / "test_a_evidence.py").write_text(
        "import pytest\n"
        + ("pytestmark = pytest.mark.browser\n" if browser else "")
        + """
@pytest.fixture
def teardown_failure():
    yield
    raise RuntimeError("teardown failed")

def test_dual(teardown_failure):
    raise AssertionError("\\x1b[31mç<&|\x60\\x1b[0m\\nDiscarded second line")

def test_other():
    raise AssertionError("long message " + "z" * 400)

def test_passed():
    pass
""",
        encoding="utf-8",
    )
    (source / "test_import.py").write_text(
        'raise RuntimeError("module import failed")\n', encoding="utf-8"
    )
    (tmp_path / "tests/test_z_unselected.py").write_text(
        'def test_unselected(): raise AssertionError("unselected case ran")\n',
        encoding="utf-8",
    )

    summary = tmp_path / "summary.md"
    output = tmp_path / "part"
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("COV_CORE_", "COVERAGE_", "PYRACAST_TEST_SHARD"))
    } | {
        "GITHUB_STEP_SUMMARY": str(summary),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "PYTEST_PLUGINS": "",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(project),
    }
    if not browser:
        output.mkdir()
        environment.update(PYRACAST_TEST_SHARD="1/2", PYRACAST_TEST_SHARD_OUTPUT=str(output))

    selection = [suite, "-m", "browser"] if browser else ["-m", "not browser"]
    result = run_command(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "xdist.plugin",
            "-p",
            "scripts.pytest_shard",
            *selection,
            "-n",
            "1" if browser else "2",
            "--color=no",
            "-q",
        ],
        tmp_path,
        environment,
        capture=True,
        encoding="utf-8",
        timeout=30,
    )
    log = result.stdout + result.stderr
    node = f"{suite}/test_a_evidence.py"
    assert result.returncode != 0, log
    assert "1 passed" in log
    assert "2 failed" in log
    assert "unselected case ran" not in log
    if not browser:
        collections = [read_manifest(path) for path in sorted(output.glob("collection-*.json"))]
        assert len(collections) == 2
        assert collections[0] == collections[1]
        assert collections[0]["selected"] == [
            f"{node}::test_dual",
            f"{node}::test_other",
            f"{node}::test_passed",
        ]
        assert f"Python shard failed [call] {node}::test_dual" in log
        assert f"Python shard failed [teardown] {node}::test_dual" in log
        assert not (output / "manifest.json").exists()
        results = read_manifest(output / "results.json")
        assert {
            key: value["outcome"] for key, value in results.items() if isinstance(value, dict)
        } == {
            f"{node}::test_dual": "error",
            f"{node}::test_other": "failed",
            f"{node}::test_passed": "passed",
        }
    summary_text = summary.read_text(encoding="utf-8") if summary.is_file() else ""
    assert "Failed tests (2):" in summary_text
    assert ("Browser scenarios" if browser else "Python part 1/2") in summary_text
    details = unescape(summary_text)
    call = details.index(f"{node}::test_dual [call]: AssertionError: ç<&|\x60")
    teardown = details.index(f"{node}::test_dual [teardown]: RuntimeError: teardown failed")
    other = details.index(f"{node}::test_other [call]: AssertionError: long message")
    assert call < teardown < other
    assert "ç&lt;&amp;" in summary_text
    assert "ç<&|\x60" not in summary_text
    assert "\x1b" not in details
    assert "Discarded second line" not in details
    long_message = "AssertionError: long message "
    assert long_message + "z" * (300 - len(long_message)) + "\n" in details
    assert details.count("Collection error:") == 1
    assert (
        f"Collection error: {suite}/test_import.py — RuntimeError: module import failed" in details
    )
    assert "test_import.py [" not in details


@pytest.mark.parametrize(
    ("unexecuted", "stale"),
    [(False, False), (True, False), (True, True)],
    ids=["complete", "unexecuted", "stale-sibling"],
)
def test_real_xdist_shards_merge_at_the_unchanged_project_floor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    unexecuted: bool,
    stale: bool,
) -> None:
    project = Path(__file__).resolve().parents[1]
    outer_data = tmp_path / "outer.dat"
    outer_data.write_bytes(b"outer coverage must be preserved")
    monkeypatch.setenv("COVERAGE_FILE", str(outer_data))
    (tmp_path / "scripts").mkdir()
    monkeypatch.setattr(check, "__file__", str(tmp_path / "scripts" / "check.py"))
    (tmp_path / "pyproject.toml").write_text(
        '[tool.coverage.run]\nbranch = true\nrelative_files = true\nsource = ["sample"]\n'
        "[tool.coverage.report]\nfail_under = 100\n",
        encoding="utf-8",
    )
    (tmp_path / "sample").mkdir()
    if unexecuted:
        (tmp_path / "sample/unexecuted.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "sample/__init__.py").write_text(
        "def choose(value):\n    if value:\n        return 1\n    return 2\n",
        encoding="utf-8",
    )
    for name, value, expected in (("a", True, 1), ("b", False, 2)):
        (tmp_path / f"test_{name}.py").write_text(
            "from sample import choose\ndef test_choice():\n"
            f"    assert choose({value}) == {expected}\n",
            encoding="utf-8",
        )
    environment = os.environ.copy()
    environment.pop("PYTEST_ADDOPTS", None)
    for name in list(environment):
        if name.startswith(("COV_CORE_", "COVERAGE_")):
            environment.pop(name)
    environment.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONPATH=str(project))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(project))
    (tmp_path / "scripts/translations.py").write_text("", encoding="utf-8")
    monkeypatch.setenv("PYTEST_PLUGINS", "pytest_cov,xdist.plugin")
    parts = tmp_path / "parts"
    parts.mkdir()
    outputs = []
    for index in (1, 2):
        output = parts / f"python-part-{index}"
        output.mkdir()
        environment.update(
            PYRACAST_TEST_SHARD=f"{index}/2",
            PYRACAST_TEST_SHARD_OUTPUT=str(output),
            COVERAGE_FILE=str(output / "coverage.dat"),
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "pytest_cov",
                "-p",
                "xdist.plugin",
                "-p",
                "scripts.pytest_shard",
                "-n",
                "2",
                "--cov=sample",
                "--cov-report=",
                "--cov-fail-under=0",
                "-q",
            ],
            cwd=tmp_path,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        finish_shard(output)
        assert (output / "results.json").is_file(), output / "results.json"
        outputs.append(output)
    assert len(validate_shards(outputs, durations=tmp_path / DURATIONS).files) == 2
    # A valid inventory cannot conceal missing executed coverage from one shard.
    full_data = (outputs[1] / "coverage.dat").read_bytes()
    (outputs[1] / "coverage.dat").write_bytes((outputs[0] / "coverage.dat").read_bytes())
    arguments = ["--combine-shards", str(parts)]
    monkeypatch.setenv("COVERAGE_FILE", str(tmp_path / "combined.dat"))
    assert check.main(arguments) == 2
    assert not (tmp_path / "coverage.xml").exists()
    (outputs[1] / "coverage.dat").write_bytes(full_data)
    if stale:
        stale_file = tmp_path / ".coverage.stale"
        result = subprocess.run(
            [sys.executable, "-m", "coverage", "run", "sample/unexecuted.py"],
            cwd=tmp_path,
            env=environment | {"COVERAGE_FILE": str(stale_file)},
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert stale_file.is_file()
        monkeypatch.delenv("COVERAGE_FILE")
    capfd.readouterr()
    assert check.main(arguments) == (2 if unexecuted else 0)
    if unexecuted:
        report = capfd.readouterr().out
        assert "sample/unexecuted.py" in report.replace("\\", "/")
        assert "Coverage failure:" in report
    if stale:
        assert (tmp_path / ".coverage.stale").is_file()
    assert (tmp_path / "coverage.xml").is_file() is not unexecuted
    assert outer_data.read_bytes() == b"outer coverage must be preserved"


def test_combine_rejects_corrupt_coverage_even_when_the_other_part_reaches_the_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(check, "__file__", str(tmp_path / "scripts/check.py"))
    monkeypatch.setenv("COVERAGE_FILE", str(tmp_path / "combined.dat"))
    (tmp_path / "pyproject.toml").write_text(
        '[tool.coverage.run]\nbranch = true\nsource = ["sample"]\n'
        "[tool.coverage.report]\nfail_under = 100\n",
        encoding="utf-8",
    )
    source = tmp_path / "sample.py"
    source.write_text("value = 1\n", encoding="utf-8")
    nodes = ["test_a.py::test_a", "test_b.py::test_b"]
    parts = tmp_path / "parts"
    parts.mkdir()
    first, second = (write_shard(parts, index, nodes) for index in (1, 2))
    (second / "coverage.dat").write_bytes(b"coverage")
    valid = first / "coverage.dat"
    valid.unlink()
    data = CoverageData(basename=str(valid))
    data.add_arcs({str(source): [(-1, 1), (1, -1)]})
    data.write()
    data.close(force=True)

    def collect(out: Path, root: Path, env: dict[str, str]) -> int:
        out.write_text(json.dumps(nodes), encoding="utf-8")
        return 0

    monkeypatch.setattr(check, "collect_tests", collect)
    assert check.main(["--combine-shards", str(parts)]) == 2
    assert "python-part-2" in capsys.readouterr().err
    assert not (tmp_path / "coverage.xml").exists()


@pytest.mark.parametrize("kind", ["empty", "lines"])
def test_part_requires_measured_branch_data(tmp_path: Path, kind: str) -> None:
    part = tmp_path / "python-part-1"
    part.mkdir()
    data = CoverageData(basename=str(part / "coverage.dat"))
    if kind == "lines":
        data.add_lines({"sample.py": [1]})
    else:
        data.add_arcs({})
    data.write()
    data.close(force=True)

    with pytest.raises(ValueError, match=r"python-part-1.*coverage data"):
        part_coverage(part)
