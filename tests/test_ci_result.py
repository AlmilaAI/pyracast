import json
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_result

PASSED: dict[str, object] = {"result": "success", "outputs": {}}
SUITES = (
    "python_part",
    "python_coverage",
    "web_part",
    "web_coverage",
    "scientific",
    "static",
    "browser_scenarios",
)
BUILDS = (
    "audit",
    "deployment",
    "image_build",
    "image_checks",
    "images",
    "shipped_web",
    "web_production",
)
ADDED_BY_THE_QUEUE = ("image_build", "images", "image_checks", "shipped_web")
MAIN_REF = "refs/heads/main"
MERGE_REF = "refs/pull/7/merge"
QUEUE_REF = f"refs/heads/gh-readonly-queue/main/pr-7-{'a' * 40}"
REFS = {"pull_request": MERGE_REF, "merge_group": QUEUE_REF}


def failures(needs: dict[str, Any], event: str, *, sonar_enabled: bool = False) -> list[str]:
    ref = REFS.get(event, MAIN_REF)
    return ci_result.failures(needs, event, ref, sonar_enabled=sonar_enabled)


def part_job_results() -> dict[str, dict[str, object]]:
    return {name: dict(PASSED) for name in ("merge_proof", "same_tree", *SUITES, *BUILDS, "sonar")}


def needs(**results: str) -> dict[str, dict[str, object]]:
    value = part_job_results()
    for name, result in results.items():
        value[name] = {"result": result, "outputs": {}}
    return value


def push_needs(proof: str = "success", proven: object = "true", **results: str) -> dict[str, Any]:
    value: dict[str, Any] = part_job_results()
    value.update(
        merge_proof={"result": proof, "outputs": {"proven": proven, "run": "5001"}},
        **{
            name: {"result": "skipped", "outputs": {}}
            for name in (*SUITES, *BUILDS, "sonar", "same_tree")
        },
    )
    for name, result in results.items():
        value[name] = {"result": result, "outputs": {}}
    return value


def test_every_passing_job_passes_the_aggregate() -> None:
    assert failures(needs(), "pull_request") == []


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_a_job_that_did_not_pass_fails_the_aggregate(result: str) -> None:
    assert failures(needs(python_part=result, deployment="success"), "push") == ["python_part"]


def test_sonar_may_be_skipped_because_its_needs_are_judged_on_their_own() -> None:
    assert failures(needs(sonar="skipped"), "push") == []
    assert failures(needs(sonar="skipped", python_part="failure"), "push") == ["python_part"]


@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_a_sonar_run_that_did_not_pass_fails_the_aggregate(result: str) -> None:
    assert failures(needs(sonar=result), "push") == ["sonar"]


def test_every_failing_job_is_named_in_order() -> None:
    assert failures(needs(python_part="failure", deployment="cancelled"), "pull_request") == [
        "deployment",
        "python_part",
    ]


def test_a_push_proven_by_its_first_job_may_skip_every_job_it_proved() -> None:
    assert failures(push_needs(), "push") == []


@pytest.mark.parametrize(
    ("value", "event"),
    [
        (push_needs(proven="false"), "push"),
        (push_needs(proven=""), "push"),
        (push_needs(proven=True), "push"),
        (push_needs(proof="failure"), "push"),
        (push_needs(proof="skipped"), "push"),
        (push_needs(), "workflow_dispatch"),
        (push_needs(), ""),
    ],
    ids=[
        "not proven",
        "no answer",
        "an answer that is no string",
        "failed first job",
        "skipped first job",
        "dispatch",
        "unknown event",
    ],
)
def test_skipped_suites_fail_without_a_proof_of_this_push(
    value: dict[str, Any], event: str
) -> None:
    assert {*SUITES, "deployment", "images", "web_production", "audit"} <= set(
        failures(value, event)
    )


@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_a_proven_push_still_fails_for_a_job_that_ran_and_did_not_pass(result: str) -> None:
    for name in (*SUITES, *BUILDS):
        assert failures(push_needs(**{name: result}), "push") == [name]


@pytest.mark.parametrize(
    ("event", "ref", "expected"),
    [
        ("pull_request", MERGE_REF, []),
        ("workflow_dispatch", "refs/heads/pr/CI", []),
        ("workflow_dispatch", MAIN_REF, ["shipped_web"]),
        ("push", MAIN_REF, ["shipped_web"]),
        ("merge_group", QUEUE_REF, ["shipped_web"]),
    ],
)
def test_the_shipped_web_suite_may_skip_only_where_nothing_can_be_released(
    event: str, ref: str, expected: list[str]
) -> None:
    jobs = needs(shipped_web="skipped")

    assert ci_result.failures(jobs, event, ref, sonar_enabled=False) == expected


