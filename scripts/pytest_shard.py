import json
import os
import platform
import re
import time
from collections import defaultdict
from collections.abc import Generator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, isfinite
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

import pytest
from coverage import CoverageData, CoverageException

if TYPE_CHECKING or __package__:
    from scripts.ci_summary import append_summary, literal_markdown, plain_text
else:
    from ci_summary import append_summary, literal_markdown, plain_text

DURATIONS = Path("tests/support/test-durations.json")
# Browser scenarios run in their own job: the parts neither import nor weigh them.
BROWSER_SCENARIOS = "tests/e2e"
ARTIFACT = re.compile(r"python-part-([1-9][0-9]*)")
# A test this slow is placed by its own time: slices of its module would be uneven.
SLOW_TEST_SECONDS = 30
# pytest-django sets these up one after the other for the first database test of a worker.
SHARED_PREPARATION = ("django_db_modify_db_settings", "django_db_setup")
SHARED_PREPARATION_SECONDS = "shared_preparation_seconds"
TEST_PHASES = ("setup", "call", "teardown")
WORKER_ENDED = "worker ended"
FAILURE_PHASES = (*TEST_PHASES, WORKER_ENDED)
WORKER_ENDED_TEXT = (
    "the test ran past its time limit or crashed its worker. "
    "A hung test's stack is in this step's log."
)
EVIDENCE_FILES = ("manifest.json", "results.json", "coverage.dat")
UNFINISHED = {"incomplete", "awaiting teardown"}
FAILED = {"failed", "error"}


def parse_shard(value: str) -> tuple[int, int]:
    index, count = (int(part) for part in value.split("/"))
    if not 1 <= index <= count:
        raise ValueError("A shard must be INDEX/COUNT with 1 <= INDEX <= COUNT")
    return index, count


def module_of(name: str) -> str:
    return name.partition("::")[0]


def suite_modules(config: pytest.Config) -> list[str]:
    root = config.rootpath
    browser = root / BROWSER_SCENARIOS
    return sorted(
        {
            path.relative_to(root).as_posix()
            for directory in config.getini("testpaths") or ["."]
            for pattern in config.getini("python_files")
            for path in (root / directory).rglob(pattern)
            if not path.is_relative_to(browser)
        }
    )


def modules_to_share(config: pytest.Config) -> list[str]:
    """The modules the command names, or the whole suite."""
    root = config.rootpath
    named = [root / module_of(argument) for argument in config.args]
    if named and all(path.is_file() for path in named):
        return sorted({path.relative_to(root).as_posix() for path in named})
    return suite_modules(config)


def measured_seconds(durations: Path) -> dict[str, Fraction]:
    if not durations.is_file():
        return {}
    table: dict[str, Fraction] = json.loads(
        durations.read_text(encoding="utf-8"), parse_float=Fraction, parse_int=Fraction
    )
    return table


@dataclass(frozen=True)
class Unit:
    """A slow test, or every `pieces`-th of the other tests of its module."""

    seconds: Fraction
    module: str
    slow_test: str = ""
    slot: int = 0
    pieces: int = 1


def shared_out(modules: list[str], measured: dict[str, Fraction], count: int) -> list[list[Unit]]:
    """Give every part its units from module names alone, so that a part imports only its own."""
    slow = [test for test in measured if "::" in test and module_of(test) in modules]
    known = [measured[module] for module in modules if module in measured]
    typical = sum(known, Fraction(0)) / len(known) if known else Fraction(1)
    total = sum(known, sum((measured[test] for test in slow), Fraction(0)))
    units = [Unit(measured[test], module_of(test), slow_test=test) for test in slow]
    for position, module in enumerate(modules):
        seconds = measured.get(module, typical)
        # Half a part at most, so a module that grows after its measurement does not fill one part.
        # One nobody measured may be the slowest of all, so every part takes its share.
        pieces = max(1, ceil(seconds * count * 2 / (total or 1))) if module in measured else count
        # Strided slices interleave parametrised cases of one test function across pieces. The first
        # slice moves on from module to module: a short module leaves its last slices empty.
        units.extend(
            Unit(seconds / pieces, module, slot=(piece - position) % pieces, pieces=pieces)
            for piece in range(pieces)
        )
    parts: list[list[Unit]] = [[] for _ in range(count)]
    loads = [Fraction(0)] * count
    for unit in sorted(units, key=lambda unit: (-unit.seconds, unit.module, unit.slow_test)):
        target = min(range(count), key=lambda part: (loads[part], part))
        parts[target].append(unit)
        loads[target] += unit.seconds
    return parts


