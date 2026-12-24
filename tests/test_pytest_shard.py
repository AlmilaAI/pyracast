import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from fractions import Fraction
from html import unescape
from math import ceil
from pathlib import Path
from typing import Literal
from unittest.mock import Mock

import pytest
from coverage import CoverageData

from scripts import check, pytest_shard
from scripts.check_stages import run_command
from scripts.ci_summary import plain_text
from scripts.pytest_shard import (
    DURATIONS,
    finish_shard,
    parse_shard,
    pytest_configure,
    read_manifest,
    run_identity,
    selected_nodes,
    validate_shards,
)
from tests.support.workflows import ci_jobs


@pytest.fixture(autouse=True)
def isolate_step_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)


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


@pytest.mark.parametrize("value", ["0/2", "3/2", "0/0", "one/two", "1/2/3"])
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
    durations = {"tests/a.py": 60, "tests/b.py": 55, "tests/c.py": 35, "tests/d.py": 20}
    DURATIONS.write_text(json.dumps(durations), encoding="utf-8")
    nodes = [f"tests/{file}.py::test_{index}" for file in "abcd" for index in range(2)]
    nodes += [f"tests/e.py::test_{index}" for index in range(4)]

    parts = [selected_nodes(nodes, index, 2) for index in (1, 2)]

    assert sorted(parts[0] + parts[1]) == nodes
    assert parts == [selected_nodes(nodes[::-1], index, 2) for index in (1, 2)]
    files = [{node.split("::", 1)[0] for node in part} for part in parts]
    assert files == [{"tests/c.py", "tests/e.py"}, {"tests/a.py", "tests/b.py", "tests/d.py"}]
    estimate = 4 * sum(durations.values()) / 8
    loads = [sum(durations.get(file, estimate) for file in part) for part in files]
    assert loads == [120, 135]
    assert abs(loads[0] - loads[1]) <= max(*durations.values(), estimate)


def test_heavy_module_is_spread_into_fewest_pieces_at_or_below_half_a_part(tmp_path: Path) -> None:
    durations = tmp_path / DURATIONS
    durations.parent.mkdir(parents=True)
    table = {
        "tests/heavy.py": 250.0,
        "tests/exact.py": 100.0,
        "tests/medium.py": 80.0,
        "tests/small.py": 70.0,
        **{f"tests/filler_{index}.py": 100.0 for index in range(5)},
    }
    durations.write_text(json.dumps(table), encoding="utf-8")
    heavy_nodes = [
        *[f"tests/heavy.py::test_case[{index}]" for index in range(6)],
        *[f"tests/heavy.py::test_extra_{index}" for index in range(3)],
    ]
    nodes = [
        *heavy_nodes,
        *[
            f"{module}::test_{index}"
            for module in table
            if module != "tests/heavy.py"
            for index in range(2)
        ],
    ]
    count = 5
    mean = sum(table.values()) / count

    parts = [
        selected_nodes(nodes, index, count, durations=durations) for index in range(1, count + 1)
    ]

    assert parts == [
        selected_nodes(list(reversed(nodes)), index, count, durations=durations)
        for index in range(1, count + 1)
    ]
    assigned = [node for part in parts for node in part]
    assert len(assigned) == len(nodes)
    assert sorted(assigned) == sorted(nodes)

    heavy_pieces = [
        [node for node in part if node.startswith("tests/heavy.py::")] for part in parts
    ]
    populated_heavy = [piece for piece in heavy_pieces if piece]
    assert len(populated_heavy) == 3
    assert sorted(len(piece) for piece in populated_heavy) == [3, 3, 3]
    parametrized_parts = [
        index
        for index, piece in enumerate(heavy_pieces)
        if any("::test_case[" in node for node in piece)
    ]
    assert len(parametrized_parts) == 3

    for whole in table.keys() - {"tests/heavy.py"}:
        assert sum(any(node.startswith(f"{whole}::") for node in part) for part in parts) == 1, (
            whole
        )

    piece_counts = {
        module: sum(any(node.startswith(f"{module}::") for node in part) for part in parts)
        for module in table
    }
    loads = [
        sum(
            table[module] / piece_counts[module]
            for module in table
            if any(node.startswith(f"{module}::") for node in part)
        )
        for part in parts
    ]
    max_undivided = max(table[module] for module in table.keys() - {"tests/heavy.py"})
    assert max(loads) <= mean + max_undivided

    extended = [
        *nodes,
        "tests/small.py::test_added",
        "tests/unmeasured.py::test_new_0",
        "tests/unmeasured.py::test_new_1",
    ]
    extended_parts = [
        selected_nodes(extended, index, count, durations=durations) for index in range(1, count + 1)
    ]
    extended_heavy = [
        piece
        for piece in (
            [node for node in part if node.startswith("tests/heavy.py::")]
            for part in extended_parts
        )
        if piece
    ]
    assert sorted(extended_heavy) == sorted(populated_heavy)


