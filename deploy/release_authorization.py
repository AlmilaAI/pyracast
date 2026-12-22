import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

type JSONValue = str | bool | int | float | list[JSONValue] | dict[str, JSONValue] | None

REQUIRED_CI_JOB = "CI result"
IMAGE_JOB = "Production images"
MERGE_PROOF_JOB = "Proof from merge queue run"
TREE_CHECK_JOB = "Check each tree once"
SONAR_JOB = "Sonar quality gate"
STOP_JOBS = frozenset({"Stop on tree check"})
# A push to main skips these jobs when the merge queue run of its commit passed them.
PROVEN_JOBS = frozenset(
    {
        IMAGE_JOB,
        "Deployment checks",
        "Web production build",
        "Dependency audit",
        "Python coverage",
        "Web coverage",
        "Scientific libraries",
        "Static checks",
        "Browser scenarios",
    }
)
PROVING_RUN_JOBS = PROVEN_JOBS | {TREE_CHECK_JOB, SONAR_JOB, REQUIRED_CI_JOB}
# GitHub lists a matrix job that was skipped once, with its matrix expression unexpanded.
SKIPPED_PART = "(part ${{ matrix.part }})"
SHIPPED_WEB_SKIPPED = f"Shipped web tests {SKIPPED_PART}"
# A merge queue group skips these jobs when its pull request run passed them on the same tree. It
# always builds and checks the release images and runs the shipped web tests and Sonar itself.
REUSED_JOBS = (PROVEN_JOBS - {IMAGE_JOB}) | {
    f"Python tests {SKIPPED_PART}",
    f"Web tests {SKIPPED_PART}",
}
# A pull request run on a tree its pull request already passed runs only its tree check and Sonar.
REPEATED_TREE_JOBS = REUSED_JOBS | {
    IMAGE_JOB,
    "Build image (${{ matrix.image }})",
    "Image checks (${{ matrix.check }})",
    SHIPPED_WEB_SKIPPED,
}
REMAINING_WORK = {
    "merge_group": (
        "This run builds and checks the release images, tests the shipped web and runs Sonar."
    ),
    "pull_request": "This run only checks the tree and runs Sonar.",
}
PROOF_HOURS = 24
# Shorter than the day GitHub keeps the tree marker, so that main and Release can still read it.
PULL_REQUEST_PROOF_HOURS = 12
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
FACTS_FILE = "release-facts.json"
PROOF_FILE = "merge-proof.json"
DEPLOYMENTS_FILE = "release-deployments.json"
UNFINISHED_FILE = "release-unfinished.json"
RELEASE_WORKFLOW_PATH = ".github/workflows/release.yml"
# The run-name of release.yml: the commit a Release judges, which its own head can be newer than.
RELEASE_NAME = re.compile(
    r"Release of (?:CI run [1-9][0-9]* attempt [1-9][0-9]* at (?P<judged>[0-9a-f]{40})"
    r"|(?P<dispatched>[0-9a-f]{40}) by dispatch)"
)
RELEASED_EVENTS = frozenset({"push", "workflow_dispatch"})
# GitHub names a merge group's branch pr-<number>-<commit> after the pull request it tests.
QUEUE_BRANCH = re.compile(r"gh-readonly-queue/main/pr-([1-9][0-9]{0,9})-[0-9a-f]{40}")
TREE_MARKER_PREFIX = "ci-tree-"
# A run names the full pull request run it reused, so that every later proof judges that full run.
REUSED_RUN_PREFIX = "reused-run-"
# What the workflows execute or read to reach a verdict, beyond product and test code. A commit is
# proven only when the pipeline that judged its merge queue run is the one main last ran
# successfully. The recorded bundle sizes (web/bundle-budget.json) are data, not pipeline: they
# follow the screens, and a run reused on the same tree has judged them already.
PIPELINE_DIRECTORIES = (".github/", "deploy/", "infra/", "scripts/", "web/eslint/", "web/testing/")
PIPELINE_FILES = frozenset(
    {
        ".dockerignore",
        ".editorconfig",
        ".gitattributes",
        ".gitignore",
        ".python-version",
        "Dockerfile",
        "pyproject.toml",
        "sonar-project.properties",
        "uv.lock",
        "web/.dockerignore",
        "web/.gitignore",
        "web/.prettierignore",
        "web/Dockerfile",
        "web/audit-exceptions.json",
        "web/coverage-floor.json",
        "web/eslint.config.mjs",
        "web/package-lock.json",
        "web/package.json",
        "web/playwright.config.ts",
        "web/playwright.integration.config.ts",
        "web/playwright.production.config.ts",
        "web/tests/support/server.ts",
        "web/tsconfig.json",
    }
)
SHA = re.compile(r"[0-9a-f]{40}")
IMAGE_ARTIFACT = re.compile(r"release-images-(?P<sha>[0-9a-f]{40})-(?P<attempt>[1-9][0-9]*)")
GIT_TIMEOUT_SECONDS = 25