def selected_seconds(
    nodes: list[str], units: list[Unit], measured: dict[str, Fraction]
) -> dict[str, Fraction]:
    """Name the tests of the units, each with the seconds it is expected to take."""
    slow = {node for node in nodes if node in measured}
    others: dict[str, list[str]] = defaultdict(list)
    for node in sorted(set(nodes) - slow):
        others[module_of(node)].append(node)
    selected: dict[str, Fraction] = {}
    for unit in units:
        if unit.slow_test:
            chosen = [unit.slow_test] if unit.slow_test in slow else []
        else:
            chosen = others[unit.module][unit.slot :: unit.pieces]
        selected |= {node: unit.seconds / len(chosen) for node in chosen}
    return selected


def run_identity() -> dict[str, str]:
    # Shards of different attempts of one run combine: a partial re-run repeats only failed shards.
    return {
        "sha": os.environ.get("GITHUB_SHA", "local"),
        "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "platform": platform.system(),
        "python": platform.python_version(),
    }


class PartSelection:
    def __init__(self, shard: str, config: pytest.Config) -> None:
        self.index, self.count = parse_shard(shard)
        self.modules = modules_to_share(config)
        self.measured = measured_seconds(config.rootpath / DURATIONS)
        self.units = shared_out(self.modules, self.measured, self.count)[self.index - 1]
        others = set(self.modules) - {unit.module for unit in self.units}
        self.not_run_here = {config.rootpath / path for path in (BROWSER_SCENARIOS, *others)}

    def pytest_ignore_collect(self, collection_path: Path) -> bool | None:
        return True if collection_path in self.not_run_here else None

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(
        self, config: pytest.Config, items: list[pytest.Item]
    ) -> None:
        collected = sorted(item.nodeid for item in items)
        seconds = selected_seconds(collected, self.units, self.measured)
        if not seconds:
            raise pytest.UsageError("The test shard is empty")
        worker = getattr(config, "workerinput", {"workerid": "main", "workercount": 1})
        config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in seconds])
        slowest_first = sorted(
            (item for item in items if item.nodeid in seconds),
            key=lambda item: -seconds[item.nodeid],
        )
        # xdist cuts the order into one run for each worker, the shorter runs first, so each worker
        # starts slow and ends quick.
        workers = worker["workercount"]
        items[:] = [
            item for first in reversed(range(workers)) for item in slowest_first[first::workers]
        ]
        manifest = {
            "index": self.index,
            "count": self.count,
            "modules": self.modules,
            "collected": collected,
            "selected": sorted(seconds),
            "identity": run_identity(),
        }
        output = Path(os.environ["PYRACAST_TEST_SHARD_OUTPUT"])
        (output / f"collection-{worker['workerid']}.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )


class SharedPreparation:
    """Record how much of a test's time prepared the database that all its worker's tests share."""

    def __init__(self) -> None:
        self.seconds = 0.0

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[object]
    ) -> Generator[None, object, object]:
        started = time.perf_counter()
        try:
            return (yield)
        finally:
            if fixturedef.argname in SHARED_PREPARATION:
                self.seconds += time.perf_counter() - started

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self) -> Generator[None, pytest.TestReport, pytest.TestReport]:
        report = yield
        report.user_properties.append((SHARED_PREPARATION_SECONDS, self.seconds))
        self.seconds = 0.0
        return report


def first_failure_line(report: pytest.TestReport | pytest.CollectReport) -> str:
    representation = report.longrepr
    crash = getattr(representation, "reprcrash", None)
    message: str = getattr(crash, "message", None) or str(representation)
    for line in message.splitlines():
        if text := plain_text(line).strip():
            return text[:300]
    return "See the full pytest report in this step's log."