def test_splitting_handles_test_count_caps_unmeasured_modules_and_any_part_count(
    tmp_path: Path,
) -> None:
    durations = tmp_path / DURATIONS
    durations.parent.mkdir(parents=True)
    table = {
        "tests/single.py": 250.0,
        "tests/pair.py": 250.0,
        "tests/heavy.py": 250.0,
        "tests/light.py": 50.0,
    }
    durations.write_text(json.dumps(table), encoding="utf-8")
    nodes = [
        "tests/single.py::test_only",
        "tests/pair.py::test_0",
        "tests/pair.py::test_1",
        *[f"tests/heavy.py::test_{index}" for index in range(7)],
        *[f"tests/light.py::test_{index}" for index in range(2)],
        *[f"tests/unmeasured.py::test_{index}" for index in range(12)],
    ]

    parts = [selected_nodes(nodes, index, 13, durations=durations) for index in range(1, 14)]
    assert sum(any(node.startswith("tests/single.py::") for node in part) for part in parts) == 1
    assert sum(any(node.startswith("tests/pair.py::") for node in part) for part in parts) == 2
    assert sum(any(node.startswith("tests/heavy.py::") for node in part) for part in parts) == 5
    assert (
        sum(any(node.startswith("tests/unmeasured.py::") for node in part) for part in parts) == 1
    )

    eight_parts = [selected_nodes(nodes, index, 8, durations=durations) for index in range(1, 9)]
    assert (
        sum(any(node.startswith("tests/heavy.py::") for node in part) for part in eight_parts) == 3
    )

    for count in range(2, 12):
        by_part = [
            selected_nodes(nodes, index, count, durations=durations)
            for index in range(1, count + 1)
        ]
        assert by_part == [
            selected_nodes(list(reversed(nodes)), index, count, durations=durations)
            for index in range(1, count + 1)
        ]
        assigned = [node for part in by_part for node in part]
        assert len(assigned) == len(nodes)
        assert sorted(assigned) == sorted(nodes)

    zero_durations = tmp_path / "zero.json"
    zero_durations.write_text(json.dumps(dict.fromkeys(table, 0.0)), encoding="utf-8")
    zero_parts = [
        selected_nodes(nodes, index, 4, durations=zero_durations) for index in range(1, 5)
    ]
    assert sorted(node for part in zero_parts for node in part) == sorted(nodes)


def write_shard(
    root: Path,
    index: int,
    nodes: list[str],
    *,
    count: int = 2,
    results: dict[str, object] | None = None,
    durations: Path | None = None,
) -> Path:
    output = root / f"python-part-{index}"
    output.mkdir(parents=True)
    selected = selected_nodes(nodes, index, count, durations=durations or root / DURATIONS)
    manifest = {
        "index": index,
        "count": count,
        "identity": run_identity(),
        "collected": nodes,
        "selected": selected,
    }
    (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (output / "results.json").write_text(
        json.dumps(
            {node: {"outcome": "passed", "reason": None, "seconds": 1.0} for node in selected}
            if results is None
            else results
        ),
        encoding="utf-8",
    )
    data = CoverageData(basename=str(output / "coverage.dat"))
    data.add_arcs({"sample.py": [(-1, 1), (1, -1)]})
    data.write()
    data.close(force=True)
    return output


def indexed(outputs: list[Path]) -> dict[int, Path]:
    return dict(enumerate(outputs, start=1))


def test_combining_checks_each_executed_test_against_its_selection(tmp_path: Path) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    passed = {"outcome": "passed", "reason": None, "seconds": 1.0}
    skipped = {"outcome": "skipped", "reason": "environment unavailable", "seconds": 0.1}
    (outputs[0] / "results.json").write_text(json.dumps({nodes[0]: passed}), encoding="utf-8")
    second = outputs[1] / "results.json"
    second.write_text(json.dumps({nodes[1]: skipped}), encoding="utf-8")

    assert validate_shards(indexed(outputs), 2, durations=tmp_path / DURATIONS).files == [
        output / "coverage.dat" for output in outputs
    ]


@pytest.mark.parametrize("defect", ["duplicate", "foreign", "duplicate outcome"])
def test_combining_rejects_a_test_run_twice_or_outside_its_selection(
    tmp_path: Path, defect: str
) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    passed = {"outcome": "passed", "reason": None, "seconds": 1.0}
    (outputs[0] / "results.json").write_text(json.dumps({nodes[0]: passed}), encoding="utf-8")
    results = {
        "duplicate": {nodes[0]: passed, nodes[1]: passed},
        "foreign": {"tests/c.py::test_foreign": passed},
        "duplicate outcome": {nodes[1]: passed | {"outcome": "duplicate"}},
    }
    (outputs[1] / "results.json").write_text(json.dumps(results[defect]), encoding="utf-8")
    expected = {
        "duplicate": "Run twice:.*test_first",
        "foreign": "Unexpected:.*test_foreign",
        "duplicate outcome": "invalid outcome: tests/b.py::test_second",
    }
    with pytest.raises(ValueError, match=expected[defect]):
        validate_shards(indexed(outputs), 2, durations=tmp_path / DURATIONS)


@pytest.mark.parametrize("defect", ["duplicate", "overlap", "inventory", "identity", "run"])
def test_aggregate_rejects_unrelated_shards(tmp_path: Path, defect: str) -> None:
    nodes = ["tests/a.py::test_first", "tests/b.py::test_second"]
    outputs = [write_shard(tmp_path, index, nodes) for index in (1, 2)]
    manifest = read_manifest(outputs[1] / "manifest.json")
    if defect == "duplicate":
        outputs[1] = outputs[0]
    elif defect == "overlap":
        manifest["selected"] = nodes
    elif defect == "inventory":
        manifest["collected"] = ["tests/c.py::test_unexpected"]
    elif defect == "identity":
        manifest["identity"] = {**run_identity(), "sha": "another-commit"}
    else:
        manifest["identity"] = {**run_identity(), "run_id": "another-run"}
    if defect != "duplicate":
        (outputs[1] / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=r"shard|inventory"):
        validate_shards(indexed(outputs), 2, durations=tmp_path / DURATIONS)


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

    assert validate_shards(indexed(outputs), 2, durations=tmp_path / DURATIONS).files == [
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
    code = check.main(["--combine-shards", str(parts), "--parts", "2"])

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
        assert any("xml" in command for command in commands) is (defect == "failed floor")
        if defect == "failed collection":
            assert not any("combine" in command for command in commands)
        if defect == "failed combination":
            assert not any("report" in command for command in commands)
        written = defect == "failed floor"
        assert (tmp_path / "test-results.json").exists() is written
        assert (tmp_path / "test-durations.json").exists() is written
    elif defect in {"missing part", "missing coverage"}:
        assert code == 1
        assert not any("combine" in command for command in commands)
        reason = {
            "missing part": "no evidence uploaded",
            "missing coverage": "coverage.dat was not uploaded",
        }[defect]
        line = f"Python coverage not measured: part 2 is incomplete ({reason})."
        assert line in capsys.readouterr().out
    else:
        assert code == 2
        assert not any("combine" in command for command in commands)
        expected_message = {
            "different inventory": "tests/c.py::test_third",
            "malformed": "Invalid test part artifact: python-part-2-1",
            "mismatch": "Invalid test part artifact: python-part-3",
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
def test_a_worker_crash_uses_the_log_when_the_step_summary_is_full(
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
        assert "See Browser scenarios details (3 lines) in this step's log." in details
    else:
        assert details == ""
    log = unescape(capsys.readouterr().out)
    assert f"Browser scenario failed [worker ended] {node}: {error}" in log
    assert log.count(error) == 1
    assert f"- {node} [worker ended]: {WORKER_ENDED}" in log
    assert "Runner error" not in log + details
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
    assert len(validate_shards(indexed(outputs), 2, durations=tmp_path / DURATIONS).files) == 2
    # A valid inventory cannot conceal missing executed coverage from one shard.
    full_data = (outputs[1] / "coverage.dat").read_bytes()
    (outputs[1] / "coverage.dat").write_bytes((outputs[0] / "coverage.dat").read_bytes())
    arguments = ["--combine-shards", str(parts), "--parts", "2"]
    monkeypatch.setenv("COVERAGE_FILE", str(tmp_path / "combined.dat"))
    capfd.readouterr()
    assert check.main(arguments) == 2
    assert "Coverage failure:" in capfd.readouterr().out
    assert (tmp_path / "coverage.xml").is_file()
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
    assert (tmp_path / "coverage.xml").is_file()
    assert outer_data.read_bytes() == b"outer coverage must be preserved"


@pytest.mark.parametrize("kind", ["empty", "lines"])
def test_coverage_without_measured_branches_is_unreadable(tmp_path: Path, kind: str) -> None:
    part = tmp_path / "python-part-1"
    part.mkdir()
    data = CoverageData(basename=str(part / "coverage.dat"))
    if kind == "lines":
        data.add_lines({"sample.py": [1]})
    else:
        data.add_arcs({})
    data.write()
    data.close(force=True)

    assert not pytest_shard.readable_branch_coverage(part / "coverage.dat")


WORKER_ENDED = (
    "the test ran past its time limit or crashed its worker. "
    "A hung test's stack is in this step's log."
)


def isolated_pytest_environment(project: Path, **variables: str) -> dict[str, str]:
    inherited = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("COV_CORE_", "COVERAGE_", "PYRACAST_TEST_SHARD"))
    }
    return inherited | {
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "PYTEST_PLUGINS": "",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(project),
        **variables,
    }


def test_a_hung_test_ends_its_worker_and_is_named_while_the_part_finishes(tmp_path: Path) -> None:
    project = Path(__file__).resolve().parents[1]
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_part.py").write_text(
        "import threading\n"
        "def test_before():\n    pass\n"
        "def test_hangs():\n    threading.Event().wait()\n"
        "def test_after():\n    pass\n",
        encoding="utf-8",
    )
    output = tmp_path / "part"
    output.mkdir()
    summary = tmp_path / "summary.md"

    result = run_command(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "xdist.plugin",
            "-p",
            "pytest_timeout",
            "-p",
            "scripts.pytest_shard",
            "-n",
            "2",
            "-o",
            "timeout=3",
            "-o",
            "timeout_method=thread",
            "--color=no",
            "-q",
        ],
        tmp_path,
        isolated_pytest_environment(
            project,
            GITHUB_STEP_SUMMARY=str(summary),
            PYRACAST_TEST_SHARD="1/2",
            PYRACAST_TEST_SHARD_OUTPUT=str(output),
        ),
        capture=True,
        encoding="utf-8",
        timeout=60,
    )

    log = result.stdout + result.stderr
    assert result.returncode == 1, log
    details = unescape(summary.read_text(encoding="utf-8")) if summary.is_file() else ""
    assert f"- test_part.py::test_hangs [worker ended]: {WORKER_ENDED}\n" in details, log
    assert {
        node: value["outcome"]
        for node, value in read_manifest(output / "results.json").items()
        if isinstance(value, dict)
    } == {
        "test_part.py::test_before": "passed",
        "test_part.py::test_hangs": "crashed",
        "test_part.py::test_after": "passed",
    }