@dataclass(frozen=True)
class Proof:
    run: int
    pull_request_run: int | None = None


@dataclass(frozen=True)
class Reuse:
    pull_request: int
    run: int
    coverage: int
    web_coverage: int


@dataclass(frozen=True)
class Images:
    run: int
    attempt: int
    artifact: int


@dataclass(frozen=True)
class Authorized:
    sha: str
    ci_run_id: int
    ci_run_attempt: int
    artifact_id: int
    proof: Proof | None = None


@dataclass(frozen=True)
class Records:
    deployments: Path
    unfinished: Path


@dataclass(frozen=True)
class Superseded:
    reason: str


class RefusedError(Exception):
    pass


class UnprovenError(Exception):
    pass


def _commit(value: JSONValue) -> str:
    if not isinstance(value, str) or SHA.fullmatch(value) is None:
        raise RefusedError(f"Unreadable commit: {value!r}")
    return value


def _in_production(sha: str, deployed: str) -> str:
    if sha == deployed:
        return f"{sha} already reached production."
    return f"{sha} is contained in {deployed}, which already reached production."


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("Expected an ISO 8601 time")
    return datetime.fromisoformat(value)


def changes_pipeline(path: str) -> bool:
    return path.startswith(PIPELINE_DIRECTORIES) or path in PIPELINE_FILES


def _newest_state(statuses: Sequence[Mapping[str, Any]]) -> object:
    # Statuses can share a one-second creation time; GitHub numbers them in creation order.
    if not statuses:
        return None
    newest = max(statuses, key=lambda status: (_instant(status["created_at"]), int(status["id"])))
    return newest["state"]


def _repository_ci(run: Mapping[str, Any] | None, facts: Mapping[str, Any]) -> bool:
    repository = facts["repository"]
    return (
        run is not None
        and run["workflow_id"] == facts["workflow_id"]
        and run["path"] == CI_WORKFLOW_PATH
        and run["repository"] == repository
        and run["head_repository"] == repository
    )


def _successful_repository_ci(run: Mapping[str, Any] | None, facts: Mapping[str, Any]) -> bool:
    return (
        run is not None
        and _repository_ci(run, facts)
        and run["event"] in RELEASED_EVENTS
        and run["head_branch"] == "main"
        and run["status"] == "completed"
        and run["conclusion"] == "success"
    )


def decide(facts: Mapping[str, Any]) -> Authorized | Superseded:
    sha = _commit(facts["release_sha"])
    run: Mapping[str, Any] | None = facts["run"]
    if facts.get("on_main") is not True:
        raise RefusedError(f"{sha} is not a commit of main")
    if run is None or run["head_sha"] != sha or not _successful_repository_ci(run, facts):
        raise RefusedError("Only a commit of main with successful repository CI may be released")
    automatic = facts["event"] == "workflow_run"
    deployed = facts.get("deployed")
    if automatic and deployed:
        return Superseded(_in_production(sha, deployed))
    changed_since = facts.get("changed_since")
    if changed_since is None:
        raise RefusedError(f"Git could not compare {sha} with the commit of this Release workflow")
    # GitHub runs the newest Release workflow, whose steps would call the older scripts of sha.
    if RELEASE_WORKFLOW_PATH in changed_since:
        return Superseded(
            f"The Release workflow changed after {sha}; the release of a newer commit contains it."
        )
    results = [job["conclusion"] for job in facts["jobs"] if job["name"] == REQUIRED_CI_JOB]
    if results != ["success"]:
        raise RefusedError(f"The {REQUIRED_CI_JOB} job of CI run {run['id']} did not pass")
    proof = _proof_of_skipped_jobs(facts, sha, run)
    builder = facts if proof is None else _proving_run(facts["proof"], proof)
    images = _built_images(builder, sha)
    return Authorized(sha, images.run, images.attempt, images.artifact, proof)


def _run_of(candidates: Sequence[Mapping[str, Any]], identifier: int) -> Mapping[str, Any]:
    (found,) = [found for found in candidates if int(found["run"]["id"]) == identifier]
    return found


def _proving_run(facts: Mapping[str, Any], proof: Proof) -> Mapping[str, Any]:
    return _run_of(facts["runs"], proof.run)


def covering_run(facts: Mapping[str, Any], proof: Proof) -> Mapping[str, Any]:
    queue_run = _proving_run(facts, proof)
    if proof.pull_request_run is None:
        return queue_run
    return _run_of(queue_run["pull_request"]["runs"], proof.pull_request_run)


def _built_images(builder: Mapping[str, Any], sha: str) -> Images:
    run = builder["run"]
    attempt, artifact = _newest_images(builder["artifacts"], sha, int(run["run_attempt"]))
    if not _built_by_image_job(builder, artifact, attempt):
        raise RefusedError(_unbuilt_images(attempt))
    return Images(int(run["id"]), attempt, int(artifact["id"]))


