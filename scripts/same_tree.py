import json
import os
import sys
from pathlib import Path


def positive_id(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("The run facts contain an invalid run or pull request ID")
    return value


def base_branch(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("The run facts contain no pull request base ref")
    return value


def checks_tree(run: dict[str, object]) -> bool:
    status = run["status"]
    if status == "completed":
        conclusion = run["conclusion"]
        if conclusion not in {
            "success",
            "action_required",
            "cancelled",
            "failure",
            "neutral",
            "skipped",
            "stale",
            "timed_out",
            "startup_failure",
        }:
            raise ValueError("A completed run has no recognized conclusion")
        return conclusion == "success"
    if status not in {"queued", "in_progress", "requested", "waiting", "pending"}:
        raise ValueError("An earlier run has no recognized status")
    return status in {"queued", "in_progress"}


def duplicate(path: Path) -> tuple[int, int] | None:
    facts = json.loads(path.read_text(encoding="utf-8"))
    if "error" in facts:
        raise ValueError("GitHub could not provide the run facts")
    current = facts["current"]
    current_pull = positive_id(current["number"])
    current_run = positive_id(current["run_id"])
    current_base = base_branch(current["base_ref"])
    runs = facts["runs"]
    if not isinstance(runs, list):
        raise ValueError("Earlier runs must be a list")
    matches: list[tuple[int, int]] = []
    for run in runs:
        run_id = positive_id(run["id"])
        if run_id >= current_run or not checks_tree(run):
            continue
        # GitHub drops a closed pull request from its runs, and a rerun would read the same.
        pulls = run.get("pulls")
        if pulls is not None and not isinstance(pulls, list):
            raise ValueError(f"The pull requests of run {run_id} must be a list")
        if pulls is None or len(pulls) != 1:
            continue
        pull = positive_id(pulls[0])
        if base_branch(run["base_ref"]) == current_base and pull != current_pull:
            matches.append((pull, run_id))
    return min(matches, key=lambda match: match[1], default=None)


def report_tree_check(message: str) -> None:
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as report:
            print(message, file=report)


def main(path: Path) -> int:
    try:
        match = duplicate(path)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(error, file=sys.stderr)
        report_tree_check(
            "Could not check earlier runs of this tree. Independent checks continue. "
            "The tree check failed. Use Re-run failed jobs to repeat the tree check and CI result."
        )
        return 1
    if match is None:
        return 0
    pull, run = match
    report_tree_check(
        f"Pull request #{pull} already checks this tree in CI run {run}. "
        "Re-run this run if that run is cancelled."
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print("duplicate=true", file=output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
