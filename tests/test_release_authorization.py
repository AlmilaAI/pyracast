import json
import runpy
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from deploy import release_authorization
from deploy.release_authorization import (
    PROOF_FILE,
    Authorized,
    Proof,
    RefusedError,
    Reuse,
    Superseded,
    UnprovenError,
    decide,
    merge_proof,
)
from tests.support.isolated_git import git as isolated_git

MAIN = "a" * 40
OLDER = "b" * 40
PARENT = "c" * 40
TREE = "d" * 40
HEAD = "e" * 40
OTHER = "f" * 40
REPOSITORY = "owner/pyracast"
FORK = "fork/pyracast"
WORKFLOW = 41
STARTED = "2026-11-21T05:00:00Z"
DEPLOYMENTS = "release-deployments.json"
UNFINISHED = "release-unfinished.json"
RELEASE_WORKFLOW = ".github/workflows/release.yml"
BEFORE_RUN = "2026-11-21T04:00:00Z"
AFTER_START = "2026-11-21T05:10:00Z"
SECOND_LATER = "2026-11-21T05:10:01Z"
RERUN_STARTED = "2026-11-21T05:20:00Z"
IMAGE_JOB = "Production images"
FIRST_ATTEMPT_STARTED = "2026-11-21T04:10:00Z"
UNBOUND_IMAGES = "Production images job of that attempt"
CLOSING_JOBS = ("Python coverage", "Web coverage")
INDEPENDENT_CHECKS = (
    "Static checks",
    "Browser scenarios",
    "Deployment checks",
    "Web production build",
    "Dependency audit",
)
TREE_CHECK = "Check each tree once"
SUITES = (*CLOSING_JOBS, "Scientific libraries", *INDEPENDENT_CHECKS)
IMAGE_BUILDS = {
    1: ("2026-11-21T04:11:00Z", "2026-11-21T04:18:00Z", "2026-11-21T04:19:00Z"),
    2: ("2026-11-21T05:01:00Z", "2026-11-21T05:08:00Z", "2026-11-21T05:09:00Z"),
}


def image_job(attempt: int, conclusion: str | None = "success", **changes: Any) -> dict[str, Any]:
    started, _, completed = IMAGE_BUILDS[attempt]
    job = {"name": IMAGE_JOB, "conclusion": conclusion}
    return job | {"started_at": started, "completed_at": completed} | changes


def run_jobs(image_attempt: int = 2) -> list[dict[str, Any]]:
    return [
        {"name": SUITES[0], "conclusion": "success"},
        image_job(image_attempt),
        {"name": "CI result", "conclusion": "success"},
        *({"name": name, "conclusion": "success"} for name in SUITES[1:]),
    ]


def facts(run_changes: dict[str, Any] | None = None, **changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "event": "workflow_run",
        "release_sha": MAIN,
        "on_main": True,
        "changed_since": [],
        "deployed": None,
        "repository": REPOSITORY,
        "workflow_id": WORKFLOW,
        "run": {
            "id": 7001,
            "run_attempt": 2,
            "workflow_id": WORKFLOW,
            "path": ".github/workflows/ci.yml",
            "repository": REPOSITORY,
            "head_repository": REPOSITORY,
            "event": "push",
            "head_branch": "main",
            "head_sha": MAIN,
            "status": "completed",
            "conclusion": "success",
            "created_at": STARTED,
            "run_started_at": STARTED,
            **(run_changes or {}),
        },
        "jobs": run_jobs(),
        "artifacts": [
            images(2, 91),
            {"id": 92, "name": "coverage-2", "expired": False, "head_sha": MAIN},
        ],
        "earlier_attempts": [{"attempt": 1, "run_started_at": FIRST_ATTEMPT_STARTED}],
        "deployments": [],
    }
    value.update(changes)
    return value


def authorized(**changes: Any) -> Authorized:
    value: dict[str, Any] = {
        "sha": MAIN,
        "ci_run_id": 7001,
        "ci_run_attempt": 2,
        "artifact_id": 91,
    }
    value.update(changes)
    return Authorized(**value)


@pytest.mark.parametrize("event", ["workflow_run", "workflow_dispatch"])
@pytest.mark.parametrize("run_event", ["push", "workflow_dispatch"])
def test_a_commit_of_main_with_a_passing_ci_result_is_authorized(
    event: str, run_event: str
) -> None:
    assert decide(facts({"event": run_event}, event=event)) == authorized()


def test_a_commit_that_production_already_contains_is_superseded_before_its_images_are_read() -> (
    None
):
    decision = decide(facts(deployed=OTHER, artifacts=[]))

    assert decision == Superseded(
        f"{MAIN} is contained in {OTHER}, which already reached production."
    )


@pytest.mark.parametrize("on_main", [False, None])
def test_a_commit_that_is_not_on_main_is_refused(on_main: bool | None) -> None:
    with pytest.raises(RefusedError, match="is not a commit of main"):
        decide(facts(on_main=on_main))


def test_a_commit_older_than_a_release_workflow_change_is_left_to_a_newer_release() -> None:
    decision = decide(facts(changed_since=["docs/a.md", RELEASE_WORKFLOW]))

    assert isinstance(decision, Superseded)
    assert "The Release workflow changed after" in decision.reason
    with pytest.raises(RefusedError, match="Git could not compare"):
        decide(facts(changed_since=None))


@pytest.mark.parametrize(
    ("run", "changes"),
    [
        ({}, {"run": None}),
        ({"head_sha": OLDER}, {}),
        ({"workflow_id": 42}, {}),
        ({"path": ".github/workflows/release.yml"}, {}),
        ({"repository": "fork/pyracast"}, {}),
        ({"head_repository": "fork/pyracast"}, {}),
        ({"head_repository": None}, {}),
        ({"event": "pull_request"}, {}),
        ({"event": "schedule"}, {}),
        ({"head_branch": "feature"}, {}),
        ({"status": "in_progress"}, {}),
        ({"conclusion": "failure"}, {}),
        ({"conclusion": "cancelled"}, {}),
        ({"conclusion": None}, {}),
    ],
)
def test_a_run_that_is_not_successful_repository_ci_on_main_is_refused(
    run: dict[str, Any], changes: dict[str, Any]
) -> None:
    with pytest.raises(RefusedError, match="successful repository CI"):
        decide(facts(run, **changes))


@pytest.mark.parametrize(
    "jobs",
    [
        [],
        [{"name": "Python coverage", "conclusion": "success"}],
        [{"name": "CI result", "conclusion": "failure"}],
        [{"name": "CI result", "conclusion": "skipped"}],
        [
            {"name": "CI result", "conclusion": "success"},
            {"name": "CI result", "conclusion": "failure"},
        ],
    ],
)
def test_only_a_single_passing_ci_result_job_authorizes(jobs: list[dict[str, str]]) -> None:
    with pytest.raises(RefusedError, match="CI result"):
        decide(facts(jobs=jobs))


def images(attempt: int, artifact: int = 91, **changes: Any) -> dict[str, Any]:
    name = f"release-images-{MAIN}-{attempt}"
    uploaded = IMAGE_BUILDS[attempt][1] if attempt in IMAGE_BUILDS else None
    return {
        "id": artifact,
        "name": name,
        "expired": False,
        "head_sha": MAIN,
        "created_at": uploaded,
        **changes,
    }


def test_a_partial_rerun_releases_the_images_of_the_attempt_that_built_them() -> None:
    kept = facts(artifacts=[images(1, 90)], jobs=run_jobs(image_attempt=1))

    assert decide(kept) == authorized(ci_run_attempt=1, artifact_id=90)


def test_images_rebuilt_in_a_later_attempt_replace_the_earlier_ones() -> None:
    assert decide(facts(artifacts=[images(1, 91), images(2, 90)])) == authorized(artifact_id=90)


def test_a_later_ci_attempt_leaves_the_images_of_the_authorizing_attempt_in_place() -> None:
    artifacts = [images(1, 90), images(2, 91)]
    first = facts(
        {"run_attempt": 1, "run_started_at": FIRST_ATTEMPT_STARTED},
        artifacts=artifacts,
        jobs=run_jobs(image_attempt=1),
    )

    assert decide(first) == authorized(ci_run_attempt=1, artifact_id=90)


@pytest.mark.parametrize(
    ("artifact", "jobs"),
    [
        (images(2, created_at=IMAGE_BUILDS[1][1]), run_jobs(image_attempt=1)),
        (images(2, created_at=IMAGE_BUILDS[1][1]), run_jobs()),
        (images(2, created_at="2026-11-21T05:30:00Z"), run_jobs(image_attempt=1)),
        (images(2, created_at="2026-11-21T05:00:59Z"), run_jobs()),
        (images(2, created_at="2026-11-21T05:09:01Z"), run_jobs()),
        (images(2, created_at=None), run_jobs()),
        (images(2), [*run_jobs()[:1], image_job(2, completed_at=None), *run_jobs()[2:]]),
    ],
    ids=[
        "named for a re-run but uploaded while the kept image job ran",
        "uploaded in an earlier attempt",
        "uploaded after the kept image job ended",
        "uploaded before the image job started",
        "uploaded after the image job ended",
        "no upload time",
        "image job without an end",
    ],
)
def test_only_images_uploaded_while_the_image_job_of_their_attempt_ran_are_released(
    artifact: dict[str, Any], jobs: list[dict[str, Any]]
) -> None:
    with pytest.raises(RefusedError, match=UNBOUND_IMAGES):
        decide(facts(artifacts=[images(1, 90), artifact], jobs=jobs))


def test_kept_images_need_the_start_of_the_attempt_their_name_carries() -> None:
    kept = facts(artifacts=[images(1, 90)], jobs=run_jobs(image_attempt=1), earlier_attempts=[])

    with pytest.raises(RefusedError, match=UNBOUND_IMAGES):
        decide(kept)


def test_images_uploaded_at_the_first_or_last_second_of_the_image_job_are_released() -> None:
    started, _, completed = IMAGE_BUILDS[2]
    for at in (started, completed):
        assert decide(facts(artifacts=[images(2, created_at=at)])) == authorized()


def test_images_named_for_an_earlier_attempt_but_created_in_the_rebuilt_image_job_are_refused() -> (
    None
):
    renamed = images(1, 90, created_at=IMAGE_BUILDS[2][1])

    with pytest.raises(RefusedError, match=UNBOUND_IMAGES):
        decide(facts(artifacts=[renamed], jobs=run_jobs()))


def without(value: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: item for name, item in value.items() if name != key}


def absent_image_facts() -> list[dict[str, Any]]:
    kept_without_start = facts(
        artifacts=[images(1, 90)],
        jobs=run_jobs(image_attempt=1),
        earlier_attempts=[{"attempt": 1}],
    )
    run_without_start = facts()
    run_without_start["run"] = without(run_without_start["run"], "run_started_at")
    return [
        facts(artifacts=[without(images(2), "created_at")]),
        facts(jobs=[*run_jobs()[:1], without(image_job(2), "started_at"), *run_jobs()[2:]]),
        facts(jobs=[*run_jobs()[:1], without(image_job(2), "completed_at"), *run_jobs()[2:]]),
        kept_without_start,
        run_without_start,
    ]


ABSENT_IMAGE_FACTS = [
    "no creation time",
    "no image job start",
    "no image job end",
    "no start of the earlier attempt",
    "no start of the run's attempt",
]


@pytest.mark.parametrize("value", absent_image_facts(), ids=ABSENT_IMAGE_FACTS)
def test_a_whole_run_whose_image_binding_lacks_a_time_is_refused_and_says_why(
    tmp_path: Path, repository: Path, value: dict[str, Any]
) -> None:
    head = commit(repository, "src/a.py")
    status, outputs, summary = run_main(tmp_path, for_commit(value, head), repository)

    assert (status, outputs) == (1, {"authorized": "false"})
    assert summary.startswith("Refused: The image artifact of attempt")


def test_a_release_rerun_after_its_cleanup_finds_no_earlier_build_to_deploy() -> None:
    artifacts = [images(1, 90), images(2, 91), {**images(1, 89), "name": "coverage-1"}]
    released = decide(facts(artifacts=artifacts))
    assert isinstance(released, Authorized)

    removed = release_authorization.cleanup_order(artifacts, released.sha, released.ci_run_attempt)
    remaining = [artifact for artifact in artifacts if artifact["id"] not in removed]

    with pytest.raises(RefusedError, match="Run CI again"):
        decide(facts(artifacts=remaining))
    assert remaining == [artifacts[2]]


def test_the_cleanup_keeps_later_attempts_and_other_commits_and_removes_the_selected_last() -> None:
    artifacts = [
        images(2, 91),
        images(3, 93),
        images(1, 90),
        images(1, 88, expired=True),
        {**images(1, 87), "name": f"release-images-{OLDER}-1"},
    ]

    assert release_authorization.cleanup_order(artifacts, MAIN, 2) == [90, 91]