def _proof_of_skipped_jobs(
    facts: Mapping[str, Any], main_sha: str, run: Mapping[str, Any]
) -> Proof | None:
    conclusions = [
        [job["conclusion"] for job in facts["jobs"] if job["name"] == name]
        for name in sorted(PROVEN_JOBS)
    ]
    if all(found == ["success"] for found in conclusions):
        return None
    if not all(found in (["success"], ["skipped"]) for found in conclusions):
        suites = ", ".join(sorted(PROVEN_JOBS))
        raise RefusedError(f"CI run {run['id']} did not end each of {suites} once")
    if run["event"] != "push":
        raise RefusedError(f"Only a push to main may skip suites in CI run {run['id']}")
    try:
        return merge_proof(facts.get("proof"), facts.get("landed"), main_sha, facts.get("tree"))
    except UnprovenError as unproven:
        raise RefusedError(
            f"CI run {run['id']} skipped jobs that no merge queue run proved: {unproven}"
        ) from None


def merge_proof(
    facts: object, changed_paths: Collection[str] | None, main_sha: str, tree: str | None = None
) -> Proof:
    with _readable(facts) as known:
        return _proof(known, changed_paths, main_sha, tree)


@contextmanager
def _readable(facts: object) -> Iterator[Mapping[str, Any]]:
    if not isinstance(facts, Mapping) or "error" in facts:
        detail = facts.get("error") if isinstance(facts, Mapping) else None
        raise UnprovenError(f"The merge queue facts are unavailable: {detail}")
    try:
        yield facts
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise UnprovenError(f"The merge queue facts are malformed ({error!r})") from None


def _skippable(facts: Mapping[str, Any]) -> frozenset[str]:
    # Sonar skips only while off; the push-only jobs and an idle stop job always skip.
    skippable = STOP_JOBS | {MERGE_PROOF_JOB, TREE_CHECK_JOB}
    if facts.get("sonar_enabled") is False:
        return skippable | {SONAR_JOB}
    return skippable


def passed_every_job(
    jobs: Sequence[Mapping[str, Any]], required: Collection[str], skippable: Collection[str]
) -> bool:
    names = [job["name"] for job in jobs]
    return all(names.count(name) == 1 for name in required) and all(
        job["conclusion"] == "success"
        or (job["conclusion"] == "skipped" and job["name"] in skippable)
        for job in jobs
    )


def _landing(facts: Mapping[str, Any], main_sha: str) -> Mapping[str, Any]:
    # The first push run of the commit is created when main reaches it.
    landings = list(facts["landings"])
    if not landings:
        raise UnprovenError(f"{main_sha} has no push run of main")
    return min(landings, key=lambda landing: int(landing["id"]))


def _queue_runs(facts: Mapping[str, Any], sha: str) -> list[Mapping[str, Any]]:
    return [
        candidate
        for candidate in facts["runs"]
        if _repository_ci(run := candidate["run"], facts)
        and run["event"] == "merge_group"
        and run["head_sha"] == sha
        and QUEUE_BRANCH.fullmatch(str(run["head_branch"]))
    ]


def _newest_until(
    candidates: Sequence[Mapping[str, Any]], moment: datetime
) -> Mapping[str, Any] | None:
    earlier = [
        candidate for candidate in candidates if _instant(candidate["run"]["created_at"]) <= moment
    ]
    return max(earlier, key=lambda candidate: int(candidate["run"]["id"]), default=None)


def _pipeline_base(facts: Mapping[str, Any], run_id: int, moment: str) -> str:
    earlier = [run for run in facts["main_runs"] if int(run["id"]) < run_id]
    if not earlier:
        raise UnprovenError(f"No successful CI run of main precedes {moment}")
    return str(max(earlier, key=lambda run: int(run["id"]))["head_sha"])


def pipeline_base(facts: Mapping[str, Any], main_sha: str) -> str:
    landing = int(_landing(facts, main_sha)["id"])
    return _pipeline_base(facts, landing, f"the landing of {main_sha}")


def _require_facts_of(facts: Mapping[str, Any], sha: str) -> None:
    if facts["sha"] != sha:
        raise UnprovenError(f"The merge queue facts name {facts['sha']}, not {sha}")


def _refuse_pipeline_change(base: str, sha: str, changed_paths: Collection[str] | None) -> None:
    if changed_paths is None:
        raise UnprovenError(f"Git could not read what main gained from {base} to {sha}")
    changed = [path for path in changed_paths if changes_pipeline(path)]
    if changed:
        raise UnprovenError(f"Main gained a pipeline change from {base} to {sha} ({changed[0]})")