def test_a_crash_report_is_recorded_as_a_crashed_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("PYRACAST_TEST_SHARD", "1/2")
    monkeypatch.setenv("PYRACAST_TEST_SHARD_OUTPUT", str(tmp_path))
    manager = pytest.PytestPluginManager()
    pytest_configure(Mock(spec=pytest.Config, pluginmanager=manager))
    node = "tests/test_example.py::test_hangs"
    manager.hook.pytest_runtest_logreport(
        report=pytest.TestReport(
            nodeid=node,
            location=("tests/test_example.py", 1, "test_hangs"),
            keywords={},
            outcome="passed",
            longrepr=None,
            when="setup",
            sections=[],
            duration=0.5,
            start=0,
            stop=0.5,
            user_properties=[],
        )
    )
    manager.hook.pytest_runtest_logreport(
        report=Mock(
            spec=pytest.TestReport,
            nodeid=node,
            when="???",
            failed=True,
            skipped=False,
            duration=0.0,
            longrepr=f"worker 'gw0' crashed while running '{node}'",
        )
    )
    manager.hook.pytest_sessionfinish(
        session=Mock(spec=pytest.Session), exitstatus=pytest.ExitCode.TESTS_FAILED
    )

    assert read_manifest(tmp_path / "results.json") == {
        node: {"outcome": "crashed", "reason": None, "seconds": 0.5}
    }
    details = unescape(summary.read_text(encoding="utf-8"))
    assert "Failed tests (1):" in details
    assert f"- {node} [worker ended]: {WORKER_ENDED}\n" in details
    log = capsys.readouterr().out
    assert f"Python shard failed [worker ended] {node}: worker 'gw0' crashed" in log
    assert "Runner error" not in log + details