@pytest.mark.parametrize(
    "artifacts",
    [
        [],
        [images(2, expired=True)],
        [images(2, expired=None)],
        [images(2, 0)],
        [images(2, id=True)],
        [images(2, id="91")],
        [images(1, 90), images(2, expired=True)],
        [images(2, head_sha=OLDER)],
        [images(1, 90), images(2, head_sha=OLDER)],
        [images(2), images(2, 93)],
        [images(3)],
        [{**images(2), "name": f"release-images-{OLDER}-2"}],
        [{**images(2), "name": f"release-images-{MAIN}-0"}],
    ],
)
def test_the_newest_image_build_must_be_one_unexpired_artifact_of_the_commit(
    artifacts: list[dict[str, Any]],
) -> None:
    with pytest.raises(RefusedError, match="unexpired image artifact"):
        decide(facts(artifacts=artifacts))


@pytest.mark.parametrize("main", ["", "A" * 40, "a" * 39, None])
def test_an_unreadable_commit_is_refused(main: str | None) -> None:
    with pytest.raises(RefusedError, match="Unreadable commit"):
        decide(facts({"head_sha": main}, release_sha=main))


def deployment(state: str = "success", **changes: Any) -> dict[str, Any]:
    status = {"id": 301, "state": state, "created_at": AFTER_START}
    return {"sha": MAIN, "created_at": AFTER_START, "statuses": [status], **changes}


def statuses(*listed: tuple[int, str, str]) -> list[dict[str, Any]]:
    return [{"id": id_, "state": state, "created_at": at} for id_, state, at in listed]


@pytest.mark.parametrize(
    ("listed", "released"),
    [
        (statuses((10, "in_progress", AFTER_START), (11, "failure", AFTER_START)), False),
        (statuses((11, "failure", AFTER_START), (10, "in_progress", AFTER_START)), False),
        (statuses((10, "in_progress", AFTER_START), (11, "success", AFTER_START)), True),
        (statuses((11, "success", AFTER_START), (10, "in_progress", AFTER_START)), True),
        (statuses((12, "in_progress", AFTER_START), (5, "success", SECOND_LATER)), True),
        (statuses((5, "success", SECOND_LATER), (12, "failure", AFTER_START)), True),
        (statuses((5, "success", AFTER_START), (4, "failure", SECOND_LATER)), False),
    ],
)
def test_the_newest_deployment_status_is_chosen_by_time_then_by_id(
    tmp_path: Path, listed: list[dict[str, Any]], released: bool
) -> None:
    _, outputs, _ = current_after(tmp_path, [deployment(statuses=listed)])

    assert outputs["current"] == ("false" if released else "true")


SONAR = "Sonar quality gate"
MERGE_PROOF = "Proof from merge queue run"
TREE_STOP = "Stop on tree check"
RETIRED_STOPS = (
    "Stop on deployment",
    "Stop on web build",
    "Stop on audit",
    "Stop on Python tests",
    "Stop on web tests",
    "Stop on scientific",
    "Stop on Python coverage",
    "Stop on web coverage",
)
QUEUE_RUN_CREATED = "2026-11-21T04:30:00Z"
QUEUE_JOBS_ENDED = "2026-11-21T04:50:00Z"
LANDED = "2026-11-21T04:52:00Z"
QUEUE_BRANCH = f"gh-readonly-queue/main/pr-82-{PARENT}"
LANDING = 7001
PROVING_JOBS = (
    IMAGE_JOB,
    *SUITES,
    SONAR,
    "CI result",
)
PRODUCT_PATHS = ["src/pyracast/views.py", "docs/DEPLOYMENT.md"]
QUEUE_IMAGES = images(1, 61, created_at=QUEUE_JOBS_ENDED)
NO_QUEUE_RUN = f"No merge queue run of this repository tested {MAIN}"


PULL_REQUEST = 82
PULL_RUN_CREATED = "2026-11-21T04:00:00Z"
PULL_JOBS_STARTED = "2026-11-21T04:01:00Z"
PULL_JOBS_ENDED = "2026-11-21T04:20:00Z"
PART = "(part ${{ matrix.part }})"
SHIPPED_SKIPPED = f"Shipped web tests {PART}"
REUSED_SUITES = (*SUITES, f"Python tests {PART}", f"Web tests {PART}")


def pull_artifact(artifact: int, name: str, **changes: Any) -> dict[str, Any]:
    value = {"id": artifact, "name": name, "expired": False, "head_sha": HEAD}
    return value | {"created_at": "2026-11-21T04:10:00Z"} | changes


def pull_jobs(**conclusions: str) -> list[dict[str, Any]]:
    names = dict.fromkeys((*PROVING_JOBS, TREE_CHECK), "success") | dict.fromkeys(
        (MERGE_PROOF, SHIPPED_SKIPPED, TREE_STOP), "skipped"
    )
    return [
        {
            "name": name,
            "conclusion": conclusion,
            "started_at": PULL_JOBS_STARTED,
            "completed_at": PULL_JOBS_ENDED,
        }
        for name, conclusion in (names | conclusions).items()
    ]


def pull_run(
    run_id: int = 5001,
    jobs: list[dict[str, Any]] | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    **changes: Any,
) -> dict[str, Any]:
    reports = [
        pull_artifact(51, f"ci-tree-{TREE}"),
        pull_artifact(52, "coverage"),
        pull_artifact(53, "web-coverage"),
    ]
    return {
        "run": {
            "id": run_id,
            "run_attempt": 1,
            "workflow_id": WORKFLOW,
            "path": ".github/workflows/ci.yml",
            "repository": REPOSITORY,
            "head_repository": REPOSITORY,
            "event": "pull_request",
            "head_branch": "pr/change",
            "head_sha": HEAD,
            "status": "completed",
            "conclusion": "success",
            "created_at": PULL_RUN_CREATED,
            "run_started_at": PULL_RUN_CREATED,
            "pulls": [PULL_REQUEST],
            **changes,
        },
        "jobs": pull_jobs() if jobs is None else jobs,
        "artifacts": reports if artifacts is None else artifacts,
        "earlier_attempts": [],
    }


def queued_pull(*runs: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "number": PULL_REQUEST,
        "head_sha": HEAD,
        "base_ref": "main",
        "head_repository": REPOSITORY,
        "merged": False,
        "runs": list(runs or (pull_run(),)),
        **changes,
    }


def queue_job(name: str, conclusion: str | None = "success", **changes: Any) -> dict[str, Any]:
    job = {
        "name": name,
        "conclusion": conclusion,
        "started_at": QUEUE_RUN_CREATED,
        "completed_at": QUEUE_JOBS_ENDED,
    }
    return job | changes


def queue_jobs() -> list[dict[str, Any]]:
    return [
        *(queue_job(name) for name in PROVING_JOBS),
        queue_job(TREE_CHECK, "skipped"),
        queue_job(MERGE_PROOF, "skipped"),
    ]


def jobs_with(name: str, conclusion: str | None) -> list[dict[str, Any]]:
    return [
        job | {"conclusion": conclusion} if job["name"] == name else job for job in queue_jobs()
    ]


def queue_run(
    run_id: int = 6001, jobs: list[dict[str, Any]] | None = None, **changes: Any
) -> dict[str, Any]:
    return {
        "run": {
            "id": run_id,
            "run_attempt": 1,
            "workflow_id": WORKFLOW,
            "path": ".github/workflows/ci.yml",
            "repository": REPOSITORY,
            "head_repository": REPOSITORY,
            "event": "merge_group",
            "head_branch": QUEUE_BRANCH,
            "head_sha": MAIN,
            "status": "completed",
            "conclusion": "success",
            "created_at": QUEUE_RUN_CREATED,
            "run_started_at": QUEUE_RUN_CREATED,
            **changes,
        },
        "jobs": queue_jobs() if jobs is None else jobs,
        "artifacts": [QUEUE_IMAGES],
        "earlier_attempts": [],
        "pull_request": queued_pull(),
    }


def main_run(run_id: int, sha: str) -> dict[str, Any]:
    return {"id": run_id, "head_sha": sha, "created_at": BEFORE_RUN}


def queue_facts(*, runs: list[dict[str, Any]] | None = None, **changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "sha": MAIN,
        "repository": REPOSITORY,
        "workflow_id": WORKFLOW,
        "sonar_enabled": True,
        "landings": [{"id": LANDING, "created_at": LANDED}],
        "main_runs": [main_run(5990, PARENT)],
        "runs": [queue_run()] if runs is None else runs,
    }
    value.update(changes)
    return value


def unproven(facts: object, reason: str, paths: list[str] | None = PRODUCT_PATHS) -> None:
    with pytest.raises(UnprovenError) as refused:
        merge_proof(facts, paths, MAIN)

    assert str(refused.value) == reason


def test_main_is_proven_by_the_merge_queue_run_of_this_exact_commit() -> None:
    assert merge_proof(queue_facts(), PRODUCT_PATHS, MAIN) == Proof(6001)


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        pytest.param(queue_facts(), None, id="its own merge queue run"),
        pytest.param(
            queue_facts(runs=[queue_run(head_sha=OTHER)]), NO_QUEUE_RUN, id="another commit"
        ),
        pytest.param(
            queue_facts(runs=[queue_run(event="pull_request", head_branch="feature")]),
            NO_QUEUE_RUN,
            id="a pull request run",
        ),
        pytest.param(
            queue_facts(runs=[queue_run(event="push", head_branch="main")]),
            NO_QUEUE_RUN,
            id="a push run",
        ),
        pytest.param(
            queue_facts(runs=[queue_run(event="push")]), NO_QUEUE_RUN, id="a push to a queue ref"
        ),
        pytest.param(
            queue_facts(runs=[queue_run(head_branch=f"gh-readonly-queue/release/pr-82-{PARENT}")]),
            NO_QUEUE_RUN,
            id="the queue of another branch",
        ),
        pytest.param(
            queue_facts(runs=[queue_run(head_branch="feature")]),
            NO_QUEUE_RUN,
            id="a merge group event outside the queue",
        ),
        pytest.param(
            queue_facts(runs=[queue_run(repository=FORK)]), NO_QUEUE_RUN, id="another repository"
        ),
        pytest.param(
            queue_facts(runs=[queue_run(head_repository=FORK)]), NO_QUEUE_RUN, id="a fork"
        ),
        pytest.param(
            queue_facts(runs=[queue_run(path=".github/workflows/image-rescan.yml")]),
            NO_QUEUE_RUN,
            id="another workflow path",
        ),
        pytest.param(
            queue_facts(runs=[queue_run(workflow_id=42)]), NO_QUEUE_RUN, id="another workflow"
        ),
        pytest.param(
            queue_facts(runs=[queue_run(created_at="2026-11-21T04:52:01Z")]),
            NO_QUEUE_RUN,
            id="a run created after the landing",
        ),
        pytest.param(
            queue_facts(
                runs=[queue_run(created_at="2026-11-21T04:53:00Z")],
                landings=[
                    {"id": 7005, "created_at": "2026-11-21T05:30:00Z"},
                    {"id": LANDING, "created_at": LANDED},
                ],
            ),
            NO_QUEUE_RUN,
            id="a run created after the first push run of the commit",
        ),
        pytest.param(queue_facts(runs=[]), NO_QUEUE_RUN, id="no run"),
        pytest.param(queue_facts(landings=[]), f"{MAIN} has no push run of main", id="no landing"),
    ],
)
def test_a_merge_queue_run_proves_only_its_own_commit_of_main(
    facts: dict[str, Any], reason: str | None
) -> None:
    if reason is None:
        assert merge_proof(facts, PRODUCT_PATHS, MAIN) == Proof(6001)
    else:
        unproven(facts, reason)


def partial_rerun_jobs(completed: str) -> list[dict[str, Any]]:
    kept = {"started_at": QUEUE_RUN_CREATED, "completed_at": "2026-11-21T04:35:00Z"}
    rerun = {"started_at": "2026-11-21T04:41:00Z", "completed_at": completed}
    return [job | (rerun if job["name"] == "Static checks" else kept) for job in queue_jobs()]


@pytest.mark.parametrize(
    ("runs", "result"),
    [
        pytest.param(
            [
                queue_run(),
                queue_run(6002, jobs_with("Static checks", "failure"), conclusion="failure"),
            ],
            "Merge queue run 6002 did not pass every job",
            id="the newest failed",
        ),
        pytest.param(
            [queue_run(6002), queue_run(jobs=jobs_with("Static checks", "failure"))],
            6002,
            id="the newest passed",
        ),
        pytest.param(
            [queue_run(6002, status="in_progress", conclusion=None), queue_run()],
            "Merge queue run 6002 did not pass every job",
            id="the newest still runs",
        ),
        pytest.param(
            [
                queue_run(
                    jobs=partial_rerun_jobs(QUEUE_JOBS_ENDED),
                    run_attempt=2,
                    run_started_at="2026-11-21T04:40:00Z",
                )
            ],
            "Merge queue run 6001 was run again",
            id="a partial re-run that kept passed jobs",
        ),
        pytest.param(
            [
                queue_run(
                    6002,
                    partial_rerun_jobs("2026-11-21T04:52:01Z"),
                    run_attempt=2,
                    run_started_at="2026-11-21T04:40:00Z",
                )
            ],
            f"Merge queue run 6002 was not complete when main reached {MAIN}",
            id="a re-run that passed after the landing",
        ),
    ],
)
def test_the_newest_merge_queue_run_of_the_commit_is_judged(
    runs: list[dict[str, Any]], result: int | str
) -> None:
    if isinstance(result, int):
        assert merge_proof(queue_facts(runs=runs), PRODUCT_PATHS, MAIN) == Proof(result)
    else:
        unproven(queue_facts(runs=runs), result)


