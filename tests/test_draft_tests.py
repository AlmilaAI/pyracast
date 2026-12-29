import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts import draft_tests
from scripts.check_stages import run_command
from scripts.ci_summary import literal_markdown
from tests.support.isolated_git import git
from tests.support.workflows import ci_jobs, commands, step, workflow

PROJECT = Path(__file__).resolve().parents[1]
MEASURED = {
    "tests/test_documentation.py": 6,
    "tests/test_quick.py": 100,
    "tests/test_slow.py": 800,
    "tests/test_slow.py::test_slowest": 201,
    "tests/test_other.py": 99,
}


def written(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    written(
        tmp_path,
        {
            str(draft_tests.DURATIONS): json.dumps(MEASURED),
            draft_tests.DOCUMENTATION_MODULE: "",
            "tests/e2e/test_signup_spec.py": 'run_spec("signup.spec.ts")',
            "tests/e2e/test_language_spec.py": 'run_spec("language.spec.ts")',
        },
    )
    return tmp_path


def test_only_what_the_branch_adds_or_changes_against_its_base_is_listed(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    written(tmp_path, dict.fromkeys(("changed", "deleted", "changed on main"), "old\n"))
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    git(tmp_path, "checkout", "-q", "-b", "branch")
    written(tmp_path, {"changed": "new\n", "added with ş": "new\n"})
    (tmp_path / "deleted").unlink()
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "branch")
    git(tmp_path, "checkout", "-q", "main")
    written(tmp_path, {"changed on main": "new\n"})
    git(tmp_path, "commit", "-q", "-a", "-m", "main")
    git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge", "branch")

    assert draft_tests.changed_files(tmp_path) == ["added with ş", "changed"]
    assert draft_tests.deleted_files(tmp_path) == ["deleted"]


def test_each_changed_test_goes_to_the_suite_that_runs_it(checkout: Path) -> None:
    found = draft_tests.draft_tests(
        checkout,
        [
            "web/tests/plant-list.spec.ts",
            "web/tests/support/server.ts",
            "web/integration/signup.spec.ts",
            "web/production-tests/release.spec.ts",
            "tests/test_quick.py",
            "tests/support/system.py",
            "tests/conftest.py",
            "src/pyracast/test_views.py",
        ],
    )

    assert found == draft_tests.DraftTests(
        python=["tests/test_documentation.py", "tests/test_quick.py"],
        python_parts=1,
        web=["tests/plant-list.spec.ts"],
        web_parts=1,
        scenarios=["tests/e2e/test_signup_spec.py"],
        left_to_the_full_run=["web/production-tests/release.spec.ts"],
    )


def test_documentation_tests_run_once_when_changed_and_also_on_deletions(checkout: Path) -> None:
    changed_doc_test = draft_tests.draft_tests(checkout, ["tests/test_documentation.py"])
    assert changed_doc_test.python == ["tests/test_documentation.py"]
    assert changed_doc_test.python_parts == 1

    deleted_only = draft_tests.draft_tests(checkout, [], deleted=["tests/test_removed.py"])
    assert deleted_only.python == ["tests/test_documentation.py"]
    assert deleted_only.python_parts == 1


def test_a_missing_documentation_module_fails_selection_explicitly(checkout: Path) -> None:
    (checkout / draft_tests.DOCUMENTATION_MODULE).unlink()

    with pytest.raises(FileNotFoundError, match=r"tests/test_documentation\.py"):
        draft_tests.draft_tests(checkout, ["docs/README.md"])

    assert draft_tests.draft_tests(checkout, []).python == []


def test_delete_only_and_rename_branches_select_only_existing_tests(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    written(
        tmp_path,
        {
            str(draft_tests.DURATIONS): json.dumps(MEASURED),
            draft_tests.DOCUMENTATION_MODULE: "",
            "tests/test_removed.py": "def test_old(): pass\n",
            "src/old.py": "x = 1\n",
        },
    )
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    git(tmp_path, "checkout", "-q", "-b", "delete-only")
    (tmp_path / "tests/test_removed.py").unlink()
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "delete test")
    git(tmp_path, "checkout", "-q", "main")
    git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge delete-only", "delete-only")

    found = draft_tests.draft_tests(
        tmp_path, draft_tests.changed_files(tmp_path), deleted=draft_tests.deleted_files(tmp_path)
    )
    assert found.python == [draft_tests.DOCUMENTATION_MODULE]
    assert found.python_parts == 1

    git(tmp_path, "checkout", "-q", "-b", "rename-only")
    (tmp_path / "src/old.py").rename(tmp_path / "src/new.py")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "rename source")
    git(tmp_path, "checkout", "-q", "main")
    git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge rename-only", "rename-only")

    renamed = draft_tests.draft_tests(
        tmp_path, draft_tests.changed_files(tmp_path), deleted=draft_tests.deleted_files(tmp_path)
    )
    assert renamed.python == [draft_tests.DOCUMENTATION_MODULE]
    assert renamed.python_parts == 1


