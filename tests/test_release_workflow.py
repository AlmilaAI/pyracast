import ast
import hashlib
import ipaddress
import json
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from collections import Counter, deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPSServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
import yaml

from deploy import (
    ci_images,
    release_authorization,
    release_record,
    release_scope,
    release_unit,
)
from scripts import ci_result
from scripts.check_stages import run_command
from tests.support.isolated_git import NO_CONFIGURATION_FILES, git
from tests.support.locked_scripts import (
    CHECK_WEB,
    WEB,
    assert_locked_script_run,
    web_package_scripts,
)
from tests.support.workflows import (
    WORKFLOWS,
    ci_job_names,
    ci_jobs,
    commands,
    job_names,
    release_jobs,
    step,
    step_index,
    workflow,
    workflow_files,
)

ROOT = Path(__file__).resolve().parents[1]
PYTHON_PARTS = len(ci_jobs()["python_part"]["strategy"]["matrix"]["part"])
TRANSFER = "Transfer the verified release and deploy through IAP"
DISPLAY_NAMES = {
    "merge_proof": "Proof from pull request run",
    "deployment": "Deployment checks",
    "images": "Production images",
    "web_production": "Web production build",
    "audit": "Dependency audit",
    "static": "Static checks",
    "web_static": "Web static checks",
    "scientific": "Scientific libraries",
    "python_coverage": "Python coverage",
    "web_coverage": "Web coverage",
    "sonar": "Sonar quality gate",
    "ci_result": "CI result",
}


def release_text() -> str:
    return (WORKFLOWS / "release.yml").read_text(encoding="utf-8")


CONTENT_CHECKOUT = "Check out incoming content into an isolated directory"
CONTENT_GUARD = "Refuse changes outside content/ or hand-committed bundle.json"
CONTENT_REFUSAL = "::error::Pull requests to content may only change files under content/: "
GUIDE_PATH = "content/TR/tr/guide.md"
FOREIGN_PATH = "README.md"
WORKFLOW_PATH = ".github/workflows/content.yml"
DEPLOYED_WORKFLOW = "name: Content\n"


def test_content_check_fetches_pr_ancestry_and_runs_the_guard_before_compilation() -> None:
    validate = workflow("content.yml")["jobs"]["validate"]
    checkout = step(validate, CONTENT_CHECKOUT)
    guard = step(validate, CONTENT_GUARD)
    compile_bundle = step(validate, "Install validator dependencies and stage compiled bundle")

    assert validate["name"] == "Content check"
    assert str(checkout["uses"]).startswith("actions/checkout@")
    assert checkout["with"] == {
        "path": "incoming",
        "fetch-depth": "${{ github.event_name == 'pull_request' && '0' || '1' }}",
        "persist-credentials": False,
    }
    assert guard["env"] == {
        "EVENT_NAME": "${{ github.event_name }}",
        "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
    }
    assert "if" not in guard
    assert not guard.get("continue-on-error", False)
    steps = validate["steps"]
    assert steps.index(checkout) < steps.index(guard) < steps.index(compile_bundle)


@pytest.fixture
def content_source(tmp_path: Path) -> Path:
    git(tmp_path, "init")
    (tmp_path / WORKFLOW_PATH).parent.mkdir(parents=True)
    (tmp_path / WORKFLOW_PATH).write_text(DEPLOYED_WORKFLOW, encoding="utf-8")
    git(tmp_path, "add", WORKFLOW_PATH)
    git(tmp_path, "commit", "-m", "Deploy the validator")
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "--initial-branch=content")
    (source / GUIDE_PATH).parent.mkdir(parents=True)
    (source / GUIDE_PATH).write_text("Original guide\n", encoding="utf-8")
    (source / FOREIGN_PATH).write_text("Repository notes\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-m", "Seed the content branch")
    git(source, "switch", "-c", "guide")
    return source


def checkout_incoming(source: Path, *, shallow: bool = False) -> None:
    depth = ("--depth=1",) if shallow else ()
    git(source.parent, "clone", "--single-branch", "--no-tags", *depth, source.as_uri(), "incoming")


def checkout_content_merge(source: Path, *, shallow: bool = False) -> str:
    git(source, "add", "-A")
    git(source, "commit", "-m", "Propose changes")
    git(source, "switch", "content")
    (source / "upstream.md").write_text("Added on the content branch\n", encoding="utf-8")
    git(source, "add", "upstream.md")
    git(source, "commit", "-m", "Advance the content branch")
    base = git(source, "rev-parse", "HEAD")
    git(source, "merge", "--no-ff", "--no-edit", "guide")
    checkout_incoming(source, shallow=shallow)
    return base


def run_content_guard(
    workspace: Path, *, event: str, base: str = ""
) -> subprocess.CompletedProcess[str]:
    script = step(workflow("content.yml")["jobs"]["validate"], CONTENT_GUARD)["run"]
    bash = shutil.which("bash")
    assert bash is not None
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return run_command(
        [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        workspace,
        {**environment, **NO_CONFIGURATION_FILES, "EVENT_NAME": event, "BASE_SHA": base},
        capture=True,
        timeout=30,
        encoding="utf-8",
    )


def test_content_check_names_foreign_paths_in_one_annotation(content_source: Path) -> None:
    (content_source / FOREIGN_PATH).write_text("Changed repository notes\n", encoding="utf-8")
    (content_source / "ölçüm%0A\n.md").write_text("Another foreign file\n", encoding="utf-8")
    base = checkout_content_merge(content_source)

    result = run_content_guard(content_source.parent, event="pull_request", base=base)

    assert result.returncode == 1
    assert result.stdout == f'{CONTENT_REFUSAL}{FOREIGN_PATH}%0A"ölçüm%250A\\n.md"\n'


@pytest.mark.parametrize(
    ("shallow", "base_override"),
    [
        pytest.param(True, None, id="base-omitted-by-shallow-checkout"),
        pytest.param(False, "f" * 40, id="missing-git-object"),
        pytest.param(False, "", id="empty-base-input"),
    ],
)
def test_content_check_rejects_unavailable_pr_base(
    content_source: Path, shallow: bool, base_override: str | None
) -> None:
    (content_source / FOREIGN_PATH).write_text("Changed repository notes\n", encoding="utf-8")
    event_base = checkout_content_merge(content_source, shallow=shallow)
    base = event_base if base_override is None else base_override

    result = run_content_guard(content_source.parent, event="pull_request", base=base)

    assert result.returncode != 0, result
    assert (base or "Missing pull request base SHA") in result.stderr


@pytest.mark.parametrize("guide", [GUIDE_PATH, 'content/TR/tr/guide\n"draft".md'])
def test_content_check_accepts_guide_changes_after_base_advances(
    content_source: Path, guide: str
) -> None:
    (content_source / guide).write_text("New guide text\n", encoding="utf-8")
    base = checkout_content_merge(content_source)

    result = run_content_guard(content_source.parent, event="pull_request", base=base)

    assert result.returncode == 0, result
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("old_path", "new_path", "reported_paths"),
    [
        pytest.param(FOREIGN_PATH, "content/moved.md", FOREIGN_PATH, id="into-content"),
        pytest.param(GUIDE_PATH, "moved.md", "moved.md", id="out-of-content"),
        pytest.param(GUIDE_PATH, "content/moved.md", None, id="within-content"),
        pytest.param(FOREIGN_PATH, "notes.md", f"{FOREIGN_PATH}%0Anotes.md", id="outside-content"),
    ],
)
def test_content_check_limits_both_ends_of_renames(
    content_source: Path, old_path: str, new_path: str, reported_paths: str | None
) -> None:
    git(content_source, "mv", old_path, new_path)
    base = checkout_content_merge(content_source)
    git(content_source.parent / "incoming", "config", "diff.renames", "true")

    result = run_content_guard(content_source.parent, event="pull_request", base=base)

    if reported_paths is None:
        assert result.returncode == 0, result
        assert result.stdout == ""
    else:
        assert result.returncode == 1, result
        assert result.stdout == f"{CONTENT_REFUSAL}{reported_paths}\n"


def propose_workflow(source: Path, text: str | None, *, executable: bool = False) -> str:
    path = source / WORKFLOW_PATH
    if text is None:
        git(source, "switch", "content")
        path.parent.mkdir(parents=True)
        path.write_text("name: Older check\n", encoding="utf-8")
        git(source, "add", WORKFLOW_PATH)
        git(source, "commit", "-m", "Keep an older check")
        git(source, "switch", "guide")
        git(source, "merge", "--ff-only", "content")
        path.unlink()
    else:
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755 if executable else 0o644)
    return checkout_content_merge(source)


def test_content_check_accepts_its_own_deployed_workflow(content_source: Path) -> None:
    (content_source / GUIDE_PATH).write_text("New guide text\n", encoding="utf-8")
    base = propose_workflow(content_source, DEPLOYED_WORKFLOW)

    result = run_content_guard(content_source.parent, event="pull_request", base=base)

    assert result.returncode == 0, result
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("text", "executable"),
    [
        pytest.param("name: Changed check\n", False, id="other-text"),
        pytest.param(DEPLOYED_WORKFLOW, True, id="other-mode"),
        pytest.param(None, False, id="removed"),
    ],
)
def test_content_check_refuses_any_other_workflow(
    content_source: Path, text: str | None, executable: bool
) -> None:
    base = propose_workflow(content_source, text, executable=executable)

    result = run_content_guard(content_source.parent, event="pull_request", base=base)

    assert result.returncode == 1, result
    assert result.stdout == f"{CONTENT_REFUSAL}{WORKFLOW_PATH}\n"


def test_content_check_refuses_foreign_files_beside_its_deployed_workflow(
    content_source: Path,
) -> None:
    (content_source / FOREIGN_PATH).write_text("Changed repository notes\n", encoding="utf-8")
    base = propose_workflow(content_source, DEPLOYED_WORKFLOW)

    result = run_content_guard(content_source.parent, event="pull_request", base=base)

    assert result.returncode == 1, result
    assert result.stdout == f"{CONTENT_REFUSAL}{FOREIGN_PATH}\n"


def test_content_check_allows_shallow_push_without_a_pr_base(content_source: Path) -> None:
    (content_source / FOREIGN_PATH).write_text("Changed repository notes\n", encoding="utf-8")
    git(content_source, "commit", "-am", "Maintain the content branch")
    checkout_incoming(content_source, shallow=True)

    result = run_content_guard(content_source.parent, event="push")

    assert result.returncode == 0, result
    assert result.stdout == ""


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_content_check_rejects_committed_bundle(content_source: Path, event: str) -> None:
    (content_source / "content/bundle.json").write_text("{}\n", encoding="utf-8")
    base = checkout_content_merge(content_source, shallow=event == "push")

    result = run_content_guard(
        content_source.parent, event=event, base=base if event != "push" else ""
    )

    assert result.returncode == 1, result
    assert result.stdout == (
        "::error::content/bundle.json is built automatically and must not be committed.\n"
    )


def job_step(job: dict[str, Any], identifier: str) -> dict[str, Any]:
    steps: list[dict[str, Any]] = job["steps"]
    matches = [item for item in steps if item.get("id") == identifier]
    assert len(matches) == 1, f"{job['name']}: expected one {identifier} step"
    return matches[0]


def after_steps(*prerequisites: str) -> str:
    conditions = ["!cancelled()", *(f"steps.{item}.outcome == 'success'" for item in prerequisites)]
    return "${{ " + " && ".join(conditions) + " }}"


def assert_step_dependencies(job: dict[str, Any], expected: dict[str, tuple[str, ...]]) -> None:
    for identifier, prerequisites in expected.items():
        candidate = job_step(job, identifier)
        assert candidate.get("if") == after_steps(*prerequisites), identifier
        assert all(
            job["steps"].index(job_step(job, prerequisite)) < job["steps"].index(candidate)
            for prerequisite in prerequisites
        ), identifier


def test_one_ci_result_job_judges_every_job_of_its_own_run() -> None:
    jobs = ci_jobs()
    result = jobs["ci_result"]
    checkout, check = result["steps"]

    assert result["name"] == release_authorization.REQUIRED_CI_JOB
    assert set(result["needs"]) == RELEASE_TESTED_JOBS | {PROOF_JOB, "sonar"}
    assert result["if"] == RESULT_CONDITION
    assert str(checkout["uses"]).startswith("actions/checkout@")
    assert check["name"] == "Require every CI job"
    assert check["run"] == "python3 scripts/ci_result.py"
    assert check["env"] == {
        "NEEDS": "${{ toJSON(needs) }}",
        "PULL_REQUEST_DRAFT": DRAFT_FLAG,
        "SONAR_ENABLED": "${{ vars.SONAR_ENABLED }}",
    }


def test_the_ci_result_runs_on_every_outcome() -> None:
    result = ci_jobs()["ci_result"]

    assert result["if"] == "${{ always() }}"
    assert step(result, "Require every CI job")["env"]["SONAR_ENABLED"] == (
        "${{ vars.SONAR_ENABLED }}"
    )


def test_the_result_requires_every_job_named_by_the_workflow() -> None:
    jobs = ci_jobs()
    required = set(jobs) - {"ci_result"}

    assert set(jobs["ci_result"]["needs"]) == required
    assert required == ci_result.REQUIRED_JOBS


GIT_STALL_LIMITS = {"GIT_HTTP_LOW_SPEED_LIMIT": "1", "GIT_HTTP_LOW_SPEED_TIME": "20"}
RELEASED_HELPER_SHA = "c6d7f69b8148880c71afe63e0102724ceca50ca6"


def ci_result_rule_problems(job: dict[str, Any]) -> list[str]:
    problems = []
    if "continue-on-error" in job:
        problems.append("result job allows failure")
    if job.get("if") != RESULT_CONDITION:
        problems.append("result job skipped on some outcomes")
    steps: list[dict[str, Any]] = job.get("steps", [])
    if len(steps) != 2:
        problems.append("result job has unexpected checkout or verdict steps")
        return problems
    first, check = steps
    if not str(first.get("uses", "")).startswith("actions/checkout@") or first.get("with") != {
        "persist-credentials": False
    }:
        problems.append("checkout does not fetch the event commit")
    if first.get("id") != "checkout" or "if" in first or "continue-on-error" in first:
        problems.append("checkout is not required")
    if first.get("timeout-minutes") != 2 or first.get("env") != GIT_STALL_LIMITS:
        problems.append("checkout limits changed")
    if (
        check.get("name") != "Require every CI job"
        or check.get("run") != "python3 scripts/ci_result.py"
    ):
        problems.append("verdict step does not run ci_result.py")
    if "if" in check:
        problems.append("verdict step overrides the checkout prerequisite")
    if "continue-on-error" in check:
        problems.append("verdict step allows failure")
    if check.get("env") != {
        "NEEDS": "${{ toJSON(needs) }}",
        "PULL_REQUEST_DRAFT": DRAFT_FLAG,
        "SONAR_ENABLED": "${{ vars.SONAR_ENABLED }}",
    }:
        problems.append("verdict step misses required inputs")
    if job.get("timeout-minutes") != 6:
        problems.append("result job time limit changed")
    return problems


def test_the_result_requires_checkout_and_ci_result_to_accept_the_run() -> None:
    assert ci_result_rule_problems(ci_jobs()["ci_result"]) == []


@pytest.mark.parametrize(
    ("mutate", "expected_problem"),
    [
        pytest.param(
            lambda job: job.update({"continue-on-error": True}),
            "result job allows failure",
            id="job absorbs failure",
        ),
        pytest.param(
            lambda job: job["steps"][1].update({"continue-on-error": True}),
            "verdict step allows failure",
            id="verdict absorbs failure",
        ),
        pytest.param(
            lambda job: job["steps"][1].update({"if": "always()"}),
            "verdict step overrides the checkout prerequisite",
            id="verdict bypasses checkout",
        ),
        pytest.param(
            lambda job: job["steps"][0].update({"continue-on-error": True}),
            "checkout is not required",
            id="checkout absorbs failure",
        ),
        pytest.param(
            lambda job: job["steps"][0]["with"].update(ref="main"),
            "checkout does not fetch the event commit",
            id="wrong commit",
        ),
        pytest.param(
            lambda job: job["steps"][0].pop("env"),
            "checkout limits changed",
            id="unbounded stall",
        ),
        pytest.param(
            lambda job: job["steps"].pop(0),
            "result job has unexpected checkout or verdict steps",
            id="checkout removed",
        ),
        pytest.param(
            lambda job: job.update({"timeout-minutes": 4}),
            "result job time limit changed",
            id="job timeout too small",
        ),
    ],
)
def test_each_broken_shape_of_the_result_job_rule_is_named(
    mutate: Callable[[dict[str, Any]], object], expected_problem: str
) -> None:
    job = ci_jobs()["ci_result"]
    mutate(job)

    assert expected_problem in ci_result_rule_problems(job)


def _write_fake_tool(directory: Path, name: str, body: str) -> None:
    tool = directory / name
    tool.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    tool.chmod(0o755)


@pytest.mark.parametrize(
    ("failures_before_success", "expected_status", "expected_tries", "expected_waits"),
    [
        pytest.param(0, 0, 1, [], id="first try passes"),
        pytest.param(2, 0, 3, ["10", "20"], id="recovers after short fault"),
        pytest.param(5, 1, 5, ["10", "20", "40", "60"], id="fails after exhausting retries"),
    ],
)
def test_python_part_retries_the_released_helper_fetch(
    tmp_path: Path,
    failures_before_success: int,
    expected_status: int,
    expected_tries: int,
    expected_waits: list[str],
) -> None:
    jobs = ci_jobs()
    python = jobs["python_part"]
    helper = job_step(python, "released_helper")
    assert helper["if"] == after_steps("checkout")
    assert "continue-on-error" not in helper

    fakes = tmp_path / "bin"
    fakes.mkdir()
    log = tmp_path / "calls.log"
    count_file = tmp_path / "count"
    count_file.write_text("0", encoding="utf-8")
    _write_fake_tool(
        fakes,
        "timeout",
        'printf "timeout %s\\n" "$*" >> "$LOG_FILE"\n'
        'if [[ "${1:-}" == --kill-after=* ]]; then shift; fi\n'
        "shift\n"
        'exec "$@"\n',
    )
    _write_fake_tool(
        fakes,
        "git",
        'n=$(cat "$COUNT_FILE")\n'
        "n=$((n + 1))\n"
        'printf "%s" "$n" > "$COUNT_FILE"\n'
        'printf "git %s\\n" "$*" >> "$LOG_FILE"\n'
        'if [ "$n" -le "$FAILURES" ]; then exit 128; fi\n',
    )
    _write_fake_tool(
        fakes,
        "sleep",
        'printf "sleep %s\\n" "$*" >> "$LOG_FILE"\n',
    )
    script = tmp_path / "helper.sh"
    script.write_text(helper["run"], encoding="utf-8", newline="\n")
    bash = shutil.which("bash")
    assert bash is not None
    environment = {
        "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
        "LOG_FILE": str(log),
        "COUNT_FILE": str(count_file),
        "FAILURES": str(failures_before_success),
    }

    outcome = run_command(
        [bash, "-eo", "pipefail", str(script)], tmp_path, environment, capture=True
    )

    assert outcome.returncode == expected_status
    lines = log.read_text(encoding="utf-8").splitlines()
    timeouts = [line for line in lines if line.startswith("timeout ")]
    fetches = [line for line in lines if line.startswith("git ")]
    waits = [line.removeprefix("sleep ") for line in lines if line.startswith("sleep ")]
    assert len(timeouts) == expected_tries
    assert all(
        line
        == (
            f"timeout --kill-after=10 60 git fetch --no-tags --depth=1 origin {RELEASED_HELPER_SHA}"
        )
        for line in timeouts
    )
    assert (
        fetches == [f"git fetch --no-tags --depth=1 origin {RELEASED_HELPER_SHA}"] * expected_tries
    )
    assert waits == expected_waits


def display_name_problems(document: dict[str, Any]) -> list[str]:
    jobs = document["jobs"]
    resolved = {identifier: job_names(identifier, job) for identifier, job in jobs.items()}
    names = {
        identifier: expanded[0] if len(expanded) == 1 else job.get("name")
        for identifier, job in jobs.items()
        for expanded in (resolved[identifier],)
    }
    counts = Counter(name for expanded in resolved.values() for name in expanded)
    problems = []
    for identifier, expected in DISPLAY_NAMES.items():
        if names.get(identifier) != expected:
            problems.append(f"{identifier} does not use {expected!r}")
        if counts[expected] != 1:
            problems.append(f"{expected!r} occurs {counts[expected]} times")

    readers = {
        "images": release_authorization.IMAGE_JOB,
        "merge_proof": release_authorization.MERGE_PROOF_JOB,
        "sonar": release_authorization.SONAR_JOB,
        "ci_result": release_authorization.REQUIRED_CI_JOB,
    }
    for identifier, expected in readers.items():
        if names.get(identifier) != expected:
            problems.append(f"Release reads a different name for {identifier}")

    proven = {names.get(job) for job in PROVEN_DISPLAY_IDS}
    if proven != release_authorization.PROVEN_JOBS:
        problems.append("Release reads different proven job names")
    required = DISPLAY_NAMES.keys() - {"merge_proof"}
    if {names.get(job) for job in required} != release_authorization.PROVING_RUN_JOBS:
        problems.append("Release reads different required job names")
    return problems


def test_each_job_name_release_reads_belongs_to_one_ci_job() -> None:
    assert display_name_problems(workflow("ci.yml")) == []


@pytest.mark.parametrize(
    ("renamed_jobs", "expected_problems"),
    [
        pytest.param(
            {"images": "Web production build", "web_production": "Production images"},
            {
                "images does not use 'Production images'",
                "web_production does not use 'Web production build'",
                "Release reads a different name for images",
            },
            id="image and web build names swapped",
        ),
        pytest.param(
            {"python_coverage": "Web coverage", "web_coverage": "Python coverage"},
            {
                "python_coverage does not use 'Python coverage'",
                "web_coverage does not use 'Web coverage'",
            },
            id="coverage names swapped",
        ),
        pytest.param(
            {"scientific": "Science"},
            {
                "scientific does not use 'Scientific libraries'",
                "Release reads different proven job names",
                "Release reads different required job names",
            },
            id="suite renamed",
        ),
        pytest.param(
            {"python_part": "Python coverage"},
            {f"'Python coverage' occurs {PYTHON_PARTS + 1} times"},
            id="matrix repeats a required name",
        ),
    ],
)
def test_each_broken_shape_of_the_display_name_rule_is_named(
    renamed_jobs: dict[str, str], expected_problems: set[str]
) -> None:
    document = workflow("ci.yml")
    for identifier, name in renamed_jobs.items():
        document["jobs"].setdefault(identifier, {})["name"] = name

    assert expected_problems <= set(display_name_problems(document))