QUEUE_RUN_FAILED = "Merge queue run 6001 did not pass every job"


@pytest.mark.parametrize(
    ("jobs", "sonar_enabled", "proven"),
    [
        pytest.param(jobs_with(SONAR, "skipped"), True, False, id="sonar skipped while on"),
        pytest.param(jobs_with(SONAR, "skipped"), False, True, id="sonar skipped while off"),
        pytest.param(jobs_with(SONAR, "skipped"), "false", False, id="sonar state unreadable"),
        pytest.param(jobs_with(SONAR, "skipped"), None, False, id="sonar state unknown"),
        pytest.param(jobs_with(SONAR, "failure"), False, False, id="sonar failed while off"),
        pytest.param(jobs_with(TREE_CHECK, "failure"), True, False, id="tree check failed"),
        pytest.param(jobs_with(TREE_CHECK, "success"), True, True, id="tree check passed"),
        pytest.param(jobs_with(MERGE_PROOF, "failure"), True, False, id="first job failed"),
    ],
)
def test_a_merge_queue_run_passes_sonar_while_sonar_is_on(
    jobs: list[dict[str, Any]], sonar_enabled: object, proven: bool
) -> None:
    facts = queue_facts(runs=[queue_run(jobs=jobs)], sonar_enabled=sonar_enabled)

    if proven:
        assert merge_proof(facts, PRODUCT_PATHS, MAIN) == Proof(6001)
    else:
        unproven(facts, QUEUE_RUN_FAILED)


@pytest.mark.parametrize(
    ("jobs", "proven"),
    [
        *(
            pytest.param(jobs_with(name, "skipped"), False, id=f"{name} skipped")
            for name in (IMAGE_JOB, "CI result")
        ),
        *(
            pytest.param(jobs_with(name, "cancelled"), False, id=f"{name} cancelled")
            for name in PROVING_JOBS
        ),
        pytest.param([*queue_jobs(), queue_job(TREE_STOP, "skipped")], True, id="idle stop job"),
        *(
            pytest.param([*queue_jobs(), queue_job(TREE_STOP, conclusion)], False, id=conclusion)
            for conclusion in ("failure", "cancelled")
        ),
        *(
            pytest.param([*queue_jobs(), queue_job(name, "skipped")], False, id=name)
            for name in (*RETIRED_STOPS, "Stop the pull request run")
        ),
        pytest.param(
            [*queue_jobs(), queue_job("Web tests (part 1)", "failure")], False, id="a failed part"
        ),
    ],
)
def test_a_merge_queue_run_may_skip_only_the_push_job_the_tree_check_and_an_idle_stop(
    jobs: list[dict[str, Any]], proven: bool
) -> None:
    facts = queue_facts(runs=[queue_run(jobs=jobs)], sonar_enabled=False)

    if proven:
        assert merge_proof(facts, PRODUCT_PATHS, MAIN) == Proof(6001)
    else:
        unproven(facts, QUEUE_RUN_FAILED)


@pytest.mark.parametrize("name", [*PROVING_JOBS, TREE_CHECK])
@pytest.mark.parametrize("count", [0, 2])
def test_a_merge_queue_run_must_report_each_proving_job_once(name: str, count: int) -> None:
    jobs = [job for job in queue_jobs() if job["name"] != name]
    jobs.extend(queue_job(name) for _ in range(count))

    unproven(queue_facts(runs=[queue_run(jobs=jobs)]), QUEUE_RUN_FAILED)


def created_before_the_landing(age: str) -> dict[str, Any]:
    jobs = [job | {"started_at": age, "completed_at": age} for job in queue_jobs()]
    return queue_facts(runs=[queue_run(jobs=jobs, created_at=age, run_started_at=age)])


@pytest.mark.parametrize(
    ("created", "reason"),
    [
        pytest.param(LANDED, None, id="0"),
        pytest.param("2026-11-20T04:52:00Z", None, id="24 h"),
        pytest.param(
            "2026-11-20T04:51:59Z",
            f"Main reached {MAIN} more than 24 hours after merge queue run 6001 was created",
            id="24 h + 1 s",
        ),
        pytest.param("2026-11-21T04:52:01Z", NO_QUEUE_RUN, id="-1 s"),
    ],
)
def test_only_a_merge_queue_run_of_the_day_before_the_landing_proves_it(
    created: str, reason: str | None
) -> None:
    facts = created_before_the_landing(created)

    if reason is None:
        assert merge_proof(facts, PRODUCT_PATHS, MAIN) == Proof(6001)
    else:
        unproven(facts, reason)


PIPELINE_PATHS = [
    ".github/workflows/ci.yml",
    ".github/workflows/release.yml",
    ".github/actions/setup/action.yml",
    ".github/dependabot.yml",
    "deploy/release_authorization.py",
    "deploy/compose.yaml",
    "infra/terraform/main.tf",
    "infra/terraform/.terraform.lock.hcl",
    "scripts/ci_result.py",
    "scripts/check.py",
    "scripts/check_scientific.py",
    "scripts/npm_audit.py",
    "scripts/start_postgres.py",
    "sonar-project.properties",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    "Dockerfile",
    ".dockerignore",
    ".gitattributes",
    ".gitignore",
    ".editorconfig",
    "web/package.json",
    "web/package-lock.json",
    "web/Dockerfile",
    "web/.dockerignore",
    "web/.gitignore",
    "web/.prettierignore",
    "web/coverage-floor.json",
    "web/audit-exceptions.json",
    "web/eslint.config.mjs",
    "web/tsconfig.json",
    "web/playwright.config.ts",
    "web/playwright.integration.config.ts",
    "web/testing/run-coverage.mjs",
    "web/testing/coverage-floor.ts",
    "web/eslint/design-tokens.mjs",
    "web/tests/support/server.ts",
]
PRODUCT_AND_DOCUMENT_PATHS = [
    "src/pyracast/views.py",
    "tests/test_release_authorization.py",
    "tests/conftest.py",
    "web/src/app/page.tsx",
    "web/tests/workspace.spec.ts",
    "web/next.config.ts",
    "web/messages/en/core.json",
    "web/bundle-budget.json",
    "docs/DEPLOYMENT.md",
    "README.md",
    "deployment/notes.md",
    "scripts.md",
    "web/package.json.md",
    "src/pyproject.toml",
]


@pytest.mark.parametrize(
    ("path", "pipeline"),
    [
        *((path, True) for path in PIPELINE_PATHS),
        *((path, False) for path in PRODUCT_AND_DOCUMENT_PATHS),
    ],
)
def test_every_pipeline_path_is_a_pipeline_change(path: str, pipeline: bool) -> None:
    assert release_authorization.changes_pipeline(path) is pipeline


@pytest.mark.parametrize("path", PIPELINE_PATHS)
def test_a_landing_that_gained_any_pipeline_path_is_never_proven(path: str) -> None:
    unproven(
        queue_facts(),
        f"Main gained a pipeline change from {PARENT} to {MAIN} ({path})",
        ["src/pyracast/views.py", path],
    )


@pytest.mark.parametrize("path", PRODUCT_AND_DOCUMENT_PATHS)
def test_a_landing_of_product_tests_and_documents_is_proven(path: str) -> None:
    assert merge_proof(queue_facts(), [path], MAIN) == Proof(6001)


@pytest.mark.parametrize(
    ("paths", "reason"),
    [
        (
            ["src/pyracast/views.py", "deploy/compose.yaml", ".github/workflows/ci.yml"],
            f"Main gained a pipeline change from {PARENT} to {MAIN} (deploy/compose.yaml)",
        ),
        (None, f"Git could not read what main gained from {PARENT} to {MAIN}"),
    ],
)
def test_a_landing_that_gained_a_pipeline_change_or_cannot_be_read_is_never_proven(
    paths: list[str] | None, reason: str
) -> None:
    unproven(queue_facts(), reason, paths)


@pytest.mark.parametrize(
    "main_runs",
    [
        [],
        [main_run(LANDING, PARENT)],
        [main_run(7002, PARENT)],
    ],
    ids=["none", "the landing itself", "a later run"],
)
def test_the_pipeline_base_is_a_successful_run_of_main_before_the_landing(
    main_runs: list[dict[str, Any]],
) -> None:
    unproven(
        queue_facts(main_runs=main_runs),
        f"No successful CI run of main precedes the landing of {MAIN}",
    )


def test_the_newest_successful_run_of_main_before_the_landing_is_the_pipeline_base() -> None:
    main_runs = [
        main_run(6990, OLDER),
        main_run(6995, PARENT),
        main_run(6980, HEAD),
        main_run(7003, OTHER),
    ]

    unproven(
        queue_facts(main_runs=main_runs),
        f"Main gained a pipeline change from {PARENT} to {MAIN} (deploy/x.sh)",
        ["deploy/x.sh"],
    )


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (queue_facts(sha=OTHER), f"The merge queue facts name {OTHER}, not {MAIN}"),
        (
            {"error": "Request timed out"},
            "The merge queue facts are unavailable: Request timed out",
        ),
        (None, "The merge queue facts are unavailable: None"),
        ([], "The merge queue facts are unavailable: None"),
        ({**queue_facts(), "runs": "unreadable"}, "The merge queue facts are malformed ("),
        (without(queue_facts(), "landings"), "The merge queue facts are malformed ("),
        (without(queue_facts(), "main_runs"), "The merge queue facts are malformed ("),
        (without(queue_facts(), "sha"), "The merge queue facts are malformed ("),
        (queue_facts(runs=[queue_run(id="first")]), "The merge queue facts are malformed ("),
        (
            queue_facts(runs=[queue_run(created_at="today")]),
            "The merge queue facts are malformed (",
        ),
        (
            queue_facts(landings=[{"id": LANDING, "created_at": None}]),
            "The merge queue facts are malformed (",
        ),
        (
            queue_facts(runs=[queue_run(jobs=[{"conclusion": "success"}])]),
            "The merge queue facts are malformed (",
        ),
        (
            queue_facts(
                runs=[
                    queue_run(
                        jobs=[
                            *queue_jobs()[:-1],
                            queue_job(MERGE_PROOF, "skipped", completed_at=None),
                        ]
                    )
                ]
            ),
            "The merge queue facts are malformed (",
        ),
    ],
)
def test_an_api_failure_or_malformed_facts_are_no_proof(value: object, reason: str) -> None:
    with pytest.raises(UnprovenError) as refused:
        merge_proof(value, PRODUCT_PATHS, MAIN)

    assert str(refused.value).startswith(reason), refused.value


def skipped_suites(**changes: str | None) -> list[dict[str, Any]]:
    conclusions = dict.fromkeys((IMAGE_JOB, *SUITES), "skipped") | changes
    return [
        {"name": "CI result", "conclusion": "success"},
        *({"name": name, "conclusion": conclusion} for name, conclusion in conclusions.items()),
    ]


def proven_run(proof: object = None, **changes: Any) -> dict[str, Any]:
    value = facts(**({"jobs": skipped_suites(), "artifacts": []} | changes))
    value["proof"] = queue_facts() if proof is None else proof
    value.setdefault("landed", list(PRODUCT_PATHS))
    return value


RELEASED_FROM_THE_QUEUE = authorized(
    ci_run_id=6001,
    ci_run_attempt=1,
    artifact_id=61,
    proof=Proof(6001),
)


def test_main_releases_the_images_of_the_merge_queue_run_that_proved_its_skipped_jobs() -> None:
    assert decide(proven_run()) == RELEASED_FROM_THE_QUEUE


def test_main_never_releases_the_images_of_a_rerun_merge_queue_run() -> None:
    kept = queue_run(
        jobs=partial_rerun_jobs(QUEUE_JOBS_ENDED),
        run_attempt=2,
        run_started_at="2026-11-21T04:40:00Z",
    ) | {
        "artifacts": [images(1, 61, created_at="2026-11-21T04:34:00Z")],
        "earlier_attempts": [{"attempt": 1, "run_started_at": QUEUE_RUN_CREATED}],
    }

    with pytest.raises(RefusedError, match="Merge queue run 6001 was run again"):
        decide(proven_run(proof=queue_facts(runs=[kept])))


UNUSABLE_QUEUE_IMAGES = [
    pytest.param([], "Run CI again", id="removed after their release"),
    pytest.param([QUEUE_IMAGES | {"expired": True}], "Run CI again", id="expired"),
    pytest.param([QUEUE_IMAGES | {"head_sha": OTHER}], "Run CI again", id="another commit"),
    pytest.param(
        [QUEUE_IMAGES | {"name": f"release-images-{OTHER}-1"}],
        "Run CI again",
        id="named for another commit",
    ),
    pytest.param(
        [QUEUE_IMAGES | {"created_at": "2026-11-21T04:51:00Z"}],
        UNBOUND_IMAGES,
        id="uploaded outside the image job",
    ),
]


@pytest.mark.parametrize(("artifacts", "reason"), UNUSABLE_QUEUE_IMAGES)
def test_main_never_releases_unusable_images_of_its_merge_queue_run(
    artifacts: list[dict[str, Any]], reason: str
) -> None:
    run = queue_run() | {"artifacts": artifacts}

    with pytest.raises(RefusedError, match=reason):
        decide(proven_run(proof=queue_facts(runs=[run])))


