import json
import os
import platform
import re
from collections import defaultdict
from collections.abc import Generator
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
ARTIFACT = re.compile(r"python-part-([1-9][0-9]*)")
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
    if not 1 <= index <= count or count < 2:
        raise ValueError("A shard must be INDEX/COUNT with 1 <= INDEX <= COUNT and COUNT >= 2")
    return index, count


def module_pieces(
    name: str, group: list[str], weight: Fraction, total: Fraction, count: int, *, measured: bool
) -> list[tuple[Fraction, str, int, list[str]]]:
    if not measured or total <= 0 or weight * count * 2 <= total or len(group) == 1:
        return [(weight, name, 0, group)]
    # Half a part at most, so a module that grows after its measurement does not fill one part.
    pieces = min(len(group), ceil(weight * count * 2 / total))
    share = weight / pieces
    # Strided slices interleave parametrised cases of one test function across pieces.
    return [(share, name, slot, group[slot::pieces]) for slot in range(pieces)]


def selected_nodes(
    nodes: list[str], index: int, count: int, *, durations: Path = DURATIONS
) -> list[str]:
    groups: dict[str, list[str]] = defaultdict(list)
    for node in sorted(nodes):
        groups[node.split("::", 1)[0]].append(node)
    timings: dict[str, Fraction] = (
        json.loads(durations.read_text(encoding="utf-8"), parse_float=Fraction, parse_int=Fraction)
        if durations.is_file()
        else {}
    )
    known = groups.keys() & timings.keys()
    measured_total = sum((timings[name] for name in known), Fraction(0))
    measured_count = sum(len(groups[name]) for name in known)
    seconds_per_test = measured_total / measured_count if measured_count else Fraction(1)
    weights = {
        name: timings[name] if name in known else len(group) * seconds_per_test
        for name, group in groups.items()
    }
    total = sum(weights.values(), Fraction(0))
    units = [
        unit
        for name, group in groups.items()
        for unit in module_pieces(name, group, weights[name], total, count, measured=name in known)
    ]
    shards: list[list[str]] = [[] for _ in range(count)]
    totals = [Fraction(0)] * count
    for weight, _, _, piece in sorted(units, key=lambda unit: (-unit[0], unit[1], unit[2])):
        target = min(range(count), key=lambda slot: (totals[slot], slot))
        shards[target].extend(piece)
        totals[target] += weight
    return sorted(shards[index - 1])


def run_identity() -> dict[str, str]:
    # Shards of different attempts of one run combine: a partial re-run repeats only failed shards.
    return {
        "sha": os.environ.get("GITHUB_SHA", "local"),
        "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "platform": platform.system(),
        "python": platform.python_version(),
    }


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    value = os.environ.get("PYRACAST_TEST_SHARD")
    if value is None:
        return
    index, count = parse_shard(value)
    nodes = sorted(item.nodeid for item in items)
    selected = selected_nodes(nodes, index, count, durations=config.rootpath / DURATIONS)
    if not selected:
        raise pytest.UsageError("The test shard is empty")
    selected_set = set(selected)
    deselected = [item for item in items if item.nodeid not in selected_set]
    items[:] = [item for item in items if item.nodeid in selected_set]
    config.hook.pytest_deselected(items=deselected)
    manifest = {
        "index": index,
        "count": count,
        "collected": nodes,
        "selected": selected,
        "identity": run_identity(),
    }
    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    output = Path(os.environ["PYRACAST_TEST_SHARD_OUTPUT"])
    (output / f"collection-{worker}.json").write_text(json.dumps(manifest), encoding="utf-8")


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
            }
        elif report.when == "setup":
            previous.update({"outcome": "duplicate", "reason": None})
        previous["seconds"] += report.duration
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


def pytest_configure(config: pytest.Config) -> None:
    if hasattr(config, "workerinput"):
        return
    shard = os.environ.get("PYRACAST_TEST_SHARD")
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
        if not valid_seconds(result.get("seconds")):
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


def incompleteness(
    output: Path, selected: list[str], results: dict[str, TestOutcome]
) -> str | None:
    for name in EVIDENCE_FILES:
        if not present(output / name):
            return f"{name} was not uploaded"
    if not readable_branch_coverage(output / "coverage.dat"):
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
        return sum(outcome["seconds"] for outcome in self.results.values())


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
        totals: dict[str, float] = defaultdict(float)
        for node, outcome in self.results.items():
            totals[node.split("::", 1)[0]] += outcome["seconds"]
        return {name: round(seconds, 3) for name, seconds in sorted(totals.items())}


def collected_inventory(
    manifests: dict[int, dict[str, object]], inventory: list[str] | None
) -> list[str]:
    collected = next(iter(manifests.values())).get("collected")
    if (
        not isinstance(collected, list)
        or not collected
        or not all(isinstance(node, str) for node in collected)
        or collected != sorted(set(collected))
    ):
        raise ValueError("Invalid collected test inventory")
    if inventory is not None and collected != inventory:
        difference = sorted(set(collected) ^ set(inventory))
        raise ValueError(f"Shards differ from the independent collection: {difference}")
    return collected


def require_provenance(
    output: Path,
    index: int,
    count: int,
    manifest: dict[str, object],
    collected: list[str],
    durations: Path,
) -> list[str]:
    selected = selected_nodes(collected, index, count, durations=durations)
    if (
        manifest.get("index") != index
        or manifest.get("count") != count
        or manifest.get("identity") != run_identity()
        or manifest.get("collected") != collected
        or manifest.get("selected") != selected
    ):
        raise ValueError(f"{output.name} test shard provenance or partition does not match")
    return selected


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
    collected = collected_inventory(manifests, inventory) if manifests else []
    parts: list[PartEvidence] = []
    incomplete: dict[int, str] = {}
    executed: set[str] = set()
    for index in range(1, count + 1):
        output = outputs.get(index)
        if output is None:
            incomplete[index] = "no evidence uploaded"
            continue
        selected = (
            require_provenance(output, index, count, manifests[index], collected, durations)
            if index in manifests
            else None
        )
        recorded = (
            read_manifest(output / "results.json") if present(output / "results.json") else {}
        )
        require_selection(output, selected, recorded, executed)
        results = recorded_outcomes(output, recorded)
        executed.update(results)
        if reason := incompleteness(output, selected or [], results):
            incomplete[index] = reason
        else:
            parts.append(PartEvidence(index, output / "coverage.dat", results))
    return ShardEvidence(parts, collected, incomplete)