def test_matrices_keep_every_concrete_part_independent() -> None:
    jobs = ci_jobs()
    assert {job for job in jobs if "strategy" in jobs[job]} == {
        "python_part",
        "web_part",
        "shipped_web",
        "image_build",
        "image_checks",
        "browser_scenarios",
    }
    assert all(job["strategy"]["fail-fast"] is False for job in jobs.values() if "strategy" in job)
    for job, suite in (
        ("python_part", "Python"),
        ("web_part", "Web"),
        ("shipped_web", "Shipped web"),
    ):
        matrix = jobs[job]["strategy"]["matrix"]
        size = len(matrix["part"])
        assert size >= 2
        assert matrix == {"part": list(range(1, size + 1))}
        assert job_names(job, jobs[job]) == [
            f"{suite} tests (part {part})" for part in range(1, size + 1)
        ]
    browser = jobs["browser_scenarios"]
    assert browser["strategy"]["matrix"] == {"part": [1, 2, 3]}
    assert job_names("browser_scenarios", browser) == [
        f"Browser scenarios (part {part})" for part in (1, 2, 3)
    ]


def test_each_part_count_is_written_once_in_its_matrix() -> None:
    text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    jobs = ci_jobs()
    assert len(jobs["python_part"]["strategy"]["matrix"]["part"]) == 40
    for suite in ("python", "web"):
        part = jobs[f"{suite}_part"]
        parts = part["strategy"]["matrix"]["part"]
        count = len(parts)
        variable = f"{suite.upper()}_PART_COUNT"
        assert parts == list(range(1, count + 1))
        assert text.count(f"&{suite}-part-count") == 1
        assert re.search(
            rf"^ +part: \[(?:[0-9]+, )*&{suite}-part-count {count}\]$", text, re.MULTILINE
        )
        assert re.search(rf"^ +{variable}: \*{suite}-part-count$", text, re.MULTILINE)
        assert job_step(jobs[f"{suite}_coverage"], "combine")["env"] == {variable: count}
        assert job_names(f"{suite}_part", part) == [
            f"{suite.title()} tests (part {index})" for index in range(1, count + 1)
        ]


def part_evidence_condition(step_id: str) -> str:
    return (
        f"${{{{ !cancelled() && (steps.{step_id}.outcome == 'success' || "
        f"steps.{step_id}.outcome == 'failure') }}}}"
    )


def report_upload_condition(path: str) -> str:
    return (
        "${{ !cancelled() && (steps.combine.outcome == 'success' || "
        f"(steps.combine.outcome == 'failure' && hashFiles('{path}') != '')) }}}}"
    )


def test_part_limits_nest_from_test_to_job() -> None:
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pytest_settings = settings["tool"]["pytest"]
    jobs = ci_jobs()
    python = jobs["python_part"]
    tests = job_step(python, "tests")
    test_limit = int(pytest_settings["timeout"])

    assert pytest_settings["timeout_method"] == "thread"
    (session,) = re.findall(r"--session-timeout=([0-9]+)", tests["run"])
    assert int(session) == 1620
    assert test_limit < pytest_settings["faulthandler_timeout"] < int(session)
    assert tests["timeout-minutes"] == 34
    assert int(session) + test_limit + 60 <= tests["timeout-minutes"] * 60
    assert tests["timeout-minutes"] + 5 <= python["timeout-minutes"] == 39
    for name, step_id in (("web_part", "build_and_test"), ("shipped_web", "tests")):
        browser_limit = job_step(jobs[name], step_id)["timeout-minutes"]
        assert browser_limit + 5 <= jobs[name]["timeout-minutes"], name
    assert jobs["static"]["timeout-minutes"] == 15
    assert jobs["browser_scenarios"]["timeout-minutes"] == 15


def test_python_parts_use_one_tests_only_command_with_live_dependencies() -> None:
    python = ci_jobs()["python_part"]
    assert [entry["run"] for entry in steps_running(python, "scripts/check.py")] == [
        "uv run --locked --no-sync --no-build python scripts/check.py --tests-only "
        "--shard ${{ matrix.part }}/${{ strategy.job-total }} "
        '--shard-output "$RUNNER_TEMP/python-part-${{ matrix.part }}" -- --session-timeout=1620'
    ]
    (tests,) = steps_running(python, "scripts/check.py")
    assert tests["env"] == {"PYTEST_XDIST_AUTO_NUM_WORKERS": "4", "PYRACAST_DEAD_PEER_TEST": "1"}
    # The keepalive pin reads a TCP session; libpq ignores keepalives on a Unix socket.
    assert ipaddress.ip_address(python["env"]["PGHOST"]).is_loopback
    assert "matrix.part" not in tests.get("if", "")
    assert step_index(python, "start_postgres --ephemeral --non-durable") < python["steps"].index(
        tests
    )
    assert step(python, "Start RabbitMQ") in python["steps"][: python["steps"].index(tests)]
    assert "pyracast migrate" not in commands(python)
    assert "uv build" not in commands(python)
    evidence = step(python, "Upload the part's verified execution and coverage data")
    assert python["steps"].index(tests) < python["steps"].index(evidence)
    assert evidence["if"] == part_evidence_condition("tests")
    assert str(evidence["uses"]).startswith("actions/upload-artifact@")
    assert evidence["with"] == {
        "name": "python-part-${{ matrix.part }}",
        "path": (
            "${{ runner.temp }}/python-part-*/manifest.json\n"
            "${{ runner.temp }}/python-part-*/results.json\n"
            "${{ runner.temp }}/python-part-*/coverage.dat\n"
        ),
        "if-no-files-found": "error",
        "overwrite": True,
        "retention-days": 1,
    }


def test_the_weekly_time_of_day_run_covers_every_part_at_each_clock() -> None:
    job = workflow("time-of-day.yml")["jobs"]["python_tests"]
    matrix = job["strategy"]["matrix"]
    names = [candidate.get("name") for candidate in job["steps"]]

    assert set(triggers("time-of-day.yml")) == {"schedule", "workflow_dispatch"}
    assert matrix["clock"] == ["5 days 00:20", "09:20", "23:50"]
    assert matrix["part"] == list(range(1, len(matrix["part"]) + 1))
    assert (
        f"--shard ${{{{ matrix.part }}}}/{len(matrix['part'])} "
        in step(job, "Run the Python tests")["run"]
    )
    gating = ci_jobs()["python_part"]
    limit = re.compile(r"--session-timeout=[0-9]+")
    assert limit.findall(commands(job)) == limit.findall(commands(gating))
    assert job["timeout-minutes"] == gating["timeout-minutes"]
    assert names[-2:] == ["Set the clock of the runner and its database", "Run the Python tests"]
    fetch = step(job, "Fetch the released recovery helper the mixed-version control runs")
    assert fetch["run"] == f"git fetch --no-tags --depth=1 origin {RELEASED_HELPER_SHA}"


def test_matrix_checkout_bounds_each_fetch_and_preserves_git_failures(tmp_path: Path) -> None:
    setup = job_step(ci_jobs()["python_part"], "fetch_deadline")
    fakes = tmp_path / "bin"
    fakes.mkdir()
    log = tmp_path / "calls.log"
    output = tmp_path / "outputs"
    _write_fake_tool(
        fakes,
        "timeout",
        'printf "timeout %s\\n" "$*" >> "$LOG_FILE"\nshift 3\nexec "$@"',
    )
    _write_fake_tool(fakes, "git", 'printf "git %s\\n" "$*" >> "$LOG_FILE"\nexit 128')
    environment = {
        "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
        "LOG_FILE": str(log),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
    }
    bash = shutil.which("bash")
    assert bash
    script = tmp_path / "setup.sh"
    script.write_text(setup["run"], encoding="utf-8")
    assert run_command([bash, "-e", str(script)], tmp_path, environment).returncode == 0
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    environment.update(PATH=values["path"], CHECKOUT_GIT=values["git"])
    fetch = "-c protocol.version=2 fetch --no-tags --depth=1 origin event"
    for command in (fetch, "checkout --force event"):
        assert run_command(["git", *command.split()], tmp_path, environment).returncode == 128
    assert job_step(workflow("draft.yml")["jobs"]["python_part"], "fetch_deadline") == setup
    assert log.read_text(encoding="utf-8").splitlines() == [
        f"timeout --verbose --kill-after=2s 40s {fakes / 'git'} {fetch}",
        f"git {fetch}",
        "git checkout --force event",
    ]


def test_one_bounded_checkout_is_required_before_ci_can_use_the_source() -> None:
    jobs = ci_jobs()
    shipped = {"deployment", "image_build", "images", "image_checks"}
    matrix = {"python_part", "web_part", "shipped_web"}
    two_minutes = {"ci_result"}
    shared = {
        "web_production",
        "audit",
        "static",
        "web_static",
        "browser_scenarios",
        "scientific",
        "python_coverage",
        "web_coverage",
    }
    assert jobs["merge_proof"]["steps"][0]["env"] == GIT_STALL_LIMITS
    for name in shipped | matrix | two_minutes | shared:
        job = jobs[name]
        limits = GIT_STALL_LIMITS.copy()
        if name in matrix:
            setup, first, *later = job["steps"]
            assert setup == job_step(jobs["python_part"], "fetch_deadline")
            assert setup["timeout-minutes"] == 1
            assert "if" not in setup
            assert "continue-on-error" not in setup
            limits.update(
                PATH="${{ steps.fetch_deadline.outputs.path }}",
                CHECKOUT_GIT="${{ steps.fetch_deadline.outputs.git }}",
            )
        else:
            first, *later = job["steps"]
        assert first == job_step(job, "checkout")
        assert first["uses"] == jobs["static"]["steps"][0]["uses"]
        assert first["timeout-minutes"] == (2 if name in two_minutes else 3)
        assert first["env"] == limits
        assert "continue-on-error" not in first
        assert "if" not in first
        inputs: dict[str, Any] = {"persist-credentials": False}
        if name in shipped:
            inputs["sparse-checkout-cone-mode"] = False
            inputs["sparse-checkout"] = (
                "\n".join(release_scope.sparse_patterns(release_scope.ALLOWLIST)) + "\n"
            )
        assert first["with"] == inputs
        assert all("actions/checkout@" not in item.get("uses", "") for item in later)
        if name in matrix:
            assert later[0]["if"] == after_steps("checkout")


def test_each_suite_closes_its_own_coverage() -> None:
    jobs = ci_jobs()
    assert "--combine-shards" in commands(jobs["python_coverage"])
    assert "npm run test:coverage-combine" in commands(jobs["web_coverage"])
    assert needed_jobs(jobs["sonar"]) == ["web_coverage"]
    assert jobs["audit"]["runs-on"] == "ubuntu-slim"
    assert {
        name: jobs[name]["timeout-minutes"]
        for name in ("python_part", "web_part", "python_coverage", "web_coverage")
    } == {"python_part": 39, "web_part": 25, "python_coverage": 10, "web_coverage": 10}


COVERAGE_UPLOADS = {
    "python_coverage": {
        "test-results": "test-results.json",
        "test-durations": "test-durations.json",
    },
    "web_coverage": {"web-coverage": "web/coverage/lcov.info"},
}


def assert_uploads_are_required(job: dict[str, Any], uploads: Sequence[dict[str, Any]]) -> None:
    assert "continue-on-error" not in job, job["name"]
    for upload in uploads:
        assert "continue-on-error" not in upload, upload["with"]["name"]