@pytest.mark.parametrize("extra", CLOSING_JOBS)
def test_a_skipped_coverage_job_must_appear_once_in_the_jobs_api(extra: str) -> None:
    jobs = [*skipped_suites(), {"name": extra, "conclusion": "skipped"}]

    with pytest.raises(RefusedError, match="did not end each of"):
        decide(proven_run(jobs=jobs))


def test_a_manually_dispatched_ci_run_must_run_every_suite() -> None:
    with pytest.raises(RefusedError, match="Only a push to main may skip"):
        decide(proven_run(run_changes={"event": "workflow_dispatch"}))


@pytest.mark.parametrize("name", INDEPENDENT_CHECKS)
def test_a_manually_dispatched_ci_run_cannot_skip_an_independent_check(name: str) -> None:
    jobs = run_jobs()
    next(job for job in jobs if job["name"] == name)["conclusion"] = "skipped"

    with pytest.raises(RefusedError, match="Only a push to main may skip"):
        decide(proven_run(jobs=jobs, run_changes={"event": "workflow_dispatch"}))


def test_a_run_of_main_that_ran_every_suite_needs_no_proof() -> None:
    value = facts(proof={"error": "Request timed out"}, landed=None)

    assert decide(value) == authorized()


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (
            proven_run(proof={"error": "Request timed out"}),
            "The merge queue facts are unavailable: Request timed out",
        ),
        (proven_run(proof=queue_facts(runs=[])), NO_QUEUE_RUN),
        (
            proven_run(landed=["deploy/x.sh"]),
            f"Main gained a pipeline change from {PARENT} to {MAIN} (deploy/x.sh)",
        ),
        (proven_run(landed=None), f"Git could not read what main gained from {PARENT} to {MAIN}"),
        (
            proven_run(proof=queue_facts(sha=OLDER)),
            f"The merge queue facts name {OLDER}, not {MAIN}",
        ),
        (
            proven_run(
                proof=queue_facts(landings=[{"id": LANDING, "created_at": "2026-11-23T00:00:00Z"}])
            ),
            f"Main reached {MAIN} more than 24 hours after merge queue run 6001 was created",
        ),
    ],
)
def test_a_run_of_main_that_skipped_suites_without_a_proof_is_refused(
    value: dict[str, Any], reason: str
) -> None:
    with pytest.raises(RefusedError) as refused:
        decide(value)

    assert (
        str(refused.value) == f"CI run 7001 skipped jobs that no merge queue run proved: {reason}"
    )


def test_one_skipped_suite_also_needs_the_proof() -> None:
    one = proven_run(jobs=skipped_suites(**dict.fromkeys(SUITES[1:], "success")))

    assert decide(one) == RELEASED_FROM_THE_QUEUE
    one["proof"] = None
    with pytest.raises(RefusedError, match="no merge queue run proved"):
        decide(one)


@pytest.mark.parametrize(
    "jobs",
    [
        skipped_suites(**{SUITES[0]: "failure"}),
        skipped_suites(**{SUITES[1]: "cancelled"}),
        skipped_suites(**{SUITES[2]: None}),
        [job for job in skipped_suites() if job["name"] != SUITES[0]],
        [job for job in run_jobs() if job["name"] != IMAGE_JOB],
        [*run_jobs(), image_job(2)],
        [*skipped_suites(), {"name": SUITES[0], "conclusion": "skipped"}],
        [*run_jobs(), {"name": SUITES[2], "conclusion": "success"}],
    ],
    ids=[
        "failed",
        "cancelled",
        "running",
        "missing",
        "no image job",
        "two image jobs",
        "twice skipped",
        "twice passed",
    ],
)
def test_a_run_of_main_must_end_each_suite_once_by_passing_or_skipping(
    jobs: list[dict[str, Any]],
) -> None:
    with pytest.raises(RefusedError, match="did not end each of"):
        decide(proven_run(jobs=jobs))


@pytest.mark.parametrize("name", INDEPENDENT_CHECKS)
@pytest.mark.parametrize("defect", ["missing", "duplicate", "failure", "cancelled"])
def test_main_must_finish_each_independent_check_once(name: str, defect: str) -> None:
    jobs = run_jobs()
    result = next(job for job in jobs if job["name"] == name)
    if defect == "missing":
        jobs.remove(result)
    elif defect == "duplicate":
        jobs.append(result.copy())
    else:
        result["conclusion"] = defect

    with pytest.raises(RefusedError, match="did not end each of"):
        decide(facts(jobs=jobs))


def run_command(
    tmp_path: Path,
    *arguments: str,
    root: Path | None = None,
    sha: str | None = None,
    event: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    environ = {
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "RUNNER_TEMP": str(tmp_path),
        **(event or {}),
    }
    if sha is not None:
        environ["GITHUB_SHA"] = sha
    for file in (output, summary):
        file.unlink(missing_ok=True)
    status = release_authorization.main(list(arguments), environ, root)
    lines = output.read_text(encoding="utf-8").splitlines() if output.exists() else []
    written = dict(line.split("=", 1) for line in lines)
    return status, written, summary.read_text(encoding="utf-8") if summary.exists() else ""


def write_proof(tmp_path: Path, proof: object) -> Path:
    path = tmp_path / PROOF_FILE
    path.write_text(json.dumps(proof), encoding="utf-8")
    return path


def for_commit(value: Any, sha: str) -> Any:
    return json.loads(json.dumps(value).replace(MAIN, sha))


def run_main(
    tmp_path: Path, value: dict[str, Any], root: Path, workflow: str | None = None
) -> tuple[int, dict[str, str], str]:
    path = tmp_path / "release-facts.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    proof = write_proof(tmp_path, value.get("proof"))
    event = {"GITHUB_WORKFLOW_SHA": workflow or git(root, "rev-parse", "HEAD")}
    return run_command(tmp_path, "authorize", str(path), str(proof), root=root, event=event)


def test_main_writes_the_authorized_release_for_the_next_jobs(
    tmp_path: Path, repository: Path
) -> None:
    head = commit(repository, "src/a.py")

    status, outputs, summary = run_main(tmp_path, for_commit(facts(), head), repository)

    assert status == 0
    assert outputs == {
        "authorized": "true",
        "sha": head,
        "ci_run_id": "7001",
        "ci_run_attempt": "2",
        "artifact_id": "91",
    }
    assert summary == f"Authorized main commit {head} with image artifact 91 of CI run 7001.\n"


def test_running_the_release_authorization_script_returns_the_gate_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = Path(__file__).resolve().parents[1] / "deploy/release_authorization.py"
    output = tmp_path / "output"
    monkeypatch.setattr(sys, "argv", [str(script), *dispatched(MAIN)])
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    with pytest.raises(SystemExit) as finished:
        runpy.run_path(str(script), run_name="__main__")

    assert finished.value.code == 0
    assert output.read_text(encoding="utf-8") == "current=true\n"


def test_main_ends_a_superseded_run_as_a_skip(tmp_path: Path, repository: Path) -> None:
    head = commit(repository, "src/a.py")
    commit(repository, RELEASE_WORKFLOW)

    status, outputs, summary = run_main(tmp_path, for_commit(facts(), head), repository)

    assert status == 0
    assert outputs == {"authorized": "false"}
    assert summary.startswith("Superseded: The Release workflow changed")


def test_main_fails_a_refused_run_and_says_why(
    tmp_path: Path, repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = commit(repository, "src/a.py")
    value = for_commit(facts({"conclusion": "failure"}), head)

    status, outputs, summary = run_main(tmp_path, value, repository)

    assert status == 1
    assert outputs == {"authorized": "false"}
    assert summary.startswith("Refused: Only a commit of main with successful repository CI")
    assert "Refused: Only a commit of main" in capsys.readouterr().err


def git(root: Path, *arguments: str, date: str = BEFORE_RUN) -> str:
    return isolated_git(
        root, *arguments, environment={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    )


def commit_staged(root: Path, date: str = BEFORE_RUN) -> str:
    git(root, "add", "--all")
    git(root, "commit", "--quiet", "--message", "change", date=date)
    return git(root, "rev-parse", "HEAD")


def commit(root: Path, *paths: str, date: str = BEFORE_RUN) -> str:
    for path in paths:
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("a", encoding="utf-8") as stream:
            stream.write("change\n")
    return commit_staged(root, date)


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    root = tmp_path / "repository"
    root.mkdir()
    git(root, "init", "--quiet", "--initial-branch=main")
    return root


def test_landed_paths_name_every_path_main_gained_since_the_base_as_git_names_it(
    repository: Path,
) -> None:
    base = commit(repository, "deploy/release.sh", "src/a.py")
    (repository / "scripts").mkdir()
    git(repository, "mv", "deploy/release.sh", "scripts/release.sh")
    commit(repository, "src/a.py")
    blob = git(repository, "hash-object", "-w", "src/a.py")
    git(repository, "update-index", "--add", "--cacheinfo", "100644", blob, " deploy.md")
    git(repository, "commit", "--quiet", "--message", "change")
    head = git(repository, "rev-parse", "HEAD")

    assert release_authorization.landed_paths(repository, base, head) == [
        " deploy.md",
        "deploy/release.sh",
        "scripts/release.sh",
        "src/a.py",
    ]
    assert release_authorization.landed_paths(repository, head, head) == []


def test_landed_paths_are_absent_when_git_cannot_read_them(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = commit(repository, "a.txt")
    git(repository, "switch", "--quiet", "-c", "side")
    side = commit(repository, "b.txt")
    git(repository, "switch", "--quiet", "main")
    head = commit(repository, "c.txt")
    landed_paths = release_authorization.landed_paths

    assert landed_paths(repository, base, head) == ["c.txt"]
    assert landed_paths(repository, side, head) is None
    assert landed_paths(repository, head, base) is None
    assert landed_paths(repository, OTHER, head) is None
    assert landed_paths(repository, "HEAD", head) is None
    assert landed_paths(repository, base, "HEAD") is None
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert landed_paths(repository, base, head) is None


def restore(root: Path, path: str, content: str) -> str:
    (root / path).write_text(content, encoding="utf-8")
    return commit_staged(root)


def pipeline_then_document(root: Path) -> dict[str, str]:
    return {
        "B": commit(root, "src/a.py", "deploy/x.sh"),
        "A": commit(root, "deploy/x.sh"),
        "X": commit(root, "docs/y.md"),
    }


def two_pipeline_changes_then_product(root: Path) -> dict[str, str]:
    return {
        "B": commit(root, "src/a.py"),
        "A": commit(root, "deploy/x.sh"),
        "S": commit(root, "deploy/y.sh"),
        "X": commit(root, "src/a.py"),
    }


def pipeline_then_product(root: Path) -> dict[str, str]:
    return {
        "B": commit(root, "src/a.py", "deploy/x.sh"),
        "A": commit(root, "deploy/x.sh"),
        "X": commit(root, "src/a.py"),
    }


def root_configuration_then_product(root: Path) -> dict[str, str]:
    return {
        "B": commit(root, "src/a.py", ".editorconfig"),
        "A": commit(root, ".editorconfig"),
        "X": commit(root, "src/a.py"),
    }


def pipeline_restored(root: Path) -> dict[str, str]:
    base = commit(root, "src/a.py", "deploy/x.sh")
    return {
        "B": base,
        "A": commit(root, "deploy/x.sh"),
        "X": restore(root, "deploy/x.sh", "change\n"),
    }


def pipeline_renamed_back(root: Path) -> dict[str, str]:
    base = commit(root, "src/a.py", "deploy/x.sh")
    git(root, "mv", "deploy/x.sh", "deploy/y.sh")
    renamed = commit_staged(root)
    git(root, "mv", "deploy/y.sh", "deploy/x.sh")
    return {"B": base, "A": renamed, "X": commit_staged(root)}


def side_base(root: Path) -> dict[str, str]:
    commit(root, "src/a.py")
    git(root, "switch", "--quiet", "-c", "side")
    side = commit(root, "src/side.py")
    git(root, "switch", "--quiet", "main")
    return {"S": side, "X": commit(root, "docs/y.md")}


def landing_facts(sha: str, *bases: str) -> dict[str, Any]:
    main_runs = [main_run(5990 + index, base) for index, base in enumerate(bases)]
    built = QUEUE_IMAGES | {"name": f"release-images-{sha}-1", "head_sha": sha}
    reports = [
        QUEUE_IMAGES | {"id": identifier, "name": name, "head_sha": sha}
        for identifier, name in ((62, "coverage"), (63, "web-coverage"))
    ]
    run = queue_run(head_sha=sha) | {"artifacts": [built, *reports]}
    return queue_facts(sha=sha, runs=[run], main_runs=main_runs)


@pytest.mark.parametrize(
    ("history", "bases", "reason"),
    [
        pytest.param(
            pipeline_then_document,
            ["B"],
            "Main gained a pipeline change from {B} to {X} (deploy/x.sh)",
            id="a pipeline change since the last successful run",
        ),
        pytest.param(pipeline_then_document, ["B", "A"], None, id="its pipeline ran on main"),
        pytest.param(
            pipeline_then_product,
            ["B"],
            "Main gained a pipeline change from {B} to {X} (deploy/x.sh)",
            id="a pipeline change whose push run has not passed",
        ),
        pytest.param(
            two_pipeline_changes_then_product,
            ["B", "A"],
            "Main gained a pipeline change from {A} to {X} (deploy/y.sh)",
            id="a second pipeline change whose waiting run was replaced",
        ),
        pytest.param(
            two_pipeline_changes_then_product,
            ["B", "A", "S"],
            None,
            id="each pipeline change ran on main",
        ),
        pytest.param(
            root_configuration_then_product,
            ["B"],
            "Main gained a pipeline change from {B} to {X} (.editorconfig)",
            id="a root configuration change in an intermediate commit",
        ),
        pytest.param(pipeline_restored, ["B"], None, id="a change and its revert"),
        pytest.param(pipeline_renamed_back, ["B"], None, id="a rename and its restore"),
        pytest.param(
            side_base,
            ["S"],
            "Git could not read what main gained from {S} to {X}",
            id="a base that is not an ancestor",
        ),
        pytest.param(
            pipeline_then_document,
            [],
            "No successful CI run of main precedes the landing of {X}",
            id="no earlier successful run",
        ),
    ],
)
def test_main_measures_the_pipeline_from_its_last_successful_ci_run(
    repository: Path,
    history: Callable[[Path], dict[str, str]],
    bases: list[str],
    reason: str | None,
) -> None:
    commits = history(repository)
    landed = commits["X"]
    value = landing_facts(landed, *(commits[name] for name in bases))

    if reason is None:
        assert release_authorization.prove_landing(repository, value, landed) == Proof(6001)
    else:
        with pytest.raises(UnprovenError) as refused:
            release_authorization.prove_landing(repository, value, landed)
        assert str(refused.value) == reason.format(**commits)


def landing_from(repository: Path) -> tuple[str, dict[str, Any]]:
    base = commit(repository, "src/a.py")
    head = commit(repository, "src/b.py", date=STARTED)
    return head, landing_facts(head, base)


def released_from(repository: Path) -> dict[str, Any]:
    head, proof = landing_from(repository)
    value = facts(jobs=skipped_suites(), release_sha=head, proof=proof)
    value["run"]["head_sha"] = head
    value["artifacts"] = []
    return value


def test_main_releases_a_run_whose_skipped_suites_its_merge_queue_run_passed(
    tmp_path: Path, repository: Path
) -> None:
    value = released_from(repository)

    status, outputs, summary = run_main(tmp_path, value, repository)

    assert status == 0
    assert outputs == {
        "authorized": "true",
        "sha": value["release_sha"],
        "ci_run_id": "6001",
        "ci_run_attempt": "1",
        "artifact_id": "61",
    }
    assert summary == (
        f"Authorized main commit {value['release_sha']} with image artifact 61 of CI run 6001, "
        "the merge queue run that passed the jobs main skipped on this commit.\n"
    )


def test_main_refuses_a_run_whose_skipped_suites_nothing_proves(
    tmp_path: Path, repository: Path
) -> None:
    value = released_from(repository)
    value["proof"]["runs"] = []

    status, outputs, summary = run_main(tmp_path, value, repository)

    assert (status, outputs) == (1, {"authorized": "false"})
    assert summary == (
        "Refused: CI run 7001 skipped jobs that no merge queue run proved: No merge queue run "
        f"of this repository tested {value['release_sha']}\n"
    )


def test_main_refuses_a_run_whose_landing_gained_a_pipeline_change(
    tmp_path: Path, repository: Path
) -> None:
    value = released_from(repository)
    base = value["proof"]["main_runs"][0]["head_sha"]
    commit(repository, "deploy/x.sh")
    head = commit(repository, "src/c.py", date=STARTED)
    value.update(release_sha=head)
    value["run"]["head_sha"] = head
    value["proof"] = landing_facts(head, base)

    status, outputs, summary = run_main(tmp_path, value, repository)

    assert (status, outputs) == (1, {"authorized": "false"})
    assert summary == (
        "Refused: CI run 7001 skipped jobs that no merge queue run proved: Main gained a "
        f"pipeline change from {base} to {head} (deploy/x.sh)\n"
    )


def test_the_first_job_of_a_push_proves_a_commit_its_merge_queue_run_passed(
    tmp_path: Path, repository: Path
) -> None:
    head, proof = landing_from(repository)

    status, outputs, summary = run_command(
        tmp_path, "prove", str(write_proof(tmp_path, proof)), root=repository, sha=head
    )

    assert (status, outputs) == (0, {"proven": "true"})
    assert summary == (
        "Merge queue run 6001 passed every job on this commit; none of them runs again. "
        "Release deploys image artifact 61 of that run.\n"
    )


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"expired": True}, "Run CI again to produce an unexpired image artifact"),
        ({"expired": None}, "Run CI again to produce an unexpired image artifact"),
        ({"id": 0}, "Run CI again to produce an unexpired image artifact"),
        ({"created_at": "2026-11-21T04:51:00Z"}, UNBOUND_IMAGES),
    ],
    ids=["expired", "unknown expiry", "no usable id", "uploaded outside the image job"],
)
def test_the_first_job_of_a_push_runs_every_job_when_no_image_can_be_reused(
    tmp_path: Path, repository: Path, change: dict[str, Any], reason: str
) -> None:
    head, proof = landing_from(repository)
    proof["runs"][0]["artifacts"][0] |= change

    status, outputs, summary = run_command(
        tmp_path, "prove", str(write_proof(tmp_path, proof)), root=repository, sha=head
    )

    assert (status, outputs) == (0, {"proven": "false"})
    assert summary.startswith("Every job runs: Merge queue run 6001 left no images to release: ")
    assert reason in summary