def test_a_scenario_changed_on_both_sides_runs_once(checkout: Path) -> None:
    changed = ["tests/e2e/test_signup_spec.py", "web/integration/signup.spec.ts"]

    assert draft_tests.draft_tests(checkout, changed).scenarios == ["tests/e2e/test_signup_spec.py"]


@pytest.mark.parametrize(
    ("modules", "parts"),
    [
        ([], 0),
        (["tests/test_quick.py"], 1),
        (["tests/test_other.py", "tests/test_quick.py"], 1),
        (["tests/test_slow.py"], 3),
        # A new module counts as an average one: 1206 s in four modules (301.5 s each).
        (["tests/test_new.py"], 1),
        (["tests/test_new.py", "tests/test_quick.py", "tests/test_other.py"], 2),
        ([f"tests/test_new_{number}.py" for number in range(100)], draft_tests.MOST_PARTS),
    ],
)
def test_a_long_list_of_modules_is_split_by_its_measured_time(
    checkout: Path, modules: list[str], parts: int
) -> None:
    assert draft_tests.draft_tests(checkout, modules).python_parts == parts


def test_a_module_measured_at_no_time_still_gets_a_part() -> None:
    measured = {"tests/test_skipped.py": 0.0, "tests/test_quick.py": 100.0}

    assert draft_tests.python_parts(["tests/test_skipped.py"], measured) == 1
    assert draft_tests.python_parts(["tests/test_documentation.py"], {}) == 1


@pytest.mark.parametrize(("specs", "parts"), [(1, 1), (20, 1), (21, 2)])
def test_a_long_list_of_specs_is_split_by_its_length(
    checkout: Path, specs: int, parts: int
) -> None:
    changed = [f"web/tests/page-{number}.spec.ts" for number in range(specs)]

    assert draft_tests.draft_tests(checkout, changed).web_parts == parts


def listed(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: list[str],
    deleted: Sequence[str] = (),
) -> tuple[dict[str, str], str]:
    monkeypatch.setattr(draft_tests, "changed_files", lambda _root: changed)
    monkeypatch.setattr(draft_tests, "deleted_files", lambda _root: list(deleted))
    output, summary = checkout / "output", checkout / "summary"

    assert (
        draft_tests.main(
            checkout, {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
        )
        == 0
    )

    lines = output.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines), summary.read_text(encoding="utf-8")