def test_the_suite_distributes_by_work_stealing_with_a_per_test_bound() -> None:
    project = Path(__file__).resolve().parents[1]
    settings = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    pytest_settings = settings["tool"]["pytest"]

    assert "--dist=worksteal" in pytest_settings["addopts"]
    assert float(pytest_settings["timeout"]) > 0
    shard_options = check.pytest_addopts_without_reports(settings).removeprefix("addopts=")
    assert "--dist=worksteal" in shlex.split(shard_options)


def collection_environment(project: Path) -> dict[str, str]:
    environment = isolated_pytest_environment(project)
    for key in (
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_TIMEOUT",
    ):
        environment.pop(key, None)
    return environment


@pytest.fixture(scope="module")
def collected_repository_inventory(tmp_path_factory: pytest.TempPathFactory) -> list[str]:
    project = Path(__file__).resolve().parents[1]
    inventory = tmp_path_factory.mktemp("inventory") / "inventory.json"
    environment = collection_environment(project)
    environment["PYRACAST_TEST_INVENTORY"] = str(inventory)
    result = run_command(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "scripts.pytest_inventory",
            "--collect-only",
            # Cold collection needlessly rewrites every test assertion for failure reports.
            "--assert=plain",
            "-n",
            "0",
            "--no-cov",
        ],
        project,
        environment,
        capture=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    collected: list[str] = json.loads(inventory.read_text(encoding="utf-8"))
    assert collected
    return collected


def expected_module_weights(
    collected: list[str], durations: Path
) -> tuple[dict[str, Fraction], set[str], dict[str, int]]:
    raw: dict[str, object] = (
        json.loads(durations.read_text(encoding="utf-8"), parse_float=Fraction, parse_int=Fraction)
        if durations.is_file()
        else {}
    )
    table = {name: seconds for name, seconds in raw.items() if isinstance(seconds, Fraction)}
    module_totals: dict[str, int] = {}
    for node in collected:
        module = node.partition("::")[0]
        module_totals[module] = module_totals.get(module, 0) + 1
    measured = {module for module in module_totals if module in table}
    measured_total = sum((table[module] for module in measured), Fraction(0))
    measured_tests = sum(module_totals[module] for module in measured)
    seconds_per_test = measured_total / measured_tests if measured_tests else Fraction(1)
    weights = {
        module: table[module] if module in measured else module_totals[module] * seconds_per_test
        for module in module_totals
    }
    return weights, measured, module_totals


def partition_and_check_rule(
    collected: list[str], part_count: int, durations: Path
) -> tuple[list[list[str]], dict[str, int], Fraction]:
    weights, measured, module_totals = expected_module_weights(collected, durations)
    total = sum(weights.values(), Fraction(0))
    mean = total / part_count
    parts: list[list[str]] = []
    assigned: list[str] = []
    module_parts: dict[str, int] = {}
    for index in range(1, part_count + 1):
        part = selected_nodes(collected, index, part_count, durations=durations)
        assert part
        assert part == selected_nodes(collected[::-1], index, part_count, durations=durations)
        parts.append(part)
        for module in {node.partition("::")[0] for node in part}:
            module_parts[module] = module_parts.get(module, 0) + 1
        assigned.extend(part)
    assert len(assigned) == len(collected)
    assert sorted(assigned) == sorted(collected)
    for module, parts_holding in module_parts.items():
        if (
            module not in measured
            or total <= 0
            or weights[module] * part_count * 2 <= total
            or module_totals[module] == 1
        ):
            assert parts_holding == 1, module
        else:
            expected_pieces = min(
                module_totals[module], ceil(weights[module] * part_count * 2 / total)
            )
            assert parts_holding == expected_pieces, module
    return parts, module_parts, mean


def expected_part_loads(
    collected: list[str], parts: list[list[str]], durations: Path
) -> tuple[list[Fraction], list[Fraction], dict[str, int], Fraction]:
    weights, _, module_totals = expected_module_weights(collected, durations)
    mean = sum(weights.values(), Fraction(0)) / len(parts)
    piece_counts: dict[str, int] = {}
    for part in parts:
        for module in {node.partition("::")[0] for node in part}:
            piece_counts[module] = piece_counts.get(module, 0) + 1
    equal_shares: list[Fraction] = []
    proportionals: list[Fraction] = []
    for part in parts:
        by_module: dict[str, int] = {}
        for node in part:
            module = node.partition("::")[0]
            by_module[module] = by_module.get(module, 0) + 1
        equal_shares.append(
            sum((weights[module] / piece_counts[module] for module in by_module), Fraction(0))
        )
        proportionals.append(
            sum(
                (
                    weights[module] * count / module_totals[module]
                    for module, count in by_module.items()
                ),
                Fraction(0),
            )
        )
    return equal_shares, proportionals, piece_counts, mean


def test_uncollected_heavy_module_in_table_counts_nowhere(tmp_path: Path) -> None:
    durations = tmp_path / DURATIONS
    durations.parent.mkdir(parents=True)
    table = {
        "tests/deleted_heavy.py": 1000.0,
        "tests/borderline.py": 180.0,
        "tests/exact.py": 100.0,
        "tests/small_a.py": 60.0,
        "tests/small_b.py": 60.0,
        **{f"tests/filler_{index}.py": 100.0 for index in range(4)},
    }
    durations.write_text(json.dumps(table), encoding="utf-8")
    collected = [
        *[f"tests/borderline.py::test_{index}" for index in range(4)],
        *[f"tests/exact.py::test_{index}" for index in range(2)],
        *[f"tests/small_a.py::test_{index}" for index in range(2)],
        *[f"tests/small_b.py::test_{index}" for index in range(2)],
        *[f"tests/filler_{index}.py::test_0" for index in range(4)],
    ]

    parts, module_parts, mean = partition_and_check_rule(collected, 4, durations)
    equal_shares, proportionals, piece_counts, load_mean = expected_part_loads(
        collected, parts, durations
    )

    assert mean == Fraction(200)
    assert load_mean == mean
    assert module_parts == {
        "tests/borderline.py": 2,
        "tests/exact.py": 1,
        "tests/small_a.py": 1,
        "tests/small_b.py": 1,
        **{f"tests/filler_{index}.py": 1 for index in range(4)},
    }
    assert piece_counts == module_parts
    assert equal_shares == [Fraction(200), Fraction(190), Fraction(190), Fraction(220)]
    assert proportionals == equal_shares
    assert sum(equal_shares) == Fraction(800)