@pytest.mark.parametrize("sonar_enabled", [True, False])
@pytest.mark.parametrize("position", [1, 2], ids=["Python", "web"])
def test_a_push_without_a_live_coverage_report_runs_every_job_while_sonar_is_on(
    tmp_path: Path, repository: Path, position: int, sonar_enabled: bool
) -> None:
    head, proof = landing_from(repository)
    proof["sonar_enabled"] = sonar_enabled
    proof["runs"][0]["artifacts"][position]["expired"] = True

    _, outputs, summary = run_command(
        tmp_path, "prove", str(write_proof(tmp_path, proof)), root=repository, sha=head
    )

    assert outputs == {"proven": "false" if sonar_enabled else "true"}
    assert ("Expected one live" in summary) is sonar_enabled


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            lambda proof, path: write_proof(path.parent, {**proof, "runs": []}),
            "No merge queue run of this repository tested",
        ),
        (
            lambda _, path: write_proof(path.parent, {"error": "Server Error"}),
            "unavailable: Server Error",
        ),
        (lambda _, path: path.unlink(), "unavailable: None"),
        (lambda _, path: path.write_text("{", encoding="utf-8"), "unavailable: None"),
    ],
    ids=["no merge queue run", "lookup failed", "no facts", "unreadable facts"],
)
def test_the_first_job_of_a_push_runs_every_job_when_nothing_proves_the_commit(
    tmp_path: Path,
    repository: Path,
    change: Callable[[dict[str, Any], Path], object],
    reason: str,
) -> None:
    head, proof = landing_from(repository)
    path = write_proof(tmp_path, proof)
    change(proof, path)

    status, outputs, summary = run_command(tmp_path, "prove", str(path), root=repository, sha=head)

    assert (status, outputs) == (0, {"proven": "false"})
    assert summary.startswith("Every job runs: ")
    assert reason in summary


@pytest.mark.parametrize("sha", [None, "", OTHER])
def test_the_first_job_of_a_push_proves_only_the_commit_its_facts_name(
    tmp_path: Path, repository: Path, sha: str | None
) -> None:
    head, proof = landing_from(repository)

    status, outputs, summary = run_command(
        tmp_path, "prove", str(write_proof(tmp_path, proof)), root=repository, sha=sha
    )

    assert (status, outputs) == (0, {"proven": "false"})
    assert summary == f"Every job runs: The merge queue facts name {head}, not {sha or ''}.\n"


def dispatched(sha: str) -> list[str]:
    return ["current", sha, DEPLOYMENTS, UNFINISHED, "--lookup", "false"]


def test_an_operator_dispatch_always_goes_on_to_deploy(tmp_path: Path) -> None:
    write_json(tmp_path / DEPLOYMENTS, [deployment()])

    assert run_command(tmp_path, *dispatched(MAIN)) == (0, {"current": "true"}, "")


@pytest.mark.parametrize("value", ["", "HEAD", "A" * 40])
def test_the_currency_check_refuses_an_unreadable_commit(tmp_path: Path, value: str) -> None:
    status, outputs, summary = run_command(tmp_path, *dispatched(value))

    assert (status, outputs) == (1, {"current": "false"})
    assert summary.startswith("Refused: ")


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def decide_again(
    tmp_path: Path, root: Path | None = None, sha: str = MAIN
) -> tuple[int, dict[str, str], str]:
    files = (str(tmp_path / DEPLOYMENTS), str(tmp_path / UNFINISHED))
    arguments = ("current", sha, *files, "--lookup", "true")
    return run_command(tmp_path, *arguments, root=root)


def current_after(tmp_path: Path, records: object) -> tuple[int, dict[str, str], str]:
    write_json(tmp_path / DEPLOYMENTS, records)
    write_json(tmp_path / UNFINISHED, [])
    return decide_again(tmp_path)


def unfinished(
    sha: str, deploy: str | None = "pending", expected: str | None = "success"
) -> dict[str, Any]:
    step = {"name": release_authorization.DEPLOY_EXPECTED_STEP, "conclusion": expected}
    jobs: list[dict[str, Any]] = [
        {"name": "authorize", "status": "completed", "conclusion": "success", "steps": [step]}
    ]
    if deploy is not None:
        jobs.append({"name": "deploy", "status": deploy, "conclusion": None})
    return {"name": f"Release of CI run 71 attempt 1 at {sha}", "jobs": jobs}


GOES_ON = (0, {"current": "true", "deployments": "read"}, "")


class Main:
    """Main and what GitHub records of its releases."""

    def __init__(self, tmp_path: Path, repository: Path) -> None:
        self.tmp_path = tmp_path
        self.repository = repository
        self.deployments: list[dict[str, Any]] = []
        self.waiting: list[dict[str, Any]] = []

    def land(self) -> str:
        return commit(self.repository, "src/a.py")

    def deployed(self, sha: str, state: str = "success") -> None:
        self.deployments.insert(0, deployment(state, sha=sha))

    def authorize(self, sha: str, **run: Any) -> tuple[int, dict[str, str], str]:
        return self.start(sha, facts(run or None))

    def start(self, sha: str, value: dict[str, Any]) -> tuple[int, dict[str, str], str]:
        value = for_commit(value, sha) | {"deployments": self.deployments}
        return run_main(self.tmp_path, value, self.repository)

    def decide_again(self, sha: str) -> tuple[int, dict[str, str], str]:
        write_json(self.tmp_path / DEPLOYMENTS, self.deployments)
        write_json(self.tmp_path / UNFINISHED, self.waiting)
        return decide_again(self.tmp_path, self.repository, sha)


@pytest.fixture
def main(tmp_path: Path, repository: Path) -> Main:
    return Main(tmp_path, repository)


def test_each_proven_commit_is_released_although_the_next_one_landed_before_its_run_ended(
    main: Main,
) -> None:
    main.deployed(main.land())
    first = main.land()
    second = main.land()

    for proven in (first, second):
        main.land()
        status, outputs, _ = main.authorize(proven)
        assert (status, outputs["authorized"], outputs["sha"]) == (0, "true", proven)
        assert main.decide_again(proven) == GOES_ON
        main.deployed(proven)


def test_an_older_commit_whose_run_ends_after_a_newer_deployment_is_never_deployed(
    main: Main,
) -> None:
    older = main.land()
    newer = main.land()
    main.deployed(newer)
    contained = f"Superseded: {older} is contained in {newer}, which already reached production.\n"

    assert main.authorize(older) == (0, {"authorized": "false"}, contained)
    assert main.decide_again(older) == (0, {"current": "false"}, contained)
    main.deployed(main.land(), "failure")
    assert main.decide_again(older) == (0, {"current": "false"}, contained)


@pytest.mark.parametrize("created", [BEFORE_RUN, AFTER_START])
@pytest.mark.parametrize("artifacts", [[], [images(2, 91)]])
def test_a_deployed_commit_is_not_deployed_again_when_its_ci_run_is_run_again(
    main: Main, created: str, artifacts: list[dict[str, Any]]
) -> None:
    commit = main.land()
    main.deployed(commit)
    main.deployments[0]["created_at"] = created
    reached = f"Superseded: {commit} already reached production.\n"

    assert main.start(commit, facts(artifacts=artifacts)) == (0, {"authorized": "false"}, reached)
    assert main.decide_again(commit) == (0, {"current": "false"}, reached)
    dispatched = main.start(commit, facts(event="workflow_dispatch"))
    assert dispatched[1]["authorized"] == "true"


@pytest.mark.parametrize("deploy", ["pending", "queued", "waiting", None])
def test_of_two_waiting_releases_only_the_newest_deploys(main: Main, deploy: str | None) -> None:
    main.deployed(main.land())
    older = main.land()
    newer = main.land()

    main.waiting = [unfinished(newer, deploy)]
    assert main.decide_again(older) == (
        0,
        {"current": "false"},
        f"Superseded: {older} is contained in {newer}, whose release waits to deploy both.\n",
    )
    main.waiting = [unfinished(older, deploy), unfinished(newer, deploy)]
    assert main.decide_again(newer) == GOES_ON