class PytestFailures:
    def __init__(self, shard: str | None, summary: str | None) -> None:
        self.heading = f"Python part {shard}" if shard else "Browser scenarios"
        self.log_prefix = "Python shard failed" if shard else "Browser scenario failed"
        self.summary = summary
        self.test_failures: dict[str, list[tuple[str, str]]] = defaultdict(list)
        self.collection_errors: set[tuple[str, str]] = set()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if not report.failed:
            return
        node = report.nodeid
        brief = first_failure_line(report)
        # xdist reports a worker that ended mid-test under the phase "???".
        phase = report.when if report.when in TEST_PHASES else WORKER_ENDED
        print(f"\n{self.log_prefix} [{phase}] {plain_text(node)}: {brief}", flush=True)
        self.test_failures[node].append(
            (phase, brief if phase in TEST_PHASES else WORKER_ENDED_TEXT)
        )

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.collection_errors.add((report.nodeid or "pytest", first_failure_line(report)))

    def pytest_sessionfinish(self, exitstatus: int) -> None:
        lines: list[str] = []
        if self.test_failures:
            lines.extend((f"Failed tests ({len(self.test_failures)}):", ""))
            for node, failures in sorted(self.test_failures.items()):
                for phase, message in sorted(
                    failures, key=lambda failure: FAILURE_PHASES.index(failure[0])
                ):
                    lines.append(
                        f"- {literal_markdown(node)} [{phase}]: {literal_markdown(message)}"
                    )
        lines.extend(
            f"- Collection error: {literal_markdown(node)} — {literal_markdown(message)}"
            for node, message in sorted(self.collection_errors)
        )
        if not lines and exitstatus:
            lines.append(f"Pytest exited with status {exitstatus}. See this step's log.")
        if lines:
            append_summary(self.summary, self.heading, lines)


class TestOutcome(TypedDict):
    outcome: str
    reason: str | None
    seconds: float
    shared_preparation_seconds: float


def own_seconds(outcome: TestOutcome) -> float:
    return max(0.0, outcome["seconds"] - outcome["shared_preparation_seconds"])


class ShardResults:
    def __init__(self, output: Path) -> None:
        self.output = output
        self.results: dict[str, TestOutcome] = {}
        self.session_stop: BaseException | None = None

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        node = report.nodeid
        previous = self.results.get(node)
        if previous is None:
            previous = self.results[node] = {
                "outcome": "incomplete",
                "reason": None,
                "seconds": 0.0,
                "shared_preparation_seconds": 0.0,
            }
        elif report.when == "setup":
            previous.update({"outcome": "duplicate", "reason": None})
        previous["seconds"] += report.duration
        previous["shared_preparation_seconds"] += sum(
            cast("float", value)
            for name, value in report.user_properties
            if name == SHARED_PREPARATION_SECONDS
        )
        if previous["outcome"] == "duplicate":
            return
        if report.when not in TEST_PHASES:
            previous.update({"outcome": "crashed", "reason": None})
        elif report.failed:
            previous.update(
                {"outcome": "failed" if report.when == "call" else "error", "reason": None}
            )
        elif report.skipped and previous["outcome"] in UNFINISHED:
            reason = report.longrepr
            previous.update(
                {
                    "outcome": "skipped",
                    "reason": str(reason[2]) if isinstance(reason, tuple) else str(reason),
                }
            )
        elif report.when == "call" and previous["outcome"] == "incomplete":
            previous["outcome"] = "awaiting teardown"
        elif report.when == "teardown" and previous["outcome"] == "awaiting teardown":
            previous["outcome"] = "passed"

    # pytest-cov saves coverage only when the test loop returns, so the session-timeout stop is
    # held inside its wrapper and raised again outside it.
    @pytest.hookimpl(wrapper=True, trylast=True, specname="pytest_runtestloop")
    def pytest_runtestloop_inner(self, session: pytest.Session) -> Generator[None, object, object]:
        try:
            return (yield)
        except (session.Failed, KeyboardInterrupt) as stop:
            if not str(stop).startswith("session-timeout"):
                raise
            self.session_stop = stop
            return True

    @pytest.hookimpl(wrapper=True, tryfirst=True, specname="pytest_runtestloop")
    def pytest_runtestloop_outer(self) -> Generator[None, object, object]:
        result = yield
        if self.session_stop is not None:
            raise self.session_stop
        return result

    def pytest_sessionfinish(self) -> None:
        (self.output / "results.json").write_text(json.dumps(self.results), encoding="utf-8")


class CollectedPart:
    """One of the equal slices of the collected tests, for a suite no weights describe."""

    def __init__(self, index: int, count: int) -> None:
        self.index, self.count = index, count

    # Last, so that the slices share what the marker expression kept.
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(
        self, config: pytest.Config, items: list[pytest.Item]
    ) -> None:
        kept = set(sorted(item.nodeid for item in items)[self.index - 1 :: self.count])
        if not kept:
            raise pytest.UsageError("The test part is empty")
        config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in kept])
        items[:] = [item for item in items if item.nodeid in kept]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--part", type=parse_shard, help="run only part INDEX/COUNT of the collected tests"
    )