def test_unmeasured_module_estimate_counts_in_mean_and_part_loads(tmp_path: Path) -> None:
    durations = tmp_path / DURATIONS
    durations.parent.mkdir(parents=True)
    table = {
        "tests/heavy.py": 200.0,
        "tests/mid.py": 100.0,
        "tests/small.py": 60.0,
    }
    durations.write_text(json.dumps(table), encoding="utf-8")
    collected = [
        *[f"tests/heavy.py::test_{index}" for index in range(6)],
        *[f"tests/mid.py::test_{index}" for index in range(4)],
        *[f"tests/small.py::test_{index}" for index in range(2)],
        *[f"tests/unmeasured.py::test_{index}" for index in range(6)],
    ]

    parts, module_parts, mean = partition_and_check_rule(collected, 4, durations)
    equal_shares, proportionals, piece_counts, load_mean = expected_part_loads(
        collected, parts, durations
    )

    assert mean == Fraction(135)
    assert load_mean == mean
    assert module_parts == {
        "tests/heavy.py": 3,
        "tests/mid.py": 2,
        "tests/small.py": 1,
        "tests/unmeasured.py": 1,
    }
    assert piece_counts == module_parts
    assert equal_shares == [Fraction(180), Fraction(380, 3), Fraction(350, 3), Fraction(350, 3)]
    assert proportionals == equal_shares
    assert sum(equal_shares) == Fraction(540)


def test_exact_multiple_of_mean_gets_exact_piece_count(tmp_path: Path) -> None:
    durations = tmp_path / DURATIONS
    durations.parent.mkdir(parents=True)
    durations.write_text(
        json.dumps({"tests/first.py": 1000.0, "tests/second.py": 1000.0}),
        encoding="utf-8",
    )
    collected = [
        *[f"tests/first.py::test_{index}" for index in range(12)],
        *[f"tests/second.py::test_{index}" for index in range(12)],
    ]

    parts, module_parts, mean = partition_and_check_rule(collected, 6, durations)

    assert mean == Fraction(1000, 3)
    assert module_parts == {"tests/first.py": 6, "tests/second.py": 6}
    assert [len(part) for part in parts] == [4, 4, 4, 4, 4, 4]

    decimal_durations = tmp_path / "decimal.json"
    decimal_durations.write_text(
        json.dumps({"tests/heavy.py": 0.2, "tests/other.py": 0.3, "tests/rest.py": 0.5}),
        encoding="utf-8",
    )
    decimal_nodes = [
        *[f"tests/heavy.py::test_{index}" for index in range(6)],
        *[f"tests/other.py::test_{index}" for index in range(6)],
        *[f"tests/rest.py::test_{index}" for index in range(5)],
    ]

    _, decimal_parts, decimal_mean = partition_and_check_rule(decimal_nodes, 5, decimal_durations)

    assert decimal_mean == Fraction(1, 5)
    assert decimal_parts == {"tests/heavy.py": 2, "tests/other.py": 3, "tests/rest.py": 5}


def test_the_hosted_parts_assign_every_collected_test_exactly_once(
    collected_repository_inventory: list[str],
) -> None:
    part_count = len(ci_jobs()["python_part"]["strategy"]["matrix"]["part"])
    assert part_count == 14
    project = Path(__file__).resolve().parents[1]
    partition_and_check_rule(collected_repository_inventory, part_count, project / DURATIONS)


def test_committed_durations_balance_the_hosted_parts_within_fifteen_percent(
    collected_repository_inventory: list[str],
) -> None:
    part_count = len(ci_jobs()["python_part"]["strategy"]["matrix"]["part"])
    project = Path(__file__).resolve().parents[1]
    collected = collected_repository_inventory
    durations = project / DURATIONS
    parts = [
        selected_nodes(collected, index, part_count, durations=durations)
        for index in range(1, part_count + 1)
    ]
    equal_shares, proportionals, _, mean = expected_part_loads(collected, parts, durations)
    ceiling = mean * Fraction(115, 100)
    for index, (equal_share_load, proportional_load) in enumerate(
        zip(equal_shares, proportionals, strict=True), start=1
    ):
        assert equal_share_load <= ceiling, (index, equal_share_load, mean)
        assert proportional_load <= ceiling, (index, proportional_load, mean)


def migration_weight_share(weights: Mapping[str, Fraction]) -> tuple[Fraction, Fraction]:
    migration_weight = sum(
        (
            weight
            for module, weight in weights.items()
            if Path(module).stem.endswith(("_migration", "_migrations"))
        ),
        Fraction(0),
    )
    total_weight = sum(weights.values(), Fraction(0))
    return migration_weight, total_weight


def test_migration_modules_stay_within_five_percent_of_suite_weight(
    collected_repository_inventory: list[str],
) -> None:
    project = Path(__file__).resolve().parents[1]
    weights, _, _ = expected_module_weights(collected_repository_inventory, project / DURATIONS)
    migration_weight, total_weight = migration_weight_share(weights)
    assert total_weight > 0
    share_percent = float(migration_weight * 100 / total_weight)
    assert migration_weight * 20 <= total_weight, (
        f"Migration test modules weigh {float(migration_weight):.3f}s of "
        f"{float(total_weight):.3f}s ({share_percent:.2f}% > 5.00%). "
        "Retire applied migration data code (marking retired_data = True) and tests that only "
        "re-run applied migrations."
    )


