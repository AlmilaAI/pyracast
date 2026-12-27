import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import release_scope
from deploy.isolated_git import git

type JSONValue = str | bool | int | float | list[JSONValue] | dict[str, JSONValue] | None

REQUIRED_CI_JOB = "CI result"
IMAGE_JOB = "Production images"
MERGE_PROOF_JOB = "Proof from pull request run"
SONAR_JOB = "Sonar quality gate"
# The jobs a merge queue run skips once the pull request run passed every job on its tree.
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
        "Web static checks",
    }
)
PROVING_RUN_JOBS = PROVEN_JOBS | {SONAR_JOB, REQUIRED_CI_JOB}
REUSING_RUN_JOBS = frozenset({MERGE_PROOF_JOB, REQUIRED_CI_JOB})
# Shorter than the day GitHub keeps the images, so that the release can still deploy them.
PULL_REQUEST_PROOF_HOURS = 12
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
OPERATOR_EVENT = "workflow_dispatch"
FACTS_FILE = "release-facts.json"
PROOF_FILE = "merge-proof.json"
# GitHub names a merge group's branch pr-<number>-<commit> after the pull request it tests.
QUEUE_BRANCH = re.compile(r"gh-readonly-queue/main/pr-([1-9][0-9]{0,9})-[0-9a-f]{40}")
# A run names the full pull request run it reused, so that every later proof judges that full run.
REUSED_RUN_PREFIX = "reused-run-"
SHA = re.compile(r"[0-9a-f]{40}")
# Named by the git tree the run tested: its commit is not the one that lands.
IMAGE_ARTIFACT = re.compile(r"release-images-(?P<tree>[0-9a-f]{40})-(?P<attempt>[1-9][0-9]*)")


@dataclass(frozen=True)
class Proof:
    run: int
    pull_request_run: int | None = None


@dataclass(frozen=True)
class Reuse:
    pull_request: int
    run: int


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


@dataclass(frozen=True)
class NothingToDeploy:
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