def test_a_newer_operator_dispatch_that_waits_also_contains_an_older_release(main: Main) -> None:
    older = main.land()
    newer = main.land()
    main.waiting = [unfinished(newer) | {"name": f"Release of {newer} by dispatch"}]

    assert main.decide_again(older)[1] == {"current": "false"}


@pytest.mark.parametrize(
    "other",
    [
        {"expected": None},
        {"expected": "failure"},
        {"expected": "skipped"},
        {"expected": "cancelled"},
        {"deploy": "completed"},
        {"deploy": "in_progress"},
    ],
)
def test_a_newer_release_that_does_not_wait_to_deploy_leaves_the_older_one_to_deploy(
    main: Main, other: dict[str, Any]
) -> None:
    older = main.land()
    main.waiting = [unfinished(main.land(), **other)]

    assert main.decide_again(older) == GOES_ON


@pytest.mark.parametrize("state", ["failure", "in_progress"])
def test_after_a_deployment_that_did_not_finish_the_next_commit_is_released(
    main: Main, state: str
) -> None:
    main.deployed(main.land())
    main.deployed(main.land(), state)
    following = main.land()

    assert main.authorize(following)[1]["authorized"] == "true"
    assert main.decide_again(following) == GOES_ON


@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
def test_a_commit_whose_run_did_not_pass_is_refused_and_the_next_good_one_contains_it(
    main: Main, conclusion: str
) -> None:
    main.deployed(main.land())
    unreleased = main.land()
    good = main.land()

    status, outputs, _ = main.authorize(unreleased, conclusion=conclusion)
    assert (status, outputs) == (1, {"authorized": "false"})
    assert main.authorize(good)[1]["authorized"] == "true"
    main.deployed(good)
    assert main.authorize(unreleased)[1] == {"authorized": "false"}


def test_a_commit_outside_the_history_of_main_is_refused(main: Main) -> None:
    main.land()

    status, outputs, summary = main.authorize(OTHER)

    assert (status, outputs) == (1, {"authorized": "false"})
    assert summary == f"Refused: {OTHER} is not a commit of main\n"


@pytest.mark.parametrize("unreadable", [None, {}, [{}], [{"name": 1, "jobs": []}]])
def test_a_release_stops_while_the_waiting_releases_are_unreadable(
    main: Main, unreadable: Any
) -> None:
    main.waiting = unreadable

    status, outputs, summary = main.decide_again(main.land())

    assert (status, outputs) == (1, {"current": "false"})
    assert summary.startswith("Refused: the releases that wait to deploy could not be read")


def test_a_deployed_commit_ends_green_while_the_waiting_releases_are_unreadable(
    main: Main,
) -> None:
    older = main.land()
    main.deployed(main.land())
    main.waiting = None  # type: ignore[assignment]

    assert main.decide_again(older)[:2] == (0, {"current": "false"})


def test_an_unfinished_run_that_names_no_commit_does_not_supersede(main: Main) -> None:
    main.waiting = [unfinished("x")]

    assert main.decide_again(main.land()) == GOES_ON


def test_outside_a_repository_nothing_is_authorized(tmp_path: Path) -> None:
    status, outputs, summary = run_main(tmp_path, facts(), tmp_path, workflow=MAIN)

    assert (status, outputs) == (1, {"authorized": "false"})
    assert summary == f"Refused: {MAIN} is not a commit of main\n"


def test_unreadable_deployments_leave_the_decision_to_the_host(main: Main) -> None:
    older = main.land()
    main.deployments = [{"sha": older}, {"sha": main.land()}]

    assert main.authorize(older)[1]["authorized"] == "true"
    assert main.decide_again(older) == (0, {"current": "true", "deployments": "unknown"}, "")


def test_a_deployed_commit_that_git_does_not_know_does_not_supersede(main: Main) -> None:
    main.deployed(OTHER)
    main.deployed("not a commit")

    assert main.decide_again(main.land()) == GOES_ON


@pytest.mark.parametrize(
    "records",
    [
        [],
        [deployment(state="in_progress")],
        [deployment(state="failure")],
        [deployment(state="inactive")],
        [deployment(statuses=[])],
        [deployment(sha=OLDER)],
    ],
)
def test_the_serialized_deploy_goes_on_without_a_successful_release_of_the_commit(
    tmp_path: Path, records: object
) -> None:
    assert current_after(tmp_path, records) == (
        0,
        {"current": "true", "deployments": "read"},
        "",
    )


@pytest.mark.parametrize(
    "records",
    [
        {"unexpected": "shape"},
        [{"sha": MAIN}],
        [deployment(statuses=[{"state": "success"}])],
    ],
)
def test_the_serialized_deploy_goes_on_and_says_the_deployments_are_unknown_when_unreadable(
    tmp_path: Path, records: object
) -> None:
    assert current_after(tmp_path, records) == (
        0,
        {"current": "true", "deployments": "unknown"},
        "",
    )


def test_the_serialized_deploy_goes_on_when_the_deployment_lookup_wrote_nothing(
    tmp_path: Path,
) -> None:
    unknown = (0, {"current": "true", "deployments": "unknown"}, "")
    write_json(tmp_path / UNFINISHED, [])

    assert decide_again(tmp_path) == unknown
    (tmp_path / DEPLOYMENTS).write_text("{", encoding="utf-8")
    assert decide_again(tmp_path) == unknown


@pytest.mark.parametrize("lookup", ["", "unknown", "True"])
def test_a_decision_refuses_an_unreadable_lookup_flag(tmp_path: Path, lookup: str) -> None:
    with pytest.raises(SystemExit) as refused:
        run_command(tmp_path, *dispatched(MAIN)[:-1], lookup)

    assert refused.value.code == 2


def test_outside_a_workflow_the_decision_needs_no_step_output_files() -> None:
    assert release_authorization.main(dispatched(MAIN), {}) == 0
    assert release_authorization.main(dispatched("HEAD"), {}) == 1


@pytest.mark.parametrize(
    "arguments",
    [
        ["authorize", "elsewhere/release-facts.json", f"runner/{PROOF_FILE}"],
        ["authorize", "runner/other.json", f"runner/{PROOF_FILE}"],
        ["authorize", "runner/release-facts.json", f"elsewhere/{PROOF_FILE}"],
        ["authorize", "runner/release-facts.json", "runner/other.json"],
        ["prove", f"elsewhere/{PROOF_FILE}"],
        ["prove", "runner/release-facts.json"],
    ],
)
def test_the_authorization_and_the_proof_read_only_their_runner_temp_files(
    tmp_path: Path, arguments: list[str]
) -> None:
    for directory in ("runner", "elsewhere"):
        (tmp_path / directory).mkdir()
    files = [tmp_path / name for name in arguments[1:]]
    for file in files:
        file.write_text(json.dumps(facts()), encoding="utf-8")
    environ = {"RUNNER_TEMP": str(tmp_path / "runner"), "GITHUB_OUTPUT": str(tmp_path / "output")}

    with pytest.raises(SystemExit) as refused:
        release_authorization.main([arguments[0], *map(str, files)], environ)

    assert refused.value.code == 2
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(
    "requested",
    [
        (f"elsewhere/{DEPLOYMENTS}", f"runner/{UNFINISHED}"),
        ("runner/records.json", f"runner/{UNFINISHED}"),
        (f"runner/{DEPLOYMENTS}", f"elsewhere/{UNFINISHED}"),
    ],
)
def test_the_release_decision_refuses_any_records_but_the_runner_temp_files(
    tmp_path: Path, requested: tuple[str, str]
) -> None:
    files = [str(tmp_path / name) for name in requested]
    environ = {"RUNNER_TEMP": str(tmp_path / "runner"), "GITHUB_OUTPUT": str(tmp_path / "output")}
    arguments = ["current", MAIN, *files, "--lookup", "true"]

    with pytest.raises(SystemExit) as refused:
        release_authorization.main(arguments, environ)

    assert refused.value.code == 2
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("runner_temp", [{}, {"RUNNER_TEMP": ""}])
@pytest.mark.parametrize(
    ("arguments", "name", "content"),
    [
        (["authorize", "release-facts.json", PROOF_FILE], "release-facts.json", facts()),
        (["prove", PROOF_FILE], PROOF_FILE, {}),
        (
            ["current", MAIN, DEPLOYMENTS, UNFINISHED, "--lookup", "true"],
            DEPLOYMENTS,
            [deployment()],
        ),
    ],
)
def test_a_command_reading_a_file_refuses_to_run_without_the_runner_temp_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runner_temp: dict[str, str],
    arguments: list[str],
    name: str,
    content: object,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    environ = {**runner_temp, "GITHUB_OUTPUT": str(tmp_path / "output")}

    with pytest.raises(SystemExit) as exit_info:
        release_authorization.main(arguments, environ)

    assert exit_info.value.code == 2
    assert "RUNNER_TEMP is required" in capsys.readouterr().err
    assert not (tmp_path / "output").exists()


def test_a_run_attempt_without_the_starts_of_its_earlier_attempts_is_refused_at_once() -> None:
    huge = facts(
        run_changes={"run_attempt": 10**12},
        artifacts=[images(1, 90)],
        jobs=run_jobs(image_attempt=1),
        earlier_attempts=[],
    )

    with pytest.raises(RefusedError, match=UNBOUND_IMAGES):
        decide(huge)


def reused_jobs(**conclusions: str) -> list[dict[str, Any]]:
    names = dict.fromkeys(REUSED_SUITES, "skipped") | {MERGE_PROOF: "success"} | conclusions
    others = [job for job in queue_jobs() if job["name"] not in names]
    return [*others, *(queue_job(name, conclusion) for name, conclusion in names.items())]


def reuse_record(run_id: int = 5001, **changes: Any) -> dict[str, Any]:
    return QUEUE_IMAGES | {"id": 64, "name": f"reused-run-{run_id}"} | changes


def reusing_queue_run(pull: dict[str, Any], *records: dict[str, Any]) -> dict[str, Any]:
    artifacts = [QUEUE_IMAGES, *(records or (reuse_record(),))]
    return queue_run(jobs=reused_jobs()) | {"pull_request": pull, "artifacts": artifacts}


RUN = f"CI run 5001 of pull request #{PULL_REQUEST}"
UNTESTED = f"No CI run of pull request #{PULL_REQUEST} tested its head"
FOREIGN = f"#{PULL_REQUEST} is not a pull request of this repository into main"
FAILED = f"{RUN} did not pass every job"
OTHER_TREE = f"{RUN} tested another tree"
NO_MARKER = f"Expected one live ci-tree-{TREE} artifact from {TREE_CHECK}"
LATER = "2026-11-21T04:30:01Z"


def tree_marker(**changes: Any) -> list[dict[str, Any]]:
    return [pull_artifact(51, f"ci-tree-{TREE}") | changes, *pull_run()["artifacts"][1:]]


def pull_jobs_without(name: str) -> list[dict[str, Any]]:
    return [job for job in pull_jobs() if job["name"] != name]