def test_a_push_whose_first_job_did_not_pass_fails_even_when_every_suite_ran() -> None:
    ran = {name: "success" for name in (*SUITES, *BUILDS)}

    assert failures(push_needs(proof="failure", **ran), "push") == ["merge_proof"]
    assert failures(push_needs(proof="skipped", **ran), "push") == ["merge_proof"]
    assert failures(push_needs(proven="false", **ran), "push") == []


def test_only_a_dispatched_run_skips_the_first_job() -> None:
    ran = {name: "success" for name in (*SUITES, *BUILDS, "same_tree")}
    jobs = push_needs(proof="skipped", **ran)

    assert failures(jobs, "workflow_dispatch") == []
    assert failures(jobs, "pull_request") == ["merge_proof"]


def test_a_pull_request_proven_by_its_first_job_still_checks_its_tree() -> None:
    assert failures(push_needs(same_tree="success"), "pull_request") == []
    assert failures(push_needs(), "pull_request") == ["same_tree"]
    assert failures(push_needs(same_tree="success", sonar="failure"), "pull_request") == ["sonar"]


@pytest.mark.parametrize(("sonar", "ran", "skipped"), [("success", 16, 1), ("skipped", 15, 2)])
def test_a_ready_pull_request_counts_sonar_only_when_it_ran(
    sonar: str, ran: int, skipped: int, capsys: pytest.CaptureFixture[str]
) -> None:
    jobs = needs(shipped_web="skipped", sonar=sonar)
    assert ci_result.main({"NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": "pull_request"}) == 0
    judged, passed = capsys.readouterr().out.splitlines()
    assert judged == f"Judging CI jobs: {', '.join(sorted(part_job_results()))}."
    assert passed == f"All required CI checks passed. Jobs run: {ran}. Jobs skipped: {skipped}."


@pytest.fixture
def verdict_environment(tmp_path: Path) -> dict[str, str]:
    return {
        "GITHUB_SERVER_URL": "https://github.example.test",
        "GITHUB_REPOSITORY": "owner/repository",
        "GITHUB_RUN_ID": "312",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }


def result_rows(summary: str) -> list[str]:
    header = "| Job ID | Job | Status |"
    lines = summary.splitlines()
    assert header in lines
    return [line for line in lines[lines.index(header) + 2 :] if line.startswith("|")]


@pytest.mark.parametrize(
    ("event", "failed", "applicable"), [("pull_request", 4, 15), ("workflow_dispatch", 6, 13)]
)
def test_red_result_reports_only_failed_or_blocked_direct_jobs_in_order(
    event: str,
    failed: int,
    applicable: int,
    verdict_environment: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    jobs = needs(
        shipped_web="skipped",
        static="failure",
        browser_scenarios="failure",
        python_part="failure",
        python_coverage="skipped",
        sonar="skipped",
    )
    expected_rows = [
        "| `browser_scenarios` | Browser scenarios | Failed |",
        "| `python_coverage` | Python coverage | Not run |",
        "| `python_part` | Python tests | Failed |",
        "| `static` | Static checks | Failed |",
    ]
    if event == "workflow_dispatch":
        for name, result in (
            ("merge_proof", "skipped"),
            ("same_tree", "skipped"),
            ("web_part", "failure"),
            ("web_coverage", "skipped"),
        ):
            jobs[name]["result"] = result
        expected_rows += [
            "| `web_coverage` | Web coverage | Not run |",
            "| `web_part` | Web tests | Failed |",
        ]
    expected_text = (
        f"CI failed: {failed} of {applicable} applicable CI jobs did not pass. "
        "Each part's failures are in its summary on the run page."
    )

    assert (
        ci_result.main(
            {**verdict_environment, "NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": event}
        )
        == 1
    )

    assert expected_text in capsys.readouterr().out.splitlines()
    summary = Path(verdict_environment["GITHUB_STEP_SUMMARY"]).read_text(encoding="utf-8")
    assert expected_text in summary
    assert result_rows(summary) == expected_rows
    assert (
        summary.count("[CI run](https://github.example.test/owner/repository/actions/runs/312)")
        == 1
    )
    assert "Timeout" not in summary
    assert "part 1" not in summary
    assert "part 2" not in summary


def test_cancelled_and_failed_optional_jobs_are_in_the_current_run_result(
    verdict_environment: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    jobs = needs(
        shipped_web="skipped",
        web_part="cancelled",
        web_coverage="skipped",
        sonar="failure",
    )
    assert (
        ci_result.main(
            {
                **verdict_environment,
                "NEEDS": json.dumps(jobs),
                "GITHUB_EVENT_NAME": "pull_request",
            }
        )
        == 1
    )

    assert "CI failed: 3 of 16 applicable CI jobs" in capsys.readouterr().out
    summary = Path(verdict_environment["GITHUB_STEP_SUMMARY"]).read_text(encoding="utf-8")
    assert result_rows(summary) == [
        "| `sonar` | Sonar quality gate | Failed |",
        "| `web_coverage` | Web coverage | Not run |",
        "| `web_part` | Web tests | Cancelled |",
    ]
    assert "/actions/runs/312)" in summary


def test_main_counts_the_jobs_a_proven_push_skipped(capsys: pytest.CaptureFixture[str]) -> None:
    assert ci_result.main({"NEEDS": json.dumps(push_needs()), "GITHUB_EVENT_NAME": "push"}) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "All required CI checks passed. Jobs run: 1. "
        "Jobs verified by the merge queue run: 14. Other jobs skipped: 2."
    )


def test_main_counts_the_jobs_a_proven_group_took_from_its_pull_request_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    jobs = push_needs(**dict.fromkeys((*ADDED_BY_THE_QUEUE, "sonar"), "success"))

    assert ci_result.main({"NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": "merge_group"}) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "All required CI checks passed. Jobs run: 6. "
        "Jobs verified by the pull request run 5001: 10. Other jobs skipped: 1."
    )


