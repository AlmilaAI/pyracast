import json
import os
import re
import subprocess
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import ceil
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from scripts.ci_summary import append_summary, literal_markdown
else:
    from ci_summary import append_summary, literal_markdown

DURATIONS = Path("tests/support/test-durations.json")
DOCUMENTATION_MODULE = "tests/test_documentation.py"
PYTHON_MODULE = re.compile(r"tests/test_\w+\.py")
SCENARIO_MODULE = re.compile(r"tests/e2e/test_\w+\.py")
WEB_SPEC = re.compile(r"web/(tests/[\w.-]+\.spec\.ts)")
SCENARIO_SPEC = re.compile(r"web/integration/([\w.-]+\.spec\.ts)")
PRODUCTION_SPEC = re.compile(r"web/production-tests/[\w.-]+\.spec\.ts")
# Test seconds that the four workers of one runner finish in about two minutes.
PART_SECONDS = 500
PART_SPECS = 20
# As many runners as the full run gives the whole Python suite.
MOST_PARTS = 40


@dataclass(frozen=True)
class DraftTests:
    python: list[str]
    python_parts: int
    web: list[str]
    web_parts: int
    scenarios: list[str]
    left_to_the_full_run: list[str]


def _diff_names(root: Path, diff_filter: str) -> list[str]:
    # A pull request run checks out the merge into its base, whose first parent is that base.
    command = [
        "git",
        "diff",
        "--name-only",
        f"--diff-filter={diff_filter}",
        "-z",
        "HEAD^1",
        "HEAD",
    ]
    listed = subprocess.run(command, cwd=root, check=True, capture_output=True)  # noqa: S603
    return [os.fsdecode(name) for name in listed.stdout.split(b"\0") if name]


def changed_files(root: Path) -> list[str]:
    return _diff_names(root, "ACMRT")


def deleted_files(root: Path) -> list[str]:
    return _diff_names(root, "D")


def module_seconds(table: Path) -> dict[str, float]:
    totals: dict[str, float] = defaultdict(float)
    for name, seconds in json.loads(table.read_text(encoding="utf-8")).items():
        totals[name.partition("::")[0]] += seconds
    return totals


def python_parts(modules: list[str], measured: dict[str, float]) -> int:
    if not modules:
        return 0
    if not measured:
        return 1
    typical = sum(measured.values()) / len(measured)
    seconds = sum(measured.get(module, typical) for module in modules)
    return min(max(1, ceil(seconds / PART_SECONDS)), MOST_PARTS)


def scenario_modules(root: Path, changed: list[str]) -> list[str]:
    specs = {found[1] for name in changed if (found := SCENARIO_SPEC.fullmatch(name))}
    running = {
        path.relative_to(root).as_posix()
        for path in (root / "tests/e2e").glob("test_*.py")
        if any(f'"{spec}"' in path.read_text(encoding="utf-8") for spec in specs)
    }
    return sorted(running.union(filter(SCENARIO_MODULE.fullmatch, changed)))


def draft_tests(root: Path, changed: list[str], *, deleted: Sequence[str] = ()) -> DraftTests:
    python_modules = set(filter(PYTHON_MODULE.fullmatch, changed))
    if changed or deleted:
        if not (root / DOCUMENTATION_MODULE).is_file():
            raise FileNotFoundError(
                f"Required documentation test module is missing: {DOCUMENTATION_MODULE}"
            )
        python_modules.add(DOCUMENTATION_MODULE)
    python = sorted(python_modules)
    web = sorted(found[1] for name in changed if (found := WEB_SPEC.fullmatch(name)))
    return DraftTests(
        python=python,
        python_parts=python_parts(python, module_seconds(root / DURATIONS)),
        web=web,
        web_parts=ceil(len(web) / PART_SPECS),
        scenarios=scenario_modules(root, changed),
        left_to_the_full_run=sorted(filter(PRODUCTION_SPEC.fullmatch, changed)),
    )


def step_outputs(tests: DraftTests) -> list[str]:
    def numbers(count: int) -> str:
        return json.dumps(list(range(1, count + 1)))

    return [
        f"python={' '.join(tests.python)}",
        f"python-parts={numbers(tests.python_parts)}",
        f"web={' '.join(tests.web)}",
        f"web-parts={numbers(tests.web_parts)}",
        f"scenarios={' '.join(tests.scenarios)}",
    ]


def summary_lines(tests: DraftTests) -> list[str]:
    lines = ["- Static checks"]
    for suite, names, parts in (
        ("Python test modules", tests.python, tests.python_parts),
        ("Web specs", tests.web, tests.web_parts),
        ("Browser scenarios", tests.scenarios, 1),
    ):
        if names:
            split = f" in {parts} parts" if parts > 1 else ""
            listed = ", ".join(map(literal_markdown, names))
            lines.append(f"- {suite} ({len(names)}{split}): {listed}")
    if tests.left_to_the_full_run:
        listed = ", ".join(map(literal_markdown, tests.left_to_the_full_run))
        lines.append(f"- Only the full run tests: {listed}")
    if len(lines) == 1:
        lines.append("- No test changed")
    return lines


def main(root: Path, environment: Mapping[str, str] = os.environ) -> int:
    tests = draft_tests(root, changed_files(root), deleted=deleted_files(root))
    with Path(environment["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(*step_outputs(tests), sep="\n", file=output)
    append_summary(
        environment["GITHUB_STEP_SUMMARY"], "Checked in this draft", summary_lines(tests)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path.cwd()))
