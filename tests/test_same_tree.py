import json
from pathlib import Path

import pytest

from scripts.same_tree import main


@pytest.mark.parametrize(
    ("run_id", "pull", "status", "conclusion", "base_ref", "matches"),
    [
        pytest.param(99, 8, "queued", None, "main", True, id="queued"),
        pytest.param(99, 8, "in_progress", None, "main", True, id="running"),
        pytest.param(99, 8, "completed", "success", "main", True, id="passed"),
        pytest.param(99, 8, "completed", "success", "pr/A", False, id="different base"),
        pytest.param(99, 8, "completed", "failure", "main", False, id="failed"),
        pytest.param(99, 8, "completed", "cancelled", "main", False, id="cancelled"),
        pytest.param(99, 8, "pending", None, "main", False, id="pending"),
        pytest.param(99, 7, "completed", "success", "main", False, id="same pull request"),
        pytest.param(101, 8, "completed", "success", "main", False, id="newer run"),
    ],
)
def test_only_earlier_active_or_passed_runs_of_another_pull_request_publish_a_duplicate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    run_id: int,
    pull: int,
    status: str,
    conclusion: str | None,
    base_ref: str,
    matches: bool,
) -> None:
    output = tmp_path / "output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    facts = tmp_path / "facts.json"
    facts.write_text(
        json.dumps(
            {
                "current": {"number": 7, "run_id": 100, "base_ref": "main"},
                "runs": [
                    {
                        "id": run_id,
                        "pulls": [pull],
                        "status": status,
                        "conclusion": conclusion,
                        "base_ref": base_ref,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert main(facts) == 0
    assert output.read_text(encoding="utf-8") == ("duplicate=true\n" if matches else "")
    assert capsys.readouterr().out == (
        f"Pull request #{pull} already checks this tree in CI run {run_id}. "
        "Re-run this run if that run is cancelled.\n"
        if matches
        else ""
    )


@pytest.mark.parametrize(
    "facts",
    [
        pytest.param(None, id="absent"),
        pytest.param("not JSON", id="invalid JSON"),
        pytest.param("null", id="wrong document type"),
        pytest.param('{"error":"API unavailable"}', id="lookup error"),
        pytest.param(
            '{"current":{"number":7,"run_id":100,"base_ref":" "},"runs":[]}',
            id="empty current base",
        ),
        pytest.param(
            '{"current":{"number":7,"run_id":100,"base_ref":"main"},'
            '"runs":[{"id":99,"status":"unknown"}]}',
            id="unrecognized run status",
        ),
        pytest.param(
            '{"current":{"number":7,"run_id":100,"base_ref":"main"},"runs":{}}',
            id="malformed run list",
        ),
        pytest.param(
            '{"current":{"number":0,"run_id":100,"base_ref":"main"},"runs":[]}',
            id="invalid current identity",
        ),
        pytest.param(
            '{"current":{"number":7,"run_id":100,"base_ref":"main"},'
            '"runs":[{"id":-1,"status":"queued","pulls":[8],"base_ref":"main"}]}',
            id="invalid earlier identity",
        ),
        pytest.param(
            '{"current":{"number":7,"run_id":100,"base_ref":"main"},'
            '"runs":[{"id":99,"status":"queued","pulls":[0],"base_ref":"main"}]}',
            id="invalid earlier pull",
        ),
        pytest.param(
            '{"current":{"number":7,"run_id":100,"base_ref":"main"},'
            '"runs":[{"id":99,"status":"queued","pulls":{},"base_ref":"main"}]}',
            id="malformed earlier pulls",
        ),
        pytest.param(
            '{"current":{"number":7,"run_id":100,"base_ref":"main"},'
            '"runs":[{"id":99,"status":"completed","conclusion":null}]}',
            id="completed run without a conclusion",
        ),
    ],
)
def test_unreadable_tree_facts_fail_and_leave_the_duplicate_output_unset(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    facts: str | None,
) -> None:
    output = tmp_path / "output"
    output.touch()
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    path = tmp_path / "facts.json"
    if facts is not None:
        path.write_text(facts, encoding="utf-8")
    message = (
        "Could not check earlier runs of this tree. Independent checks continue. "
        "The tree check failed."
    )

    assert main(path) != 0
    assert output.read_text(encoding="utf-8") == ""
    assert message in capsys.readouterr().out
    assert message in summary.read_text(encoding="utf-8")
    assert "Re-run failed jobs" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "pulls",
    [{}, {"pulls": None}, {"pulls": []}, {"pulls": [8, 9]}],
    ids=["absent", "null", "closed", "several"],
)
@pytest.mark.parametrize("another_run_matches", [False, True])
def test_an_earlier_run_without_exactly_one_pull_request_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pulls: dict[str, list[int] | None],
    another_run_matches: bool,
) -> None:
    skipped = {"id": 98, "status": "completed", "conclusion": "success", **pulls}
    match = {"id": 99, "status": "queued", "pulls": [8], "base_ref": "main"}
    facts = tmp_path / "facts.json"
    facts.write_text(
        json.dumps(
            {
                "current": {"number": 7, "run_id": 100, "base_ref": "main"},
                "runs": [skipped, match] if another_run_matches else [skipped],
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert main(facts) == 0
    assert output.read_text(encoding="utf-8") == ("duplicate=true\n" if another_run_matches else "")


@pytest.mark.parametrize("missing_base", ["current", "earlier"])
def test_missing_pull_request_base_ref_fails_without_a_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_base: str
) -> None:
    current = {"number": 7, "run_id": 100, "base_ref": "main"}
    earlier = {
        "id": 99,
        "pulls": [8],
        "status": "completed",
        "conclusion": "success",
        "base_ref": "main",
    }
    (current if missing_base == "current" else earlier).pop("base_ref")
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({"current": current, "runs": [earlier]}), encoding="utf-8")
    output = tmp_path / "output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert main(facts) != 0
    assert output.read_text(encoding="utf-8") == ""