@pytest.mark.parametrize(
    ("migration_seconds", "other_seconds", "within_ceiling"),
    [
        (Fraction(0), Fraction(100), True),
        (Fraction(5), Fraction(95), True),
        (Fraction(501, 100), Fraction(9499, 100), False),
    ],
    ids=["zero-percent", "exact-five-percent", "above-five-percent"],
)
def test_migration_share_ceiling_allows_five_percent_and_refuses_above(
    migration_seconds: Fraction, other_seconds: Fraction, within_ceiling: bool
) -> None:
    migration_weight, total_weight = migration_weight_share(
        {
            "tests/test_ledgered_migrations.py": migration_seconds,
            "tests/test_api.py": other_seconds,
        }
    )
    assert (migration_weight * 20 <= total_weight) is within_ceiling


LEDGER = "tests/test_ledgered_migrations.py"


def collected_timeouts(
    tmp_path: Path,
    *modules: str,
    options: tuple[str, ...] = (),
    **variables: str,
) -> dict[str, object]:
    project = Path(__file__).resolve().parents[1]
    environment = collection_environment(project)
    environment["PYTHONPATH"] = os.pathsep.join((str(tmp_path), str(project)))
    environment.update(variables)
    probe = tmp_path / "timeout_probe.py"
    probe.write_text(
        """import json
from pathlib import Path
import pytest

@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items):
    markers = {
        item.nodeid: [(mark.args, mark.kwargs) for mark in item.iter_markers("timeout")]
        for item in items
    }
    Path(__file__).with_suffix(".json").write_text(json.dumps(markers), encoding="utf-8")
""",
        encoding="utf-8",
    )
    args = [] if "PYTEST_DISABLE_PLUGIN_AUTOLOAD" in environment else ["--no-cov", "-n", "0"]
    result = run_command(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            *args,
            "-p",
            probe.stem,
            *options,
            *modules,
        ],
        project,
        environment,
        capture=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    markers = read_manifest(probe.with_suffix(".json"))
    assert {node.partition("::")[0] for node in markers} == set(modules)
    return markers


def test_migration_modules_get_their_own_time_limit(tmp_path: Path) -> None:
    project = Path(__file__).resolve().parents[1]
    settings = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    config = settings["tool"]["pytest"]
    assert config["timeout"] == "360"
    assert config["faulthandler_timeout"] == 300
    assert config["timeout_method"] == "thread"

    retired = "tests/test_retired_history_migrations.py"
    ordinary = "tests/test_update_clock.py"
    markers = collected_timeouts(tmp_path, LEDGER, retired, ordinary)
    assert {
        f"{LEDGER}::test_every_other_migration_is_applied_as_django_applies_it[fake]",
        f"{LEDGER}::test_the_migrate_command_applies_with_the_ledgered_executor_only_while_it_runs",
        f"{retired}::test_backward_plans_unapplying_retired_data_migrations_are_refused",
    } <= markers.keys()
    for node, timeouts in markers.items():
        assert timeouts == ([] if node.startswith(f"{ordinary}::") else [[[900], {}]]), node


@pytest.mark.parametrize(
    ("options", "environment", "expected"),
    [
        pytest.param((), {}, 900, id="default"),
        pytest.param(("--timeout=0",), {}, None, id="cli-disabled"),
        pytest.param(("--timeout=60",), {}, None, id="cli-shorter"),
        pytest.param((), {"PYTEST_TIMEOUT": "0"}, None, id="env-disabled"),
        pytest.param((), {"PYTEST_TIMEOUT": "60"}, None, id="env-shorter"),
        pytest.param(("-o", "timeout=0"), {}, None, id="override-disabled"),
        pytest.param(("-o", "timeout=60"), {}, None, id="override-shorter"),
        pytest.param(("-o", "timeout=1200"), {}, None, id="override-longer"),
        pytest.param(("-p", "explicit_timeout"), {}, 1200, id="existing-marker"),
        pytest.param(
            ("-p", "pytest_django.plugin", "-p", "pytest_timeout", "-o", "addopts=-q"),
            {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
            900,
            id="explicit-plugin",
        ),
    ],
)
def test_migration_timeout_respects_explicit_settings(
    tmp_path: Path, options: tuple[str, ...], environment: dict[str, str], expected: int | None
) -> None:
    if "explicit_timeout" in options:
        (tmp_path / "explicit_timeout.py").write_text(
            "import pytest\n"
            "@pytest.hookimpl(tryfirst=True)\n"
            "def pytest_collection_modifyitems(items):\n"
            "    for item in items:\n"
            "        item.add_marker(pytest.mark.timeout(1200))\n",
            encoding="utf-8",
        )
    markers = collected_timeouts(tmp_path, LEDGER, options=options, **environment)
    assert len(markers) == 11
    for node, timeouts in markers.items():
        assert timeouts == ([] if expected is None else [[[expected], {}]]), node


@pytest.mark.parametrize(
    ("options", "setting"),
    [
        pytest.param(("-p", "no:timeout"), "", id="no-plugin"),
        pytest.param((), "", id="no-limit"),
        pytest.param((), "timeout = 0", id="disabled"),
        pytest.param((), "timeout = 1200", id="longer"),
    ],
)
def test_migration_timeout_leaves_disabled_or_longer_limits_alone(
    tmp_path: Path, options: tuple[str, ...], setting: str
) -> None:
    config = tmp_path / "pytest.ini"
    config.write_text(
        "[pytest]\nDJANGO_SETTINGS_MODULE = tests.settings\npythonpath = .\n"
        f"markers =\n    migration: migration tests\n{setting}\n",
        encoding="utf-8",
    )
    options += ("-c", str(config), "--rootdir", str(Path(__file__).resolve().parents[1]))
    markers = collected_timeouts(tmp_path, LEDGER, options=options)
    assert len(markers) == 11
    for node, timeouts in markers.items():
        assert timeouts == [], node


def test_a_part_stopped_at_its_session_limit_still_writes_its_evidence_and_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    project = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(check, "__file__", str(tmp_path / "scripts" / "check.py"))
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/translations.py").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest]\naddopts = ["-q", "--cov=sample"]\n'
        '[tool.coverage.run]\nbranch = true\nrelative_files = true\nsource = ["sample"]\n'
        "[tool.coverage.report]\nfail_under = 100\n",
        encoding="utf-8",
    )
    (tmp_path / "sample").mkdir()
    (tmp_path / "sample/__init__.py").write_text(
        "import time\ndef wait(seconds):\n    time.sleep(seconds)\n", encoding="utf-8"
    )
    (tmp_path / "test_slow.py").write_text(
        "import pytest\nfrom sample import wait\n"
        "@pytest.mark.parametrize('case', range(12))\n"
        "def test_slow(case):\n    wait(1)\n",
        encoding="utf-8",
    )
    (tmp_path / "test_quick.py").write_text("def test_quick():\n    pass\n", encoding="utf-8")
    for name in list(os.environ):
        if name.startswith(("COV_CORE_", "COVERAGE_", "PYRACAST_TEST_SHARD")):
            monkeypatch.delenv(name)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTEST_PLUGINS", "pytest_cov,xdist.plugin,pytest_timeout")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    monkeypatch.setenv("PYTHONPATH", str(project))
    parts = tmp_path / "parts"
    first = parts / "python-part-1"

    stopped = check.main(
        [
            "--tests-only",
            "--shard",
            "1/2",
            "--shard-output",
            str(first),
            "--",
            "--session-timeout=2",
        ]
    )

    assert stopped != 0
    for name in ("manifest.json", "results.json", "coverage.dat"):
        assert (first / name).is_file(), name
    manifest = read_manifest(first / "manifest.json")
    selected = manifest["selected"]
    assert isinstance(selected, list)
    not_run = len(set(selected) - read_manifest(first / "results.json").keys())
    assert not_run
    collected = manifest["collected"]
    assert isinstance(collected, list)
    write_shard(parts, 2, collected, durations=tmp_path / DURATIONS)
    capfd.readouterr()

    assert check.main(["--combine-shards", str(parts), "--parts", "2"]) == 1

    reason = f"{not_run} selected tests did not run"
    assert (
        f"Python coverage not measured: part 1 is incomplete ({reason})." in capfd.readouterr().out
    )
    assert not (tmp_path / "coverage.xml").exists()