def test_main_counts_the_jobs_a_proven_pull_request_took_from_its_earlier_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    jobs = push_needs(same_tree="success", sonar="success")

    assert ci_result.main({"NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": "pull_request"}) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "All required CI checks passed. Jobs run: 3. "
        "Jobs verified by the pull request run 5001: 13. Other jobs skipped: 1."
    )


def test_a_non_push_never_uses_proof_to_count_skipped_suites(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert ci_result.main({"NEEDS": json.dumps(push_needs()), "GITHUB_EVENT_NAME": ""}) == 1
    assert "CI failed: 14 of 15 applicable CI jobs" in capsys.readouterr().out


def test_a_push_with_proof_and_no_skipped_suites_uses_the_ordinary_count(
    capsys: pytest.CaptureFixture[str],
) -> None:
    jobs = push_needs(**dict.fromkeys((*SUITES, *BUILDS), "success"))
    assert ci_result.main({"NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": "push"}) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "All required CI checks passed. Jobs run: 15. Jobs skipped: 2."
    )


def draft_needs() -> dict[str, dict[str, object]]:
    return {name: {"result": "skipped"} for name in needs()}


@pytest.mark.parametrize("run", [draft_needs(), needs()], ids=["jobs skipped", "jobs passed"])
def test_a_draft_pull_request_run_is_never_a_pass(
    run: dict[str, dict[str, object]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert ci_result.main({"PULL_REQUEST_DRAFT": "true", "NEEDS": json.dumps(run)}) == 1
    assert capsys.readouterr().out == (
        "A draft pull request is not verified; mark it ready for review to run CI.\n"
    )


@pytest.mark.parametrize("draft", ["false", ""])
def test_a_pull_request_that_is_not_a_draft_is_judged_by_its_jobs(draft: str) -> None:
    environ = {"PULL_REQUEST_DRAFT": draft, "GITHUB_EVENT_NAME": "pull_request"}

    assert ci_result.main({**environ, "NEEDS": json.dumps(needs())}) == 0
    assert ci_result.main({**environ, "NEEDS": json.dumps(draft_needs())}) == 1


@pytest.mark.parametrize("value", ["", "[]", "{}", '{"a": {}}', '{"a": []}'])
def test_main_refuses_needs_it_cannot_read(value: str) -> None:
    with pytest.raises(ValueError, match="needs"):
        ci_result.main({"NEEDS": value})


def test_main_refuses_an_unexpected_job_result() -> None:
    with pytest.raises(ValueError, match=r"Unexpected CI job result .*static.*timed_out"):
        ci_result.main(
            {"NEEDS": json.dumps(needs(static="timed_out")), "GITHUB_EVENT_NAME": "push"}
        )


@pytest.mark.parametrize("unexpected", [False, True], ids=["missing", "extra"])
def test_the_aggregate_requires_the_exact_job_list(
    capsys: pytest.CaptureFixture[str], unexpected: bool
) -> None:
    jobs = part_job_results()
    if unexpected:
        name = "unrecognized"
        jobs[name] = dict(PASSED)
    else:
        name = "audit"
        del jobs[name]

    assert ci_result.main({"NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": "pull_request"}) == 1
    assert name in capsys.readouterr().out


@pytest.mark.parametrize(
    ("job", "event", "proof", "expected"),
    [
        ("python_part", "pull_request", "false", 1),
        ("python_part", "pull_request", "true", 0),
        ("images", "pull_request", "false", 1),
        ("images", "pull_request", "true", 0),
        ("merge_proof", "pull_request", "true", 1),
        ("same_tree", "pull_request", "true", 1),
        ("python_part", "push", "false", 1),
        ("python_part", "push", "true", 0),
        ("images", "push", "false", 1),
        ("images", "push", "true", 0),
        *((name, "merge_group", "true", 1) for name in ADDED_BY_THE_QUEUE),
        ("python_part", "merge_group", "false", 1),
        ("same_tree", "pull_request", "false", 1),
        ("same_tree", "push", "false", 0),
        ("same_tree", "merge_group", "false", 0),
        ("python_part", "merge_group", "true", 0),
        ("merge_proof", "merge_group", "true", 1),
    ],
)
def test_only_the_event_and_proof_allow_a_required_job_to_skip(
    job: str, event: str, proof: str, expected: int
) -> None:
    jobs = part_job_results()
    jobs["merge_proof"]["outputs"] = {"proven": proof, "run": "5001"}
    jobs[job]["result"] = "skipped"

    assert ci_result.main({"NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": event}) == expected


def merge_group_needs(**results: str) -> dict[str, dict[str, object]]:
    return needs(**({"same_tree": "skipped"} | results))


def proven_merge_group_needs(skipped: str) -> dict[str, dict[str, object]]:
    jobs = merge_group_needs(**{skipped: "skipped"})
    jobs["merge_proof"] = {"result": "success", "outputs": {"proven": "true", "run": "5001"}}
    return jobs


def not_run(name: str) -> str:
    return f"| `{name}` | {ci_result.JOB_NAMES[name]} | Not run |"


@pytest.mark.parametrize(
    ("jobs", "event", "sonar_enabled", "rows"),
    [
        pytest.param(merge_group_needs(sonar="skipped"), "merge_group", None, [], id="sonar unset"),
        pytest.param(
            merge_group_needs(sonar="skipped"), "merge_group", "false", [], id="sonar off"
        ),
        pytest.param(merge_group_needs(), "merge_group", "true", [], id="sonar passed"),
        pytest.param(
            merge_group_needs(merge_proof="skipped"),
            "merge_group",
            "true",
            [not_run("merge_proof")],
            id="first job skipped",
        ),
        pytest.param(
            merge_group_needs(sonar="skipped"),
            "merge_group",
            "true",
            [not_run("sonar")],
            id="sonar skipped while on",
        ),
        pytest.param(
            needs(sonar="skipped"),
            "pull_request",
            "true",
            [],
            id="sonar skipped on a pull request",
        ),
        pytest.param(
            push_needs(
                proven="false", sonar="skipped", **dict.fromkeys((*SUITES, *BUILDS), "success")
            ),
            "push",
            "true",
            [],
            id="sonar skipped on a push",
        ),
        *(
            pytest.param(
                merge_group_needs(**{name: "skipped"}),
                "merge_group",
                "false",
                [not_run(name)],
                id=f"{name} skipped",
            )
            for name in (*SUITES, *BUILDS)
        ),
        *(
            pytest.param(
                proven_merge_group_needs(name),
                "merge_group",
                "false",
                [not_run(name)] if name in ADDED_BY_THE_QUEUE else [],
                id=f"{name} skipped with a proof",
            )
            for name in (*SUITES, *BUILDS)
        ),
        pytest.param(
            merge_group_needs(python_part="cancelled", sonar="cancelled"),
            "merge_group",
            "true",
            [
                "| `python_part` | Python tests | Cancelled |",
                "| `sonar` | Sonar quality gate | Cancelled |",
            ],
            id="a cancelled run",
        ),
    ],
)
def test_a_merge_queue_run_may_skip_only_the_tree_check_proven_jobs_and_sonar_while_off(
    jobs: dict[str, dict[str, object]],
    event: str,
    sonar_enabled: str | None,
    rows: list[str],
    verdict_environment: dict[str, str],
) -> None:
    environ = {**verdict_environment, "NEEDS": json.dumps(jobs), "GITHUB_EVENT_NAME": event}
    if sonar_enabled is not None:
        environ["SONAR_ENABLED"] = sonar_enabled

    status = ci_result.main(environ)

    summary = Path(verdict_environment["GITHUB_STEP_SUMMARY"])
    written = result_rows(summary.read_text(encoding="utf-8")) if summary.exists() else []
    assert (status, written) == (1 if rows else 0, rows)