def _pull_request_run(
    facts: Mapping[str, Any], group: Mapping[str, Any], tree: str | None
) -> Mapping[str, Any]:
    number = int(QUEUE_BRANCH.sub(r"\1", group["run"]["head_branch"]))
    pull = group["pull_request"]
    _require_own_pull_request(facts, pull, number)
    started = _instant(group["run"]["created_at"])
    tested = _newest_until(
        [
            candidate
            for candidate in _pull_request_runs(facts, pull)
            if candidate["run"]["head_sha"] == pull["head_sha"]
        ],
        started,
    )
    if tested is None:
        raise UnprovenError(f"No CI run of pull request #{number} tested its head")
    return _full_run(facts, pull, tested, started, tree)


def _earlier_run(
    facts: Mapping[str, Any], head: Mapping[str, Any], tree: str | None
) -> Mapping[str, Any]:
    pull = head["pull_request"]
    number = int(pull["number"])
    _require_own_pull_request(facts, pull, number)
    started = _instant(head["run"]["created_at"])
    tested = _newest_until(
        [
            candidate
            for candidate in _pull_request_runs(facts, pull)
            if int(candidate["run"]["id"]) < int(head["run"]["id"])
            and number in candidate["run"]["pulls"]
            and not _stopped_before_a_verdict(candidate)
        ],
        started,
    )
    if tested is None:
        raise UnprovenError(f"No earlier CI run of pull request #{number} tested this tree")
    return _full_run(facts, pull, tested, started, tree)


def _stopped_before_a_verdict(candidate: Mapping[str, Any]) -> bool:
    # The next push cancels a run; its result job then fails although no check did.
    return candidate["run"]["conclusion"] == "cancelled" and all(
        job["conclusion"] in {"success", "skipped", "cancelled"}
        for job in candidate["jobs"]
        if job["name"] != REQUIRED_CI_JOB
    )


def _require_own_pull_request(
    facts: Mapping[str, Any], pull: Mapping[str, Any], number: int
) -> None:
    if "error" in pull:
        raise UnprovenError(f"The facts of #{number} are unavailable: {pull['error']}")
    if (pull["number"], pull["base_ref"], pull["head_repository"]) != (
        number,
        "main",
        facts["repository"],
    ):
        raise UnprovenError(f"#{number} is not a pull request of this repository into main")