def pytest_configure(config: pytest.Config) -> None:
    if part := config.getoption("part"):
        config.pluginmanager.register(CollectedPart(*part))
    shard = os.environ.get("PYRACAST_TEST_SHARD")
    if shard is not None:
        config.pluginmanager.register(PartSelection(shard, config))
        config.pluginmanager.register(SharedPreparation())
    if hasattr(config, "workerinput"):
        return
    if shard is not None:
        config.pluginmanager.register(ShardResults(Path(os.environ["PYRACAST_TEST_SHARD_OUTPUT"])))
    config.pluginmanager.register(PytestFailures(shard, os.environ.get("GITHUB_STEP_SUMMARY")))


def read_manifest(path: Path) -> dict[str, object]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Invalid shard manifest: {path}")
    return value


def finish_shard(output: Path) -> None:
    manifests = [read_manifest(path) for path in sorted(output.glob("collection-*.json"))]
    if not manifests or any(manifest != manifests[0] for manifest in manifests):
        raise ValueError("Test workers did not collect the same shard")
    (output / "manifest.json").write_text(json.dumps(manifests[0]), encoding="utf-8")


def downloaded_shards(root: Path, count: int) -> dict[int, Path]:
    # An absent root means no part uploaded evidence: a download of zero artifacts succeeds.
    if not root.is_dir():
        return {}
    found: dict[int, Path] = {}
    for output in sorted(root.iterdir()):
        match = ARTIFACT.fullmatch(output.name)
        if not match or not output.is_dir() or int(match[1]) > count:
            raise ValueError(f"Invalid test part artifact: {output.name}")
        found[int(match[1])] = output
    return found


def present(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def require_selection(
    output: Path, selected: list[str] | None, results: dict[str, object], executed: set[str]
) -> None:
    foreign = [] if selected is None else sorted(results.keys() - set(selected))
    repeated = sorted(results.keys() & executed)
    if foreign or repeated:
        raise ValueError(
            f"{output.name} test results differ from its selection. "
            f"Run twice: {repeated}. Unexpected: {foreign}."
        )


def valid_seconds(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and isfinite(value)
        and value >= 0
    )


def valid_outcome(result: dict[str, object]) -> bool:
    reason = result.get("reason")
    if result.get("outcome") == "skipped":
        return isinstance(reason, str)
    return reason is None and result.get("outcome") in {
        "passed",
        "crashed",
        *FAILED,
        *UNFINISHED,
    }


def recorded_outcomes(output: Path, results: dict[str, object]) -> dict[str, TestOutcome]:
    for node, result in results.items():
        if not isinstance(result, dict) or not valid_outcome(result):
            raise ValueError(f"{output.name} has an invalid outcome: {node}")
        if not all(
            valid_seconds(result.get(key)) for key in ("seconds", SHARED_PREPARATION_SECONDS)
        ):
            raise ValueError(f"{output.name} has invalid elapsed seconds: {node}")
    return cast("dict[str, TestOutcome]", results)


def readable_branch_coverage(path: Path) -> bool:
    data = CoverageData(basename=str(path), read_only=True)
    try:
        data.read()
        files = data.measured_files()
        if not files or not data.has_arcs():
            return False
        for file in files:
            data.arcs(file)
    except CoverageException:
        return False
    finally:
        data.close(force=True)
    return True


def coverage_readability(candidates: list[tuple[int, Path]]) -> dict[int, bool]:
    workers = min(len(candidates), os.process_cpu_count() or 1)
    # CoverageData reads SQLite rows under the GIL; separate processes scale across runner cores.
    if workers > 1 and len(candidates) >= 4:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(readable_branch_coverage, (path for _, path in candidates)))
        return dict(zip((index for index, _ in candidates), results, strict=True))
    return {index: readable_branch_coverage(path) for index, path in candidates}


def incompleteness(
    output: Path,
    selected: list[str],
    results: dict[str, TestOutcome],
    *,
    coverage_readable: bool | None = None,
) -> str | None:
    for name in EVIDENCE_FILES:
        if not present(output / name):
            return f"{name} was not uploaded"
    readable = (
        readable_branch_coverage(output / "coverage.dat")
        if coverage_readable is None
        else coverage_readable
    )
    if not readable:
        return "unreadable coverage data"
    outcomes = {node: result["outcome"] for node, result in sorted(results.items())}
    if crashed := [node for node, outcome in outcomes.items() if outcome == "crashed"]:
        return f"a worker ended while running {crashed[0]}"
    if unfinished := [node for node, outcome in outcomes.items() if outcome in UNFINISHED]:
        return f"{unfinished[0]} did not finish"
    if not_run := len(set(selected) - results.keys()):
        return f"{not_run} selected tests did not run"
    return None


@dataclass(frozen=True)
class PartEvidence:
    index: int
    coverage: Path
    results: dict[str, TestOutcome]

    @property
    def seconds(self) -> float:
        return sum(own_seconds(outcome) for outcome in self.results.values())


