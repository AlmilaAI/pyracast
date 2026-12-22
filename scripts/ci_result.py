import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SONAR_JOB = "sonar"
PROOF_JOB = "merge_proof"
SHIPPED_JOB = "shipped_web"
PROVEN_JOBS = frozenset(
    {
        "audit",
        "deployment",
        "image_build",
        "image_checks",
        "images",
        "web_production",
        SHIPPED_JOB,
        "python_part",
        "python_coverage",
        "web_part",
        "web_coverage",
        "scientific",
        "static",
        "browser_scenarios",
    }
)
# What a merge queue group adds to its pull request run, so it runs these on every tree.
QUEUE_JOBS = frozenset({"image_build", "image_checks", "images", SHIPPED_JOB})
JOB_NAMES = {
    "audit": "Dependency audit",
    "browser_scenarios": "Browser scenarios",
    "deployment": "Deployment checks",
    "image_build": "Build image",
    "image_checks": "Image checks",
    "images": "Production images",
    "merge_proof": "Proof from merge queue run",
    "python_coverage": "Python coverage",
    "python_part": "Python tests",
    "same_tree": "Check each tree once",
    "scientific": "Scientific libraries",
    SHIPPED_JOB: "Shipped web tests",
    "sonar": "Sonar quality gate",
    "static": "Static checks",
    "web_coverage": "Web coverage",
    "web_part": "Web tests",
    "web_production": "Web production build",
}
FAILURE_LABELS = {"failure": "Failed", "cancelled": "Cancelled", "skipped": "Not run"}
REQUIRED_JOBS = frozenset(JOB_NAMES)


def proven(needs: Mapping[str, Mapping[str, Any]]) -> bool:
    proof = needs.get(PROOF_JOB, {})
    outputs = proof.get("outputs")
    return (
        proof.get("result") == "success"
        and isinstance(outputs, Mapping)
        and outputs.get("proven") == "true"
    )


def releasable(event: str, ref: str) -> bool:
    return event == "merge_group" or (
        ref == "refs/heads/main" and event in {"push", "workflow_dispatch"}
    )


def skippable(
    needs: Mapping[str, Mapping[str, Any]], event: str, ref: str, *, sonar_enabled: bool
) -> frozenset[str]:
    # The verdict judges Sonar's prerequisites even when the scan is skipped; the run that tests
    # what lands on main must also pass the scan while Sonar is on.
    base = frozenset() if event == "merge_group" and sonar_enabled else frozenset({SONAR_JOB})
    if event in {"push", "workflow_dispatch", "merge_group"}:
        base |= {"same_tree"}
    if not releasable(event, ref):
        base |= {SHIPPED_JOB}
    if event not in {"push", "merge_group", "pull_request"}:
        return base | {PROOF_JOB}
    return base | reused_jobs(event) if proven(needs) else base


def reused_jobs(event: str) -> frozenset[str]:
    if event == "merge_group":
        return PROVEN_JOBS - QUEUE_JOBS
    return PROVEN_JOBS if event == "push" else PROVEN_JOBS - {SHIPPED_JOB}


def failures(
    needs: Mapping[str, Mapping[str, Any]], event: str, ref: str, *, sonar_enabled: bool
) -> list[str]:
    allowed = skippable(needs, event, ref, sonar_enabled=sonar_enabled)
    return sorted(
        name
        for name, need in needs.items()
        if need["result"] != "success" and not (need["result"] == "skipped" and name in allowed)
    )


def read_needs(value: str) -> dict[str, dict[str, Any]]:
    try:
        needs = json.loads(value)
    except ValueError:
        raise ValueError("The CI needs are not JSON.") from None
    if (
        not isinstance(needs, dict)
        or not needs
        or not all(
            isinstance(need, dict) and isinstance(need.get("result"), str)
            for need in needs.values()
        )
    ):
        raise ValueError("The CI needs name no job results.")
    for name, need in needs.items():
        result = need["result"]
        if result != "success" and result not in FAILURE_LABELS:
            raise ValueError(f"Unexpected CI job result for {name}: {result}.")
    return needs


def report_failed_jobs(
    needs: Mapping[str, Mapping[str, Any]],
    failed: list[str],
    applicable: int,
    environ: Mapping[str, str],
) -> None:
    message = (
        f"CI failed: {len(failed)} of {applicable} applicable CI jobs did not pass. "
        "Each part's failures are in its summary on the run page."
    )
    rows = [
        f"| `{name}` | {JOB_NAMES[name]} | {FAILURE_LABELS[needs[name]['result']]} |"
        for name in failed
    ]
    table = "\n".join([message, "", "| Job ID | Job | Status |", "| --- | --- | --- |", *rows])
    print(table)
    if summary := environ.get("GITHUB_STEP_SUMMARY"):
        run = (
            f"{environ['GITHUB_SERVER_URL']}/{environ['GITHUB_REPOSITORY']}"
            f"/actions/runs/{environ['GITHUB_RUN_ID']}"
        )
        with Path(summary).open("a", encoding="utf-8") as output:
            print(table, f"[CI run]({run})", sep="\n\n", file=output)


def proving_run(needs: Mapping[str, Mapping[str, Any]], event: str) -> str:
    if event == "push":
        return "merge queue run"
    return f"pull request run {needs[PROOF_JOB]['outputs']['run']}"


def report_result(
    needs: Mapping[str, Mapping[str, Any]], event: str, environ: Mapping[str, str]
) -> int:
    sonar_enabled = environ.get("SONAR_ENABLED") == "true"
    ref = environ.get("GITHUB_REF", "")
    allowed = skippable(needs, event, ref, sonar_enabled=sonar_enabled)
    skipped = {name for name in allowed if needs[name]["result"] == "skipped"}
    applicable = len(needs) - len(skipped)
    if failed := failures(needs, event, ref, sonar_enabled=sonar_enabled):
        report_failed_jobs(needs, failed, applicable, environ)
        return 1
    proved = skipped & reused_jobs(event) if proven(needs) else frozenset()
    counts = (
        f"Jobs verified by the {proving_run(needs, event)}: {len(proved)}. "
        f"Other jobs skipped: {len(skipped - proved)}."
        if proved
        else f"Jobs skipped: {len(skipped)}."
    )
    print(f"All required CI checks passed. Jobs run: {applicable}. {counts}")
    return 0


def main(environ: Mapping[str, str] = os.environ) -> int:
    needs = read_needs(environ["NEEDS"])
    # A skipped job reports success to a required check, so a draft's run must fail here.
    if environ.get("PULL_REQUEST_DRAFT") == "true":
        print("A draft pull request is not verified; mark it ready for review to run CI.")
        return 1
    if set(needs) != REQUIRED_JOBS:
        missing = ", ".join(sorted(REQUIRED_JOBS - needs.keys()))
        extra = ", ".join(sorted(needs.keys() - REQUIRED_JOBS))
        print(f"Unexpected CI job list. Missing: {missing or 'none'}. Extra: {extra or 'none'}.")
        return 1
    print(f"Judging CI jobs: {', '.join(sorted(needs))}.")
    return report_result(needs, environ.get("GITHUB_EVENT_NAME", ""), environ)


if __name__ == "__main__":
    raise SystemExit(main())