def test_the_jobs_and_the_summary_get_the_same_list(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs, summary = listed(
        checkout,
        monkeypatch,
        [
            "tests/test_slow.py",
            "tests/test_quick.py",
            "web/tests/format.spec.ts",
            "web/integration/language.spec.ts",
            "web/production-tests/release.spec.ts",
        ],
    )

    assert outputs == {
        "python": "tests/test_documentation.py tests/test_quick.py tests/test_slow.py",
        "python-parts": "[1, 2, 3]",
        "web": "tests/format.spec.ts",
        "web-parts": "[1]",
        "scenarios": "tests/e2e/test_language_spec.py",
    }
    assert [line.split(":")[0] for line in summary.splitlines() if line.startswith("- ")] == [
        "- Static checks",
        "- Python test modules (3 in 3 parts)",
        "- Web specs (1)",
        "- Browser scenarios (1)",
        "- Only the full run tests",
    ]


def test_a_doc_only_change_still_runs_the_documentation_tests(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs, summary = listed(checkout, monkeypatch, ["docs/README.md"])

    assert outputs == {
        "python": "tests/test_documentation.py",
        "python-parts": "[1]",
        "web": "",
        "web-parts": "[]",
        "scenarios": "",
    }
    docs_test = literal_markdown("tests/test_documentation.py")
    assert f"- Static checks\n- Python test modules (1): {docs_test}\n" in summary


def test_a_delete_only_change_runs_the_documentation_tests(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs, summary = listed(checkout, monkeypatch, [], deleted=["src/pyracast/old.py"])

    assert outputs == {
        "python": "tests/test_documentation.py",
        "python-parts": "[1]",
        "web": "",
        "web-parts": "[]",
        "scenarios": "",
    }
    docs_test = literal_markdown("tests/test_documentation.py")
    assert f"- Static checks\n- Python test modules (1): {docs_test}\n" in summary


def test_an_empty_change_starts_no_test_job(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs, summary = listed(checkout, monkeypatch, [])

    assert outputs == {
        "python": "",
        "python-parts": "[]",
        "web": "",
        "web-parts": "[]",
        "scenarios": "",
    }
    assert "- Static checks\n- No test changed\n" in summary


def test_the_parts_of_the_named_modules_together_run_exactly_those(tmp_path: Path) -> None:
    measured = {"first": 30, "second": 30} | {f"unnamed_{number}": 100 for number in range(5)}
    written(
        tmp_path,
        {
            "pytest.ini": "[pytest]\ntestpaths = tests\n",
            str(draft_tests.DURATIONS): json.dumps(
                {f"tests/test_{name}.py": seconds for name, seconds in measured.items()}
            ),
            **{
                f"tests/test_{name}.py": "def test_one(): pass\ndef test_two(): pass\n"
                for name in measured
            },
        },
    )
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("COV_CORE_", "COVERAGE_", "PYRACAST_TEST_SHARD"))
    } | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": "", "PYTHONPATH": str(PROJECT)}

    def ran(shard: str) -> list[str]:
        output = tmp_path / shard.replace("/", "-")
        output.mkdir()
        shares = {"PYRACAST_TEST_SHARD": shard, "PYRACAST_TEST_SHARD_OUTPUT": str(output)}
        command = [sys.executable, "-m", "pytest", "-p", "xdist.plugin", "-n", "1"]
        named = ["-p", "scripts.pytest_shard", "tests/test_first.py", "tests/test_second.py"]
        result = run_command([*command, *named], tmp_path, environment | shares, capture=True)
        assert result.returncode == 0, result.stdout + result.stderr
        return list(json.loads((output / "results.json").read_text(encoding="utf-8")))

    every = [
        f"tests/test_{module}.py::test_{case}"
        for module in ("first", "second")
        for case in ("one", "two")
    ]
    assert sorted(ran("1/2") + ran("2/2")) == every
    assert sorted(ran("1/1")) == every


def draft() -> dict[Any, Any]:
    return workflow("draft.yml")


def test_a_draft_runs_beside_the_full_run_and_stops_for_a_newer_push_or_the_ready_state() -> None:
    document = draft()
    in_draft = "${{ github.event.pull_request.draft }}"

    assert document[True] == {"pull_request": workflow("ci.yml")[True]["pull_request"]}
    assert "ready_for_review" in document[True]["pull_request"]["types"]
    assert document["concurrency"] == {
        "group": "draft-${{ github.event.pull_request.number }}",
        "cancel-in-progress": True,
    }
    for name, job in document["jobs"].items():
        if "needs" in job:
            assert job["needs"] == "changed_tests", name
            assert job["if"].startswith("needs.changed_tests.outputs."), name
        else:
            assert job["if"] == in_draft, name


def test_a_draft_run_holds_no_secret_and_writes_nothing() -> None:
    document = draft()

    assert document["permissions"] == {"contents": "read"}
    assert document["cache-mode"] == "read"
    assert "secrets." not in json.dumps(document["jobs"])
    assert [job for job in document["jobs"].values() if "permissions" in job] == []


def test_a_draft_job_name_is_never_the_name_of_a_job_of_the_full_run() -> None:
    full = {job["name"] for job in ci_jobs().values()}

    assert not full & {job["name"] for job in draft()["jobs"].values()}


OWN_STEPS = {
    # The draft runs the whole static gate in one job; the full run gives the web's part its own.
    "static": ["Run source checks"],
    "python_part": ["Run the changed Python tests"],
    "web_part": [
        "Build the app for the changed specs",
        "Run the changed specs",
        "Upload Playwright failure traces",
    ],
    "browser_scenarios": [
        "Run the changed browser scenarios against Django and PostgreSQL",
        "Upload Playwright failure traces",
    ],
}


LEFT_OUT = {
    "static": {
        *("database", "migrate", "migration_check", "application_check"),
        *("wheel", "wheel_import", "summary"),
    },
    "python_part": {"evidence", "summary"},
    "web_part": {"build_and_test", "evidence", "summary"},
    "browser_scenarios": {"summary"},
}


def test_a_draft_sets_up_its_jobs_with_the_steps_of_the_full_run() -> None:
    known = [candidate for job in ci_jobs().values() for candidate in job["steps"]]
    jobs = draft()["jobs"]

    assert jobs.keys() == {"changed_tests", *OWN_STEPS}
    for name, own in OWN_STEPS.items():
        steps = jobs[name]["steps"]
        setup = steps
        if name in {"python_part", "web_part"}:
            deadline, checkout = ci_jobs()[name]["steps"][:2]
            assert steps[:2] == [deadline, checkout | {"timeout-minutes": 3}]
            setup = steps[2:]
        assert [found["name"] for found in setup if found not in known] == own, name
        assert jobs[name]["env"] == ci_jobs()[name]["env"], name
        needed = {found["id"] for found in ci_jobs()[name]["steps"] if "id" in found}
        missing = needed - {found["id"] for found in steps}
        assert missing <= LEFT_OUT[name], name


def test_a_draft_runs_its_tests_as_the_full_run_does() -> None:
    jobs = draft()["jobs"]
    python = step(jobs["python_part"], "Run the changed Python tests")
    full = step(ci_jobs()["python_part"], "Run the Python tests")

    joined = " ".join(python["run"].replace("\\\n", "").split())
    command, arguments = full["run"].split(" -- ")
    assert f"{command} -- --no-cov {arguments} " in joined
    assert python["env"].items() >= full["env"].items()
    assert python["timeout-minutes"] == full["timeout-minutes"]
    assert "--reporter=list,./testing/failure-reporter.ts" in commands(jobs["web_part"])
    assert "-p scripts.pytest_shard" in commands(jobs["browser_scenarios"])