@pytest.mark.parametrize("identifier", COVERAGE_UPLOADS)
def test_coverage_upload_errors_fail_the_closer_and_block_sonar(identifier: str) -> None:
    jobs = ci_jobs()
    job = jobs[identifier]
    uploads = [
        item
        for item in job["steps"]
        if str(item.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert {item["with"]["name"]: item["with"]["path"] for item in uploads} == COVERAGE_UPLOADS[
        identifier
    ]
    assert_uploads_are_required(job, uploads)
    assert jobs["sonar"]["if"] == SONAR_CONDITION


@pytest.mark.parametrize("identifier", COVERAGE_UPLOADS)
def test_coverage_closers_upload_every_expected_report_after_successful_combination(
    identifier: str,
) -> None:
    job = ci_jobs()[identifier]
    combine = job_step(job, "combine")
    uploads = COVERAGE_UPLOADS[identifier]
    producer = identifier.removesuffix("_coverage")
    (download,) = [
        candidate
        for candidate in job["steps"]
        if str(candidate.get("uses", "")).startswith("actions/download-artifact@")
    ]
    assert download["with"] == {
        "pattern": f"{producer}-part-*",
        "path": f"${{{{ runner.temp }}}}/{producer}-parts",
        "merge-multiple": True,
        "github-token": "${{ github.token }}",
        "run-id": "${{ github.run_id }}",
        "digest-mismatch": "error",
    }
    assert job["steps"].index(download) < job["steps"].index(combine)
    assert combine.get("if", "success()") in {"success()", "${{ success() }}"}
    assert combine["run"] == (
        "uv run --locked --no-sync --no-build python scripts/check.py --combine-shards "
        '"$RUNNER_TEMP/python-parts" --parts "$PYTHON_PART_COUNT"'
        if identifier == "python_coverage"
        else 'npm run test:coverage-combine -- "$RUNNER_TEMP/web-parts" --parts="$WEB_PART_COUNT"'
    )
    for report, path in uploads.items():
        upload = job_step(job, report)
        assert upload["if"] == report_upload_condition(path)
        assert job["steps"].index(combine) < job["steps"].index(upload)
        assert upload["with"] == {
            "name": report,
            "path": path,
            "overwrite": True,
            "if-no-files-found": "error",
            "retention-days": 7,
        }
    # Sonar reads the web report's identifier and failures; nothing reads Python's.
    assert job.get("outputs") == (
        None
        if identifier == "python_coverage"
        else {
            "web-coverage": "${{ steps.web-coverage.outputs.artifact-id }}",
            "failed-tests": "${{ steps.combine.outputs.failed-tests }}",
        }
    )


@pytest.mark.parametrize(
    ("identifier", "report"),
    [
        (identifier, report)
        for identifier, reports in COVERAGE_UPLOADS.items()
        for report in reports
    ],
)
def test_coverage_contract_rejects_tolerating_each_required_upload(
    identifier: str, report: str
) -> None:
    job = ci_jobs()[identifier]
    uploads = [
        item
        for item in job["steps"]
        if str(item.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert_uploads_are_required(job, uploads)
    (target,) = [upload for upload in uploads if upload["with"]["name"] == report]
    target["continue-on-error"] = True

    with pytest.raises(AssertionError, match=report):
        assert_uploads_are_required(job, uploads)


def test_web_parts_run_only_their_instrumented_suite_and_upload_its_own_evidence() -> None:
    web = ci_jobs()["web_part"]
    *_, release, node, install, chromium, checkers, tests, traces, evidence, report = web["steps"]

    assert str(node["uses"]).startswith("actions/setup-node@")
    assert release["id"] == "node_release"
    assert node["with"] == {
        "node-version": "${{ steps.node_release.outputs.version }}",
        "cache": "npm",
        "cache-dependency-path": "web/package-lock.json",
    }
    assert web["env"] == {"NEXT_TELEMETRY_DISABLED": "1"}
    assert [item["run"] for item in (install, chromium, tests)] == [
        "npm ci --ignore-scripts",
        "bash ../.github/scripts/install_chromium.sh",
        "npm run test:coverage -- --shard=${{ matrix.part }}/${{ strategy.job-total }}",
    ]
    assert all("matrix.part" not in item.get("if", "") for item in (install, chromium, tests))
    assert all(item["working-directory"] == "web" for item in (install, chromium, tests))
    assert checkers["run"] == "bash .github/scripts/install_content_tools.sh"
    assert tests["env"] == {"CI_WEB_TEST_BUILD": "1"}
    assert tests["name"] == "Build and run the web coverage tests"
    assert traces["if"] == NOT_CANCELLED
    assert traces["with"] == {
        "name": "playwright-results-web-${{ matrix.part }}-${{ github.run_attempt }}",
        "path": (
            "web/coverage/test-results/**/trace.zip\n"
            "web/coverage/test-results/**/error-context.md\n"
        ),
        "if-no-files-found": "ignore",
        "retention-days": 3,
    }
    assert evidence["if"] == part_evidence_condition("build_and_test")
    assert evidence["with"] == {
        "name": "web-part-${{ matrix.part }}",
        "path": "web/coverage/web-part-*/part.json",
        "if-no-files-found": "error",
        "overwrite": True,
        "retention-days": 1,
    }
    assert report["id"] == "summary"
    assert report["if"] == "${{ !cancelled() && failure() }}"
    assert all("continue-on-error" not in item for item in web["steps"])


DATABASE_START = (
    "uv run --locked --no-sync --no-build python -m scripts.start_postgres "
    "--ephemeral --non-durable"
)
STATIC_DEPENDENCIES = {
    "uv": ("checkout",),
    "node_release": ("checkout",),
    "node": ("node_release",),
    "sync": ("checkout", "uv"),
    "web_dependencies": ("checkout", "node"),
    "database": ("sync",),
    "source_checks": ("sync",),
    "migrate": ("sync", "database"),
    "migration_check": ("sync", "database"),
    "application_check": ("sync", "database"),
    "wheel": ("checkout", "uv"),
    "wheel_import": ("wheel",),
    "summary": (),
}


def test_static_validation_keeps_its_independent_commands_eligible() -> None:
    jobs = ci_jobs()
    assert "static" in jobs
    static = jobs["static"]
    assert static["name"] == "Static checks"
    assert static["env"] == jobs["python_part"]["env"]
    checkout = job_step(static, "checkout")
    assert str(checkout["uses"]).startswith("actions/checkout@")
    assert checkout["with"] == {"persist-credentials": False}
    assert_step_dependencies(static, STATIC_DEPENDENCIES)
    expected_commands = {
        "sync": "uv sync --locked --no-build",
        "web_dependencies": "npm --prefix web ci --ignore-scripts",
        "database": DATABASE_START,
        "source_checks": (
            "uv run --locked --no-sync --no-build python scripts/check.py --static-only "
            "--without-web-static"
        ),
        "migrate": "uv run --locked --no-sync --no-build pyracast migrate --noinput",
        "migration_check": "uv run --locked --no-sync --no-build pyracast migrate --check",
        "application_check": "uv run --locked --no-sync --no-build pyracast check",
        "wheel": "uv build --no-sources",
    }
    assert {name: job_step(static, name)["run"] for name in expected_commands} == expected_commands
    assert job_step(static, "source_checks")["env"] == {
        "PYRACAST_WEB_DEPENDENCIES": "${{ steps.web_dependencies.outcome }}"
    }
    wheel_import = job_step(static, "wheel_import")
    assert wheel_import["shell"] == "python"
    assert "wheel, = pathlib.Path('dist').glob('*.whl')" in wheel_import["run"]
    assert "'--no-install-project'" in wheel_import["run"]
    assert "'--no-build', str(wheel.resolve())" in wheel_import["run"]
    assert (
        "[str(python), '-I', '-c', 'import pyracast; print(pyracast.__version__)']"
        in wheel_import["run"]
    )
    assert wheel_import["run"].count("cwd=pathlib.Path.home(), check=True") == 2


def test_the_web_static_checks_run_in_their_own_job() -> None:
    web = ci_jobs()["web_static"]

    assert web["name"] == "Web static checks"
    assert job_step(web, "checkout")["with"] == {"persist-credentials": False}
    for identifier, command in {
        "web_dependencies": "npm ci --ignore-scripts",
        "source_checks": "npm run check:static",
    }.items():
        assert job_step(web, identifier)["run"] == command
        assert job_step(web, identifier)["working-directory"] == "web"
    assert job_step(web, "source_checks")["if"] == after_steps("uv", "web_dependencies")


BROWSER_DEPENDENCIES = {
    "uv": ("checkout",),
    "node_release": ("checkout",),
    "node": ("node_release",),
    "sync": ("checkout", "uv"),
    "database": ("sync",),
    "catalogs": ("sync",),
    "web_dependencies": ("checkout", "node"),
    "chromium": ("web_dependencies",),
    "build": ("web_dependencies",),
    "scenarios": ("database", "catalogs", "chromium", "build"),
    "traces": (),
    "summary": (),
}


def _install_chromium(tmp_path: Path, statuses: list[int]) -> tuple[int, list[str]]:
    fakes = tmp_path / "bin"
    fakes.mkdir()
    log = tmp_path / "calls.log"
    answers = tmp_path / "statuses"
    answers.write_text("".join(f"{status}\n" for status in statuses), encoding="utf-8")
    _write_fake_tool(fakes, "sudo", 'echo "sudo $*" >> "$LOG_FILE"')
    _write_fake_tool(fakes, "node", "exit 1")
    _write_fake_tool(
        fakes,
        "timeout",
        "[[ $3 == */node && $4 == node_modules/.bin/playwright ]]\n"
        'echo "$2 ${*:5}" >> "$LOG_FILE"\n'
        'status=$(head -n 1 "$STATUSES")\n'
        'sed -i 1d "$STATUSES"\n'
        'exit "$status"',
    )
    bash = shutil.which("bash")
    assert bash is not None

    outcome = run_command(
        [bash, str(ROOT / ".github" / "scripts" / "install_chromium.sh")],
        tmp_path,
        {
            "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
            "LOG_FILE": str(log),
            "STATUSES": str(answers),
        },
        capture=True,
    )

    return outcome.returncode, log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("statuses", "limits", "expected_status"),
    [
        pytest.param([0], [90], 0, id="first attempt"),
        pytest.param([124, 0], [90, 90], 0, id="one stall"),
        pytest.param([137, 124, 0], [90, 90, 0], 0, id="two stalls"),
        pytest.param([124, 124, 137], [90, 90, 0], 137, id="killed last attempt"),
        pytest.param([1], [90], 1, id="failed download"),
    ],
)
def test_only_the_browser_is_installed_and_only_a_stalled_download_is_repeated(
    tmp_path: Path, statuses: list[int], limits: list[int], expected_status: int
) -> None:
    calls = [f"{limit} install --only-shell chromium" for limit in limits]

    assert _install_chromium(tmp_path, statuses) == (expected_status, calls)


def test_browser_scenarios_run_as_a_standalone_suite_with_their_own_traces() -> None:
    jobs = ci_jobs()
    assert "browser_scenarios" in jobs
    browser = jobs["browser_scenarios"]
    assert browser["name"] == "Browser scenarios (part ${{ matrix.part }})"
    assert browser["env"] == jobs["python_part"]["env"]
    assert str(job_step(browser, "checkout")["uses"]).startswith("actions/checkout@")
    assert job_step(browser, "checkout")["with"] == {"persist-credentials": False}
    assert_step_dependencies(browser, BROWSER_DEPENDENCIES)
    for identifier, command in {
        "sync": "uv sync --locked --no-build",
        "database": DATABASE_START,
        "catalogs": "uv run --locked --no-sync --no-build python scripts/translations.py",
        "web_dependencies": "npm ci --ignore-scripts",
        "chromium": "bash ../.github/scripts/install_chromium.sh",
        "build": "npm run build",
        "scenarios": (
            "uv run --locked --no-sync --no-build python -m pytest -p scripts.pytest_shard "
            "--part=${{ matrix.part }}/${{ strategy.job-total }} tests/e2e -m browser -n 1 --no-cov"
        ),
    }.items():
        assert job_step(browser, identifier)["run"] == command
    for identifier in ("web_dependencies", "chromium", "build"):
        assert job_step(browser, identifier)["working-directory"] == "web"
    assert job_step(browser, "build")["env"] == {"CI_WEB_TEST_BUILD": "1"}
    traces = job_step(browser, "traces")
    assert traces["with"] == {
        "name": "playwright-results-browser-${{ matrix.part }}-${{ github.run_attempt }}",
        "path": (
            "web/integration-results/**/trace.zip\nweb/integration-results/**/error-context.md\n"
        ),
        "if-no-files-found": "ignore",
        "retention-days": 3,
    }
    assert browser["steps"].index(traces) > browser["steps"].index(job_step(browser, "scenarios"))


def test_only_hosted_instrumented_and_integration_builds_delegate_type_checking() -> None:
    opt_ins = []
    for identifier, job in ci_jobs().items():
        assert "CI_WEB_TEST_BUILD" not in job.get("env", {})
        for item in job["steps"]:
            if "CI_WEB_TEST_BUILD" in item.get("env", {}):
                assert item["env"]["CI_WEB_TEST_BUILD"] == "1"
                opt_ins.append((identifier, item["run"]))

    assert set(opt_ins) == {
        ("browser_scenarios", "npm run build"),
        (
            "web_part",
            "npm run test:coverage -- --shard=${{ matrix.part }}/${{ strategy.job-total }}",
        ),
    }
    assert len(opt_ins) == 2


def test_codeql_runs_for_ready_pull_requests_and_skips_drafts() -> None:
    document = workflow("codeql.yml")

    assert document[True]["pull_request"]["types"] == [
        "opened",
        "synchronize",
        "reopened",
        "ready_for_review",
        "converted_to_draft",
    ]
    assert (
        document["jobs"]["analyze"]["if"]
        == "${{ github.event_name != 'pull_request' || !github.event.pull_request.draft }}"
    )


def test_the_release_asks_for_a_tested_commit_before_it_does_anything_else() -> None:
    steps = release_jobs()["deploy"]["steps"]
    names = [candidate.get("name") for candidate in steps]

    assert release_authorization.REQUIRED_CI_JOB in ci_job_names(ci_jobs())
    assert names[:4] == [CHECK_OUT_MAIN, TAKE_NEWEST, COLLECT_FACTS, DECIDE]
    assert steps[3]["run"] == (
        'python3 deploy/release_authorization.py authorize "$RUNNER_TEMP/release-facts.json"'
    )


def test_the_one_release_job_takes_turns_and_no_waiting_release_is_cancelled() -> None:
    document = workflow("release.yml")
    jobs = release_jobs()

    assert "concurrency" not in document
    assert list(jobs) == ["deploy"]
    assert jobs["deploy"]["if"] == (
        "vars.GCP_DEPLOY_ENABLED == 'true' && github.ref == 'refs/heads/main'"
    )
    assert jobs["deploy"]["concurrency"] == {
        "group": "production-release",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert "cancelWorkflowRun" not in release_text()


RECORD_END = "Record how the deployment of this commit ended"


def test_the_deployment_record_names_the_released_commit_and_how_its_deployment_ended() -> None:
    deploy = release_jobs()["deploy"]
    steps = deploy["steps"]
    start = step(deploy, "Record that this commit is being deployed")
    transfer = step(deploy, TRANSFER)
    end = step(deploy, RECORD_END)
    script = " ".join((ROOT / DEPLOYMENT_RECORD).read_text(encoding="utf-8").split())

    assert deploy["environment"] == {"name": "production", "deployment": False}
    assert "startDeployment({ github, context }, process.env.RELEASE_SHA)" in str(start["with"])
    assert "ref: sha, environment: 'production', auto_merge: false, required_contexts: []" in script
    assert steps.index(start) + 1 == steps.index(transfer)
    assert end["if"] == "always() && steps.deployment.outputs.id != ''"
    assert end["env"]["STATE"] == (
        "${{ job.status != 'success' && 'failure' || "
        "steps.transfer.outputs.installed == 'true' && 'success' || 'inactive' }}"
    )


def test_the_images_of_a_run_outlive_every_landing_that_may_reuse_it() -> None:
    retained = job_step(ci_jobs()["images"], "retain")["with"]["retention-days"]

    assert retained * 24 > release_authorization.PULL_REQUEST_PROOF_HOURS
    assert "deleteArtifact" not in release_text()


SCAN = "Scan every image; block every high or critical vulnerability"
RELEASE_IMAGES = ("backend", "web", "gateway", "postgres", "rabbitmq")
CONTEXTS = {
    "backend": ".",
    "web": "web",
    "gateway": "deploy/gateway",
    "postgres": "deploy/postgres",
    "rabbitmq": "deploy/rabbitmq",
}
SUPPORT_IMAGE_IDENTITIES = [
    "POSTGRES_IMAGE=$(docker image inspect pyracast-postgres:ci --format '{{.Id}}')",
    "RABBITMQ_IMAGE=$(docker image inspect pyracast-rabbitmq:ci --format '{{.Id}}')",
    '[[ "$POSTGRES_IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]]',
    '[[ "$RABBITMQ_IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]]',
]
SCAN_IMAGES_COMMAND = (
    "bash deploy/scan-images.sh pyracast-backend:ci pyracast-web:ci pyracast-gateway:ci "
    '"$POSTGRES_IMAGE" "$RABBITMQ_IMAGE"'
)
SCANNED = [*SUPPORT_IMAGE_IDENTITIES, SCAN_IMAGES_COMMAND]
BROKER_ROUND_TRIP = "Move queued work to the built broker and back to the live release's broker"
HANDED_TO_SMOKE = [
    'echo "POSTGRES_IMAGE=$POSTGRES_IMAGE" >> "$GITHUB_ENV"',
    'echo "RABBITMQ_IMAGE=$RABBITMQ_IMAGE" >> "$GITHUB_ENV"',
]

CHECK_OUT_MAIN = "Check out main with full history"
TAKE_NEWEST = "Take the newest commit of main"
COLLECT_FACTS = "Collect the runs that tested it and the commits production received"
DECIDE = "Require a run that passed every job on its tree"
TAKEN = "steps.newest.outputs.taken == 'true'"
NEEDED = "steps.decision.outputs.authorized == 'true'"
RELEASE_FACTS = ".github/scripts/release_facts.cjs"
DEPLOYMENT_RECORD = ".github/scripts/deployment_record.cjs"
INSTALLED = "steps.transfer.outputs.installed == 'true'"
COLLECTED = "steps.support.outcome == 'success'"
# True after a failed or superseded transfer as well, so a skipped release stays untouched.
ATTEMPTED = "${{ !cancelled() && steps.transfer.outcome != 'skipped' }}"


def first_download(job: dict[str, Any]) -> int:
    return step_index(job, "actions/download-artifact@")


def test_the_release_deploys_what_ci_scanned_and_verifies_it_before_any_cloud_credential() -> None:
    deploy = release_jobs()["deploy"]

    assert "scan-images.sh" not in release_text()
    assert "image_checks" in ci_result.PROVEN_JOBS
    assert (
        first_download(deploy)
        < step_index(deploy, "deploy/ci_images.py verify")
        < step_index(deploy, "google-github-actions/auth@")
        < step_index(deploy, "deploy/oci-images.sh publish")
    )


def test_a_release_with_nothing_to_do_skips_every_later_step_and_ends_green() -> None:
    deploy = release_jobs()["deploy"]
    steps = deploy["steps"]
    newest, collect, decision = steps[1:4]
    transfer, recorded = (steps.index(step(deploy, name)) for name in (TRANSFER, RECORD_END))

    assert (newest["id"], decision["id"]) == ("newest", "decision")
    assert "if" not in newest
    assert collect["if"] == decision["if"] == TAKEN
    assert not any("continue-on-error" in candidate for candidate in steps[: transfer + 1])
    assert {candidate["if"] for candidate in steps[4 : transfer + 1]} == {NEEDED}
    assert [candidate["if"] for candidate in steps[transfer + 1 : recorded]] == [
        ATTEMPTED,
        INSTALLED,
    ]
    assert {candidate["if"] for candidate in steps[recorded + 1 :]} == {INSTALLED, COLLECTED}


def test_a_live_release_leaves_its_support_images_without_being_able_to_fail_by_it() -> None:
    deploy = release_jobs()["deploy"]
    after = deploy["steps"][deploy["steps"].index(step(deploy, RECORD_END)) + 1 :]
    collect, *left = after

    assert collect["if"] == INSTALLED
    assert collect["id"] == "support"
    assert collect["run"] == (
        'bash deploy/oci-images.sh keep "$RUNNER_TEMP/release-images" "$RELEASE_SHA" '
        '"$GCP_ARTIFACT_REPOSITORY" < "$RUNNER_TEMP/running-images"'
    )
    assert all(candidate["continue-on-error"] is True for candidate in after)
    assert [candidate["if"] for candidate in left] == [COLLECTED] * len(ci_images.SUPPORT_IMAGES)
    assert [candidate["with"] for candidate in left] == [
        {
            "name": f"${{{{ steps.support.outputs.{image} }}}}",
            "path": f"${{{{ runner.temp }}}}/release-images/kept/{image}/",
            "compression-level": 0,
            "if-no-files-found": "error",
            "overwrite": True,
            "retention-days": 14,
        }
        for image in ci_images.SUPPORT_IMAGES
    ]


IMAGE_CHECKS = {
    "scan": SCAN_IMAGES_COMMAND,
    **{
        f"smoke-{part}": (
            "bash deploy/smoke.sh pyracast-backend:ci pyracast-web:ci pyracast-gateway:ci "
            f'"$POSTGRES_IMAGE" "$RABBITMQ_IMAGE" {part}'
        )
        for part in ("service", "reset", "restore")
    },
    "broker-rollback": 'bash deploy/test-broker-rollback.sh pyracast-backend:ci "$RABBITMQ_IMAGE"',
}


def test_each_image_check_runs_once_on_the_five_images_the_run_bound() -> None:
    checks = ci_jobs()["image_checks"]
    load = step(checks, "Load the images this run built")
    guarded = {
        candidate["if"]: candidate["run"]
        for candidate in checks["steps"]
        if "if" in candidate and "run" in candidate
    }

    assert checks["strategy"]["matrix"] == {"check": list(IMAGE_CHECKS)}
    assert guarded == {
        f"matrix.check == '{check}'": command for check, command in IMAGE_CHECKS.items()
    }
    assert load["run"].splitlines() == [
        "uv run --no-project --python 3.15.2 python deploy/ci_images.py verify "
        '"$RUNNER_TEMP/release-images" "$TESTED_TREE" "$GITHUB_RUN_ID" "$IMAGES_ATTEMPT"',
        'bash deploy/oci-images.sh load "$RUNNER_TEMP/release-images"',
        *SUPPORT_IMAGE_IDENTITIES,
        *HANDED_TO_SMOKE,
    ]
    assert checks["env"] == {
        "IMAGES_ARTIFACT": "${{ needs.images.outputs.artifact }}",
        "IMAGES_ATTEMPT": "${{ needs.images.outputs.attempt }}",
    }
    assert not (ROOT / "deploy" / "scan-support.sh").exists()


def test_the_broker_rehearsal_builds_with_the_pinned_builder_of_the_release_images() -> None:
    jobs = ci_jobs()
    checks = jobs["image_checks"]
    builder = step(checks, "Set up the pinned builder of the live release's broker")

    assert builder["if"] == "matrix.check == 'broker-rollback'"
    assert builder_setups(checks) == builder_setups(jobs["image_build"])
    assert checks["steps"].index(builder) < step_index(checks, IMAGE_CHECKS["broker-rollback"])


FIND_RUNNING = "Find the support image that production runs"
TAKE_RUNNING = "Take it from the release that left it"


def test_a_failed_deployment_check_image_build_or_image_check_fails_the_run() -> None:
    jobs = ci_jobs()

    for identifier in ("deployment", "image_build", "images", "image_checks"):
        job = jobs[identifier]
        assert identifier in needed_jobs(jobs["ci_result"])
        assert "continue-on-error" not in job
        excused = [
            candidate["name"] for candidate in job["steps"] if "continue-on-error" in candidate
        ]
        assert excused == ([FIND_RUNNING, TAKE_RUNNING] if identifier == "image_build" else [])


def image_build() -> dict[str, Any]:
    (build,) = image_builds(ci_jobs()["image_build"])
    return build


def test_ci_builds_each_release_image_once_into_the_archive_the_release_reads() -> None:
    jobs = ci_jobs()
    job = jobs["image_build"]
    build = image_build()
    handed = step(job, "Hand the image archive to the job that binds all five")

    assert job["strategy"]["matrix"]["include"] == [
        {"image": name, "context": context} for name, context in CONTEXTS.items()
    ]
    assert tuple(CONTEXTS) == ci_images.IMAGES
    assert "file" not in build
    assert build["context"] == "${{ matrix.context }}"
    assert build["platforms"] == "linux/amd64"
    assert build["tags"] == "pyracast-${{ matrix.image }}:ci"
    assert build["outputs"] == (
        "type=oci,dest=${{ runner.temp }}/image/${{ matrix.image }}.oci.tar"
    )
    assert build["provenance"] == "mode=max"
    assert build["sbom"].startswith("generator=docker/buildkit-syft-scanner:stable-1@sha256:")
    assert build["labels"] == "org.opencontainers.image.revision=${{ env.TESTED_TREE }}"
    assert handed["with"] == {
        "name": "production-image-${{ matrix.image }}",
        "path": "${{ runner.temp }}/image/",
        "compression-level": 0,
        "if-no-files-found": "error",
        "overwrite": True,
        "retention-days": 1,
    }


DEPLOYMENT_DEPENDENCIES = {
    **dict.fromkeys(
        (
            "actionlint",
            "shellcheck",
            "release_recovery",
            "boot",
            "systemd",
            "content_unit",
            "terraform",
        ),
        ("checkout",),
    ),
    "terraform_fmt": ("terraform",),
    "terraform_init": ("terraform",),
    "terraform_validate": ("terraform_init",),
    "summary": (),
}


@pytest.mark.parametrize("name", ["ci.yml", "draft.yml"])
def test_every_container_a_check_starts_has_its_image_fetched_with_retries_first(
    name: str,
) -> None:
    starting = [
        step["run"]
        for job in workflow(name)["jobs"].values()
        for step in job["steps"]
        if "docker run" in step.get("run", "")
    ]

    assert starting
    for run in starting:
        assert 0 <= run.find("bash deploy/pull_image.sh") < run.find("docker run"), run


def test_deployment_steps_run_after_their_own_prerequisites() -> None:
    deployment = ci_jobs()["deployment"]
    assert_step_dependencies(deployment, DEPLOYMENT_DEPENDENCIES)
    steps = {
        "actionlint": "-c 'actionlint -color'",
        "shellcheck": "-c 'shellcheck deploy/*.sh .github/scripts/*.sh'",
        "release_recovery": "/source/test-release.sh",
        "boot": "/source/test-boot.sh",
        "systemd": "systemd-analyze verify deploy/systemd/*.service deploy/systemd/*.timer",
        "content_unit": "bash deploy/test-content-sync.sh",
        "start_unit": "bash deploy/test-start-unit.sh",
        "terraform_fmt": "terraform fmt -check -recursive",
        "terraform_init": "terraform init -backend=false -input=false -lockfile=readonly",
        "terraform_validate": "terraform validate",
    }
    for identifier, command in steps.items():
        assert command in job_step(deployment, identifier)["run"], identifier
    for identifier in ("release_recovery", "boot"):
        run = job_step(deployment, identifier)["run"]
        assert "--network none" in run
        assert '-v "$PWD/deploy:/source:ro"' in run
    for identifier in ("terraform_fmt", "terraform_init", "terraform_validate"):
        assert job_step(deployment, identifier)["working-directory"] == "infra/terraform"
    assert all(
        "rhysd/actionlint:1.7.12@sha256:" in job_step(deployment, identifier)["run"]
        for identifier in ("actionlint", "shellcheck")
    )


def test_one_job_binds_the_five_archives_to_its_run_and_retains_them_for_the_release() -> None:
    images = ci_jobs()["images"]
    retain = job_step(images, "retain")
    bind = job_step(images, "bind")

    assert images["name"] == release_authorization.IMAGE_JOB
    assert images["if"] == AFTER_IMAGES["images"]
    assert bind["env"] == {"BUILT": "${{ toJSON(needs.image_build.outputs) }}"}
    assert bind["run"].splitlines() == [
        f"for image in {' '.join(ci_images.IMAGES)}; do",
        """  jq -er --arg digest "$image-digest" '.[$digest]' <<< "$BUILT" """
        '> "$RUNNER_TEMP/release-images/$image.digest"',
        "done",
        "uv run --no-project --python 3.15.2 python deploy/ci_images.py prepare "
        '"$RUNNER_TEMP/release-images" "$TESTED_TREE" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT"',
        'echo "attempt=$GITHUB_RUN_ATTEMPT" >> "$GITHUB_OUTPUT"',
    ]
    assert images["outputs"] == {
        "artifact": "${{ steps.retain.outputs.artifact-id }}",
        "attempt": "${{ steps.bind.outputs.attempt }}",
    }
    assert retain["with"] == {
        "name": "release-images-${{ env.TESTED_TREE }}-${{ github.run_attempt }}",
        "path": "${{ runner.temp }}/release-images/",
        "compression-level": 0,
        "if-no-files-found": "error",
        "retention-days": 1,
    }


def builder_setups(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        candidate["with"]
        for candidate in job["steps"]
        if str(candidate.get("uses", "")).startswith("docker/setup-buildx-action@")
    ]


def test_both_builders_use_the_verified_plugin_only_when_building() -> None:
    jobs = ci_jobs()
    for name, condition in (
        ("image_build", "steps.taken.outcome != 'success'"),
        ("image_checks", "matrix.check == 'broker-rollback'"),
    ):
        job = jobs[name]
        index = step_index(job, "docker/setup-buildx-action@")
        install, setup = job["steps"][index - 1 : index + 1]
        assert install["run"] == "bash .github/scripts/install_buildx.sh"
        assert install["if"] == setup["if"] == condition
        assert "version" not in setup["with"]
        assert setup["with"]["driver-opts"].startswith("image=moby/buildkit:")
        assert "continue-on-error" not in install
        assert "continue-on-error" not in setup


@pytest.mark.skipif(sys.platform != "linux", reason="the plugin is for Linux runners")
@pytest.mark.parametrize(
    ("responses", "version", "installed", "passed"),
    [
        ([503, 200], "v0.39.0", True, True),
        ([503, 503], "", False, False),
        ([404], "", False, False),
        pytest.param([302], "", False, False, id="redirect to HTTP"),
        ([200], "corrupt", False, False),
        ([200], "v0.39.1", True, False),
    ],
)
def test_buildx_retries_only_transient_downloads_and_requires_digest_and_cli_version(
    tmp_path: Path, responses: list[int], version: str, installed: bool, passed: bool
) -> None:
    payload = b"plugin"
    requests: list[str] = []

    class Asset(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            status = responses[min(len(requests), len(responses)) - 1]
            self.send_response(status)
            if status == 302:
                self.send_header("Location", f"http://127.0.0.1:{server.server_port}/plugin")
            body = b"broken" if version == "corrupt" else payload
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    script = (ROOT / ".github/scripts/install_buildx.sh").read_text(encoding="utf-8")
    digest = "5fb31a097304fbf6dd4038649a0decf32c2b9510e4047acd7d68b9d700c46194"
    assert digest in script
    assert "https://github.com/docker/buildx/releases/download/" in script
    script = script.replace(digest, hashlib.sha256(payload).hexdigest())
    plugin = tmp_path / "cli-plugins/docker-buildx"
    _write_fake_tool(
        tmp_path,
        "docker",
        '[[ "$*" == "buildx version" && -x "$DOCKER_CONFIG/cli-plugins/docker-buildx" ]]\n'
        f'echo "github.com/docker/buildx {version} revision"',
    )
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    run_command(
        shlex.split(
            "openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc "
            "-subj /CN=localhost -addext subjectAltName=IP:127.0.0.1 -keyout key.pem -out cert.pem"
        ),
        tmp_path,
        {"PATH": os.environ["PATH"]},
        timeout=10,
    ).check_returncode()
    with HTTPSServer(("127.0.0.1", 0), Asset, certfile=cert, keyfile=key) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            result = run_command(
                [
                    "bash",
                    "-c",
                    script.replace("https://github.com", f"https://127.0.0.1:{server.server_port}"),
                ],
                tmp_path,
                {
                    "PATH": f"{tmp_path}:{os.environ['PATH']}",
                    "DOCKER_CONFIG": str(tmp_path),
                    "CURL_CA_BUNDLE": str(cert),
                },
                capture=True,
                timeout=15,
            )
        finally:
            server.shutdown()
            worker.join()

    assert requests == [
        "/docker/buildx/releases/download/v0.39.0/buildx-v0.39.0.linux-amd64"
    ] * len(responses)
    assert (result.returncode == 0) == passed
    assert plugin.exists() == installed
    if responses == [302]:
        assert 'Protocol "http" disabled' in result.stderr


def test_no_image_build_reads_or_writes_a_shared_cache() -> None:
    (rescan,) = workflow("image-rescan.yml")["jobs"].values()

    for job in (ci_jobs()["image_build"], rescan):
        assert [setup.get("cache-binary") for setup in builder_setups(job)] == [False]
        for build in image_builds(job):
            assert "cache-from" not in build
            assert "cache-to" not in build


def test_a_support_image_is_taken_from_the_release_that_left_it_or_built() -> None:
    job = ci_jobs()["image_build"]
    name = step(job, "Name the support image by the git tree of its folder")
    find = step(job, FIND_RUNNING)
    take = step(job, TAKE_RUNNING)
    script = " ".join(find["with"]["script"].split())
    building = job["steps"][job["steps"].index(take) + 1 : step_index(job, "docker/build-push") + 1]

    assert {name for name, context in CONTEXTS.items() if context.startswith("deploy/")} == set(
        ci_images.SUPPORT_IMAGES
    )
    assert name["if"] == find["if"] == "startsWith(matrix.context, 'deploy/')"
    assert name["env"] == {"IMAGE": "${{ matrix.image }}"}
    assert name["run"].splitlines() == [
        'tree=$(git rev-parse --verify "HEAD:deploy/$IMAGE")',
        'echo "name=support-image-$IMAGE-$tree" >> "$GITHUB_OUTPUT"',
    ]
    assert find["env"] == {"NAME": f"${{{{ steps.{name['id']}.outputs.name }}}}"}
    assert script == (
        f"const runningImage = require('./{SUPPORT_IMAGE}'); "
        "await runningImage({ github, context, core }, process.env.NAME);"
    )
    assert take["if"] == "steps.running.outputs.artifact != ''"
    assert take["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "ARTIFACT": "${{ steps.running.outputs.artifact }}",
        "SHA256": "${{ steps.running.outputs.sha256 }}",
    }
    assert [candidate["if"] for candidate in building] == [
        f"steps.{take['id']}.outcome != 'success'"
    ] * 4


@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on the hosted Linux")
@pytest.mark.parametrize(
    ("answers", "outcome", "tries"),
    [("ok", 0, 1), ("hang ok", 0, 2), ("part ok", 0, 2), ("hang part", 1, 2)],
)
def test_only_the_whole_archive_of_the_named_artifact_is_unpacked_in_two_tries(
    tmp_path: Path, answers: str, outcome: int, tries: int
) -> None:
    script = step(ci_jobs()["image_build"], TAKE_RUNNING)["run"]
    archive = tmp_path / "left.zip"
    with zipfile.ZipFile(archive, "w") as packed:
        packed.writestr("gateway.digest", "sha256:" + "0" * 64)
    # In place of the download and its time limit: a hang ends as `timeout` ends it.
    stand_in = """timeout() {
      echo "$4" >> "$LOG"
      read -r answer rest < "$ANSWERS"
      echo "$rest" > "$ANSWERS"
      case $answer in
        ok) cat "$ARCHIVE" ;;
        part) head -c 20 "$ARCHIVE" ;;
        hang) head -c 20 "$ARCHIVE"; return 124 ;;
      esac
    }
    """
    (tmp_path / "answers").write_text(answers)
    bash = shutil.which("bash")
    assert bash is not None
    finished = subprocess.run(  # noqa: S603 -- Resolved bash on the step's own script.
        [bash, "-e", "-c", stand_in + script],
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "ARCHIVE": str(archive),
            "ANSWERS": str(tmp_path / "answers"),
            "LOG": str(tmp_path / "log"),
            "ARTIFACT": "70",
            "SHA256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "GITHUB_REPOSITORY": "AlmilaAI/pyracast",
        },
        check=False,
    )

    assert finished.returncode == outcome
    assert (tmp_path / "log").read_text().split() == [
        "repos/AlmilaAI/pyracast/actions/artifacts/70/zip"
    ] * tries
    left = tmp_path / "image"
    assert [path.name for path in left.glob("*")] == ([] if outcome else ["gateway.digest"])


SUPPORT_IMAGE = ".github/scripts/support_image.cjs"
SUPPORT_LOOKUP = """
const { releases, left } = JSON.parse(process.env.FACTS);
const asked = [];
const outputs = {};
const log = [];
const github = { rest: { actions: {
  listWorkflowRuns: async options => {
    asked.push(options);
    return { data: { workflow_runs: releases } };
  },
  listWorkflowRunArtifacts: async ({ run_id: run }) => ({ data: { artifacts: left[run] ?? [] } }),
} } };
const core = {
  info: line => log.push(line), notice: line => log.push(line),
  setOutput: (name, value) => { outputs[name] = value; },
};
const context = { repo: { owner: 'AlmilaAI', repo: 'pyracast' } };
require(process.env.SCRIPT)({ github, context, core }, process.env.NAME)
  .then(() => console.log(JSON.stringify({ asked, outputs, log })));
"""


def release_run(identifier: int, **changes: object) -> dict[str, object]:
    return {
        "id": identifier,
        "path": ".github/workflows/release.yml",
        "event": "push",
        "head_branch": "main",
        "head_repository": {"full_name": "AlmilaAI/pyracast"},
        "conclusion": "success",
        **changes,
    }


@pytest.mark.parametrize(
    ("releases", "left", "found"),
    [
        ([release_run(3), release_run(2)], {3: {}, 2: {}}, 3),
        ([release_run(3), release_run(2)], {2: {}}, 2),
        ([release_run(3, event="workflow_dispatch")], {3: {}}, 3),
        ([release_run(3, event="workflow_run")], {3: {}}, 3),
        ([release_run(3), release_run(2)], {3: {"expired": True}, 2: {}}, 2),
        ([release_run(3)], {3: {"name": "support-image-gateway-" + "0" * 40}}, None),
        ([release_run(3, head_repository={"full_name": "stranger/pyracast"})], {3: {}}, None),
        ([release_run(3, head_repository=None)], {3: {}}, None),
        ([release_run(3, path=".github/workflows/ci.yml")], {3: {}}, None),
        ([release_run(3, head_branch="pr/other")], {3: {}}, None),
        ([release_run(3, conclusion="failure")], {3: {}}, None),
        ([], {}, None),
    ],
    ids=[
        "newest",
        "newest that left one",
        "dispatched",
        "started by CI",
        "expired",
        "another folder",
        "fork",
        "deleted fork",
        "another workflow",
        "another branch",
        "failed",
        "no release",
    ],
)
def test_only_a_successful_release_from_main_hands_ci_the_image_of_the_same_folder(
    tmp_path: Path,
    releases: list[dict[str, object]],
    left: dict[int, dict[str, object]],
    found: int | None,
) -> None:
    name = "support-image-gateway-" + "1" * 40
    facts = {
        "releases": releases,
        "left": {
            run: [
                {
                    "id": run * 10,
                    "name": name,
                    "expired": False,
                    "digest": "sha256:" + "a" * 64,
                    **artifact,
                }
            ]
            for run, artifact in left.items()
        },
    }

    result = run_command(
        ["node", "-e", SUPPORT_LOOKUP],
        tmp_path,
        os.environ
        | {"FACTS": json.dumps(facts), "SCRIPT": str(ROOT / SUPPORT_IMAGE), "NAME": name},
        capture=True,
    )

    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout)
    assert answer["asked"] == [
        {
            "owner": "AlmilaAI",
            "repo": "pyracast",
            "workflow_id": "release.yml",
            "branch": "main",
            "status": "success",
            "per_page": 20,
        }
    ]
    assert answer["outputs"] == (
        {} if found is None else {"artifact": found * 10, "sha256": "a" * 64}
    )
    assert answer["log"][-1] == (
        f"None of the last 20 releases left {name}: building it."
        if found is None
        else f"Release run {found} left {name}."
    )


def triggers(name: str) -> dict[str, Any]:
    document = workflow(name)
    found: dict[str, Any] = document["on"] if "on" in document else document[True]
    return found


def image_builds(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        candidate["with"]
        for candidate in job["steps"]
        if str(candidate.get("uses", "")).startswith("docker/build-push-action@")
    ]


DEPLOYED_SCAN = "Scan the deployed images; block every high or critical vulnerability"
WITHOUT_READER = "env.IMAGE_RESCAN == ''"
WITH_READER = "env.IMAGE_RESCAN != ''"


def test_without_its_reader_setting_the_image_rescan_rebuilds_and_scans_main_daily() -> None:
    document = workflow("image-rescan.yml")
    (job,) = document["jobs"].values()
    built = [
        (build["context"], Path(build.get("file", f"{build['context']}/Dockerfile")), build["tags"])
        for build in image_builds(job)
    ]
    released = [
        (context, Path(context, "Dockerfile"), f"pyracast-{name}:ci")
        for name, context in CONTEXTS.items()
    ]
    builds = [
        candidate
        for candidate in job["steps"]
        if str(candidate.get("uses", "")).startswith("docker/build-push-action@")
    ]

    assert re.fullmatch(r"\d+ \d+ \* \* \*", triggers("image-rescan.yml")["schedule"][0]["cron"])
    assert "workflow_dispatch" in triggers("image-rescan.yml")
    assert document["permissions"] == {"contents": "read"}
    assert job["name"] == "Rescan the release images"
    assert job["env"]["IMAGE_RESCAN"] == "${{ vars.GCP_IMAGE_RESCAN }}"
    assert "environment" not in job
    assert built == released
    assert all(build["with"]["load"] is True for build in builds)
    assert {candidate["if"] for candidate in builds} == {WITHOUT_READER}
    assert step(job, SCAN)["if"] == WITHOUT_READER
    assert step(job, SCAN)["run"].splitlines() == SCANNED


def test_with_its_reader_setting_the_image_rescan_scans_the_deployed_digests() -> None:
    (job,) = workflow("image-rescan.yml")["jobs"].values()
    reader = step(job, "Read the registry reader of the deployed images")
    (authenticate,) = [
        candidate
        for candidate in job["steps"]
        if str(candidate.get("uses", "")).startswith("google-github-actions/auth@")
    ]
    deployed = step(job, DEPLOYED_SCAN)
    images = " ".join(f'"$REPOSITORY/{name}:production"' for name in RELEASE_IMAGES)

    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert reader["if"] == authenticate["if"] == deployed["if"] == WITH_READER
    assert reader["run"] == 'python3 deploy/image_rescan.py "$IMAGE_RESCAN" >> "$GITHUB_OUTPUT"'
    assert authenticate["with"] == {
        "workload_identity_provider": "${{ steps.reader.outputs.provider }}",
        "service_account": "${{ steps.reader.outputs.service_account }}",
        "token_format": "access_token",
    }
    assert deployed["env"] == {
        "REGISTRY_ACCESS_TOKEN": "${{ steps.google-auth.outputs.access_token }}",
        "REPOSITORY": "${{ steps.reader.outputs.repository }}",
    }
    assert deployed["run"].splitlines() == [
        "printf '%s' \"$REGISTRY_ACCESS_TOKEN\" | docker login -u oauth2accesstoken "
        '--password-stdin "https://${REPOSITORY%%/*}"',
        f"for image in {' '.join(RELEASE_IMAGES)}; do",
        '  docker pull --quiet --platform linux/amd64 "$REPOSITORY/$image:production"',
        "done",
        f"bash deploy/scan-images.sh {images}",
    ]
    assert (
        job["steps"].index(reader) < job["steps"].index(authenticate) < job["steps"].index(deployed)
    )


def test_the_installer_runs_in_a_transient_unit_that_the_job_only_follows() -> None:
    deploy = release_jobs()["deploy"]
    transfer = step(deploy, TRANSFER)["run"]
    stage = '"/run/pyracast-release-$RELEASE_SHA-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"'

    assert "install-release.sh" not in release_text()
    assert f"run_stage={stage}" in transfer
    assert 'local stage="$run_stage-$1"' in transfer
    assert (
        "release_unit.py' start $start_options '$stage' '$RELEASE_SHA' '$BACKEND_IMAGE' "
        "'$WEB_IMAGE' '$GATEWAY_IMAGE' '$POSTGRES_IMAGE' '$RABBITMQ_IMAGE'\""
    ) in transfer
    assert (
        "if [ -f '$stage/bundle/deploy/release_unit.py' ]; "
        "then sudo python3 '$stage/bundle/deploy/release_unit.py' follow "
        "'$stage'; else echo 'The release stage is gone.'; exit 75; fi"
    ) in transfer
    assert re.search(r"while \(\( status == 255 && attempt < \d+ \)\)", transfer)
    assert release_unit.CONNECTION_LOST == 255
    assert "if sudo systemctl is-active --quiet '$unit'; then" in transfer
    assert 'unit="${stage#/run/}.service"' in transfer
    assert transfer.index("trap cleanup EXIT") < transfer.index("git archive")
    assert transfer.index("trap - EXIT\ncleanup\n") < transfer.index("if (( status == 4 ))")
    assert transfer.endswith('exit "$status"\n')


RELEASED_SHA = "c" * 40
MAIN_SHA = "d" * 40
RUN_STAGE = f"/run/pyracast-release-{RELEASED_SHA}-77-1"
FAKE_GCLOUD = """
import json
import os
import subprocess
import sys
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
arguments = sys.argv[1:]
with (state / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps(arguments) + "\\n")
if arguments[:3] == ["secrets", "versions", "access"]:
    Path(arguments[-1].removeprefix("--out-file=")).write_text("{}", encoding="utf-8")
    raise SystemExit(0)
command = next((a.removeprefix("--command=") for a in arguments if a.startswith("--command=")), "")
if "release_unit.py' start" in command:
    kind = "start"
elif "release_unit.py' follow" in command:
    kind = "follow"
else:
    kind = "cleanup"
script = json.loads((state / "script.json").read_text(encoding="utf-8"))
answers = script.setdefault(kind, [])
answer = answers.pop(0) if answers else 0
(state / "script.json").write_text(json.dumps(script), encoding="utf-8")
host = state / "host"
if kind == "start":
    sent = sys.stdin.buffer.read()
    if answer in ("host", "damaged", "cut"):
        host.mkdir()
        command = command.replace("/run/", f"{host}/")
        sent = sent if answer == "host" else sent[: int(os.environ["FAKE_RECEIVED"])]
        ran = subprocess.run(["bash", "-c", command], input=sent, check=False)
        raise SystemExit(255 if answer == "cut" else ran.returncode)
if answer == "gone":
    raise SystemExit(subprocess.run(["bash", "-c", command], check=False).returncode)
raise SystemExit(answer)
"""

HOST_UNIT = """
import sys
from pathlib import Path

stage = Path(next(argument for argument in sys.argv[1:] if "pyracast-release-" in argument))
print("The host starts", stage.name, "with", sorted(path.name for path in stage.iterdir()))
"""


class Transfer:
    def __init__(
        self, result: subprocess.CompletedProcess[str], calls: list[list[str]], state: Path
    ) -> None:
        self.result = result
        self.calls = calls
        self.state = state

    def written(self, name: str) -> str:
        path = self.state / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def remote(self, fragment: str) -> list[str]:
        return [
            argument.removeprefix("--command=")
            for call in self.calls
            for argument in call
            if argument.startswith("--command=") and fragment in argument
        ]

    def started_stages(self) -> list[str]:
        return [
            re.findall(r"start +(?:--automatic +)?'(/run/pyracast-release-[^']+)'", command)[0]
            for command in self.remote("release_unit.py' start")
        ]

    def cleaned_stages(self) -> list[str]:
        return [
            re.findall(r"rm -rf -- '(/run/pyracast-release-[^']+)'", command)[0]
            for command in self.remote("systemctl is-active")
        ]


def run_transfer(
    tmp_path: Path, answers: dict[str, list[object]], automatic: str, received: int = 0
) -> Transfer:
    fakes = tmp_path / "bin"
    fakes.mkdir()
    gcloud = fakes / "gcloud"
    gcloud.write_text(f"#!{sys.executable}\n{FAKE_GCLOUD}", encoding="utf-8")
    (fakes / "git").write_text(
        '#!/bin/sh\nfor a in "$@"; do case $a in --output=*) '
        f"cp '{tmp_path}/bundle.tar.gz' \"${{a#--output=}}\";; esac; done\n",
        encoding="utf-8",
    )
    (fakes / "sudo").write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
    unit = tmp_path / "release_unit.py"
    unit.write_text(HOST_UNIT, encoding="utf-8")
    with tarfile.open(tmp_path / "bundle.tar.gz", "w:gz") as bundle:
        bundle.add(unit, "deploy/release_unit.py")
    (fakes / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for fake in fakes.iterdir():
        fake.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    (state / "script.json").write_text(json.dumps(answers), encoding="utf-8")
    (tmp_path / "tmp").mkdir()
    script = tmp_path / "transfer.sh"
    script.write_text(step(release_jobs()["deploy"], TRANSFER)["run"], encoding="utf-8")
    bash = shutil.which("bash")
    assert bash is not None
    images = {
        f"{name}_IMAGE": f"us-docker.pkg.dev/project/repo/{name.lower()}@sha256:{'0' * 64}"
        for name in ("BACKEND", "WEB", "GATEWAY", "POSTGRES", "RABBITMQ")
    }
    environment = {
        "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(tmp_path / "tmp"),
        "FAKE_STATE": str(state),
        "FAKE_RECEIVED": str(received),
        "RELEASE_SHA": RELEASED_SHA,
        "GITHUB_OUTPUT": str(state / "output"),
        "GITHUB_STEP_SUMMARY": str(state / "summary"),
        "GITHUB_RUN_ID": "77",
        "GITHUB_RUN_ATTEMPT": "1",
        "GCP_INSTANCE": "pyracast",
        "GCP_PROJECT_ID": "project",
        "GCP_ZONE": "zone",
        "GCP_MIGRATION_SECRET": "migration",
        "AUTOMATIC_RELEASE": automatic,
        **images,
    }
    result = subprocess.run(  # noqa: S603 -- Resolved bash on the step's own script.
        [bash, str(script)], env=environment, capture_output=True, text=True, check=False
    )
    lines = (state / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    assert list((tmp_path / "tmp").iterdir()) == []
    return Transfer(result, [json.loads(line) for line in lines], state)


@pytest.mark.parametrize(
    ("starts", "tries", "status"),
    [
        ([0], 1, 0),
        ([75, 0], 2, 0),
        ([75, 75], 2, 75),
        ([75, 2], 2, 2),
        ([3], 1, 3),
        ([1], 1, 1),
    ],
)
@pytest.mark.parametrize("automatic", ["true", "false"])
def test_the_job_tries_the_same_release_once_more_only_when_asked_to(
    tmp_path: Path, starts: list[int], tries: int, status: int, automatic: str
) -> None:
    transfer = run_transfer(tmp_path, {"start": list(starts)}, automatic)

    stages = [f"{RUN_STAGE}-{number}" for number in range(1, tries + 1)]
    assert transfer.result.returncode == status
    assert transfer.started_stages() == stages
    assert transfer.cleaned_stages() == stages
    options = "--automatic" if automatic == "true" else ""
    assert all(
        f"release_unit.py' start {options} '/run/" in command
        for command in transfer.remote("release_unit.py' start")
    )
    retried = "The release did not run to its end; trying the same release once more."
    assert (retried in transfer.result.stdout) is (tries == 2)
    assert transfer.written("output") == ("installed=true\n" if status == 0 else "")


def test_a_release_the_host_finds_older_than_production_ends_green_and_installs_nothing(
    tmp_path: Path,
) -> None:
    transfer = run_transfer(tmp_path, {"start": [release_record.OVERTAKEN]}, "true")

    assert transfer.result.returncode == 0
    assert transfer.started_stages() == transfer.cleaned_stages() == [f"{RUN_STAGE}-1"]
    assert transfer.written("output") == ""
    assert transfer.written("summary") == (
        f"Superseded: production already runs a commit that contains {RELEASED_SHA}; "
        "nothing was changed.\n"
    )


def test_the_host_receives_every_commit_the_release_contains_with_the_bundle(
    tmp_path: Path, landings: Callable[[str], str]
) -> None:
    earlier = [landings("first.py"), landings("second.py")]
    lines = [
        line.strip()
        for line in step(release_jobs()["deploy"], TRANSFER)["run"].splitlines()
        if line.strip().startswith(("git rev-list", "git archive"))
    ]
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "a.sh").write_text("", encoding="utf-8")
    git(tmp_path, "add", "deploy")
    git(tmp_path, "commit", "-q", "-m", "bundle")
    release = git(tmp_path, "rev-parse", "HEAD")
    stage = tmp_path / "stage"
    stage.mkdir()
    bash = shutil.which("bash")
    assert bash is not None

    subprocess.run(  # noqa: S603 -- Resolved bash on the step's own lines.
        [bash, "-ec", "\n".join(lines)],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "local_stage": str(stage), "RELEASE_SHA": release},
        check=True,
    )

    with tarfile.open(stage / "release.tar.gz") as bundle:
        assert bundle.getnames() == ["deploy", "deploy/a.sh", "commits"]
        listed = bundle.extractfile("commits")
        assert listed is not None
        contained = listed.read().decode().split()
    assert contained == [release, *reversed(earlier)]
    installer = (ROOT / "deploy" / "install-release.sh").read_text(encoding="utf-8")
    assert 'admission=(--commits "$bundle/commits")\n' in installer


def test_a_lost_stage_after_a_lost_connection_tries_the_release_once_more(
    tmp_path: Path,
) -> None:
    transfer = run_transfer(tmp_path, {"start": [255, 0], "follow": [255, "gone"]}, "true")

    assert transfer.result.returncode == 0
    assert "The release stage is gone." in transfer.result.stdout
    assert transfer.started_stages() == [f"{RUN_STAGE}-1", f"{RUN_STAGE}-2"]
    assert transfer.cleaned_stages() == [f"{RUN_STAGE}-1", f"{RUN_STAGE}-2"]


def test_one_connection_carries_both_files_and_starts_the_release(tmp_path: Path) -> None:
    transfer = run_transfer(tmp_path, {"start": ["host"]}, "true")

    assert transfer.result.returncode == 0
    assert (
        f"The host starts {Path(RUN_STAGE).name}-1 with "
        "['bundle', 'migration.json', 'release.tar.gz']"
    ) in transfer.result.stdout
    assert [call[:2] for call in transfer.calls] == [
        ["secrets", "versions"],
        ["compute", "ssh"],
        ["compute", "ssh"],
    ]


# Bytes of the stream: none, up to the end of migration.json, into the bundle.
CUT_STREAMS = pytest.mark.parametrize("received", [0, 1024, 1600])


@CUT_STREAMS
def test_an_upload_the_host_cannot_unpack_starts_nothing_and_fails_the_job(
    tmp_path: Path, received: int
) -> None:
    transfer = run_transfer(tmp_path, {"start": ["damaged"]}, "true", received)

    assert transfer.result.returncode == 1
    assert "The host starts" not in transfer.result.stdout
    assert transfer.started_stages() == transfer.cleaned_stages() == [f"{RUN_STAGE}-1"]


@CUT_STREAMS
def test_an_upload_cut_by_a_lost_connection_starts_nothing_and_is_tried_once_more(
    tmp_path: Path, received: int
) -> None:
    transfer = run_transfer(tmp_path, {"start": ["cut", 0], "follow": ["gone"]}, "true", received)

    assert transfer.result.returncode == 0
    assert "The host starts" not in transfer.result.stdout
    assert "The release stage is gone." in transfer.result.stdout
    assert transfer.started_stages() == [f"{RUN_STAGE}-1", f"{RUN_STAGE}-2"]
    assert transfer.cleaned_stages() == [f"{RUN_STAGE}-1", f"{RUN_STAGE}-2"]


def test_only_the_first_attempt_of_an_automatic_release_installs_as_automatic() -> None:
    transfer = step(release_jobs()["deploy"], TRANSFER)

    assert transfer["env"] == {
        "AUTOMATIC_RELEASE": (
            "${{ github.event_name != 'workflow_dispatch' && github.run_attempt == 1 }}"
        )
    }
    assert "${{" not in transfer["run"]
    assert (
        "start_options=\nif [[ $AUTOMATIC_RELEASE == true ]]; then start_options=--automatic; fi\n"
    ) in transfer["run"]
    assert transfer["run"].count("$start_options") == 1


def test_the_release_tags_and_records_the_digests_that_run_not_those_just_built() -> None:
    steps = release_jobs()["deploy"]["steps"]
    record = step(release_jobs()["deploy"], "Protect and record the digests that production runs")

    assert commands(release_jobs()["deploy"]).count("pin_release_images.py") == 1
    assert record["run"].splitlines() == [
        "images=$(python3 deploy/pin_release_images.py)",
        r'''printf '%s\n' "$images" > "$RUNNER_TEMP/running-images"''',
        (
            r"printf 'Production runs after the release of %s\n\n%s\n' "
            '"$RELEASE_SHA" "$images" >> "$GITHUB_STEP_SUMMARY"'
        ),
    ]
    assert record["if"] == ATTEMPTED
    assert steps.index(record) == steps.index(step(release_jobs()["deploy"], TRANSFER)) + 1


def test_the_migration_secret_version_is_pinned_when_configured_and_numeric() -> None:
    deploy = release_jobs()["deploy"]
    validate = step(deploy, "Validate deployment configuration")["run"]
    transfer = step(deploy, TRANSFER)["run"]
    outputs = (ROOT / "infra" / "terraform" / "outputs.tf").read_text(encoding="utf-8")

    variable = "GCP_MIGRATION_SECRET_VERSION"
    assert deploy["env"][variable] == f"${{{{ vars.{variable} }}}}"
    assert (
        "[[ -z $GCP_MIGRATION_SECRET_VERSION || $GCP_MIGRATION_SECRET_VERSION =~ ^[1-9][0-9]*$ ]]"
        in validate
    )
    assert 'gcloud secrets versions access "${GCP_MIGRATION_SECRET_VERSION:-latest}"' in transfer
    assert "versions access latest" not in transfer
    assert re.search(
        r"GCP_MIGRATION_SECRET_VERSION\s*=\s*tostring\(var\.migration_secret_version\)", outputs
    )


def test_every_release_probes_the_public_origin_or_warns_that_none_is_set() -> None:
    deploy = release_jobs()["deploy"]
    probe = step(deploy, "Probe the public origin through the edge")
    outputs = (ROOT / "infra" / "terraform" / "outputs.tf").read_text(encoding="utf-8")

    assert probe["env"] == {"PYRACAST_PUBLIC_ORIGIN": "${{ vars.PYRACAST_PUBLIC_ORIGIN }}"}
    assert probe["run"] == 'python3 deploy/probe_origin.py "$PYRACAST_PUBLIC_ORIGIN"'
    assert deploy["steps"].index(probe) > deploy["steps"].index(step(deploy, TRANSFER))
    assert re.search(r'PYRACAST_PUBLIC_ORIGIN\s*=\s*"https://\$\{var\.domain\}"', outputs)


CHECKOUT_MAIN = {
    "ref": "refs/heads/main",
    "fetch-depth": 0,
    "persist-credentials": False,
    "sparse-checkout-cone-mode": False,
    "sparse-checkout": "\n".join(release_scope.sparse_patterns(release_scope.ALLOWLIST)) + "\n",
}
CACHE_MODE_IGNORE = (
    '^unexpected key "cache-mode" for "workflow" section[.] expected one of "concurrency", '
    '"defaults", "env", "jobs", "name", "on", "permissions", "run-name"$'
)


CHECKOUT_CHANGES = ("actions/checkout@", "refs/heads/")
READ_ONLY_GIT_COMMANDS = frozenset(
    {
        "archive",
        "cat-file",
        "diff",
        "log",
        "ls-files",
        "ls-tree",
        "merge-base",
        "rev-list",
        "rev-parse",
        "show",
    }
)
GIT_COMMAND = re.compile(
    r"(?<![\w.-])git(?:\s+(?:-C\s+\S+|-c\s+\S+|--[\w-]+(?:=\S+)?))*\s+(?P<command>[\w-]+)"
)


def strings_in(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings_in(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings_in(item)


def changes_the_checked_out_commit(steps: list[dict[str, Any]]) -> bool:
    return any(
        any(change in text for change in CHECKOUT_CHANGES)
        or any(command not in READ_ONLY_GIT_COMMANDS for command in GIT_COMMAND.findall(text))
        for text in strings_in(steps)
    )


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard origin/main",
        "git pull --ff-only",
        "git fetch origin main",
        "echo x\ngit rebase origin/main",
        "git -C . restore --source=HEAD~1 .",
        "git -c advice.detachedHead=false switch main",
    ],
)
def test_the_checkout_guard_sees_a_git_command_that_is_not_read_only(command: str) -> None:
    later = [{"name": "Package", "run": 'git archive --format=tar.gz HEAD > "$RUNNER_TEMP/a"'}]

    assert changes_the_checked_out_commit([*later, {"name": "Move", "run": command}])


@pytest.mark.parametrize(
    "command",
    [
        'git archive --format=tar.gz --output "$RUNNER_TEMP/release.tar.gz" HEAD',
        "gh api repos/owner/repository/git/refs",
    ],
)
def test_the_checkout_guard_allows_a_read_only_command(command: str) -> None:
    assert not changes_the_checked_out_commit([{"name": "Read", "run": command}])


def holds_an_identity(job: dict[str, Any]) -> bool:
    return job.get("permissions", {}).get("id-token") == "write" or "environment" in job


@pytest.mark.parametrize("path", workflow_files(), ids=lambda path: path.name)
def test_a_workflow_whose_job_holds_an_identity_grants_no_cache_access(path: Path) -> None:
    document = workflow(path.name)
    jobs = document["jobs"].values()

    if any(holds_an_identity(job) for job in jobs):
        assert document.get("cache-mode") == "none"
    assert [job for job in jobs if "cache-mode" in job] == []


def test_the_release_checks_out_the_tip_of_main_once_and_never_moves_from_it() -> None:
    checkout, *later = release_jobs()["deploy"]["steps"]

    assert str(checkout["uses"]).startswith("actions/checkout@")
    assert checkout["with"] == CHECKOUT_MAIN
    assert not changes_the_checked_out_commit(later)
    assert "RELEASE_SHA" not in release_jobs()["deploy"]["env"]


@dataclass(frozen=True)
class Taken:
    status: int
    environment: str
    outputs: str
    log: str


@pytest.fixture
def take_newest(tmp_path: Path) -> Callable[[str], Taken]:
    """The step of a release run of the given commit, in a checkout of the tip of main."""

    def take(own: str) -> Taken:
        files = {name: tmp_path / name for name in ("GITHUB_ENV", "GITHUB_OUTPUT", "summary")}
        for path in files.values():
            path.write_text("", encoding="utf-8")
        environment = {
            name: value for name, value in os.environ.items() if not name.startswith("GIT_")
        }
        bash = shutil.which("bash")
        assert bash is not None
        result = subprocess.run(  # noqa: S603 -- Resolved bash on the step's own script.
            [bash, "-e", "-c", step(release_jobs()["deploy"], TAKE_NEWEST)["run"]],
            cwd=tmp_path,
            env={
                **environment,
                "GITHUB_SHA": own,
                "GITHUB_ENV": str(files["GITHUB_ENV"]),
                "GITHUB_OUTPUT": str(files["GITHUB_OUTPUT"]),
                "GITHUB_STEP_SUMMARY": str(files["summary"]),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return Taken(
            result.returncode,
            files["GITHUB_ENV"].read_text(encoding="utf-8"),
            files["GITHUB_OUTPUT"].read_text(encoding="utf-8"),
            result.stdout + result.stderr,
        )

    return take


@pytest.fixture
def landings(tmp_path: Path) -> Callable[[str], str]:
    git(tmp_path, "init", "-q", "-b", "main")

    def land(changed: str) -> str:
        path = tmp_path / changed
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write("change\n")
        git(tmp_path, "add", changed)
        git(tmp_path, "commit", "-q", "-m", changed)
        return git(tmp_path, "rev-parse", "HEAD")

    return land


def test_two_landings_within_one_release_both_end_on_the_newer(
    landings: Callable[[str], str], take_newest: Callable[[str], Taken]
) -> None:
    landings("deploying.py")
    first, second = landings("first.py"), landings("second.py")

    for own in (first, second):
        taken = take_newest(own)
        assert taken.status == 0, taken.log
        assert taken.environment == f"RELEASE_SHA={second}\n"
        assert taken.outputs == "taken=true\n"


def test_a_release_leaves_a_commit_with_another_release_workflow_to_the_run_that_has_it(
    landings: Callable[[str], str], take_newest: Callable[[str], Taken]
) -> None:
    first, changed, last = (
        landings(name) for name in ("first.py", ".github/workflows/release.yml", "last.py")
    )

    gave_way = take_newest(first)
    assert (gave_way.status, gave_way.environment, gave_way.outputs) == (0, "", "")
    assert f"a later run releases {last}" in gave_way.log
    for own in (changed, last):
        assert take_newest(own).environment == f"RELEASE_SHA={last}\n"


def test_a_main_without_the_landed_commit_is_not_released(
    tmp_path: Path, landings: Callable[[str], str], take_newest: Callable[[str], Taken]
) -> None:
    landings("base.py")
    git(tmp_path, "checkout", "-q", "-b", "side")
    removed = landings("removed.py")
    git(tmp_path, "checkout", "-q", "main")

    refused = take_newest(removed)

    assert (refused.status, refused.environment, refused.outputs) == (1, "", "")
    assert "::error title=Main is not released::" in refused.log


def test_the_cache_mode_lint_exception_names_exactly_the_declaring_workflows() -> None:
    configuration = yaml.safe_load((ROOT / ".github" / "actionlint.yaml").read_text("utf-8"))
    excepted = {
        Path(path).name
        for path, rules in configuration["paths"].items()
        if CACHE_MODE_IGNORE in rules["ignore"]
    }
    declaring = {path.name for path in workflow_files() if "cache-mode" in workflow(path.name)}

    assert excepted == declaring


AUDIT_COMMANDS = ("pip-audit --strict", "scripts/npm_audit.py web")
SCHEDULED_AUDIT = "dependency-audit.yml"


def audit_jobs() -> list[tuple[str, str]]:
    return [
        (path.name, identifier)
        for path in workflow_files()
        for identifier, job in workflow(path.name)["jobs"].items()
        if any(fragment in commands(job) for fragment in AUDIT_COMMANDS)
    ]


AUDIT_DEPENDENCIES = {
    "sync": ("uv",),
    "uv": ("checkout",),
    "node_release": ("checkout",),
    "node": ("node_release",),
    "export": ("uv",),
    "python": ("sync", "export"),
    "web": ("uv", "node"),
}


def steps_running(job: dict[str, Any], command: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = job["steps"]
    return [
        candidate
        for candidate in steps
        if any(
            command in line
            for line in candidate.get("run", "").splitlines()
            if not line.lstrip().startswith("#")
        )
    ]


def audit_step(job: dict[str, Any], command: str) -> dict[str, Any]:
    (found,) = steps_running(job, command)
    return found


def audit_problems(ci: dict[str, Any], scheduled: dict[str, Any]) -> list[str]:
    audit = ci["jobs"]["audit"]
    (daily,) = scheduled["jobs"].values()
    python, web = (steps_running(audit, command) for command in AUDIT_COMMANDS)
    steps = audit["steps"]
    problems = []
    if daily["steps"] != steps:
        problems.append("scheduled audit drifts")
    for identifier, candidates, problem in (
        ("python", python, "Python audit disabled"),
        ("web", web, "web audit hidden"),
    ):
        if len(candidates) != 1:
            problems.append(problem)
            continue
        (candidate,) = candidates
        prerequisites = AUDIT_DEPENDENCIES[identifier]
        preceding = {step.get("id") for step in steps[: steps.index(candidate)]}
        if (
            candidate.get("id") != identifier
            or candidate.get("if") != after_steps(*prerequisites)
            or not set(prerequisites) <= preceding
        ):
            problems.append(problem)
    if any("continue-on-error" in candidate for candidate in [audit, daily, *python, *web]):
        problems.append("audit failure ignored")
    return problems


def in_both_audits(
    change: Callable[[dict[str, Any]], object],
) -> Callable[[dict[str, Any], dict[str, Any]], object]:
    def apply(ci: dict[str, Any], scheduled: dict[str, Any]) -> None:
        for job in (ci["jobs"]["audit"], *scheduled["jobs"].values()):
            change(job)

    return apply


def comment_out(command: str) -> Callable[[dict[str, Any]], object]:
    return lambda job: audit_step(job, command).update(
        {"run": "# " + audit_step(job, command)["run"]}
    )


def move_to_front(command: str) -> Callable[[dict[str, Any]], object]:
    return lambda job: job["steps"].insert(
        0, job["steps"].pop(job["steps"].index(audit_step(job, command)))
    )


PYTHON_AUDIT, WEB_AUDIT = AUDIT_COMMANDS
AUDIT_BROKEN_SHAPES: list[tuple[str, Callable[[dict[str, Any], dict[str, Any]], object], str]] = [
    (
        "Python audit off in both",
        in_both_audits(lambda job: audit_step(job, PYTHON_AUDIT).update({"if": False})),
        "Python audit disabled",
    ),
    (
        "Python audit removed from both",
        in_both_audits(lambda job: job["steps"].remove(audit_step(job, PYTHON_AUDIT))),
        "Python audit disabled",
    ),
    (
        "web audit off in both",
        in_both_audits(lambda job: audit_step(job, WEB_AUDIT).update({"if": False})),
        "web audit hidden",
    ),
    (
        "web audit only after a passing Python audit in both",
        in_both_audits(lambda job: audit_step(job, WEB_AUDIT).pop("if")),
        "web audit hidden",
    ),
    (
        "Python audit after an unnamed sync in both",
        in_both_audits(lambda job: audit_step(job, "uv sync").pop("id")),
        "Python audit disabled",
    ),
    (
        "web audit after an unnamed Node setup in both",
        in_both_audits(lambda job: job_step(job, "node").pop("id")),
        "web audit hidden",
    ),
    (
        "Python audit commented out in both",
        in_both_audits(comment_out(PYTHON_AUDIT)),
        "Python audit disabled",
    ),
    (
        "web audit commented out in both",
        in_both_audits(comment_out(WEB_AUDIT)),
        "web audit hidden",
    ),
    (
        "web audit before setup in both",
        in_both_audits(move_to_front(WEB_AUDIT)),
        "web audit hidden",
    ),
    (
        "Python audit may fail in both",
        in_both_audits(
            lambda job: audit_step(job, PYTHON_AUDIT).update({"continue-on-error": True})
        ),
        "audit failure ignored",
    ),
    (
        "daily audit alone changed",
        lambda ci, scheduled: next(iter(scheduled["jobs"].values()))["steps"].pop(),
        "scheduled audit drifts",
    ),
]


@pytest.mark.parametrize(
    ("break_shape", "problem"),
    [(shape, problem) for _, shape, problem in AUDIT_BROKEN_SHAPES],
    ids=[name for name, _, _ in AUDIT_BROKEN_SHAPES],
)
def test_each_broken_shape_of_the_two_audits_is_named(
    break_shape: Callable[[dict[str, Any], dict[str, Any]], object], problem: str
) -> None:
    ci, scheduled = workflow("ci.yml"), workflow(SCHEDULED_AUDIT)
    break_shape(ci, scheduled)

    assert problem in audit_problems(ci, scheduled)


def test_one_job_runs_both_dependency_audits_in_ci_and_on_a_daily_schedule() -> None:
    audit = ci_jobs()["audit"]
    (scheduled,) = workflow(SCHEDULED_AUDIT)["jobs"].values()

    assert audit_jobs() == [("ci.yml", "audit"), (SCHEDULED_AUDIT, "audit")]
    assert audit_problems(workflow("ci.yml"), workflow(SCHEDULED_AUDIT)) == []
    assert (scheduled["name"], scheduled["timeout-minutes"]) == (
        audit["name"],
        audit["timeout-minutes"],
    )
    assert "if" not in scheduled
    assert "needs" not in scheduled
    assert workflow(SCHEDULED_AUDIT)["permissions"] == {"contents": "read"}
    assert set(triggers(SCHEDULED_AUDIT)) == {"schedule"}
    (schedule,) = triggers(SCHEDULED_AUDIT)["schedule"]
    assert re.fullmatch(r"\d+ \d+ \* \* \*", schedule["cron"])


def test_dependency_audits_use_only_their_own_required_setup() -> None:
    audit = ci_jobs()["audit"]
    assert_step_dependencies(audit, AUDIT_DEPENDENCIES)
    assert job_step(audit, "sync")["run"] == "uv sync --locked --no-build"


def test_the_web_audit_runs_its_locked_script_outside_the_project_environment() -> None:
    command = shlex.split(job_step(ci_jobs()["audit"], "web")["run"])

    assert_locked_script_run(command, ROOT / "scripts/npm_audit.py", ["web"])


@pytest.mark.parametrize(
    ("name", "mode"),
    [
        ("typecheck", "typecheck"),
        ("lint", "lint"),
        ("check", "test"),
        ("check:static", "static"),
        ("check:coverage", "test:coverage"),
    ],
)
def test_every_web_quality_command_runs_the_locked_check_script(name: str, mode: str) -> None:
    assert_locked_script_run(shlex.split(web_package_scripts()[name]), CHECK_WEB, [mode], WEB)


SLIM_RUNNER = "ubuntu-slim"
SLIM_JOBS = {
    "ci.yml": {
        "merge_proof",
        "ci_result",
        "audit",
    },
    "draft.yml": {"changed_tests"},
    "market-rules-watch.yml": {"watch"},
    SCHEDULED_AUDIT: {"audit"},
}
SLIM_TOOL_JOBS = {
    f"{SCHEDULED_AUDIT} audit": ["actions/checkout", "astral-sh/setup-uv", "actions/setup-node"],
    "ci.yml audit": ["actions/checkout", "astral-sh/setup-uv", "actions/setup-node"],
}
SLIM_PYTHON = (3, 12)
SLIM_JOB_MINUTES = 15
SYSTEM_PYTHON_SCRIPT = re.compile(r"\bpython3 ([\w./-]+\.py)\b")


def slim_jobs() -> Iterator[tuple[str, dict[str, Any]]]:
    for path in workflow_files():
        for identifier, job in workflow(path.name)["jobs"].items():
            if job["runs-on"] == SLIM_RUNNER:
                yield f"{path.name} {identifier}", job


def test_the_small_jobs_run_on_the_slim_runner_and_every_other_job_on_ubuntu_latest() -> None:
    for path in workflow_files():
        for identifier, job in workflow(path.name)["jobs"].items():
            small = identifier in SLIM_JOBS.get(path.name, set())
            expected = SLIM_RUNNER if small else "ubuntu-latest"
            assert job["runs-on"] == expected, f"{path.name} {identifier}"


def test_every_slim_job_fits_the_slim_runner_and_its_python() -> None:
    scripts = set()
    for name, job in slim_jobs():
        steps = " ".join(str(candidate.get("uses", "")) for candidate in job["steps"])
        assert job["timeout-minutes"] <= SLIM_JOB_MINUTES, name
        assert "services" not in job, name
        assert "container" not in job, name
        assert "docker" not in f"{steps} {commands(job)}", name
        if name in SLIM_TOOL_JOBS:
            actions = [
                str(candidate["uses"]).split("@")[0]
                for candidate in job["steps"]
                if "uses" in candidate
            ]
            assert actions == SLIM_TOOL_JOBS[name], name
            continue
        for tool in ("setup-uv", "setup-node", "setup-python", "setup-buildx"):
            assert tool not in steps, name
        for fragment in ("uv ", "npm ", "npx "):
            assert fragment not in commands(job), name
        scripts |= set(SYSTEM_PYTHON_SCRIPT.findall(commands(job)))
    assert scripts == {
        "scripts/ci_result.py",
        "scripts/draft_tests.py",
        "scripts/watch_market_rules.py",
        "deploy/release_authorization.py",
    }
    for script in scripts:
        source = ROOT / script
        ast.parse(source.read_text(encoding="utf-8"), str(source), feature_version=SLIM_PYTHON)


SHIPPED_BUILD_SUITE = "Run the mocked browser suite against the production web build"
SHIPPED_BUILD_SHARD_COMMAND = "npm test -- --shard=${{ matrix.part }}/${{ strategy.job-total }}"
UNPROVEN = (
    "${{ !cancelled() && !github.event.pull_request.draft && "
    "needs.merge_proof.outputs.proven != 'true' }}"
)
PASS_ON_RETRY = {"PLAYWRIGHT_ACCEPT_PASS_ON_RETRY": "1"}
BUILD_SELECTORS = ("NEXT_DIST_DIR", "PLAYWRIGHT_COVERAGE")
PRODUCTION_DEPENDENCIES = {
    "node_release": ("checkout",),
    "node": ("node_release",),
    "web_dependencies": ("node",),
    "chromium": ("web_dependencies",),
    "build": ("web_dependencies",),
    "second_build": ("web_dependencies",),
    "worker": ("chromium", "build", "second_build"),
    "traces": (),
    "summary": (),
}


def needed_jobs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def shipped_job(document: dict[str, Any]) -> dict[str, Any]:
    job: dict[str, Any] = document["jobs"]["shipped_web"]
    return job


def shipped_suite(document: dict[str, Any]) -> dict[str, Any]:
    return step(shipped_job(document), SHIPPED_BUILD_SUITE)


def shipped_build_suite_problems(document: dict[str, Any]) -> list[str]:
    jobs = document["jobs"]
    job = shipped_job(document)
    steps = job["steps"]
    suites = [
        index
        for index, candidate in enumerate(steps)
        if candidate.get("name") == SHIPPED_BUILD_SUITE
    ]
    if len(suites) != 1:
        return ["no single suite step"]
    (index,) = suites
    suite = steps[index]
    builds = [
        position
        for position, candidate in enumerate(steps)
        if candidate.get("run") == "npm run build" and "env" not in candidate
    ]
    scopes = {"workflow": document, "job": job, "step": suite}
    problems = [
        f"build selected at {scope} level"
        for scope, owner in scopes.items()
        if any(name in owner.get("env", {}) for name in BUILD_SELECTORS)
    ]
    if suite.get("run") != SHIPPED_BUILD_SHARD_COMMAND:
        problems.append("another command")
    if "if" in suite:
        problems.append("another condition")
    if suite.get("env") != PASS_ON_RETRY:
        problems.append("another suite environment")
    if "continue-on-error" in suite or "continue-on-error" in job:
        problems.append("failure ignored")
    if job.get("if") != UNPROVEN:
        problems.append("job condition")
    if not builds or builds[0] > index:
        problems.append("suite before the ordinary build")
    if "shipped_web" not in needed_jobs(jobs["ci_result"]):
        problems.append("result job without the shipped suite")
    strategy = job.get("strategy", {})
    if strategy.get("fail-fast") is not False:
        problems.append("parts fail fast")
    parts = strategy.get("matrix", {}).get("part", [])
    if len(parts) < 2 or parts != list(range(1, len(parts) + 1)):
        problems.append("bad shard indices")
    traces = job_step(job, "traces")
    if (
        traces.get("with", {}).get("name")
        != "playwright-production-results-${{ matrix.part }}-${{ github.run_attempt }}"
    ):
        problems.append("colliding failure trace artifact")
    return problems


def test_the_mocked_browser_suite_runs_against_the_shipped_web_build_in_every_full_run() -> None:
    document = workflow("ci.yml")
    traces = job_step(shipped_job(document), "traces")
    config = (ROOT / "web" / "playwright.config.ts").read_text(encoding="utf-8")

    assert shipped_build_suite_problems(document) == []
    assert f"process.env.{next(iter(PASS_ON_RETRY))}" in config
    assert traces["if"] == NOT_CANCELLED
    assert traces["with"]["path"].split() == [
        "web/test-results/**/trace.zip",
        "web/test-results/**/error-context.md",
    ]


def test_the_production_build_job_runs_the_worker_scenarios_over_two_builds() -> None:
    production = ci_jobs()["web_production"]
    assert_step_dependencies(production, PRODUCTION_DEPENDENCIES)
    ordinary = job_step(production, "build")
    second = job_step(production, "second_build")
    assert ordinary["run"] == second["run"] == "npm run build"
    assert "env" not in ordinary
    assert second["env"] == {"NEXT_DIST_DIR": ".next-second"}
    assert job_step(production, "worker")["run"] == "npm run test:production"
    assert all("continue-on-error" not in item for item in production["steps"])


SUMMARY_JOBS = ("static", "web_static", "deployment", "web_production", "browser_scenarios")
STEP_PREREQUISITE = re.compile(r"\bsteps\.([\w-]+)\.outcome == 'success'")
MATRIX_SUMMARY_STEPS = {
    "python_part": (
        "fetch_deadline",
        "checkout",
        "uv",
        "sync",
        "released_helper",
        "database",
        "rabbitmq",
        "tests",
        "evidence",
    ),
    "web_part": (
        "fetch_deadline",
        "checkout",
        "node_release",
        "node",
        "web_dependencies",
        "chromium",
        "content_tools",
        "build_and_test",
        "traces",
        "evidence",
    ),
    "shipped_web": (
        "fetch_deadline",
        "checkout",
        "node_release",
        "node",
        "web_dependencies",
        "chromium",
        "build",
        "tests",
        "traces",
    ),
}


@pytest.mark.parametrize("identifier", MATRIX_SUMMARY_STEPS)
def test_a_matrix_reports_failed_steps_with_its_part_identity(identifier: str) -> None:
    jobs = ci_jobs()
    job = jobs[identifier]
    preceding = MATRIX_SUMMARY_STEPS[identifier]
    *ordinary, report = job["steps"]

    assert report.get("id") == "summary"
    assert tuple(candidate["id"] for candidate in ordinary) == preceding
    assert report["if"] == "${{ !cancelled() && failure() }}"
    assert report["shell"] == "python"
    assert "continue-on-error" not in report
    assert report["env"] == {
        "MATRIX_PART": "${{ matrix.part }}",
        **{f"OUTCOME_{step}": f"${{{{ steps.{step}.outcome }}}}" for step in preceding},
    }
    assert report["run"] == job_step(jobs["deployment"], "summary")["run"]


@pytest.mark.parametrize(
    ("job", "failed", "skipped"),
    [
        ("python_part", "fetch_deadline", MATRIX_SUMMARY_STEPS["python_part"][1:]),
        ("python_part", "checkout", MATRIX_SUMMARY_STEPS["python_part"][2:]),
        ("web_part", "checkout", MATRIX_SUMMARY_STEPS["web_part"][2:]),
        (
            "web_part",
            "web_dependencies",
            ("chromium", "content_tools", "build_and_test", "evidence"),
        ),
        ("web_part", "build_and_test", ("evidence",)),
        (
            "web_part",
            "node_release",
            ("node", "web_dependencies", "chromium", "content_tools", "build_and_test", "evidence"),
        ),
    ],
)
def test_the_matrix_reports_setup_and_command_failures_without_a_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    job: str,
    failed: str,
    skipped: tuple[str, ...],
) -> None:
    matrix = ci_jobs()[job]
    candidate = job_step(matrix, "summary")
    summary = tmp_path / "summary.md"
    script = tmp_path / "report.py"
    script.write_text(candidate["run"], encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("MATRIX_PART", "2")
    monkeypatch.delenv("PREREQUISITES", raising=False)
    statuses = {failed: "failure", **dict.fromkeys(skipped, "skipped")}
    for identifier in MATRIX_SUMMARY_STEPS[job]:
        monkeypatch.setenv(f"OUTCOME_{identifier}", statuses.get(identifier, "success"))

    runpy.run_path(str(script))

    report = summary.read_text(encoding="utf-8")
    assert "### Part 2 step outcomes" in report
    assert f"Failed steps: {failed}" in report
    assert f"Skipped steps: {', '.join(sorted(skipped))}" in report
    assert "Open each failed step in this job to read its log." in report


def assert_summary_prerequisites(job: dict[str, Any]) -> None:
    report = job_step(job, "summary")
    preceding = job["steps"][:-1]
    identifiers = [candidate["id"] for candidate in preceding]
    assert job["steps"][-1] == report
    assert len(set(identifiers)) == len(identifiers)
    assert report["if"] == NOT_CANCELLED
    assert report["shell"] == "python"
    assert "continue-on-error" not in report
    report_env = report["env"]
    assert {key: value for key, value in report_env.items() if key.startswith("OUTCOME_")} == {
        f"OUTCOME_{identifier}": f"${{{{ steps.{identifier}.outcome }}}}"
        for identifier in identifiers
    }
    actual: dict[str, list[str]] = {identifiers[0]: []}
    for candidate in preceding[1:]:
        condition = candidate["if"]
        assert condition.startswith("${{ !cancelled()"), candidate["id"]
        actual[candidate["id"]] = STEP_PREREQUISITE.findall(condition)
    prerequisites = json.loads(report_env["PREREQUISITES"])
    assert list(prerequisites.items()) == list(actual.items()), "summary prerequisites"
    assert set(report_env) - {"PREREQUISITES"} == {
        f"OUTCOME_{identifier}" for identifier in identifiers
    }


@pytest.mark.parametrize("identifier", SUMMARY_JOBS)
def test_hosted_summary_reads_only_its_jobs_declared_outcomes_and_prerequisites(
    identifier: str,
) -> None:
    jobs = ci_jobs()
    assert identifier in jobs
    assert_summary_prerequisites(jobs[identifier])
    assert (
        job_step(jobs[identifier], "summary")["run"] == job_step(jobs["static"], "summary")["run"]
    )


@pytest.mark.parametrize(
    ("identifier", "step_id", "condition"),
    [
        ("static", "migration_check", after_steps("sync", "migrate")),
        ("deployment", "terraform_validate", after_steps("terraform")),
    ],
)
def test_summary_contract_detects_a_prerequisite_change_without_a_matching_map(
    identifier: str, step_id: str, condition: str
) -> None:
    job = ci_jobs()[identifier]
    assert_summary_prerequisites(job)
    job_step(job, step_id)["if"] = condition

    with pytest.raises(AssertionError, match="summary prerequisites"):
        assert_summary_prerequisites(job)


@pytest.mark.parametrize(
    ("job", "failed", "skipped", "detail"),
    [
        (
            "static",
            "checkout",
            tuple(identifier for identifier in STATIC_DEPENDENCIES if identifier != "summary"),
            "uv: Not run: needs checkout",
        ),
        (
            "static",
            "database",
            ("migrate", "migration_check", "application_check"),
            "migrate: Not run: needs database",
        ),
        ("deployment", "actionlint", (), "Failed steps: actionlint"),
        pytest.param("deployment", None, (), None, id="green-deployment"),
        pytest.param(
            "deployment", None, ("boot",), "Skipped steps: boot", id="unexpected-skip-alone"
        ),
        ("web_production", "worker", (), "Failed steps: worker"),
        ("browser_scenarios", "build", ("scenarios",), "scenarios: Not run: needs build"),
        pytest.param(
            "web_production",
            "node_release",
            ("node", "web_dependencies", "chromium", "build", "second_build", "worker"),
            "node: Not run: needs node_release",
            id="unread-node-release",
        ),
        pytest.param(
            "static",
            "node_release",
            ("node", "web_dependencies"),
            "node: Not run: needs node_release",
            id="unread-node-release-static",
        ),
    ],
)
def test_hosted_summary_reports_failures_and_skips_without_repository_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    job: str,
    failed: str | None,
    skipped: tuple[str, ...],
    detail: str | None,
) -> None:
    hosted = ci_jobs()[job]
    candidate = job_step(hosted, "summary")
    summary = tmp_path / "summary.md"
    script = tmp_path / "report.py"
    script.write_text(candidate["run"], encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("PREREQUISITES", candidate["env"]["PREREQUISITES"])
    monkeypatch.delenv("MATRIX_PART", raising=False)
    statuses = dict.fromkeys(skipped, "skipped")
    if failed is not None:
        statuses[failed] = "failure"
    for key in candidate["env"]:
        if key.startswith("OUTCOME_"):
            outcome = key.removeprefix("OUTCOME_")
            monkeypatch.setenv(key, statuses.get(outcome, "success"))

    runpy.run_path(str(script))

    if detail is None:
        assert not summary.exists()
        return
    report = summary.read_text(encoding="utf-8")
    if failed is not None:
        assert f"Failed steps: {failed}" in report
    if skipped:
        skipped_in_step_order = [step["id"] for step in hosted["steps"] if step["id"] in skipped]
        assert f"Skipped steps: {', '.join(skipped_in_step_order)}" in report
    assert detail in report


def suite_first(document: dict[str, Any]) -> None:
    steps = shipped_job(document)["steps"]
    steps.insert(0, steps.pop(steps.index(shipped_suite(document))))


BROKEN_SHAPES: list[tuple[str, Callable[[dict[str, Any]], object], str]] = [
    ("renamed step", lambda d: shipped_suite(d).update(name="Run it"), "no single suite step"),
    ("cannot fail", lambda d: shipped_suite(d).update(run="npm test || true"), "another command"),
    ("other suite", lambda d: shipped_suite(d).update(run="npm run check"), "another command"),
    (
        "always",
        lambda d: shipped_suite(d).update({"if": "always()"}),
        "another condition",
    ),
    ("no pass on the retry", lambda d: shipped_suite(d).pop("env"), "another suite environment"),
    (
        "step continues on error",
        lambda d: shipped_suite(d).update({"continue-on-error": True}),
        "failure ignored",
    ),
    (
        "job continues on error",
        lambda d: shipped_job(d).update({"continue-on-error": True}),
        "failure ignored",
    ),
    (
        "job condition",
        lambda d: shipped_job(d).update({"if": "github.event_name == 'push'"}),
        "job condition",
    ),
    (
        "workflow directory",
        lambda d: d.update(env={"NEXT_DIST_DIR": ".next-second"}),
        "build selected at workflow level",
    ),
    (
        "job directory",
        lambda d: shipped_job(d)["env"].update(NEXT_DIST_DIR=".next-second"),
        "build selected at job level",
    ),
    (
        "job coverage",
        lambda d: shipped_job(d)["env"].update(PLAYWRIGHT_COVERAGE="1"),
        "build selected at job level",
    ),
    (
        "step directory",
        lambda d: shipped_suite(d)["env"].update(NEXT_DIST_DIR=".next-second"),
        "build selected at step level",
    ),
    ("suite first", suite_first, "suite before the ordinary build"),
    (
        "not judged by the result job",
        lambda d: d["jobs"]["ci_result"]["needs"].remove("shipped_web"),
        "result job without the shipped suite",
    ),
    (
        "unsharded suite",
        lambda d: shipped_suite(d).update(run="npm test"),
        "another command",
    ),
    (
        "fail fast enabled",
        lambda d: shipped_job(d)["strategy"].update({"fail-fast": True}),
        "parts fail fast",
    ),
    (
        "no shard matrix",
        lambda d: shipped_job(d).pop("strategy"),
        "bad shard indices",
    ),
    (
        "duplicate shard index",
        lambda d: shipped_job(d)["strategy"]["matrix"].update(part=[1, 1, 2]),
        "bad shard indices",
    ),
    (
        "single shard",
        lambda d: shipped_job(d)["strategy"]["matrix"].update(part=[1]),
        "bad shard indices",
    ),
    (
        "colliding trace artifact",
        lambda d: job_step(shipped_job(d), "traces")["with"].update(
            name="playwright-production-results-${{ github.run_attempt }}"
        ),
        "colliding failure trace artifact",
    ),
]


@pytest.mark.parametrize(
    ("break_shape", "problem"),
    [(shape, problem) for _, shape, problem in BROKEN_SHAPES],
    ids=[name for name, _, _ in BROKEN_SHAPES],
)
def test_each_broken_shape_of_the_shipped_build_suite_is_named(
    break_shape: Callable[[dict[str, Any]], object], problem: str
) -> None:
    document = workflow("ci.yml")
    break_shape(document)

    assert problem in shipped_build_suite_problems(document)


RELEASE_TESTED_JOBS = {
    "deployment",
    "image_build",
    "images",
    "image_checks",
    "shipped_web",
    "python_part",
    "python_coverage",
    "web_part",
    "web_coverage",
    "web_production",
    "scientific",
    "audit",
    "static",
    "web_static",
    "browser_scenarios",
}
PINNED_ACTION = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
PARENT = "c" * 40
TREE = "d" * 40


PROOF_JOB = "merge_proof"
PROVEN_JOB_IDS = {
    "audit",
    "browser_scenarios",
    "deployment",
    "image_build",
    "python_part",
    "scientific",
    "shipped_web",
    "static",
    "web_part",
    "web_production",
    "web_static",
}
COVERAGE_PRODUCERS = {"python_coverage": "python_part", "web_coverage": "web_part"}
IMAGE_PRODUCERS = {"images": "image_build", "image_checks": "images"}
PROVEN_DEPENDENTS = COVERAGE_PRODUCERS | IMAGE_PRODUCERS
PROVEN_DISPLAY_IDS = (
    *COVERAGE_PRODUCERS,
    "audit",
    "deployment",
    "images",
    "scientific",
    "static",
    "web_production",
    "web_static",
)


def closer_condition(producer: str) -> str:
    return (
        f"${{{{ !cancelled() && (needs.{producer}.result == 'success' || "
        f"needs.{producer}.result == 'failure') }}}}"
    )


AFTER_IMAGES = {
    job: f"${{{{ !cancelled() && needs.{producer}.result == 'success' }}}}"
    for job, producer in IMAGE_PRODUCERS.items()
}
DEPENDENT_CONDITIONS = AFTER_IMAGES | {
    job: closer_condition(producer) for job, producer in COVERAGE_PRODUCERS.items()
}


PROOF_EVENTS = "github.event_name == 'merge_group'"
PROOF_CONDITIONS = dict.fromkeys(PROVEN_JOB_IDS, UNPROVEN)
SONAR_CONDITION = (
    "vars.SONAR_ENABLED == 'true' && !cancelled() && "
    "(needs.web_coverage.result == 'success' || "
    "(github.event_name == 'pull_request' && needs.web_coverage.outputs.web-coverage != '')) && "
    "github.actor != 'dependabot[bot]' && (github.event_name != 'pull_request' || "
    "github.event.pull_request.head.repo.full_name == github.repository)"
)
SONAR_LABEL = "Label coverage measured while tests failed"


@pytest.mark.parametrize(
    ("failed", "label"),
    [("0", None), ("3", "Sonar used coverage measured while 3 web tests failed.")],
)
def test_sonar_labels_coverage_measured_while_tests_failed(
    tmp_path: Path, failed: str, label: str | None
) -> None:
    sonar = ci_jobs()["sonar"]
    steps = sonar["steps"]
    labelling = step(sonar, SONAR_LABEL)
    downloads = [
        index
        for index, candidate in enumerate(steps)
        if str(candidate.get("uses", "")).startswith("actions/download-artifact@")
    ]
    scan_first, scan_retry = [
        index
        for index, candidate in enumerate(steps)
        if str(candidate.get("uses", "")).startswith("SonarSource/")
    ]
    assert max(downloads) < steps.index(labelling) < scan_first < scan_retry
    assert labelling["env"] == {
        "WEB_FAILED_TESTS": "${{ needs.web_coverage.outputs.failed-tests }}"
    }
    assert "if" not in labelling
    assert labelling["shell"] == "python"
    assert "${{" not in labelling["run"]
    summary = tmp_path / "summary.md"
    environment = os.environ | {
        "GITHUB_STEP_SUMMARY": str(summary),
        "WEB_FAILED_TESTS": failed,
    }

    result = run_command(
        [sys.executable, "-c", labelling["run"]], tmp_path, environment, capture=True
    )

    assert result.returncode == 0, result.stderr

    written = summary.read_text(encoding="utf-8") if summary.is_file() else ""
    assert written == ("" if label is None else f"{label}\n")


PROVE = 'python3 deploy/release_authorization.py prove "$RUNNER_TEMP/merge-proof.json"'
COLLECT_PROOF = "Collect the pull request run that may have tested this tree"
PROOF_COLLECTOR = ".github/scripts/merge_proof_facts.cjs"
RUN_FACTS = ".github/scripts/run_facts.cjs"
PROOF_READS = {"contents": "read", "actions": "read", "pull-requests": "read"}
PROOF_OUTPUTS = {
    "proven": (
        "${{ steps.decision.outputs.proven == 'true' && steps.record.outcome == 'success' }}"
    ),
    "run": "${{ steps.decision.outputs.run }}",
}


def proof_rule_problems(document: dict[str, Any]) -> list[str]:
    jobs = document["jobs"]
    proof = jobs.get(PROOF_JOB, {})
    steps = proof.get("steps", [])
    decisions = [candidate for candidate in steps if candidate.get("run") == PROVE]
    checkouts = [
        candidate for candidate in steps if "actions/checkout@" in candidate.get("uses", "")
    ]
    skipped_by_proof = {
        identifier
        for identifier, job in jobs.items()
        if f"needs.{PROOF_JOB}.outputs.proven != 'true'" in str(job.get("if", ""))
    }
    problems = []
    if (
        proof.get("name") != release_authorization.MERGE_PROOF_JOB
        or proof.get("if") != PROOF_EVENTS
    ):
        problems.append("first job on other events")
    if proof.get("permissions") != PROOF_READS:
        problems.append("first job with other permissions")
    if len(checkouts) != 1:
        problems.append("first job without one checkout")
    if len(decisions) != 1 or proof.get("outputs") != PROOF_OUTPUTS:
        problems.append("first job decides elsewhere")
    if skipped_by_proof | PROVEN_DEPENDENTS.keys() != ci_result.PROVEN_JOBS:
        problems.append("jobs skipped by the proof differ from those the result job accepts")
    if skipped_by_proof != PROVEN_JOB_IDS:
        problems.append("the proof skips other suites")
    for identifier in sorted(skipped_by_proof):
        job = jobs[identifier]
        if job.get("needs") != PROOF_JOB or job.get("if") != PROOF_CONDITIONS[identifier]:
            problems.append(f"{identifier} on another condition")
    for identifier, producer in PROVEN_DEPENDENTS.items():
        job = jobs[identifier]
        if needed_jobs(job) != [producer] or job.get("if") != DEPENDENT_CONDITIONS[identifier]:
            problems.append(f"{identifier} on another condition")
    names = {jobs.get(identifier, {}).get("name") for identifier in PROVEN_DISPLAY_IDS}
    if names != release_authorization.PROVEN_JOBS:
        problems.append("the release judges other jobs")
    if ci_result.PROOF_JOB != PROOF_JOB or PROOF_JOB not in needed_jobs(jobs["ci_result"]):
        problems.append("result job without the first job")
    return problems


def test_a_merge_queue_run_skips_every_job_a_pull_request_run_passed_on_the_same_tree() -> None:
    document = workflow("ci.yml")
    jobs = document["jobs"]

    assert proof_rule_problems(document) == []
    assert PROVEN_JOB_IDS | PROVEN_DEPENDENTS.keys() == ci_result.PROVEN_JOBS
    assert RELEASE_TESTED_JOBS == ci_result.PROVEN_JOBS
    assert needed_jobs(jobs["sonar"]) == ["web_coverage"]


def test_a_run_reuses_a_pull_request_run_only_once_it_recorded_it_for_the_release() -> None:
    proof = ci_jobs()[PROOF_JOB]
    decision, record = proof["steps"][-2:]

    assert decision["id"] == "decision"
    assert decision["run"] == PROVE
    assert record["id"] == "record"
    assert record["if"] == "steps.decision.outputs.run != ''"
    assert record["continue-on-error"] is True
    assert record["with"]["name"] == (
        f"{release_authorization.REUSED_RUN_PREFIX}${{{{ steps.decision.outputs.run }}}}"
    )


EVENT_CONDITION = re.compile(
    r"github\.(event_name|ref|base_ref|head_ref|event\.(?!pull_request\.draft))"
)


def event_conditions(document: dict[str, Any]) -> list[str]:
    return [
        f"{identifier}: {owner.get('name')}"
        for identifier in sorted(ci_result.PROVEN_JOBS)
        for owner in (document["jobs"][identifier], *document["jobs"][identifier]["steps"])
        if EVENT_CONDITION.search(str(owner.get("if", "")))
    ]


def test_a_full_run_of_the_queue_does_what_a_pull_request_run_does() -> None:
    document = workflow("ci.yml")
    assert event_conditions(document) == []

    document["jobs"]["shipped_web"]["if"] = "${{ github.event_name == 'merge_group' }}"
    document["jobs"]["image_checks"]["steps"][-1]["if"] = "github.ref == 'refs/heads/main'"
    assert event_conditions(document) == [
        f"image_checks: {BROKER_ROUND_TRIP}",
        "shipped_web: Shipped web tests (part ${{ matrix.part }})",
    ]


NAME_TREE = [
    "tree=$(git rev-parse --verify 'HEAD^{tree}')",
    'echo "TESTED_TREE=$tree" >> "$GITHUB_ENV"',
]


def test_images_are_named_by_the_tree_of_the_checkout_that_builds_and_checks_them() -> None:
    for identifier in ("image_build", "images", "image_checks"):
        checkout, name_tree = ci_jobs()[identifier]["steps"][:2]

        assert checkout["uses"].startswith("actions/checkout@")
        assert "ref" not in checkout["with"]
        assert name_tree["run"].splitlines() == NAME_TREE

    verify = step(
        release_jobs()["deploy"],
        "Verify source, run and immutable archive contents before cloud authentication",
    )
    name_tree, check = verify["run"].splitlines()
    assert name_tree == 'tree=$(git rev-parse --verify "$RELEASE_SHA^{tree}")'
    assert check == (
        "uv run --no-project --python 3.15.2 python deploy/ci_images.py verify "
        '"$RUNNER_TEMP/release-images" "$tree" "$CI_RUN_ID" "$CI_RUN_ATTEMPT"'
    )


def test_no_workflow_looks_for_an_artifact_by_name_across_the_repository() -> None:
    sources = [*WORKFLOWS.glob("*.yml"), *(ROOT / ".github/scripts").glob("*.cjs")]

    for path in sources:
        source = path.read_text(encoding="utf-8")
        assert "listArtifactsForRepo" not in source, path.name
        # One named by its id is that artifact and no other.
        assert not re.search(r"actions/artifacts\b(?!/\$ARTIFACT/zip)", source), path.name


PROOF_BROKEN_SHAPES: list[tuple[str, Callable[[dict[str, Any]], object], str]] = [
    (
        "first job on every event",
        lambda d: d["jobs"][PROOF_JOB].pop("if"),
        "first job on other events",
    ),
    (
        "first job may write",
        lambda d: d["jobs"][PROOF_JOB]["permissions"].update(actions="write"),
        "first job with other permissions",
    ),
    (
        "first job answers from a fixed value",
        lambda d: d["jobs"][PROOF_JOB].update(outputs={"proven": "true"}),
        "first job decides elsewhere",
    ),
    (
        "audit repeated after the proof",
        lambda d: d["jobs"]["audit"].update({"if": NOT_A_DRAFT}),
        "jobs skipped by the proof differ from those the result job accepts",
    ),
    (
        "images bound after a failed build",
        lambda d: d["jobs"]["images"].update({"if": NOT_CANCELLED}),
        "images on another condition",
    ),
    (
        "suite skipped with a skipped first job",
        lambda d: d["jobs"]["python_part"].update({"if": UNPROVEN.replace("!cancelled() && ", "")}),
        "python_part on another condition",
    ),
    (
        "suite renamed",
        lambda d: d["jobs"]["scientific"].update(name="Science"),
        "the release judges other jobs",
    ),
    (
        "result job blind to the first job",
        lambda d: d["jobs"]["ci_result"]["needs"].remove(PROOF_JOB),
        "result job without the first job",
    ),
]


@pytest.mark.parametrize(
    ("break_shape", "problem"),
    [(shape, problem) for _, shape, problem in PROOF_BROKEN_SHAPES],
    ids=[name for name, _, _ in PROOF_BROKEN_SHAPES],
)
def test_each_broken_shape_of_the_proof_rule_is_named(
    break_shape: Callable[[dict[str, Any]], object], problem: str
) -> None:
    document = workflow("ci.yml")
    break_shape(document)

    assert problem in proof_rule_problems(document)


def test_a_merge_queue_run_collects_the_facts_of_its_own_commit() -> None:
    collected = step(ci_jobs()[PROOF_JOB], COLLECT_PROOF)

    assert collected["continue-on-error"] is True
    assert collected["env"] == {"SONAR_ENABLED": "${{ vars.SONAR_ENABLED }}"}
    assert " ".join(collected["with"]["script"].split()) == (
        f"const {{ queueFacts }} = require('./{PROOF_COLLECTOR}'); "
        "const proof = await queueFacts({ github, context }); "
        "require('fs').writeFileSync(`${process.env.RUNNER_TEMP}/merge-proof.json`, "
        "JSON.stringify(proof));"
    )


def test_a_release_collects_the_facts_of_the_newest_commit_of_main_with_retries() -> None:
    collected = step(release_jobs()["deploy"], COLLECT_FACTS)

    assert "continue-on-error" not in collected
    assert collected["env"] == {"SONAR_ENABLED": "${{ vars.SONAR_ENABLED }}"}
    assert collected["with"]["retries"] == 3
    assert " ".join(collected["with"]["script"].split()) == (
        f"const releaseFacts = require('./{RELEASE_FACTS}'); "
        "const facts = await releaseFacts({ github, context, core }, process.env.RELEASE_SHA); "
        "require('fs').writeFileSync(`${process.env.RUNNER_TEMP}/release-facts.json`, "
        "JSON.stringify(facts));"
    )


FACTS_HARNESS = """
const asked = [];
const answers = JSON.parse(process.env.ANSWERS);
let turn = 0;
global.setTimeout = (next, wait) => { asked.push(`wait ${wait}`); turn += 1; next(); };
const run = (id, event, status) => ({
  id, event, status, run_attempt: 1, workflow_id: 7, repository: { full_name: 'owner/repository' },
  head_branch: event === 'merge_group' ? 'gh-readonly-queue/main/pr-5-base' : 'topic',
});
const rest = {
  actions: {
    getWorkflow: async () => ({ data: { id: 7 } }),
    listWorkflowRuns: async options => {
      const { event, status, head_sha: sha } = options;
      asked.push([event, status, sha].filter(Boolean).join(' '));
      if (event === 'merge_group') {
        const answer = answers.queue[Math.min(turn, answers.queue.length - 1)];
        if (answer === 'unlisted') return { data: { workflow_runs: [] } };
        if (answer === 'error') throw new Error('unavailable');
        return { data: { workflow_runs: [run(11, event, answer)] } };
      }
      if (event === 'workflow_dispatch') {
        return { data: { workflow_runs: answers.dispatched ? [run(33, event, 'completed')] : [] } };
      }
      return { data: { workflow_runs: [run(22, event, 'completed')] } };
    },
    listJobsForWorkflowRunAttempt: async () => ({ data: [] }),
    listWorkflowRunArtifacts: async () => ({ data: [] }),
  },
  pulls: { get: async () => ({ data: {
    number: 5, merged: true, head: { sha: 'head', repo: { full_name: 'owner/repository' } },
    base: { ref: 'main' },
  } }) },
  repos: {
    listDeployments: async () => {
      if (answers.deployments === 'error') throw new Error('unavailable');
      return { data: [{ id: 1, sha: 'served', created_at: 'then', task: 'deploy' }] };
    },
    listDeploymentStatuses: async () => ({ data: [
      { id: 2, state: 'success', created_at: 'later', creator: {} },
    ] }),
  },
};
const github = { rest, paginate: async (call, options) => {
  const { data } = await call(options);
  return data.workflow_runs ?? data;
} };
const core = { warning: line => asked.push(line) };
const context = { eventName: 'push', repo: { owner: 'owner', repo: 'repository' }, sha: 'own' };
require(process.env.SCRIPT)({ github, context, core }, 'tip')
  .then(facts => console.log(JSON.stringify({ asked, facts })));
"""


def release_facts(
    tmp_path: Path, queue: list[str], *, dispatched: bool = False, deployments: str = ""
) -> tuple[list[str], dict[str, Any]]:
    answers = {"queue": queue, "dispatched": dispatched, "deployments": deployments}
    result = run_command(
        ["node", "-e", FACTS_HARNESS],
        tmp_path,
        os.environ | {"ANSWERS": json.dumps(answers), "SCRIPT": str(ROOT / RELEASE_FACTS)},
        capture=True,
    )
    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout)
    return answer["asked"], answer["facts"]


def test_the_release_facts_hold_the_runs_of_the_newest_commit_and_the_deployments(
    tmp_path: Path,
) -> None:
    asked, facts = release_facts(tmp_path, ["completed"])

    assert asked == ["workflow_dispatch success tip", "merge_group tip", "pull_request head"]
    assert facts["event"] == "push"
    assert facts["release_sha"] == facts["proof"]["sha"] == "tip"
    assert facts["repository"] == "owner/repository"
    assert facts["workflow_id"] == 7
    assert facts["dispatched"] is None
    assert facts["deployments"] == [
        {
            "id": 1,
            "sha": "served",
            "created_at": "then",
            "statuses": [{"id": 2, "state": "success", "created_at": "later"}],
        }
    ]
    (queued,) = facts["proof"]["runs"]
    assert queued["run"]["id"] == 11
    assert [tested["run"]["id"] for tested in queued["pull_request"]["runs"]] == [22]


def test_the_release_facts_name_the_run_an_operator_dispatched_for_the_commit(
    tmp_path: Path,
) -> None:
    _, facts = release_facts(tmp_path, ["completed"], dispatched=True)

    assert facts["dispatched"]["run"]["id"] == 33


def test_a_release_waits_for_the_queue_run_that_landed_its_commit_to_end(tmp_path: Path) -> None:
    asked, facts = release_facts(tmp_path, ["unlisted", "in_progress", "error", "completed"])

    assert asked.count("wait 10000") == 3
    assert facts["proof"]["runs"][0]["run"]["status"] == "completed"


def test_a_release_stops_waiting_for_a_queue_run_that_does_not_end(tmp_path: Path) -> None:
    asked, facts = release_facts(tmp_path, ["in_progress"])

    assert asked.count("wait 10000") == 6
    assert facts["proof"]["runs"][0]["run"]["status"] == "in_progress"


def test_a_release_leaves_unreadable_deployments_to_the_host(tmp_path: Path) -> None:
    asked, facts = release_facts(tmp_path, ["completed"], deployments="error")

    assert facts["deployments"] is None
    assert asked[-1] == "Production deployments unavailable: unavailable"


def test_the_run_facts_name_each_run_its_jobs_of_one_attempt_and_its_artifacts() -> None:
    script = " ".join((ROOT / RUN_FACTS).read_text(encoding="utf-8").split())

    assert (
        "const describeRun = run => ({ "
        "id: run.id, run_attempt: run.run_attempt, workflow_id: run.workflow_id, "
        "path: run.path, repository: run.repository.full_name, "
        "head_repository: run.head_repository?.full_name ?? null, event: run.event, "
        "head_branch: run.head_branch, head_sha: run.head_sha, status: run.status, "
        "conclusion: run.conclusion, created_at: run.created_at, "
        "run_started_at: run.run_started_at, "
        "pulls: run.pull_requests?.map(pull => pull.number) ?? [], });"
    ) in script
    assert (
        "github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, { "
        "...repository, run_id: run.id, attempt_number: run.run_attempt, per_page: 100, "
        "})).map(job => ({ name: job.name, conclusion: job.conclusion, "
        "started_at: job.started_at, completed_at: job.completed_at, }))"
    ) in script
    assert (
        "github.paginate(github.rest.actions.listWorkflowRunArtifacts, { "
        "...repository, run_id: run.id, per_page: 100, })).map(artifact => ({ "
        "id: artifact.id, name: artifact.name, expired: artifact.expired, "
        "head_sha: artifact.workflow_run?.head_sha ?? null, created_at: artifact.created_at, }))"
    ) in script
    assert (
        "for (let attempt = 1; attempt < run.run_attempt; attempt += 1) { const { data } = "
        "await github.rest.actions.getWorkflowRunAttempt({ ...repository, run_id: run.id, "
        "attempt_number: attempt, }); attempts.push({ attempt, run_started_at: "
        "data.run_started_at }); }"
    ) in script
    assert (
        "({ run: describeRun(run), jobs: await attemptJobs(github, repository, run), "
        "artifacts: await runArtifacts(github, repository, run), "
        "earlier_attempts: await earlierAttempts(github, repository, run), });"
    ) in script
    assert "module.exports = { runFacts };" in script
    for selection in ("filter(", "reduce(", "sort(", "slice(", ".find("):
        assert selection not in script


QUEUED_PULL_REQUEST_ARGS = (
    "${{ github.event_name == 'merge_group' && "
    "format('-Dsonar.pullrequest.key={0} -Dsonar.pullrequest.branch={1} "
    "-Dsonar.pullrequest.base=main', steps.queued.outputs.pull_request, "
    "steps.queued.outputs.branch) || '' }}"
)
SONAR_CONFIGURATION_ENV = {
    "SONAR_TOKEN": "${{ secrets.SONAR_TOKEN }}",
    "SONAR_PROJECT_KEY": "${{ vars.SONAR_PROJECT_KEY }}",
    "SONAR_ORGANIZATION": "${{ vars.SONAR_ORGANIZATION }}",
}
SONAR_SCAN_CONDITION = "github.ref != 'refs/heads/main' || steps.tip.outputs.analyse == 'true'"
SONAR_SCAN_RETRY_WAIT_CONDITION = (
    "${{ success() && steps.scan_first.outcome != 'success' && "
    "steps.scan_first.outcome != 'skipped' }}"
)
SONAR_SCAN_RETRY_CONDITION = (
    "${{ success() && steps.scan_first.outcome != 'success' && "
    "steps.scan_wait.outcome == 'success' }}"
)


def sonar_scan_rule_problems(job: dict[str, Any]) -> list[str]:
    problems = []
    if "continue-on-error" in job:
        problems.append("sonar job allows failure")
    steps: list[dict[str, Any]] = job.get("steps", [])
    if len(steps) < 4:
        problems.append("sonar job has unexpected scan retry steps")
        return problems
    *prior, first, wait, retry = steps
    if any("continue-on-error" in candidate for candidate in prior):
        problems.append("earlier sonar step allows failure")
    if any(str(candidate.get("uses", "")).startswith("SonarSource/") for candidate in prior):
        problems.append("unexpected scan step outside the retry pair")
    if prior[0].get("name") != "Validate Sonar configuration":
        problems.append("sonar job runs a step before it checks its configuration")
    if not str(first.get("uses", "")).startswith("SonarSource/sonarqube-scan-action@"):
        problems.append("first scan is not SonarSource/sonarqube-scan-action")
    if first.get("id") != "scan_first" or first.get("if") != SONAR_SCAN_CONDITION:
        problems.append("first scan is skipped by more than a main that moved")
    if first.get("continue-on-error") is not True:
        problems.append("first scan does not allow retry")
    if first.get("env") != SONAR_CONFIGURATION_ENV or first.get("with") != {
        "args": QUEUED_PULL_REQUEST_ARGS
    }:
        problems.append("first scan misses required inputs or environment")
    first_limit = first.get("timeout-minutes")
    if not isinstance(first_limit, int) or isinstance(first_limit, bool) or first_limit < 1:
        problems.append("first scan has no time limit")
    if wait.get("id") != "scan_wait" or wait.get("if") != SONAR_SCAN_RETRY_WAIT_CONDITION:
        problems.append("wait does not run only after failed first scan")
    if "continue-on-error" in wait:
        problems.append("wait allows failure")
    if not re.fullmatch(r"sleep [1-9][0-9]*", str(wait.get("run", "")).strip()):
        problems.append("wait is not a bounded sleep")
    if (
        retry.get("uses") != first.get("uses")
        or retry.get("with") != first.get("with")
        or retry.get("env") != first.get("env")
    ):
        problems.append("retry scan does not match first scan")
    if retry.get("id") != "scan_retry" or retry.get("if") != SONAR_SCAN_RETRY_CONDITION:
        problems.append("retry scan does not run only after wait on failed first scan")
    if "continue-on-error" in retry:
        problems.append("retry scan allows failure")
    retry_limit = retry.get("timeout-minutes")
    if not isinstance(retry_limit, int) or isinstance(retry_limit, bool) or retry_limit < 1:
        problems.append("retry scan has no time limit")
    job_limit = job.get("timeout-minutes")
    if (
        isinstance(first_limit, int)
        and not isinstance(first_limit, bool)
        and isinstance(retry_limit, int)
        and not isinstance(retry_limit, bool)
        and isinstance(job_limit, int)
        and not isinstance(job_limit, bool)
        and first_limit + retry_limit + 1 > job_limit
    ):
        problems.append("sonar job time limit does not fit both scan tries and the wait")
    return problems


def test_the_sonar_job_retries_the_scan_once_and_passes_only_after_a_scan_succeeds() -> None:
    raw = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")

    assert sonar_scan_rule_problems(ci_jobs()["sonar"]) == []
    assert raw.count("&sonar-configuration") == 1
    assert raw.count("*sonar-configuration") == 2
    assert raw.count("&sonar-scan-inputs") == 1
    assert raw.count("*sonar-scan-inputs") == 1


@pytest.mark.parametrize(
    ("mutate", "expected_problem"),
    [
        pytest.param(
            lambda job: job.update({"continue-on-error": True}),
            "sonar job allows failure",
            id="job absorbs failure",
        ),
        pytest.param(
            lambda job: job["steps"][0].update({"continue-on-error": True}),
            "earlier sonar step allows failure",
            id="earlier step absorbs failure",
        ),
        pytest.param(
            lambda job: job["steps"][-3].update({"if": "${{ always() }}"}),
            "first scan is skipped by more than a main that moved",
            id="first scan conditional",
        ),
        pytest.param(
            lambda job: job["steps"][-3].pop("continue-on-error", None),
            "first scan does not allow retry",
            id="first scan without retry",
        ),
        pytest.param(
            lambda job: job["steps"][-2].update({"continue-on-error": True}),
            "wait allows failure",
            id="wait absorbs failure",
        ),
        pytest.param(
            lambda job: job["steps"][-2].update(
                {"if": "${{ !cancelled() && steps.scan_first.outcome != 'success' }}"}
            ),
            "wait does not run only after failed first scan",
            id="wait runs after earlier step failure",
        ),
        pytest.param(
            lambda job: job["steps"][-1].update({"continue-on-error": True}),
            "retry scan allows failure",
            id="retry scan absorbs failure",
        ),
        pytest.param(
            lambda job: job["steps"][-1].update({"if": "${{ failure() }}"}),
            "retry scan does not run only after wait on failed first scan",
            id="retry scan on wrong condition",
        ),
        pytest.param(
            lambda job: job["steps"][-1].update({"with": {"args": ""}}),
            "retry scan does not match first scan",
            id="retry scan drifts on inputs",
        ),
        pytest.param(
            lambda job: job["steps"][-1].update(
                {"env": {"SONAR_TOKEN": "${{ secrets.SONAR_TOKEN }}"}}
            ),
            "retry scan does not match first scan",
            id="retry scan drifts on environment",
        ),
        pytest.param(
            lambda job: job["steps"][-1].update({"uses": "SonarSource/sonarqube-scan-action@v0"}),
            "retry scan does not match first scan",
            id="retry scan drifts on action pin",
        ),
        pytest.param(
            lambda job: job["steps"].append({"name": "Trailing step", "run": "true"}),
            "unexpected scan step outside the retry pair",
            id="trailing step after retry scan",
        ),
        pytest.param(
            lambda job: job["steps"].insert(1, job["steps"].pop(0)),
            "sonar job runs a step before it checks its configuration",
            id="checkout before the configuration check",
        ),
        pytest.param(
            lambda job: job.update({"timeout-minutes": 14}),
            "sonar job time limit does not fit both scan tries and the wait",
            id="job timeout too small",
        ),
    ],
)
def test_each_broken_shape_of_the_sonar_scan_rule_is_named(
    mutate: Callable[[dict[str, Any]], object], expected_problem: str
) -> None:
    job = ci_jobs()["sonar"]
    mutate(job)

    assert expected_problem in sonar_scan_rule_problems(job)


def test_a_merge_queue_run_analyses_its_queue_commit_as_its_pull_request_into_main() -> None:
    sonar = ci_jobs()["sonar"]
    queued = step(sonar, "Name the queued pull request")
    first_scan, retry_scan = [
        candidate
        for candidate in sonar["steps"]
        if str(candidate.get("uses", "")).startswith("SonarSource/sonarqube-scan-action@")
    ]

    assert queued["id"] == "queued"
    assert queued["if"] == "github.event_name == 'merge_group'"
    assert queued["run"] == "python3 -m scripts.merge_queue"
    assert "${{" not in queued["run"]
    assert sonar["steps"].index(queued) < sonar["steps"].index(first_scan)
    assert first_scan["with"] == retry_scan["with"] == {"args": QUEUED_PULL_REQUEST_ARGS}
    assert "sonar.branch.name" not in (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")


def test_the_first_job_has_one_name_in_ci_and_in_the_release_proof() -> None:
    assert (
        ci_jobs()["merge_proof"]["name"]
        == ci_result.JOB_NAMES["merge_proof"]
        == release_authorization.MERGE_PROOF_JOB
        == "Proof from pull request run"
    )


def test_every_job_runs_to_the_end_in_a_dispatched_run_of_main() -> None:
    document = workflow("ci.yml")
    jobs = ci_jobs()

    assert set(jobs) == RELEASE_TESTED_JOBS | {PROOF_JOB, "sonar", "ci_result"}
    assert draft_rule_problems(document) == []
    for identifier in RELEASE_TESTED_JOBS:
        expected = (DEPENDENT_CONDITIONS | PROOF_CONDITIONS)[identifier]
        assert jobs[identifier].get("if") == expected, identifier
        assert "continue-on-error" not in jobs[identifier], identifier
    assert jobs["sonar"]["if"] == SONAR_CONDITION
    assert jobs["ci_result"]["if"] == RESULT_CONDITION


# Without a queue key GitHub keeps one waiting run for each group and cancels it for a newer one.
ONE_RUN_FOR_EACH_REF = {
    "group": "ci-${{ github.workflow }}-${{ github.ref }}",
    "cancel-in-progress": "${{ github.ref != 'refs/heads/main' }}",
}


def test_ci_leaves_a_landed_commit_alone_and_replaces_only_a_run_outside_main() -> None:
    document = workflow("ci.yml")
    assert document["concurrency"] == ONE_RUN_FOR_EACH_REF
    assert pull_request_trigger(document) == {
        "pull_request": {"types": PULL_REQUEST_TYPES},
        "merge_group": {"types": ["checks_requested"], "branches": ["main"]},
        "workflow_dispatch": None,
    }
    assert document["jobs"]["ci_result"]["if"] == RESULT_CONDITION


QUEUE_REF_PREFIX = "refs/heads/gh-readonly-queue/"


def test_a_merge_queue_run_shares_no_concurrency_group_with_a_push_or_a_pull_request() -> None:
    assert workflow("ci.yml")["concurrency"] == ONE_RUN_FOR_EACH_REF
    assert not "refs/heads/main".startswith(QUEUE_REF_PREFIX)
    assert not QUEUE_REF_PREFIX.startswith(("refs/heads/main", "refs/pull/"))
    assert "concurrency" not in workflow("codeql.yml") or "merge_group" not in triggers(
        "codeql.yml"
    )


def test_every_landing_starts_its_release_and_a_lost_one_is_taken_up_daily() -> None:
    assert triggers("release.yml").keys() == {"push", "schedule", "workflow_dispatch"}
    assert triggers("release.yml")["push"] == {"branches": ["main"]}
    (daily,) = triggers("release.yml")["schedule"]
    assert re.fullmatch(r"\d+ \d+ \* \* \*", daily["cron"])
    assert workflow("release.yml")["run-name"] == "Release of ${{ github.sha }} or newer"
    assert "merge_group" not in triggers("codeql.yml")


PACKAGE_COMMANDS = {
    "astral-sh/setup-uv": "uv sync --locked --no-build",
    "actions/setup-node": "npm ci --ignore-scripts",
}


def test_a_changed_lock_file_refills_on_main_the_caches_that_ci_reads() -> None:
    document = workflow("dependency-caches.yml")
    (job,) = document["jobs"].values()
    ci_steps = [candidate for owner in ci_jobs().values() for candidate in owner["steps"]]

    assert triggers("dependency-caches.yml") == {
        "push": {
            "branches": ["main"],
            "paths": [
                "pyproject.toml",
                "uv.lock",
                "scripts/*.py.lock",
                "web/package-lock.json",
                ".github/workflows/dependency-caches.yml",
            ],
        },
        "workflow_dispatch": None,
    }
    for action, command in PACKAGE_COMMANDS.items():
        (setup,) = [
            candidate
            for candidate in job["steps"]
            if str(candidate.get("uses", "")).startswith(f"{action}@")
        ]
        assert any(
            candidate.get("uses") == setup["uses"] and candidate["with"] == setup["with"]
            for candidate in ci_steps
        ), action
        assert any(candidate.get("run") == command for candidate in ci_steps), command
        assert command in [candidate.get("run") for candidate in job["steps"]]


# The ruleset's check timeout (docs/flows/developer-quality-gate.md, "Landing a pull request").
MERGE_QUEUE_CHECK_TIMEOUT_MINUTES = 90
RUNNER_PICKUP_MINUTES = 15


def longest_chain_of_job_limits(jobs: dict[str, dict[str, Any]], end: str) -> int:
    job = jobs[end]
    earlier = [longest_chain_of_job_limits(jobs, needed) for needed in needed_jobs(job)]
    return int(job["timeout-minutes"]) + max(earlier, default=0)


def test_the_longest_chain_of_job_limits_on_a_merge_group_ends_inside_the_merge_queue_timeout() -> (
    None
):
    chain = longest_chain_of_job_limits(ci_jobs(), "ci_result")

    assert chain <= MERGE_QUEUE_CHECK_TIMEOUT_MINUTES - RUNNER_PICKUP_MINUTES
    assert chain == 61


def test_nothing_dispatches_the_release_and_an_operator_dispatch_names_no_run() -> None:
    assert triggers("release.yml")["workflow_dispatch"] is None
    assert "inputs." not in release_text()
    for path in workflow_files():
        assert "createWorkflowDispatch" not in path.read_text(encoding="utf-8"), path.name


NOT_A_DRAFT = "${{ !github.event.pull_request.draft }}"
PULL_REQUEST_TYPES = ["opened", "synchronize", "reopened", "ready_for_review", "converted_to_draft"]
DRAFT_FLAG = "${{ github.event.pull_request.draft }}"
RESULT_CONDITION = "${{ always() }}"
NOT_CANCELLED = "${{ !cancelled() }}"
STATUS_FUNCTION = re.compile(r"\b(?:always|cancelled|failure)\(\)")


def pull_request_trigger(document: dict[Any, Any]) -> dict[str, Any]:
    on: dict[str, Any] = document["on"] if "on" in document else document[True]
    return on


def draft_rule_problems(document: dict[str, Any]) -> list[str]:
    jobs = document["jobs"]
    past_a_skip = {
        **PROOF_CONDITIONS,
        **DEPENDENT_CONDITIONS,
        "sonar": SONAR_CONDITION,
        "ci_result": RESULT_CONDITION,
    }
    problems = []
    if pull_request_trigger(document)["pull_request"] != {"types": PULL_REQUEST_TYPES}:
        problems.append("draft changes start no run")
    for identifier, job in sorted(jobs.items()):
        condition = str(job.get("if", ""))
        if identifier == PROOF_JOB:
            if condition != PROOF_EVENTS:
                problems.append(f"{identifier} runs on a draft")
        elif "needs" not in job or (
            STATUS_FUNCTION.search(condition) and condition != past_a_skip.get(identifier)
        ):
            problems.append(f"{identifier} runs on a draft")
    if jobs["ci_result"].get("if") != RESULT_CONDITION:
        problems.append("result job skipped on a draft")
    if (
        step(jobs["ci_result"], "Require every CI job").get("env", {}).get("PULL_REQUEST_DRAFT")
        != DRAFT_FLAG
    ):
        problems.append("result job blind to drafts")
    return problems


DRAFT_BROKEN_SHAPES: list[tuple[str, Callable[[dict[str, Any]], object], str]] = [
    (
        "default types",
        lambda d: pull_request_trigger(d).update(pull_request=None),
        "draft changes start no run",
    ),
    (
        "no run when marked ready",
        lambda d: pull_request_trigger(d)["pull_request"]["types"].remove("ready_for_review"),
        "draft changes start no run",
    ),
    (
        "no run when made a draft",
        lambda d: pull_request_trigger(d)["pull_request"]["types"].remove("converted_to_draft"),
        "draft changes start no run",
    ),
    (
        "image job always",
        lambda d: d["jobs"]["image_build"].update({"if": NOT_CANCELLED}),
        "image_build runs on a draft",
    ),
    (
        "audit on another condition",
        lambda d: d["jobs"]["audit"].update({"if": "${{ !cancelled() && true }}"}),
        "audit runs on a draft",
    ),
    (
        "new job without the rule",
        lambda d: d["jobs"].update(lint={"runs-on": "ubuntu-latest", "steps": []}),
        "lint runs on a draft",
    ),
    (
        "analysis past a skip",
        lambda d: d["jobs"]["sonar"].update({"if": "${{ always() }}"}),
        "sonar runs on a draft",
    ),
    (
        "result job skipped with the rest",
        lambda d: d["jobs"]["ci_result"].update({"if": NOT_A_DRAFT}),
        "result job skipped on a draft",
    ),
    (
        "result job without the draft flag",
        lambda d: step(d["jobs"]["ci_result"], "Require every CI job")["env"].pop(
            "PULL_REQUEST_DRAFT"
        ),
        "result job blind to drafts",
    ),
]


@pytest.mark.parametrize(
    ("break_shape", "problem"),
    [(shape, problem) for _, shape, problem in DRAFT_BROKEN_SHAPES],
    ids=[name for name, _, _ in DRAFT_BROKEN_SHAPES],
)
def test_each_broken_shape_of_the_draft_rule_is_named(
    break_shape: Callable[[dict[str, Any]], object], problem: str
) -> None:
    document = workflow("ci.yml")
    break_shape(document)

    assert problem in draft_rule_problems(document)


def ci_dependency_problems(jobs: dict[str, dict[str, Any]]) -> set[str]:
    expected = {
        "merge_proof": set(),
        **{key: {PROOF_JOB} for key in PROVEN_JOB_IDS},
        **{job: {producer} for job, producer in PROVEN_DEPENDENTS.items()},
        "sonar": {"web_coverage"},
        "ci_result": RELEASE_TESTED_JOBS | {PROOF_JOB, "sonar"},
    }
    return {
        job
        for job in expected.keys() | jobs.keys()
        if job not in jobs or job not in expected or set(needed_jobs(jobs[job])) != expected[job]
    }


def test_independent_jobs_wait_only_for_their_inputs() -> None:
    assert ci_dependency_problems(ci_jobs()) == set()


def test_ci_jobs_keep_their_runner_limits_and_own_token_scopes() -> None:
    document = workflow("ci.yml")
    jobs = document["jobs"]
    assert document["permissions"] == {"contents": "read"}
    read_artifacts = {"contents": "read", "actions": "read"}
    assert {
        identifier: job["permissions"] for identifier, job in jobs.items() if "permissions" in job
    } == {
        **dict.fromkeys(
            (
                "image_build",
                "images",
                "image_checks",
                "python_coverage",
                "web_coverage",
                "sonar",
            ),
            read_artifacts,
        ),
        "merge_proof": PROOF_READS,
    }
    assert {identifier: job["timeout-minutes"] for identifier, job in jobs.items()} == {
        "merge_proof": 5,
        "ci_result": 6,
        **dict.fromkeys(("audit", "images", "python_coverage", "web_coverage"), 10),
        **dict.fromkeys(("static", "browser_scenarios", "deployment", "image_checks"), 15),
        **dict.fromkeys(("image_build", "shipped_web"), 20),
        **dict.fromkeys(("web_production", "web_static"), 12),
        "web_part": 25,
        "python_part": 39,
        "scientific": 10,
        "sonar": 15,
    }


@pytest.mark.parametrize("failed_part", [1, 2])
def test_a_failed_python_part_leaves_every_sibling_eligible(failed_part: int) -> None:
    jobs = ci_jobs()
    strategy = jobs["python_part"]["strategy"]
    siblings = set(strategy["matrix"]["part"]) - {failed_part}
    assert len(siblings) == len(strategy["matrix"]["part"]) - 1
    assert strategy["fail-fast"] is False
    assert not any(
        "python_part" in needed_jobs(job) and "cancelWorkflowRun" in str(job["steps"])
        for job in jobs.values()
    )
    assert jobs["python_coverage"]["if"] == closer_condition("python_part")
    assert jobs["ci_result"]["if"] == RESULT_CONDITION


def test_the_deploy_job_may_record_deployments_and_change_nothing_else_on_github() -> None:
    assert release_jobs()["deploy"]["permissions"] == {
        "contents": "read",
        "actions": "read",
        "id-token": "write",
        "deployments": "write",
        "pull-requests": "read",
    }


def permitted(job: dict[str, Any], document: dict[str, Any], scope: str) -> str:
    permissions = job.get("permissions", document.get("permissions", {}))
    return str(permissions.get(scope, "none"))


# The GITHUB_TOKEN scope each call needs (docs.github.com, "Permissions required for GitHub Apps").
API_SCOPES = {
    "actions.cancelWorkflowRun": ("actions", "write"),
    "actions.createWorkflowDispatch": ("actions", "write"),
    "actions.deleteArtifact": ("actions", "write"),
    "actions.getWorkflow": ("actions", "read"),
    "actions.getWorkflowRun": ("actions", "read"),
    "actions.getWorkflowRunAttempt": ("actions", "read"),
    "actions.listArtifactsForRepo": ("actions", "read"),
    "actions.listJobsForWorkflowRunAttempt": ("actions", "read"),
    "actions.listWorkflowRunArtifacts": ("actions", "read"),
    "actions.listWorkflowRuns": ("actions", "read"),
    "git.getCommit": ("contents", "read"),
    "pulls.get": ("pull-requests", "read"),
    "pulls.list": ("pull-requests", "read"),
    "repos.createDeployment": ("deployments", "write"),
    "repos.createDeploymentStatus": ("deployments", "write"),
    "repos.listDeploymentStatuses": ("deployments", "read"),
    "repos.listDeployments": ("deployments", "read"),
    "repos.listPullRequestsAssociatedWithCommit": ("pull-requests", "read"),
}
ACTION_SCOPES = {
    "actions/checkout@": ("contents", "read"),
    "google-github-actions/auth@": ("id-token", "write"),
    "github/codeql-action/analyze@": ("security-events", "write"),
}
LEVELS = {"none": 0, "read": 1, "write": 2}
GITHUB_CALL = re.compile(r"github\.rest\.(\w+\.\w+)")
LOCAL_REQUIRE = re.compile(r"""\brequire\(\s*['"](\.{1,2}/[^'"]+)['"]\s*\)""")


def needed_scopes(candidate: dict[str, Any]) -> list[tuple[str, tuple[str, str]]]:
    uses = str(candidate.get("uses", ""))
    options = candidate.get("with", {})
    needed = [(uses, scope) for prefix, scope in ACTION_SCOPES.items() if uses.startswith(prefix)]
    if uses.startswith("actions/download-artifact@") and "github-token" in options:
        needed.append((uses, ("actions", "read")))
    if uses.startswith("actions/github-script@"):
        root = ROOT.resolve()
        pending = deque([(root, str(options["script"]))])
        seen: set[Path] = set()
        while pending:
            directory, source = pending.popleft()
            needed.extend((call, API_SCOPES[call]) for call in GITHUB_CALL.findall(source))
            for required in LOCAL_REQUIRE.findall(source):
                path = (directory / required).resolve()
                if not path.is_relative_to(root):
                    raise ValueError(f"Required script is outside the repository: {path}")
                if path not in seen:
                    seen.add(path)
                    pending.append((path.parent, path.read_text(encoding="utf-8")))
    return needed


def workflow_scope_violations(
    document: dict[str, Any],
) -> tuple[int, list[tuple[str, str]]]:
    calls = 0
    violations = []
    for identifier, job in document["jobs"].items():
        for candidate in job["steps"]:
            for call, (scope, level) in needed_scopes(candidate):
                calls += 1
                granted = permitted(job, document, scope)
                if LEVELS[granted] < LEVELS[level]:
                    violations.append((identifier, call))
    return calls, violations


def test_every_github_call_of_a_workflow_step_is_within_the_permissions_of_its_job() -> None:
    calls = 0
    for path in sorted(WORKFLOWS.glob("*.yml")):
        count, violations = workflow_scope_violations(workflow(path.name))
        calls += count
        assert violations == [], path.name

    assert calls > len(API_SCOPES)


def test_the_merge_proof_collector_uses_the_permissions_of_its_job() -> None:
    document = workflow("ci.yml")
    job = document["jobs"][PROOF_JOB]

    assert needed_scopes(step(job, COLLECT_PROOF)) == [
        ("pulls.get", ("pull-requests", "read")),
        ("actions.listWorkflowRuns", ("actions", "read")),
        ("actions.getWorkflow", ("actions", "read")),
        ("actions.listWorkflowRuns", ("actions", "read")),
        ("actions.listJobsForWorkflowRunAttempt", ("actions", "read")),
        ("actions.listWorkflowRunArtifacts", ("actions", "read")),
        ("actions.getWorkflowRunAttempt", ("actions", "read")),
    ]
    job["permissions"]["actions"] = "none"
    _, violations = workflow_scope_violations(document)

    assert violations == [
        (PROOF_JOB, "actions.listWorkflowRuns"),
        (PROOF_JOB, "actions.getWorkflow"),
        (PROOF_JOB, "actions.listWorkflowRuns"),
        (PROOF_JOB, "actions.listJobsForWorkflowRunAttempt"),
        (PROOF_JOB, "actions.listWorkflowRunArtifacts"),
        (PROOF_JOB, "actions.getWorkflowRunAttempt"),
    ]
    for document_name, identifier in (("release.yml", "deploy"), ("sonar-main.yml", None)):
        permissions = (
            workflow(document_name)["permissions"]
            if identifier is None
            else workflow(document_name)["jobs"][identifier]["permissions"]
        )
        assert permissions["pull-requests"] == "read", document_name


def test_a_workflow_step_cannot_load_a_missing_script() -> None:
    candidate = {
        "uses": "actions/github-script@pinned",
        "with": {"script": "require('./.github/scripts/missing.cjs')"},
    }

    with pytest.raises(FileNotFoundError, match=r"missing\.cjs"):
        needed_scopes(candidate)


def test_a_workflow_step_accounts_for_calls_in_nested_scripts_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "collector.cjs").write_text(
        "require('./helper.cjs'); require('././helper.cjs');", encoding="utf-8"
    )
    (scripts / "helper.cjs").write_text("github.rest.actions.getWorkflow()", encoding="utf-8")
    candidate = {
        "uses": "actions/github-script@pinned",
        "with": {"script": "require('./scripts/collector.cjs')"},
    }

    assert needed_scopes(candidate) == [("actions.getWorkflow", ("actions", "read"))]


def test_a_workflow_step_cannot_load_a_script_outside_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    monkeypatch.setattr(f"{__name__}.ROOT", root)
    outside = tmp_path / "outside.cjs"
    outside.write_text("", encoding="utf-8")
    candidate = {
        "uses": "actions/github-script@pinned",
        "with": {"script": "require('./../outside.cjs')"},
    }

    with pytest.raises(ValueError, match=re.escape(str(outside))):
        needed_scopes(candidate)


def test_no_workflow_runs_for_pull_request_targets_and_every_action_is_pinned_by_commit() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        assert "pull_request_target" not in triggers(path.name), path.name
        for job in workflow(path.name)["jobs"].values():
            for candidate in job["steps"]:
                if "uses" in candidate:
                    assert PINNED_ACTION.fullmatch(str(candidate["uses"])), candidate["uses"]


USES_LINE = re.compile(r"\s*(?:- )?uses: (?P<value>.*)")
PINNED_ACTION_WITH_RELEASE = re.compile(rf"{PINNED_ACTION.pattern} # v\d+(?:\.\d+){{0,2}}")


@pytest.mark.parametrize("path", workflow_files(), ids=lambda path: path.name)
def test_every_uses_line_names_its_action_commit_and_release_in_plain_text(path: Path) -> None:
    values = [
        found["value"]
        for line in path.read_text(encoding="utf-8").splitlines()
        if (found := USES_LINE.fullmatch(line))
    ]

    assert values
    assert [value for value in values if not PINNED_ACTION_WITH_RELEASE.fullmatch(value)] == []


def test_no_ci_job_may_write_with_its_token() -> None:
    writers = {
        identifier
        for identifier, job in ci_jobs().items()
        if "write" in str(job.get("permissions", {}))
    }

    assert workflow("ci.yml")["permissions"] == {"contents": "read"}
    assert writers == set()
