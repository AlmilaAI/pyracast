import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import Any, TypedDict

from deploy.release_authorization import MERGE_PROOF_JOB, PROVEN_JOBS, SHA, SONAR_JOB

SKIPPED_WITH_PROOF = PROVEN_JOBS | {SONAR_JOB}
ROUTING_JOBS = SKIPPED_WITH_PROOF | {MERGE_PROOF_JOB}


class LandingRun(TypedDict):
    id: int
    run_attempt: int
    conclusion: str
    head_sha: str


def _api(endpoint: str, *options: str) -> Any:
    response = subprocess.run(  # noqa: S603 -- GitHub metadata goes into REST GET arguments.
        ["gh", "api", endpoint, *options],  # noqa: S607 -- The hosted runner supplies gh.
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        timeout=60,
    )
    return json.loads(response.stdout)


def _job_conclusions(attempt: str) -> dict[str, str | None]:
    pages = _api(f"{attempt}/jobs?per_page=100", "--paginate", "--slurp")
    conclusions: dict[str, str | None] = {}
    for page in pages:
        for job in page["jobs"]:
            name = job["name"]
            if name in ROUTING_JOBS:
                if name in conclusions:
                    raise SystemExit(f"CI attempt lists {name} more than once")
                conclusions[name] = job["conclusion"]
    return conclusions


def _uses_proof(jobs: dict[str, str | None]) -> bool:
    return jobs.get(MERGE_PROOF_JOB) == "success" and all(
        jobs.get(name) == "skipped" for name in SKIPPED_WITH_PROOF
    )


def _is_main_tip(repository: str, sha: str) -> bool:
    tip = _api(f"repos/{repository}/git/ref/heads/main")["object"]["sha"]
    if not SHA.fullmatch(tip):
        raise SystemExit("GitHub did not return a commit SHA for main")
    if sha != tip:
        print(f"::notice::Skipping Sonar analysis for {sha} because main is now at {tip}.")
        return False
    return True


def _owns_follow_up(repository: str, run: LandingRun) -> bool:
    attempts = f"repos/{repository}/actions/runs/{run['id']}/attempts"
    current = _job_conclusions(f"{attempts}/{run['run_attempt']}")
    missing = sorted(name for name in ROUTING_JOBS if not current.get(name))
    if missing:
        raise SystemExit("Missing CI job conclusions: " + ", ".join(missing))
    if not _uses_proof(current):
        print("::notice::This CI attempt did not skip coverage using a merge queue proof.")
        return False

    for number in range(1, run["run_attempt"]):
        attempt = f"{attempts}/{number}"
        earlier = _job_conclusions(attempt)
        if earlier.get(SONAR_JOB) in {"success", "failure"} or (
            _uses_proof(earlier) and _api(attempt)["conclusion"] != "cancelled"
        ):
            print(f"::notice::CI attempt {number} owns the Sonar analysis for this landing.")
            return False
    return True


def _request_analysis() -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print("analyse=true", file=output)


def confirm_tip(sha: str) -> None:
    if _is_main_tip(os.environ["GITHUB_REPOSITORY"], sha):
        _request_analysis()


def main() -> None:
    if os.environ.get("SONAR_ENABLED") != "true":
        print("::notice::Skipping Sonar main because SONAR_ENABLED is not true.")
        return
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    run: LandingRun = event["workflow_run"]
    if run["conclusion"] == "cancelled":
        print("::notice::Skipping Sonar main because CI was cancelled.")
        return
    repository = os.environ["GITHUB_REPOSITORY"]
    if _is_main_tip(repository, run["head_sha"]) and _owns_follow_up(repository, run):
        _request_analysis()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--confirm-tip", metavar="SHA")
    tip = parser.parse_args().confirm_tip
    if tip is None:
        main()
    else:
        confirm_tip(tip)