MARKER_FORGERIES: dict[str, dict[str, Any]] = {
    "that expired": {"expired": True},
    "of unknown expiry": {"expired": None},
    "of another head": {"head_sha": OTHER},
    "uploaded before the tree job": {"created_at": PULL_RUN_CREATED},
    "uploaded after the tree job": {"created_at": "2026-11-21T04:20:01Z"},
}
ATTACKS = {
    "a fork's run": (queued_pull(pull_run(head_repository=FORK)), UNTESTED),
    "a deleted fork's run": (queued_pull(pull_run(head_repository=None)), UNTESTED),
    "a queued fork pull request": (queued_pull(head_repository=FORK), FOREIGN),
    "a queued pull request of a deleted fork": (queued_pull(head_repository=None), FOREIGN),
    "facts of another pull request": (queued_pull(number=83), FOREIGN),
    "another base branch": (queued_pull(base_ref="release"), FOREIGN),
    "a run of another pull request": (
        queued_pull(pull_run(pulls=[83])),
        f"{RUN} belongs to other pull requests",
    ),
    "a head shared by two pull requests": (
        queued_pull(pull_run(pulls=[PULL_REQUEST, 83])),
        f"{RUN} belongs to other pull requests",
    ),
    "a run that names no pull request": (
        queued_pull(pull_run(pulls=[])),
        f"{RUN} belongs to other pull requests",
    ),
    "an older head": (queued_pull(pull_run(head_sha=OTHER)), UNTESTED),
    "no run": (queued_pull() | {"runs": []}, UNTESTED),
    "another workflow": (queued_pull(pull_run(workflow_id=42)), UNTESTED),
    "another workflow path": (queued_pull(pull_run(path=".github/workflows/x.yml")), UNTESTED),
    "a dispatched run": (queued_pull(pull_run(event="workflow_dispatch")), UNTESTED),
    "a run created after the group": (queued_pull(pull_run(created_at=LATER)), UNTESTED),
    "a draft run": (
        queued_pull(
            pull_run(
                jobs=pull_jobs(
                    **dict.fromkeys((*PROVING_JOBS, TREE_CHECK), "skipped")
                    | {"CI result": "failure"}
                ),
                conclusion="failure",
            )
        ),
        FAILED,
    ),
    "a cancelled run": (queued_pull(pull_run(conclusion="cancelled")), FAILED),
    "a failed run": (queued_pull(pull_run(conclusion="failure")), FAILED),
    "a run still at work": (
        queued_pull(pull_run(status="in_progress", conclusion=None)),
        FAILED,
    ),
    "a newer failed run beside a good one": (
        queued_pull(pull_run(5000), pull_run(5001, conclusion="failure")),
        FAILED,
    ),
    **{
        f"{name} {conclusion}": (
            queued_pull(pull_run(jobs=pull_jobs(**{name: conclusion}))),
            FAILED,
        )
        for name in (*PROVING_JOBS, TREE_CHECK)
        for conclusion in ("skipped", "failure", "cancelled")
    },
    **{
        f"{name} missing": (queued_pull(pull_run(jobs=pull_jobs_without(name))), FAILED)
        for name in (*PROVING_JOBS, TREE_CHECK)
    },
    "a skipped part": (
        queued_pull(pull_run(jobs=pull_jobs(**{f"Python tests {PART}": "skipped"}))),
        FAILED,
    ),
    "a job reported twice": (
        queued_pull(pull_run(jobs=[*pull_jobs(), pull_jobs()[0]])),
        FAILED,
    ),
    "a re-run": (queued_pull(pull_run(run_attempt=2)), f"{RUN} was run again"),
    "jobs that ended after the group started": (
        queued_pull(pull_run(jobs=[*pull_jobs()[1:], pull_jobs()[0] | {"completed_at": LATER}])),
        f"{RUN} was not complete when the run that reuses it started",
    ),
    "a run older than 12 hours": (
        queued_pull(pull_run(created_at="2026-11-20T16:29:59Z")),
        f"{RUN} was created more than 12 hours before the run that reuses it",
    ),
    "another tree": (
        queued_pull(pull_run(artifacts=tree_marker(name=f"ci-tree-{OTHER}"))),
        OTHER_TREE,
    ),
    "no tree marker": (queued_pull(pull_run(artifacts=tree_marker()[1:])), OTHER_TREE),
    "a second tree marker": (
        queued_pull(pull_run(artifacts=[*tree_marker(), pull_artifact(54, f"ci-tree-{OTHER}")])),
        OTHER_TREE,
    ),
    "a doubled tree marker": (
        queued_pull(pull_run(artifacts=[*tree_marker(), *tree_marker()[:1]])),
        OTHER_TREE,
    ),
    **{
        f"a tree marker {name}": (queued_pull(pull_run(artifacts=tree_marker(**change))), NO_MARKER)
        for name, change in MARKER_FORGERIES.items()
    },
}
every_attack = pytest.mark.parametrize(("pull", "reason"), ATTACKS.values(), ids=ATTACKS.keys())


@every_attack
def test_main_and_release_judge_again_the_pull_request_run_a_group_reused(
    pull: dict[str, Any], reason: str
) -> None:
    facts = queue_facts(runs=[reusing_queue_run(pull)])

    with pytest.raises(UnprovenError) as refused:
        merge_proof(facts, PRODUCT_PATHS, MAIN, TREE)
    assert reason in str(refused.value)
    with pytest.raises(RefusedError) as unreleased:
        decide(proven_run(proof=facts) | {"tree": TREE})
    assert reason in str(unreleased.value)


@pytest.mark.parametrize("pulls", [[PULL_REQUEST], []], ids=["named", "no longer named"])
def test_main_inherits_a_group_that_reused_its_merged_pull_request(pulls: list[int]) -> None:
    pull = queued_pull(pull_run(pulls=pulls), merged=True)
    facts = queue_facts(runs=[reusing_queue_run(pull)])

    assert merge_proof(facts, PRODUCT_PATHS, MAIN, TREE) == Proof(6001, 5001)
    released = decide(proven_run(proof=facts) | {"tree": TREE})
    assert isinstance(released, Authorized)
    assert (released.ci_run_id, released.artifact_id) == (6001, 61)


@pytest.mark.parametrize(
    "record",
    [
        QUEUE_IMAGES,
        reuse_record(5002),
        reuse_record(expired=True),
        reuse_record(head_sha=OTHER),
        reuse_record(created_at=LANDED),
    ],
    ids=["missing", "of another run", "expired", "of another commit", "outside the first job"],
)
def test_main_and_release_inherit_only_the_run_the_group_recorded(record: dict[str, Any]) -> None:
    pull = queued_pull(pull_run(pulls=[]), merged=True)
    facts = queue_facts(runs=[reusing_queue_run(pull, record)])

    with pytest.raises(UnprovenError, match=f"Expected one live reused-run-5001 .*{MERGE_PROOF}"):
        merge_proof(facts, PRODUCT_PATHS, MAIN, TREE)


def test_unreadable_pull_request_facts_stop_only_the_group_that_reused_its_run() -> None:
    unreadable = {"pull_request": {"error": "Server Error"}}

    whole = queue_facts(runs=[queue_run() | unreadable])
    assert merge_proof(whole, PRODUCT_PATHS, MAIN) == Proof(6001)
    unproven(
        queue_facts(runs=[reusing_queue_run(queued_pull()) | unreadable]),
        f"The facts of #{PULL_REQUEST} are unavailable: Server Error",
    )


def test_a_group_that_skipped_suites_is_no_proof_while_its_tree_is_unknown() -> None:
    facts = queue_facts(runs=[reusing_queue_run(queued_pull())])

    unproven(facts, OTHER_TREE)


@pytest.mark.parametrize(
    "name", [IMAGE_JOB, "Image checks (scan)", SHIPPED_SKIPPED, SONAR, "CI result"]
)
def test_a_group_may_never_skip_what_it_adds_to_its_pull_request_run(name: str) -> None:
    run = queue_run(jobs=reused_jobs(**{name: "skipped"}))

    with pytest.raises(UnprovenError, match=QUEUE_RUN_FAILED):
        merge_proof(queue_facts(runs=[run]), PRODUCT_PATHS, MAIN, TREE)


def test_sonar_off_lets_a_pull_request_run_without_analysis_be_reused() -> None:
    pull = queued_pull(pull_run(jobs=pull_jobs(**{SONAR: "skipped"})))
    facts = queue_facts(runs=[reusing_queue_run(pull)], sonar_enabled=False)

    assert merge_proof(facts, PRODUCT_PATHS, MAIN, TREE) == Proof(6001, 5001)


def test_a_pull_request_run_of_exactly_12_hours_is_reused() -> None:
    pull = queued_pull(pull_run(created_at="2026-11-20T16:30:00Z"))
    facts = queue_facts(runs=[reusing_queue_run(pull)])

    assert merge_proof(facts, PRODUCT_PATHS, MAIN, TREE) == Proof(6001, 5001)


def group_from(repository: Path, *paths: str) -> tuple[str, dict[str, Any]]:
    base = commit(repository, "src/a.py")
    head = commit(repository, *(paths or ("src/b.py",)))
    tree = git(repository, "rev-parse", f"{head}^{{tree}}")
    artifacts = [pull_artifact(51, f"ci-tree-{tree}"), *pull_run()["artifacts"][1:]]
    pull = queued_pull(pull_run(artifacts=artifacts))
    facts = landing_facts(head, base)
    running = queue_run(jobs=[], head_sha=head, status="in_progress", conclusion=None)
    facts.update(landings=[], runs=[running | {"pull_request": pull}])
    return head, facts


def prove_group(repository: Path, facts: object, sha: str, run_id: str = "6001") -> Reuse:
    return release_authorization.prove_group(repository, facts, sha, run_id)


def test_a_group_reuses_the_run_that_tested_its_tree(repository: Path) -> None:
    head, facts = group_from(repository)

    assert prove_group(repository, facts, head) == Reuse(PULL_REQUEST, 5001, 52, 53)


@every_attack
def test_a_group_runs_in_full_after_any_doubt_about_its_pull_request_run(
    repository: Path, monkeypatch: pytest.MonkeyPatch, pull: dict[str, Any], reason: str
) -> None:
    head, facts = group_from(repository)
    monkeypatch.setattr(release_authorization, "commit_tree", lambda _root, _sha: TREE)
    facts["runs"][0]["pull_request"] = pull

    with pytest.raises(UnprovenError) as refused:
        prove_group(repository, facts, head)
    assert reason in str(refused.value)


REPEAT = 5101
REPEAT_CREATED = "2026-11-21T04:22:00Z"
REPEAT_ENDED = "2026-11-21T04:26:00Z"
REPEATED = f"CI run {REPEAT} of pull request #{PULL_REQUEST}"
UNNAMED = "names no single run it reused"
REPEAT_SKIPPED = (
    *REUSED_SUITES,
    IMAGE_JOB,
    "Build image (${{ matrix.image }})",
    "Image checks (${{ matrix.check }})",
    SHIPPED_SKIPPED,
)


def repeat_artifact(artifact: int, name: str, **changes: Any) -> dict[str, Any]:
    return pull_artifact(artifact, name, created_at=REPEAT_CREATED) | changes


def repeat_run(
    *records: dict[str, Any],
    tree: str = TREE,
    conclusions: dict[str, str] | None = None,
    **run: Any,
) -> dict[str, Any]:
    names = (
        dict.fromkeys((TREE_CHECK, MERGE_PROOF, SONAR, "CI result"), "success")
        | dict.fromkeys((*REPEAT_SKIPPED, TREE_STOP), "skipped")
        | (conclusions or {})
    )
    jobs = [
        queue_job(name, conclusion, started_at=REPEAT_CREATED, completed_at=REPEAT_ENDED)
        for name, conclusion in names.items()
    ]
    artifacts = [
        repeat_artifact(71, f"ci-tree-{tree}"),
        *(records or (repeat_artifact(72, "reused-run-5001"),)),
    ]
    return pull_run(REPEAT, jobs, artifacts, **{"created_at": REPEAT_CREATED} | run)


def with_repeat(pull: dict[str, Any], repeat: dict[str, Any] | None = None) -> dict[str, Any]:
    return pull | {"runs": [repeat or repeat_run(), *pull["runs"]]}


# The full run of a repeated tree tested an older head, and no run is younger than its own jobs.
OF_THE_FULL_RUN = {
    name: attack
    for name, attack in ATTACKS.items()
    if name not in {"an older head", "a run created after the group"}
}


@pytest.mark.parametrize("merged", [False, True], ids=["queued", "landed"])
def test_a_proof_follows_a_repeated_tree_to_its_full_run(merged: bool) -> None:
    pulls: list[int] = [] if merged else [PULL_REQUEST]
    full = pull_run(
        head_sha=OTHER,
        pulls=pulls,
        artifacts=[artifact | {"head_sha": OTHER} for artifact in pull_run()["artifacts"]],
    )
    pull = with_repeat(queued_pull(full, merged=merged), repeat_run(pulls=pulls))
    facts = queue_facts(runs=[reusing_queue_run(pull)])

    proof = merge_proof(facts, PRODUCT_PATHS, MAIN, TREE)

    assert proof == Proof(6001, 5001)
    reports = release_authorization.coverage_artifacts(
        release_authorization.covering_run(facts, proof)
    )
    assert reports == (52, 53)
    released = decide(proven_run(proof=facts) | {"tree": TREE})
    assert isinstance(released, Authorized)
    assert (released.ci_run_id, released.artifact_id) == (6001, 61)


@pytest.mark.parametrize(("pull", "reason"), OF_THE_FULL_RUN.values(), ids=OF_THE_FULL_RUN.keys())
def test_a_repeated_tree_is_no_proof_after_any_doubt_about_its_full_run(
    pull: dict[str, Any], reason: str
) -> None:
    facts = queue_facts(runs=[reusing_queue_run(with_repeat(pull))])

    with pytest.raises(UnprovenError) as refused:
        merge_proof(facts, PRODUCT_PATHS, MAIN, TREE)
    assert reason in str(refused.value) or (reason == UNTESTED and UNNAMED in str(refused.value))


REPEAT_FAILED = f"{REPEATED} did not pass every job"
RECORD_FORGERIES: dict[str, dict[str, Any]] = {
    "expired": {"expired": True},
    "of another head": {"head_sha": OTHER},
    "uploaded after the first job": {"created_at": "2026-11-21T04:26:01Z"},
}
REPEAT_ATTACKS = {
    "failed": (repeat_run(conclusion="failure"), REPEAT_FAILED),
    "still at work": (repeat_run(status="in_progress", conclusion=None), REPEAT_FAILED),
    "run again": (repeat_run(run_attempt=2), f"{REPEATED} was run again"),
    "of another pull request": (repeat_run(pulls=[83]), "belongs to other pull requests"),
    "without Sonar": (repeat_run(conclusions={SONAR: "skipped"}), REPEAT_FAILED),
    "without its tree check": (repeat_run(conclusions={TREE_CHECK: "skipped"}), REPEAT_FAILED),
    "with a failed job": (repeat_run(conclusions={"Static checks": "failure"}), REPEAT_FAILED),
    "on another tree": (repeat_run(tree=OTHER), f"{REPEATED} tested another tree"),
    "of another branch": (repeat_run(head_branch="pr/other"), UNNAMED),
    "started before the full run ended": (
        repeat_run(created_at="2026-11-21T04:19:59Z"),
        f"{RUN} was not complete",
    ),
    "naming no run": (repeat_run(repeat_artifact(72, "coverage")), REPEAT_FAILED),
    "naming itself": (repeat_run(repeat_artifact(72, f"reused-run-{REPEAT}")), REPEAT_FAILED),
    "naming a run nobody read": (repeat_run(repeat_artifact(72, "reused-run-4001")), UNNAMED),
    "naming two runs": (
        repeat_run(repeat_artifact(72, "reused-run-5001"), repeat_artifact(73, "reused-run-4001")),
        UNNAMED,
    ),
    "whose first job was skipped": (
        repeat_run(conclusions={MERGE_PROOF: "skipped"}),
        f"Expected one live reused-run-5001 artifact from {MERGE_PROOF}",
    ),
    **{
        f"whose record is {name}": (
            repeat_run(repeat_artifact(72, "reused-run-5001", **change)),
            f"Expected one live reused-run-5001 artifact from {MERGE_PROOF}",
        )
        for name, change in RECORD_FORGERIES.items()
    },
}