def _pull_request_runs(
    facts: Mapping[str, Any], pull: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    return [
        candidate
        for candidate in pull["runs"]
        if _repository_ci(candidate["run"], facts) and candidate["run"]["event"] == "pull_request"
    ]


def _run_name(pull: Mapping[str, Any], run: Mapping[str, Any]) -> str:
    return f"CI run {run['id']} of pull request #{pull['number']}"


def _full_run(
    facts: Mapping[str, Any],
    pull: Mapping[str, Any],
    tested: Mapping[str, Any],
    started: datetime,
    tree: str | None,
) -> Mapping[str, Any]:
    # A run that reused another one proves nothing by itself: the full run it names is judged too.
    skippable = _skippable(facts) - {TREE_CHECK_JOB}
    records = [
        artifact["name"]
        for artifact in tested["artifacts"]
        if artifact["name"].startswith(REUSED_RUN_PREFIX)
    ]
    full, complete_by = tested, started
    if records:
        _require_pass(pull, tested, skippable | REPEATED_TREE_JOBS, started)
        _require_tree(pull, tested, tree)
        full = _recorded_run(facts, pull, tested, records)
        complete_by = _instant(tested["run"]["created_at"])
    _require_pass(pull, full, skippable | {SHIPPED_WEB_SKIPPED}, complete_by)
    if started - _instant(full["run"]["created_at"]) > timedelta(hours=PULL_REQUEST_PROOF_HOURS):
        raise UnprovenError(
            f"{_run_name(pull, full['run'])} was created more than {PULL_REQUEST_PROOF_HOURS} "
            "hours before the run that reuses it"
        )
    _require_tree(pull, full, tree)
    return full


def _recorded_run(
    facts: Mapping[str, Any],
    pull: Mapping[str, Any],
    tested: Mapping[str, Any],
    records: Sequence[str],
) -> Mapping[str, Any]:
    recorded = [
        candidate
        for candidate in _pull_request_runs(facts, pull)
        if records == [f"{REUSED_RUN_PREFIX}{candidate['run']['id']}"]
        and candidate["run"]["head_branch"] == tested["run"]["head_branch"]
    ]
    if len(recorded) != 1:
        raise UnprovenError(
            f"{_run_name(pull, tested['run'])} names no single run it reused ({', '.join(records)})"
        )
    made_artifact(tested, records[0], MERGE_PROOF_JOB)
    return recorded[0]


def _require_tree(pull: Mapping[str, Any], candidate: Mapping[str, Any], tree: str | None) -> None:
    markers = [
        artifact["name"]
        for artifact in candidate["artifacts"]
        if artifact["name"].startswith(TREE_MARKER_PREFIX)
    ]
    if tree is None or markers != [TREE_MARKER_PREFIX + tree]:
        raise UnprovenError(f"{_run_name(pull, candidate['run'])} tested another tree")
    made_artifact(candidate, markers[0], TREE_CHECK_JOB)


def _require_pass(
    pull: Mapping[str, Any],
    candidate: Mapping[str, Any],
    skippable: Collection[str],
    complete_by: datetime,
) -> None:
    run = candidate["run"]
    name = _run_name(pull, run)
    # GitHub no longer names the pull request of a run once that pull request is merged.
    if run["pulls"] != [pull["number"]] and not (pull["merged"] is True and run["pulls"] == []):
        raise UnprovenError(f"{name} belongs to other pull requests")
    if run["run_attempt"] != 1:
        raise UnprovenError(f"{name} was run again")
    if (run["status"], run["conclusion"]) != ("completed", "success") or not passed_every_job(
        candidate["jobs"], PROVING_RUN_JOBS, skippable
    ):
        raise UnprovenError(f"{name} did not pass every job")
    if any(_instant(job["completed_at"]) > complete_by for job in candidate["jobs"]):
        raise UnprovenError(f"{name} was not complete when the run that reuses it started")


def made_artifact(candidate: Mapping[str, Any], name: str, producer: str) -> int:
    (job,) = [job for job in candidate["jobs"] if job["name"] == producer]
    started = _instant(job["started_at"])
    completed = _instant(job["completed_at"])
    ids = [
        artifact["id"]
        for artifact in candidate["artifacts"]
        if artifact["name"] == name
        and job["conclusion"] == "success"
        and _retained(artifact)
        and artifact["head_sha"] == candidate["run"]["head_sha"]
        and started <= _instant(artifact["created_at"]) <= completed
    ]
    if len(ids) != 1:
        raise ValueError(f"Expected one live {name} artifact from {producer}")
    return int(ids[0])


def coverage_artifacts(candidate: Mapping[str, Any]) -> tuple[int, int]:
    return (
        made_artifact(candidate, "coverage", "Python coverage"),
        made_artifact(candidate, "web-coverage", "Web coverage"),
    )


def _proof(
    facts: Mapping[str, Any],
    changed_paths: Collection[str] | None,
    main_sha: str,
    tree: str | None,
) -> Proof:
    _require_facts_of(facts, main_sha)
    landed = _instant(_landing(facts, main_sha)["created_at"])
    candidate = _newest_until(_queue_runs(facts, main_sha), landed)
    if candidate is None:
        raise UnprovenError(f"No merge queue run of this repository tested {main_sha}")
    run = candidate["run"]
    identifier = int(run["id"])
    if (run["status"], run["conclusion"]) != ("completed", "success") or not passed_every_job(
        candidate["jobs"], PROVING_RUN_JOBS, _skippable(facts) | REUSED_JOBS
    ):
        raise UnprovenError(f"Merge queue run {identifier} did not pass every job")
    if any(_instant(job["completed_at"]) > landed for job in candidate["jobs"]):
        raise UnprovenError(
            f"Merge queue run {identifier} was not complete when main reached {main_sha}"
        )
    if run["run_attempt"] != 1:
        raise UnprovenError(f"Merge queue run {identifier} was run again")
    # Tests that read the real clock are inherited only from a run of the same day.
    if landed - _instant(run["created_at"]) > timedelta(hours=PROOF_HOURS):
        raise UnprovenError(
            f"Main reached {main_sha} more than {PROOF_HOURS} hours after merge queue run "
            f"{identifier} was created"
        )
    _refuse_pipeline_change(pipeline_base(facts, main_sha), main_sha, changed_paths)
    if not any(
        job["conclusion"] == "skipped" and job["name"] in REUSED_JOBS for job in candidate["jobs"]
    ):
        return Proof(identifier)
    reused = int(_pull_request_run(facts, candidate, tree)["run"]["id"])
    made_artifact(candidate, f"{REUSED_RUN_PREFIX}{reused}", MERGE_PROOF_JOB)
    return Proof(identifier, reused)


def _made_by(
    artifact: Mapping[str, Any],
    job: Mapping[str, Any],
    attempt: int,
    attempt_starts: Mapping[int, object],
) -> bool:
    try:
        started = _instant(job.get("started_at"))
        created = _instant(artifact.get("created_at"))
        ended = _instant(job.get("completed_at"))
        return _attempt_of(started, attempt_starts) == attempt and started <= created <= ended
    except (TypeError, ValueError):
        return False


def _attempt_of(started: datetime, attempt_starts: Mapping[int, object]) -> int | None:
    # A re-run lists the jobs it kept with the times of the attempt that ran them.
    begun = [attempt for attempt, start in attempt_starts.items() if _instant(start) <= started]
    return max(begun, default=None)


def _built_by_image_job(
    builder: Mapping[str, Any], artifact: Mapping[str, Any], attempt: int
) -> bool:
    (image_job,) = [job for job in builder["jobs"] if job["name"] == IMAGE_JOB]
    starts = _attempt_starts(builder["earlier_attempts"], builder["run"])
    return starts is not None and _made_by(artifact, image_job, attempt, starts)


def _attempt_starts(
    earlier_attempts: Sequence[Mapping[str, Any]], run: Mapping[str, Any]
) -> dict[int, object] | None:
    current = int(run["run_attempt"])
    starts = {
        entry.get("attempt"): entry.get("run_started_at")
        for entry in earlier_attempts
        if isinstance(entry.get("attempt"), int) and 1 <= entry["attempt"] < current
    }
    if len(starts) != current - 1:
        return None
    return starts | {current: run.get("run_started_at")}


def _unbuilt_images(attempt: int) -> str:
    return (
        f"The image artifact of attempt {attempt} was not created within the {IMAGE_JOB} job "
        "of that attempt"
    )


def _newest_images(
    artifacts: Sequence[Mapping[str, Any]], sha: str, run_attempt: int
) -> tuple[int, Mapping[str, Any]]:
    # The newest build up to the authorizing attempt: a partial re-run keeps earlier images, and a
    # later attempt never changes what this release deploys.
    built = [
        (int(match["attempt"]), artifact)
        for artifact in artifacts
        if (match := IMAGE_ARTIFACT.fullmatch(artifact["name"])) and match["sha"] == sha
    ]
    attempt = max((built_in for built_in, _ in built if built_in <= run_attempt), default=0)
    newest = [artifact for built_in, artifact in built if built_in == attempt]
    if len(newest) != 1 or not _retained(newest[0]) or newest[0]["head_sha"] != sha:
        raise RefusedError("Run CI again to produce an unexpired image artifact")
    return attempt, newest[0]


def _retained(artifact: Mapping[str, Any]) -> bool:
    identifier = artifact["id"]
    return artifact["expired"] is False and type(identifier) is int and identifier > 0


def cleanup_order(artifacts: Sequence[Mapping[str, Any]], sha: str, run_attempt: int) -> list[int]:
    # Mirrors the cleanup job of release.yml: every unexpired build up to the released attempt,
    # oldest first, so a partly failed cleanup never leaves an older build without the selected one.
    built = sorted(
        (int(match["attempt"]), int(artifact["id"]))
        for artifact in artifacts
        if (match := IMAGE_ARTIFACT.fullmatch(artifact["name"]))
        and match["sha"] == sha
        and int(match["attempt"]) <= run_attempt
        and not artifact["expired"]
    )
    return [identifier for _, identifier in built]


def _contains(root: Path, newer: str, older: str) -> bool:
    # False also when Git cannot tell: the host compares again before anything changes.
    if SHA.fullmatch(newer) is None or SHA.fullmatch(older) is None:
        return False
    try:
        _git(root, "merge-base", "--is-ancestor", older, newer)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _containing(root: Path, commits: Collection[str], sha: str) -> str | None:
    return next((other for other in commits if other == sha or _contains(root, other, sha)), None)


def _deployed(records: object) -> list[str] | None:
    # None: the records are unreadable, so what reached production is unknown.
    if not isinstance(records, list):
        return None
    try:
        return [
            str(record["sha"])
            for record in records
            if _newest_state(record["statuses"]) == "success"
        ]
    except (KeyError, TypeError, ValueError):
        return None


def _waits_to_deploy(jobs: Sequence[Mapping[str, Any]]) -> bool:
    # GitHub may not list a job yet that waits for its turn.
    scans = [job["conclusion"] for job in jobs if job["name"] == "scan"]
    deploys = [job["status"] for job in jobs if job["name"] == "deploy"]
    return scans == ["success"] and not {"in_progress", "completed"} & set(deploys)


def _waiting(releases: object) -> list[str] | None:
    if not isinstance(releases, list):
        return None
    try:
        return [
            match["judged"] or match["dispatched"]
            for release in releases
            if (match := RELEASE_NAME.fullmatch(release["name"]))
            and _waits_to_deploy(release["jobs"])
        ]
    except (KeyError, TypeError):
        return None


def _git(root: Path, *arguments: str) -> str:
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("git")
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    result = subprocess.run(  # noqa: S603 -- Resolved git executable; arguments are validated SHAs.
        [git, "-C", str(root), *arguments],
        capture_output=True,
        check=False,
        timeout=GIT_TIMEOUT_SECONDS,
        env=environment,
    )
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout)
    return result.stdout.decode("utf-8")