def _newest_record(records: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    # Records can share a one-second creation time; GitHub numbers them in creation order.
    return max(records, key=lambda record: (_instant(record["created_at"]), int(record["id"])))


def _newest_state(statuses: Sequence[Mapping[str, Any]]) -> object:
    return _newest_record(statuses)["state"] if statuses else None


def _repository_ci(run: Mapping[str, Any], facts: Mapping[str, Any]) -> bool:
    repository = facts["repository"]
    return bool(
        run["workflow_id"] == facts["workflow_id"]
        and run["path"] == CI_WORKFLOW_PATH
        and run["repository"] == repository
        and run["head_repository"] == repository
    )


def _dispatched_run(facts: Mapping[str, Any], sha: str) -> Mapping[str, Any] | None:
    # An operator dispatches CI on main to build its images again; those go out before proven ones.
    candidate: Mapping[str, Any] | None = facts["dispatched"]
    if candidate is None:
        return None
    run = candidate["run"]
    if not (
        _repository_ci(run, facts)
        and (run["event"], run["head_branch"]) == (OPERATOR_EVENT, "main")
        and run["head_sha"] == sha
        and (run["status"], run["conclusion"]) == ("completed", "success")
        and passed_every_job(
            candidate["jobs"],
            PROVEN_JOBS | {REQUIRED_CI_JOB},
            {MERGE_PROOF_JOB, SONAR_JOB},
        )
    ):
        raise RefusedError(f"The dispatched CI run {run['id']} did not pass every job on {sha}")
    return candidate


def _tested(facts: Mapping[str, Any], sha: str) -> Mapping[str, Any]:
    dispatched = _dispatched_run(facts, sha)
    if dispatched is not None:
        return dispatched
    try:
        proof = merge_proof(facts["proof"], sha, facts["tree"])
    except UnprovenError as unproven:
        raise RefusedError(
            f"No run proves {sha}: {unproven}. Dispatch CI on main, then Release."
        ) from None
    return covering_run(facts["proof"], proof)


def decide(facts: Mapping[str, Any]) -> Authorized | NothingToDeploy:
    sha = _commit(facts["release_sha"])
    deployed = facts.get("deployed")
    if facts["event"] != OPERATOR_EVENT:
        if deployed:
            return NothingToDeploy(_in_production(sha, deployed))
        # Before the proof: the images of a commit that ships nothing may be gone for good.
        if facts.get("ships") is False:
            return NothingToDeploy(facts["scope"])
    images = _built_images(_tested(facts, sha), facts["tree"])
    return Authorized(sha, images.run, images.attempt, images.artifact)


def _run_of(candidates: Sequence[Mapping[str, Any]], identifier: int) -> Mapping[str, Any]:
    (found,) = [found for found in candidates if int(found["run"]["id"]) == identifier]
    return found


def covering_run(facts: Mapping[str, Any], proof: Proof) -> Mapping[str, Any]:
    queue_run = _run_of(facts["runs"], proof.run)
    if proof.pull_request_run is None:
        return queue_run
    return _run_of(queue_run["pull_request"]["runs"], proof.pull_request_run)


def _built_images(builder: Mapping[str, Any], tree: str | None) -> Images:
    run = builder["run"]
    attempt, artifact = _newest_images(builder, tree)
    if not _built_by_image_job(builder, artifact, attempt):
        raise RefusedError(_unbuilt_images(attempt))
    return Images(int(run["id"]), attempt, int(artifact["id"]))


def merge_proof(facts: object, main_sha: str, tree: str | None = None) -> Proof:
    with _readable(facts) as known:
        return _proof(known, main_sha, tree)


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
    # Sonar skips only while off; a pull request run has no earlier run to reuse.
    skippable = frozenset({MERGE_PROOF_JOB})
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


def _queue_runs(facts: Mapping[str, Any], sha: str) -> list[Mapping[str, Any]]:
    return [
        candidate
        for candidate in facts["runs"]
        if _repository_ci(run := candidate["run"], facts)
        and run["event"] == "merge_group"
        and run["head_sha"] == sha
        and QUEUE_BRANCH.fullmatch(str(run["head_branch"]))
    ]


def _newest(candidates: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    return max(candidates, key=lambda candidate: int(candidate["run"]["id"]), default=None)


def _require_facts_of(facts: Mapping[str, Any], sha: str) -> None:
    if facts["sha"] != sha:
        raise UnprovenError(f"The merge queue facts name {facts['sha']}, not {sha}")


def _pull_request_run(
    facts: Mapping[str, Any], group: Mapping[str, Any], tree: str | None
) -> Mapping[str, Any]:
    number = int(QUEUE_BRANCH.sub(r"\1", group["run"]["head_branch"]))
    pull = group["pull_request"]
    _require_own_pull_request(facts, pull, number)
    started = _instant(group["run"]["created_at"])
    tested = _newest(
        candidate
        for candidate in _pull_request_runs(facts, pull)
        if candidate["run"]["head_sha"] == pull["head_sha"]
        and _instant(candidate["run"]["created_at"]) <= started
    )
    if tested is None:
        raise UnprovenError(f"No CI run of pull request #{number} tested its head")
    return _full_run(facts, pull, tested, started, tree)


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
    _require_pass(pull, tested, _skippable(facts), started)
    if started - _instant(tested["run"]["created_at"]) > timedelta(hours=PULL_REQUEST_PROOF_HOURS):
        raise UnprovenError(
            f"{_run_name(pull, tested['run'])} was created more than {PULL_REQUEST_PROOF_HOURS} "
            "hours before the run that reuses it"
        )
    _require_tree(pull, tested, tree)
    return tested


def _require_tree(pull: Mapping[str, Any], candidate: Mapping[str, Any], tree: str | None) -> None:
    name = _run_name(pull, candidate["run"])
    built = {
        match["tree"]
        for artifact in candidate["artifacts"]
        if (match := IMAGE_ARTIFACT.fullmatch(artifact["name"]))
    }
    if tree is None or built - {tree}:
        raise UnprovenError(f"{name} tested another tree")
    try:
        _built_images(candidate, tree)
    except RefusedError as refused:
        raise UnprovenError(f"{name} left no images to release: {refused}") from None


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


def web_coverage_artifact(candidate: Mapping[str, Any]) -> int:
    return made_artifact(candidate, "web-coverage", "Web coverage")


def _proof(facts: Mapping[str, Any], main_sha: str, tree: str | None) -> Proof:
    _require_facts_of(facts, main_sha)
    candidate = _newest(_queue_runs(facts, main_sha))
    if candidate is None:
        raise UnprovenError(f"No merge queue run of this repository tested {main_sha}")
    run = candidate["run"]
    identifier = int(run["id"])
    skipped = {job["name"] for job in candidate["jobs"] if job["conclusion"] == "skipped"}
    # Whatever this run skipped, the pull request run it reused must have passed.
    reuses = not skipped <= _skippable(facts)
    required = REUSING_RUN_JOBS if reuses else PROVING_RUN_JOBS
    skippable = skipped - required if reuses else _skippable(facts)
    if (run["status"], run["conclusion"]) != ("completed", "success") or not passed_every_job(
        candidate["jobs"], required, skippable
    ):
        raise UnprovenError(f"Merge queue run {identifier} did not pass every job")
    if run["run_attempt"] != 1:
        raise UnprovenError(f"Merge queue run {identifier} was run again")
    if not reuses:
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


def _newest_images(builder: Mapping[str, Any], tree: str | None) -> tuple[int, Mapping[str, Any]]:
    # The newest build up to the authorizing attempt: a partial re-run keeps earlier images, and a
    # later attempt never changes what this release deploys.
    built = [
        (int(match["attempt"]), artifact)
        for artifact in builder["artifacts"]
        if (match := IMAGE_ARTIFACT.fullmatch(artifact["name"])) and match["tree"] == tree
    ]
    run = builder["run"]
    attempt = max(
        (built_in for built_in, _ in built if built_in <= int(run["run_attempt"])), default=0
    )
    newest = [artifact for built_in, artifact in built if built_in == attempt]
    if len(newest) != 1 or not _retained(newest[0]) or newest[0]["head_sha"] != run["head_sha"]:
        raise RefusedError("Run CI again to produce an unexpired image artifact")
    return attempt, newest[0]


def _retained(artifact: Mapping[str, Any]) -> bool:
    identifier = artifact["id"]
    return artifact["expired"] is False and type(identifier) is int and identifier > 0


def _contains(root: Path, newer: str, older: str) -> bool:
    # False also when Git cannot tell: the host compares again before anything changes.
    if SHA.fullmatch(newer) is None or SHA.fullmatch(older) is None:
        return False
    try:
        git(root, "merge-base", "--is-ancestor", older, newer)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _containing(root: Path, commits: Collection[str], sha: str) -> str | None:
    return next((other for other in commits if other == sha or _contains(root, other, sha)), None)


def _deployed(records: object) -> list[str]:
    # Unreadable records name nothing: the host then decides whether production runs the commit.
    if not isinstance(records, list):
        return []
    try:
        return [
            str(record["sha"])
            for record in records
            if _newest_state(record["statuses"]) == "success"
        ]
    except (KeyError, TypeError, ValueError):
        return []


def _serving(records: object) -> str:
    # A newest deployment that did not succeed leaves production in doubt: no older one serves
    # as the baseline then.
    try:
        newest = _newest_record(records)  # type: ignore[arg-type]
        return str(newest["sha"]) if _newest_state(newest["statuses"]) == "success" else ""
    except (KeyError, TypeError, ValueError):
        return ""


def commit_tree(root: Path, sha: str) -> str | None:
    if SHA.fullmatch(sha) is None:
        return None
    try:
        return git(root, "rev-parse", "--verify", f"{sha}^{{tree}}").strip()
    except (OSError, subprocess.SubprocessError):
        return None


def prove_landing(root: Path, facts: object, sha: str) -> Proof:
    return merge_proof(facts, sha, commit_tree(root, sha))


def prove_group(root: Path, facts: object, sha: str, run_id: str) -> Reuse:
    with _readable(facts) as known:
        _require_facts_of(known, sha)
        groups = [group for group in _queue_runs(known, sha) if str(group["run"]["id"]) == run_id]
        if len(groups) != 1:
            raise UnprovenError(f"Run {run_id} is not a merge queue run of {sha}")
        (group,) = groups
        full = _pull_request_run(known, group, commit_tree(root, sha))
        _require_sonar_report(known, full)
        return Reuse(int(group["pull_request"]["number"]), int(full["run"]["id"]))


def _require_sonar_report(facts: Mapping[str, Any], covering: Mapping[str, Any]) -> None:
    # The analysis of main reads the coverage of the run that tested its tree.
    if facts["sonar_enabled"] is not False:
        web_coverage_artifact(covering)


def _append(path: str | None, line: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(line + "\n")


def _authorize(facts_path: Path, environ: Mapping[str, str], root: Path) -> int:
    output = environ.get("GITHUB_OUTPUT")
    summary = environ.get("GITHUB_STEP_SUMMARY")
    try:
        facts = json.loads(facts_path.read_text(encoding="utf-8"))
        sha = str(facts.get("release_sha"))
        facts["tree"] = commit_tree(root, sha)
        facts["deployed"] = _containing(root, _deployed(facts["deployments"]), sha)
        scope = release_scope.decide(_serving(facts["deployments"]), sha, root)
        facts |= {"ships": scope.release, "scope": scope.reason}
        decision = decide(facts)
    except RefusedError as refused:
        _append(output, "authorized=false")
        _append(summary, f"Refused: {refused}")
        print(f"::error title=Main is not released::{refused}")
        return 1
    if isinstance(decision, NothingToDeploy):
        _append(output, "authorized=false")
        _append(summary, decision.reason)
        print(decision.reason)
        return 0
    for key, value in (
        ("authorized", "true"),
        ("ci_run_id", decision.ci_run_id),
        ("ci_run_attempt", decision.ci_run_attempt),
        ("artifact_id", decision.artifact_id),
    ):
        _append(output, f"{key}={value}")
    message = (
        f"Authorized main commit {decision.sha} with image artifact {decision.artifact_id} "
        f"of CI run {decision.ci_run_id}, which passed every job on its tree."
    )
    _append(summary, message)
    print(message)
    return 0


def _prove(proof_path: Path, environ: Mapping[str, str], root: Path) -> None:
    output = environ.get("GITHUB_OUTPUT")
    summary = environ.get("GITHUB_STEP_SUMMARY")
    sha = environ.get("GITHUB_SHA", "")
    try:
        reuse = prove_group(root, _read_records(proof_path), sha, environ.get("GITHUB_RUN_ID", ""))
    except UnprovenError as unproven:
        _append(output, "proven=false")
        _append(summary, f"Every job runs: {unproven}.")
        print(f"Every job runs: {unproven}.")
        return
    _append(output, f"run={reuse.run}")
    _append(output, "proven=true")
    _append(summary, _reused(reuse))


def _reused(reuse: Reuse) -> str:
    return (
        f"CI run {reuse.run} of pull request #{reuse.pull_request} passed every job on this tree; "
        "none of them runs again. Release deploys its images."
    )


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


def main(
    arguments: Sequence[str] | None = None,
    environ: Mapping[str, str] = os.environ,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    authorize = commands.add_parser("authorize")
    authorize.add_argument("facts", type=Path)
    prove = commands.add_parser("prove")
    prove.add_argument("proof", type=Path)
    options = parser.parse_args(arguments)
    runner_temp = environ.get("RUNNER_TEMP")
    if options.command == "authorize":
        facts = _runner_file(parser, runner_temp, options.facts, FACTS_FILE)
        return _authorize(facts, environ, root or Path.cwd())
    proof = _runner_file(parser, runner_temp, options.proof, PROOF_FILE)
    _prove(proof, environ, root or Path.cwd())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