CLOSER_NODES = ["tests/a.py::test_first", "tests/b.py::test_second"]
TEST_LIMIT = '[tool.pytest]\ntimeout = "360"\n'


def result_of(state: str, seconds: float = 1.0) -> dict[str, object]:
    return {"outcome": state, "reason": None, "seconds": seconds}


def closer_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    nodes: list[str] = CLOSER_NODES,
    pytest_table: str = "",
    source: str = "value = 1\n",
) -> Path:
    monkeypatch.setattr(check, "__file__", str(tmp_path / "scripts" / "check.py"))
    (tmp_path / "pyproject.toml").write_text(
        f"{pytest_table}[tool.coverage.run]\nbranch = true\nrelative_files = true\n"
        "[tool.coverage.report]\nfail_under = 100\n",
        encoding="utf-8",
    )
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")

    def collect(out: Path, root: Path, env: dict[str, str]) -> int:
        out.write_text(json.dumps(nodes), encoding="utf-8")
        return 0

    monkeypatch.setattr(check, "collect_tests", collect)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    return tmp_path / "parts"


def close_parts(tmp_path: Path) -> int:
    return check.main(["--combine-shards", str(tmp_path / "parts"), "--parts", "2"])


def step_file(tmp_path: Path, name: str) -> str:
    path = tmp_path / name
    return unescape(path.read_text(encoding="utf-8")) if path.is_file() else ""


def test_the_closer_combines_the_hosted_parts_in_numeric_order_and_rejects_extras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    part_count = len(ci_jobs()["python_part"]["strategy"]["matrix"]["part"])
    assert part_count == 14
    assert parse_shard("14/14") == (14, 14)
    for invalid in ("0/14", "15/14"):
        with pytest.raises(ValueError, match="shard"):
            parse_shard(invalid)

    modules = [f"tests/test_{index:02}.py" for index in range(25)]
    nodes = [f"{module}::test_example" for module in modules]
    parts = closer_checkout(tmp_path, monkeypatch, nodes=nodes)
    table = tmp_path / DURATIONS
    table.parent.mkdir(parents=True)
    table.write_text(json.dumps(dict.fromkeys(modules[:-1], 1.0)), encoding="utf-8")
    for index in range(1, part_count + 1):
        write_shard(parts, index, nodes, count=part_count, durations=table)

    command = ["--combine-shards", str(parts), "--parts", str(part_count)]
    assert check.main(command) == 0
    assert read_manifest(tmp_path / "test-results.json") == dict.fromkeys(
        nodes, result_of("passed")
    )
    assert read_manifest(tmp_path / "test-durations.json") == dict.fromkeys(modules, 1.0)
    summary = step_file(tmp_path, "summary.md")
    assert re.findall(r"Part (\d+):", summary) == [str(i) for i in range(1, part_count + 1)]
    assert f"Not in the table: {modules[-1]}" in summary

    (parts / "python-part-15").mkdir()
    assert check.main(command) == 2
    assert "Invalid test part artifact: python-part-15" in capsys.readouterr().err


def test_the_closer_reports_coverage_while_tests_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parts = closer_checkout(tmp_path, monkeypatch)
    write_shard(parts, 1, CLOSER_NODES, results={CLOSER_NODES[0]: result_of("failed")})
    write_shard(parts, 2, CLOSER_NODES, results={CLOSER_NODES[1]: result_of("error")})

    assert close_parts(tmp_path) == 1

    red = "Python coverage 100 %, measured while 2 tests failed."
    log = capsys.readouterr().out
    assert red in log
    assert all(node in log for node in CLOSER_NODES)
    assert (tmp_path / "coverage.xml").is_file()
    assert set(read_manifest(tmp_path / "test-results.json")) == set(CLOSER_NODES)
    assert not (tmp_path / "test-durations.json").exists()
    assert step_file(tmp_path, "output").splitlines() == ["failed-tests=2"]
    assert red in step_file(tmp_path, "summary.md")