def landed_paths(root: Path, base: str, sha: str) -> list[str] | None:
    if SHA.fullmatch(base) is None or SHA.fullmatch(sha) is None:
        return None
    try:
        _git(root, "merge-base", "--is-ancestor", base, sha)
        changed = _git(root, "diff", "--name-only", "--no-renames", "-z", base, sha)
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    return [path for path in changed.split("\0") if path]


def _main_commit(root: Path) -> str:
    try:
        return _git(root, "rev-parse", "--verify", "HEAD").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def commit_tree(root: Path, sha: str) -> str | None:
    if SHA.fullmatch(sha) is None:
        return None
    try:
        return _git(root, "rev-parse", "--verify", f"{sha}^{{tree}}").strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _paths_main_gained(root: Path, facts: object, sha: str) -> list[str] | None:
    # Unreadable facts gain nothing here; merge_proof names what is wrong with them.
    if not isinstance(facts, Mapping):
        return None
    try:
        base = pipeline_base(facts, sha)
    except (UnprovenError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return landed_paths(root, base, sha)


def prove_landing(root: Path, facts: object, sha: str) -> Proof:
    return merge_proof(facts, _paths_main_gained(root, facts, sha), sha, commit_tree(root, sha))


def prove_group(root: Path, facts: object, sha: str, run_id: str) -> Reuse:
    with _readable(facts) as known:
        _require_facts_of(known, sha)
        groups = [group for group in _queue_runs(known, sha) if str(group["run"]["id"]) == run_id]
        if len(groups) != 1:
            raise UnprovenError(f"Run {run_id} is not a merge queue run of {sha}")
        (group,) = groups
        base = _pipeline_base(known, int(run_id), f"merge queue run {run_id}")
        _refuse_pipeline_change(base, sha, landed_paths(root, base, sha))
        return _reuse(
            group["pull_request"], _pull_request_run(known, group, commit_tree(root, sha))
        )


def _reuse(pull: Mapping[str, Any], full: Mapping[str, Any]) -> Reuse:
    coverage, web_coverage = coverage_artifacts(full)
    return Reuse(int(pull["number"]), int(full["run"]["id"]), coverage, web_coverage)


def prove_head(root: Path, facts: object, sha: str, run_id: str) -> Reuse:
    # An equal tree holds an equal pipeline, so the pipeline that judged the full run is this one.
    # The merge queue still refuses the proof when the pull request itself changes the pipeline.
    with _readable(facts) as known:
        _require_facts_of(known, sha)
        heads = [
            candidate
            for candidate in known["runs"]
            if _repository_ci(run := candidate["run"], known)
            and run["event"] == "pull_request"
            and str(run["id"]) == run_id
        ]
        if len(heads) != 1:
            raise UnprovenError(f"Run {run_id} is not a pull request run of this repository")
        (head,) = heads
        if head["run"]["run_attempt"] != 1:
            raise UnprovenError(f"Run {run_id} was run again")
        return _reuse(head["pull_request"], _earlier_run(known, head, commit_tree(root, sha)))


def _reusable_images(facts: object, proof: Proof, sha: str) -> Images:
    with _readable(facts) as known:
        try:
            return _built_images(_proving_run(known, proof), sha)
        except RefusedError as refused:
            raise UnprovenError(
                f"Merge queue run {proof.run} left no images to release: {refused}"
            ) from None


def _require_sonar_reports(facts: object, proof: Proof) -> None:
    with _readable(facts) as known:
        if known["sonar_enabled"] is not False:
            coverage_artifacts(covering_run(known, proof))


def _append(path: str | None, line: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(line + "\n")


def _authorize(facts_path: Path, proof_path: Path, environ: Mapping[str, str], root: Path) -> int:
    output = environ.get("GITHUB_OUTPUT")
    summary = environ.get("GITHUB_STEP_SUMMARY")
    try:
        facts = json.loads(facts_path.read_text(encoding="utf-8"))
        facts["proof"] = _read_records(proof_path)
        sha = str(facts.get("release_sha"))
        facts["landed"] = _paths_main_gained(root, facts["proof"], sha)
        facts["tree"] = commit_tree(root, sha)
        facts["on_main"] = _contains(root, _main_commit(root), sha)
        facts["changed_since"] = landed_paths(root, sha, environ.get("GITHUB_WORKFLOW_SHA", ""))
        facts["deployed"] = _containing(root, _deployed(facts.get("deployments")) or [], sha)
        decision = decide(facts)
    except RefusedError as refused:
        _append(output, "authorized=false")
        _append(summary, f"Refused: {refused}")
        print(f"Refused: {refused}", file=sys.stderr)
        return 1
    if isinstance(decision, Superseded):
        _append(output, "authorized=false")
        _append(summary, f"Superseded: {decision.reason}")
        return 0
    for key, value in (
        ("authorized", "true"),
        ("sha", decision.sha),
        ("ci_run_id", decision.ci_run_id),
        ("ci_run_attempt", decision.ci_run_attempt),
        ("artifact_id", decision.artifact_id),
    ):
        _append(output, f"{key}={value}")
    message = (
        f"Authorized main commit {decision.sha} with image artifact {decision.artifact_id} "
        f"of CI run {decision.ci_run_id}"
    )
    if decision.proof is not None:
        message += ", the merge queue run that passed the jobs main skipped on this commit"
    _append(summary, f"{message}.")
    return 0


def _prove(proof_path: Path, environ: Mapping[str, str], root: Path) -> None:
    output = environ.get("GITHUB_OUTPUT")
    summary = environ.get("GITHUB_STEP_SUMMARY")
    sha = environ.get("GITHUB_SHA", "")
    facts = _read_records(proof_path)
    reports: dict[str, int] = {}
    event = environ.get("GITHUB_EVENT_NAME")
    try:
        if event in {"merge_group", "pull_request"}:
            prove = prove_group if event == "merge_group" else prove_head
            reuse = prove(root, facts, sha, environ.get("GITHUB_RUN_ID", ""))
            reports = {
                "run": reuse.run,
                "coverage": reuse.coverage,
                "web-coverage": reuse.web_coverage,
            }
            message = f"{_reused(reuse)} {REMAINING_WORK[event]}"
        else:
            proof = prove_landing(root, facts, sha)
            _require_sonar_reports(facts, proof)
            message = _inherited(proof, _reusable_images(facts, proof, sha))
    except UnprovenError as unproven:
        _append(output, "proven=false")
        _append(summary, f"Every job runs: {unproven}.")
        return
    for key, value in reports.items():
        _append(output, f"{key}={value}")
    _append(output, "proven=true")
    _append(summary, message)


def _inherited(proof: Proof, images: Images) -> str:
    source = "" if proof.pull_request_run is None else f" with CI run {proof.pull_request_run}"
    return (
        f"Merge queue run {proof.run}{source} passed every job on this commit; none of them runs "
        f"again. Release deploys image artifact {images.artifact} of that run."
    )


def _reused(reuse: Reuse) -> str:
    return f"CI run {reuse.run} of pull request #{reuse.pull_request} passed its jobs on this tree."


def _runner_file(
    parser: argparse.ArgumentParser, runner_temp: str | None, requested: Path, name: str
) -> Path:
    if not runner_temp:
        parser.error("RUNNER_TEMP is required")
    expected = Path(runner_temp) / name
    if requested != expected:
        parser.error(f"only {expected} is read")
    return expected


def _read_records(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _current(
    release_sha: str,
    environ: Mapping[str, str],
    root: Path,
    records: Records | None,
) -> int:
    output = environ.get("GITHUB_OUTPUT")
    summary = environ.get("GITHUB_STEP_SUMMARY")
    try:
        release = _commit(release_sha)
    except RefusedError as refused:
        _append(output, "current=false")
        _append(summary, f"Refused: {refused}")
        return 1
    if records is None:
        _append(output, "current=true")
        return 0
    deployed = _deployed(_read_records(records.deployments))
    contained = _containing(root, deployed or [], release)
    if contained is not None:
        return _superseded(environ, _in_production(release, contained))
    waiting = _waiting(_read_records(records.unfinished))
    if waiting is None:
        _append(output, "current=false")
        _append(
            summary,
            "Refused: the releases that wait to deploy could not be read, so a newer one may "
            "contain this one. Run this Release again.",
        )
        return 1
    newer = _containing(root, [other for other in waiting if other != release], release)
    if newer is not None:
        return _superseded(
            environ, f"{release} is contained in {newer}, whose release waits to deploy both."
        )
    _append(output, "current=true")
    _append(output, f"deployments={'unknown' if deployed is None else 'read'}")
    return 0


def _superseded(environ: Mapping[str, str], reason: str) -> int:
    _append(environ.get("GITHUB_OUTPUT"), "current=false")
    _append(environ.get("GITHUB_STEP_SUMMARY"), f"Superseded: {reason}")
    return 0


def main(
    arguments: Sequence[str] | None = None,
    environ: Mapping[str, str] = os.environ,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    authorize = commands.add_parser("authorize")
    authorize.add_argument("facts", type=Path)
    authorize.add_argument("proof", type=Path)
    prove = commands.add_parser("prove")
    prove.add_argument("proof", type=Path)
    current = commands.add_parser("current")
    current.add_argument("release_sha")
    current.add_argument("deployments", type=Path)
    current.add_argument("unfinished", type=Path)
    # An operator's dispatch always releases, so it looks up no other release.
    current.add_argument("--lookup", choices=("true", "false"), required=True)
    options = parser.parse_args(arguments)
    runner_temp = environ.get("RUNNER_TEMP")
    if options.command == "authorize":
        facts = _runner_file(parser, runner_temp, options.facts, FACTS_FILE)
        proof = _runner_file(parser, runner_temp, options.proof, PROOF_FILE)
        return _authorize(facts, proof, environ, root or Path.cwd())
    if options.command == "prove":
        proof = _runner_file(parser, runner_temp, options.proof, PROOF_FILE)
        _prove(proof, environ, root or Path.cwd())
        return 0
    records = None
    if options.lookup == "true":
        records = Records(
            _runner_file(parser, runner_temp, options.deployments, DEPLOYMENTS_FILE),
            _runner_file(parser, runner_temp, options.unfinished, UNFINISHED_FILE),
        )
    return _current(options.release_sha, environ, root or Path.cwd(), records)


if __name__ == "__main__":
    raise SystemExit(main())