@pytest.mark.parametrize(("repeat", "reason"), REPEAT_ATTACKS.values(), ids=REPEAT_ATTACKS.keys())
def test_a_doubtful_run_of_a_repeated_tree_is_no_proof(repeat: dict[str, Any], reason: str) -> None:
    facts = queue_facts(runs=[reusing_queue_run(with_repeat(queued_pull(), repeat))])

    with pytest.raises(UnprovenError) as refused:
        merge_proof(facts, PRODUCT_PATHS, MAIN, TREE)
    assert reason in str(refused.value)


def test_a_run_that_reused_a_repeated_tree_is_never_the_full_run() -> None:
    third = repeat_run(
        repeat_artifact(72, f"reused-run-{REPEAT}"), created_at="2026-11-21T04:27:00Z", id=5102
    )
    pull = with_repeat(with_repeat(queued_pull()), third)

    with pytest.raises(UnprovenError, match=REPEAT_FAILED):
        merge_proof(queue_facts(runs=[reusing_queue_run(pull)]), PRODUCT_PATHS, MAIN, TREE)


HEAD_RUN = 5201
RUNNING_HEAD: dict[str, Any] = {
    "created_at": QUEUE_RUN_CREATED,
    "status": "in_progress",
    "conclusion": None,
}


def head_facts(pull: dict[str, Any], **run: Any) -> dict[str, Any]:
    head = pull_run(
        HEAD_RUN,
        jobs=[],
        artifacts=[],
        **RUNNING_HEAD | run,
    )
    return queue_facts(runs=[head | {"pull_request": pull}], landings=[], main_runs=[])


@pytest.fixture
def merge_of_the_head(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(release_authorization, "commit_tree", lambda _root, _sha: TREE)
    return tmp_path


def prove_head(root: Path, facts: object) -> Reuse:
    return release_authorization.prove_head(root, facts, MAIN, str(HEAD_RUN))


@pytest.mark.parametrize(
    "pull",
    [queued_pull(), with_repeat(queued_pull())],
    ids=["the full run", "a run that reused it"],
)
def test_a_new_head_with_a_proven_tree_reuses_the_full_run(
    merge_of_the_head: Path, pull: dict[str, Any]
) -> None:
    running = pull_run(HEAD_RUN, created_at=QUEUE_RUN_CREATED, status="in_progress")
    pull["runs"].append(running)

    assert prove_head(merge_of_the_head, head_facts(pull)) == Reuse(PULL_REQUEST, 5001, 52, 53)


def test_a_run_the_next_push_cancelled_says_nothing_about_its_tree(
    merge_of_the_head: Path,
) -> None:
    stopped = {"Static checks": "cancelled", "CI result": "failure"}
    cancelled = pull_run(5002, jobs=pull_jobs(**stopped), conclusion="cancelled")
    pull = queued_pull(pull_run(), cancelled)

    assert prove_head(merge_of_the_head, head_facts(pull)).run == 5001

    cancelled["jobs"] = pull_jobs(**stopped | {"Dependency audit": "failure"})
    with pytest.raises(UnprovenError, match=r"CI run 5002 .* did not pass every job"):
        prove_head(merge_of_the_head, head_facts(pull))


NO_EARLIER_RUN = f"No earlier CI run of pull request #{PULL_REQUEST} tested this tree"
OF_AN_EARLIER_RUN = {name: attack for name, attack in ATTACKS.items() if name != "an older head"}


@pytest.mark.parametrize(
    ("pull", "reason"), OF_AN_EARLIER_RUN.values(), ids=OF_AN_EARLIER_RUN.keys()
)
def test_a_new_head_runs_in_full_after_any_doubt_about_the_earlier_run(
    merge_of_the_head: Path, pull: dict[str, Any], reason: str
) -> None:
    with pytest.raises(UnprovenError) as refused:
        prove_head(merge_of_the_head, head_facts(pull))
    assert reason in str(refused.value) or str(refused.value).startswith("No earlier CI run of")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"id": HEAD_RUN + 1}, "is not a pull request run of this repository"),
        ({"head_repository": FORK}, "is not a pull request run of this repository"),
        ({"event": "push"}, "is not a pull request run of this repository"),
        ({"run_attempt": 2}, f"Run {HEAD_RUN} was run again"),
    ],
    ids=["another run", "a fork", "another event", "a re-run"],
)
def test_only_the_first_attempt_of_a_pull_request_run_of_this_repository_reuses_a_run(
    merge_of_the_head: Path, change: dict[str, Any], reason: str
) -> None:
    with pytest.raises(UnprovenError, match=reason):
        prove_head(merge_of_the_head, head_facts(queued_pull(), **change))


@pytest.mark.parametrize("position", [1, 2], ids=["Python", "web"])
def test_a_new_head_without_live_coverage_for_sonar_runs_in_full(
    merge_of_the_head: Path, position: int
) -> None:
    pull = queued_pull()
    pull["runs"][0]["artifacts"][position]["expired"] = True

    with pytest.raises(UnprovenError, match="Expected one live"):
        prove_head(merge_of_the_head, head_facts(pull))


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        ({"error": "Server Error"}, "unavailable: Server Error"),
        (None, "unavailable"),
        (head_facts(queued_pull()) | {"sha": OTHER}, "facts name"),
        (head_facts({}), "malformed"),
        (head_facts(queued_pull() | {"runs": None}), "malformed"),
        (head_facts(queued_pull() | {"runs": []}), NO_EARLIER_RUN),
    ],
    ids=["lookup failed", "no facts", "another commit", "no pull request", "no runs", "no marker"],
)
def test_a_new_head_runs_in_full_when_its_facts_are_unreadable(
    merge_of_the_head: Path, facts: object, reason: str
) -> None:
    with pytest.raises(UnprovenError, match=reason):
        prove_head(merge_of_the_head, facts)


def test_the_first_job_of_a_pull_request_compares_the_tree_git_reads(
    tmp_path: Path, repository: Path
) -> None:
    head = commit(repository, "deploy/x.sh")
    tree = git(repository, "rev-parse", "HEAD^{tree}")
    earlier = pull_run(artifacts=tree_marker(name=f"ci-tree-{tree}"))
    event = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_RUN_ID": str(HEAD_RUN)}

    def first_job(sha: str) -> tuple[int, dict[str, str], str]:
        proof = write_proof(tmp_path, head_facts(queued_pull(earlier)) | {"sha": sha})
        return run_command(tmp_path, "prove", str(proof), root=repository, sha=sha, event=event)

    status, outputs, summary = first_job(head)
    assert (status, outputs) == (
        0,
        {"proven": "true", "run": "5001", "coverage": "52", "web-coverage": "53"},
    )
    assert summary == (
        "CI run 5001 of pull request #82 passed its jobs on this tree. "
        "This run only checks the tree and runs Sonar.\n"
    )
    (tmp_path / "output").unlink()

    status, outputs, summary = first_job(commit(repository, "src/b.py"))
    assert (status, outputs) == (0, {"proven": "false"})
    assert summary.endswith(
        "Every job runs: CI run 5001 of pull request #82 tested another tree.\n"
    )


def test_a_group_of_several_pull_requests_whose_tree_nobody_tested_runs_in_full(
    repository: Path,
) -> None:
    _, facts = group_from(repository)
    grouped = commit(repository, "src/c.py")
    facts["sha"] = facts["runs"][0]["run"]["head_sha"] = grouped

    with pytest.raises(UnprovenError, match="tested another tree"):
        prove_group(repository, facts, grouped)


def test_a_group_with_a_changed_pipeline_runs_in_full(repository: Path) -> None:
    head, facts = group_from(repository, "deploy/x.sh")

    with pytest.raises(UnprovenError, match=r"pipeline change from .* \(deploy/x\.sh\)"):
        prove_group(repository, facts, head)


@pytest.mark.parametrize("position", [1, 2], ids=["Python", "web"])
def test_a_group_without_live_coverage_for_sonar_runs_in_full(
    repository: Path, position: int
) -> None:
    head, facts = group_from(repository)
    pull = facts["runs"][0]["pull_request"]
    pull["runs"][0]["artifacts"][position]["expired"] = True

    with pytest.raises(UnprovenError, match="Expected one live"):
        prove_group(repository, facts, head)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda facts: facts.update(sha=OTHER), "facts name"),
        (lambda facts: facts["runs"].clear(), "Run 6001 is not a merge queue run"),
        (lambda facts: facts["runs"][0]["run"].update(id=6002), "is not a merge queue run"),
        (lambda facts: facts["runs"][0]["run"].update(event="push"), "is not a merge queue run"),
        (
            lambda facts: facts["runs"][0]["run"].update(head_branch="feature"),
            "is not a merge queue run",
        ),
        (lambda facts: facts["main_runs"].clear(), "No successful CI run of main precedes"),
        (lambda facts: facts["main_runs"][0].update(id=6005), "No successful CI run of main"),
        (lambda facts: facts["runs"][0].update(pull_request=None), "malformed"),
        (lambda facts: facts["runs"][0].pop("pull_request"), "malformed"),
        (lambda facts: facts.update(error="Server Error"), "unavailable: Server Error"),
    ],
    ids=[
        "another commit",
        "no run",
        "another run",
        "another event",
        "another branch",
        "no run of main",
        "only a later run of main",
        "no pull request",
        "no pull request facts",
        "lookup failed",
    ],
)
def test_a_group_reads_only_the_facts_of_its_own_run(
    repository: Path, change: Callable[[dict[str, Any]], object], reason: str
) -> None:
    head, facts = group_from(repository)
    change(facts)

    with pytest.raises(UnprovenError, match=reason):
        prove_group(repository, facts, head)


def test_the_tree_of_a_commit_git_cannot_read_is_unknown(repository: Path) -> None:
    head = commit(repository, "a.txt")
    commit_tree = release_authorization.commit_tree

    assert commit_tree(repository, head) == git(repository, "rev-parse", "HEAD^{tree}")
    assert commit_tree(repository, OTHER) is None
    assert commit_tree(repository, "HEAD") is None


def prove_in_group(
    tmp_path: Path, repository: Path, facts: dict[str, Any], sha: str
) -> tuple[int, dict[str, str], str]:
    arguments = ("prove", str(write_proof(tmp_path, facts)))
    event = {"GITHUB_EVENT_NAME": "merge_group", "GITHUB_RUN_ID": "6001"}
    return run_command(tmp_path, *arguments, root=repository, sha=sha, event=event)


def test_the_first_job_of_a_group_hands_the_reused_reports_to_sonar(
    tmp_path: Path, repository: Path
) -> None:
    head, facts = group_from(repository)

    status, outputs, summary = prove_in_group(tmp_path, repository, facts, head)

    assert (status, outputs) == (
        0,
        {"proven": "true", "run": "5001", "coverage": "52", "web-coverage": "53"},
    )
    assert summary == (
        "CI run 5001 of pull request #82 passed its jobs on this tree. This run builds and checks "
        "the release images, tests the shipped web and runs Sonar.\n"
    )


def test_a_group_that_records_new_bundle_sizes_reuses_a_run(repository: Path) -> None:
    head, facts = group_from(repository, "web/bundle-budget.json")

    assert prove_group(repository, facts, head).run == 5001


def test_the_first_job_of_an_unproven_group_names_no_reports(
    tmp_path: Path, repository: Path
) -> None:
    head, facts = group_from(repository, "scripts/check.py")

    status, outputs, summary = prove_in_group(tmp_path, repository, facts, head)

    assert (status, outputs) == (0, {"proven": "false"})
    assert summary.startswith("Every job runs: Main gained a pipeline change")


def test_a_push_names_the_pull_request_run_its_group_reused(
    tmp_path: Path, repository: Path
) -> None:
    head, facts = group_from(repository)
    built = QUEUE_IMAGES | {"name": f"release-images-{head}-1", "head_sha": head}
    facts["landings"] = [{"id": LANDING, "created_at": LANDED}]
    group = facts["runs"][0]
    group["run"].update(status="completed", conclusion="success")
    group.update(jobs=reused_jobs(), artifacts=[built, reuse_record(head_sha=head)])

    status, outputs, summary = run_command(
        tmp_path, "prove", str(write_proof(tmp_path, facts)), root=repository, sha=head
    )

    assert (status, outputs) == (0, {"proven": "true"})
    assert summary.startswith("Merge queue run 6001 with CI run 5001 passed every job")