@pytest.mark.parametrize(
    ("case", "reasons"),
    [
        ("absent root", {1: "no evidence uploaded", 2: "no evidence uploaded"}),
        ("only part 2", {1: "no evidence uploaded"}),
        ("no manifest", {1: "manifest.json was not uploaded"}),
        ("no results", {1: "results.json was not uploaded"}),
        ("no coverage", {1: "coverage.dat was not uploaded"}),
        ("corrupt coverage", {1: "unreadable coverage data"}),
        ("not run", {1: "1 selected tests did not run"}),
        ("crashed", {1: f"a worker ended while running {CLOSER_NODES[0]}"}),
        ("incomplete", {1: f"{CLOSER_NODES[0]} did not finish"}),
        ("awaiting teardown", {1: f"{CLOSER_NODES[0]} did not finish"}),
    ],
)
def test_an_incomplete_part_is_named_and_yields_no_percentage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    reasons: dict[int, str],
) -> None:
    parts = closer_checkout(tmp_path, monkeypatch)
    if case != "absent root":
        results: dict[str, object] | None = (
            {}
            if case == "not run"
            else {CLOSER_NODES[0]: result_of(case)}
            if case in {"crashed", "incomplete", "awaiting teardown"}
            else None
        )
        first = write_shard(parts, 1, CLOSER_NODES, results=results)
        write_shard(parts, 2, CLOSER_NODES)
        if case == "only part 2":
            shutil.rmtree(first)
        missing = {
            "no manifest": "manifest.json",
            "no results": "results.json",
            "no coverage": "coverage.dat",
        }
        if case in missing:
            (first / missing[case]).unlink()
        if case == "corrupt coverage":
            (first / "coverage.dat").write_bytes(b"coverage")

    assert close_parts(tmp_path) == 1

    expected = [
        f"Python coverage not measured: part {index} is incomplete ({reason})."
        for index, reason in sorted(reasons.items())
    ]
    log = capsys.readouterr().out
    assert [line for line in log.splitlines() if "coverage not measured" in line] == expected
    assert all(line in step_file(tmp_path, "summary.md") for line in expected)
    assert not (tmp_path / "coverage.xml").exists()
    assert not step_file(tmp_path, "output")


@pytest.mark.parametrize("defect", ["part count", "outcome"])
def test_evidence_that_contradicts_its_run_is_refused_as_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], defect: str
) -> None:
    parts = closer_checkout(tmp_path, monkeypatch)
    first = write_shard(
        parts,
        1,
        CLOSER_NODES,
        results={CLOSER_NODES[0]: result_of("lost")} if defect == "outcome" else None,
    )
    write_shard(parts, 2, CLOSER_NODES, results={CLOSER_NODES[1]: result_of("crashed")})
    if defect == "part count":
        manifest = read_manifest(first / "manifest.json")
        manifest["count"] = 3
        (first / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert close_parts(tmp_path) == 2

    assert "Invalid test shards" in capsys.readouterr().err
    assert not (tmp_path / "coverage.xml").exists()


def test_combined_coverage_below_the_floor_still_writes_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parts = closer_checkout(tmp_path, monkeypatch, source="value = 1\nif value:\n    other = 2\n")
    for index in (1, 2):
        write_shard(parts, index, CLOSER_NODES)

    assert close_parts(tmp_path) != 0

    assert (tmp_path / "coverage.xml").is_file()
    assert (tmp_path / "test-durations.json").is_file()
    assert step_file(tmp_path, "output").splitlines() == ["failed-tests=0"]


UNBOUNDED_TABLES = {
    "no limit": "",
    "zero limit": '[tool.pytest]\ntimeout = "0"\n',
    "negative limit": '[tool.pytest]\ntimeout = "-1"\n',
}


@pytest.mark.parametrize("case", ["unbalanced", "balanced", "red", *UNBOUNDED_TABLES])
def test_the_closer_summary_shows_balance_missing_modules_and_the_bound_margin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    parts = closer_checkout(
        tmp_path, monkeypatch, pytest_table=UNBOUNDED_TABLES.get(case, TEST_LIMIT)
    )
    table = tmp_path / DURATIONS
    table.parent.mkdir(parents=True)
    measured = {"tests/a.py": 1.0} | ({"tests/b.py": 1.0} if case == "balanced" else {})
    table.write_text(json.dumps(measured), encoding="utf-8")
    first, second = (200.0, 190.0) if case == "balanced" else (250.0, 200.0)
    write_shard(
        parts,
        1,
        CLOSER_NODES,
        durations=table,
        results={CLOSER_NODES[0]: result_of("passed", first)},
    )
    write_shard(
        parts,
        2,
        CLOSER_NODES,
        durations=table,
        results={CLOSER_NODES[1]: result_of("failed" if case == "red" else "passed", second)},
    )

    assert close_parts(tmp_path) == (1 if case == "red" else 0)

    summary = step_file(tmp_path, "summary.md")
    assert f"Part 1: {first:.0f} s" in summary
    assert f"Part 2: {second:.0f} s" in summary
    refresh = "Refresh tests/support/test-durations.json from this run's test-durations artifact."
    unbalanced = case == "unbalanced" or case in UNBOUNDED_TABLES
    assert (refresh in summary) is unbalanced
    assert ("Not in the table: tests/b.py" in summary) is unbalanced
    bounded_slow_test = case in {"unbalanced", "red"}
    margin = f"{CLOSER_NODES[0]} took 250 s, more than two thirds of the 360-s test limit."
    assert (margin in summary) is bounded_slow_test
    assert ("-s test limit." in summary) is bounded_slow_test