@dataclass(frozen=True)
class ShardEvidence:
    parts: list[PartEvidence]
    collected: list[str]
    incomplete: dict[int, str]

    @property
    def files(self) -> list[Path]:
        return [part.coverage for part in self.parts]

    @property
    def results(self) -> dict[str, TestOutcome]:
        return {node: outcome for part in self.parts for node, outcome in part.results.items()}

    @property
    def failures(self) -> dict[str, str]:
        return {
            node: outcome["outcome"]
            for node, outcome in sorted(self.results.items())
            if outcome["outcome"] in FAILED
        }

    def durations(self) -> dict[str, float]:
        totals = dict.fromkeys(map(module_of, self.results), 0.0)
        for node, outcome in self.results.items():
            seconds = own_seconds(outcome)
            name = node if seconds >= SLOW_TEST_SECONDS else module_of(node)
            totals[name] = totals.get(name, 0.0) + seconds
        return {name: round(seconds, 3) for name, seconds in sorted(totals.items())}


def checked_names(manifest: dict[str, object], key: str) -> list[str]:
    names = manifest.get(key)
    if (
        not isinstance(names, list)
        or not all(isinstance(name, str) for name in names)
        or names != sorted(set(names))
    ):
        raise ValueError(f"Invalid {key} in a test shard manifest")
    return names


def collected_inventory(
    manifests: dict[int, dict[str, object]], modules: list[str], inventory: list[str] | None
) -> list[str]:
    parts = [set(checked_names(manifest, "collected")) for manifest in manifests.values()]
    collected = sorted(set().union(*parts) if inventory is None else inventory)
    if outside := sorted(set(map(module_of, collected)) - set(modules)):
        raise ValueError(f"No shard was given the tests of {outside}")
    return collected


def require_provenance(
    output: Path, expected: dict[str, object], manifest: dict[str, object]
) -> None:
    for key, value in expected.items():
        found = manifest.get(key)
        if found != value:
            if isinstance(value, list) and isinstance(found, list):
                found = sorted(set(value) ^ set(found))
            raise ValueError(f"{output.name} test shard differs in its {key}: {found}")


def validate_shards(
    outputs: dict[int, Path],
    count: int,
    *,
    durations: Path = DURATIONS,
    inventory: list[str] | None = None,
) -> ShardEvidence:
    manifests = {
        index: read_manifest(output / "manifest.json")
        for index, output in sorted(outputs.items())
        if present(output / "manifest.json")
    }
    modules = checked_names(next(iter(manifests.values())), "modules") if manifests else []
    collected = collected_inventory(manifests, modules, inventory) if manifests else []
    measured = measured_seconds(durations)
    shares = shared_out(modules, measured, count)
    parts: list[PartEvidence] = []
    incomplete: dict[int, str] = {}
    executed: set[str] = set()
    checked: list[tuple[int, Path, list[str], dict[str, TestOutcome]]] = []
    coverage_candidates: list[tuple[int, Path]] = []
    for index in range(1, count + 1):
        output = outputs.get(index)
        if output is None:
            incomplete[index] = "no evidence uploaded"
            continue
        selected: list[str] | None = None
        if index in manifests:
            units = shares[index - 1]
            own_modules = {unit.module for unit in units}
            own_tests = [node for node in collected if module_of(node) in own_modules]
            selected = sorted(selected_seconds(own_tests, units, measured))
            expected = {
                "index": index,
                "count": count,
                "identity": run_identity(),
                "modules": modules,
                "collected": own_tests,
                "selected": selected,
            }
            require_provenance(output, expected, manifests[index])
        recorded = (
            read_manifest(output / "results.json") if present(output / "results.json") else {}
        )
        require_selection(output, selected, recorded, executed)
        results = recorded_outcomes(output, recorded)
        executed.update(results)
        checked.append((index, output, selected or [], results))
        if all(present(output / name) for name in EVIDENCE_FILES):
            coverage_candidates.append((index, output / "coverage.dat"))
    readable = coverage_readability(coverage_candidates)
    for index, output, selected_nodes, results in checked:
        if reason := incompleteness(
            output,
            selected_nodes,
            results,
            coverage_readable=readable.get(index),
        ):
            incomplete[index] = reason
        else:
            parts.append(PartEvidence(index, output / "coverage.dat", results))
    # The parts and their shares come from one calculation; only this notices a test it left out.
    if not incomplete and (left_out := sorted(set(collected) - executed)):
        raise ValueError(f"No shard ran {left_out}")
    return ShardEvidence(parts, collected, incomplete)
