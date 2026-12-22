import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from shutil import copyfile
from tempfile import mkdtemp
from typing import Any
from zipfile import ZipFile

import pytest

from deploy import release_authorization
from deploy.release_authorization import UnprovenError
from scripts import sonar_coverage, sonar_main
from tests.support.isolated_git import git
from tests.support.workflows import WORKFLOWS, ci_jobs, run_directory, step, workflow

MAIN = "a" * 40
BASE = "b" * 40
HEAD = "d" * 40
REPOSITORY = "owner/repository"
CHECKOUT = Path(__file__).resolve().parents[1]
SOURCE_SHA = "${{ github.event.workflow_run.head_sha }}"
PROVEN_ONLY = "steps.landing.outputs.analyse == 'true'"
TIP_REF = f"repos/{REPOSITORY}/git/ref/heads/main"
ATTEMPT = f"repos/{REPOSITORY}/actions/runs/9/attempts"
PROVEN = {
    "Proof from merge queue run": "success",
    "Python coverage": "skipped",
    "Web coverage": "skipped",
    "Scientific libraries": "skipped",
    "Static checks": "skipped",
    "Browser scenarios": "skipped",
    "Dependency audit": "skipped",
    "Deployment checks": "skipped",
    "Production images": "skipped",
    "Web production build": "skipped",
    "Sonar quality gate": "skipped",
}


@pytest.fixture
def landing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], Path, Path]:
    responses: dict[str, Any] = {TIP_REF: {"object": {"sha": MAIN}}}

    def request(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[:2] == ["gh", "api"]
        endpoint = command[2]
        assert command[3:] == (["--paginate", "--slurp"] if "/jobs?" in endpoint else [])
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(responses[endpoint]))

    event = tmp_path / "event.json"
    output = tmp_path / "output"
    monkeypatch.setattr(subprocess, "run", request)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("SONAR_ENABLED", "true")
    return responses, event, output


def write_event(event: Path, *, attempt: int = 1, conclusion: str = "success") -> None:
    event.write_text(
        json.dumps(
            {
                "workflow_run": {
                    "head_sha": MAIN,
                    "id": 9,
                    "run_attempt": attempt,
                    "conclusion": conclusion,
                }
            }
        ),
        encoding="utf-8",
    )


def attempt_jobs(jobs: dict[str, str]) -> list[dict[str, Any]]:
    return [{"jobs": [{"name": name, "conclusion": result}]} for name, result in jobs.items()]


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_the_proven_attempt_routes_to_sonar_main(
    landing: tuple[dict[str, Any], Path, Path], conclusion: str
) -> None:
    responses, event, output = landing
    write_event(event, conclusion=conclusion)
    responses[f"{ATTEMPT}/1/jobs?per_page=100"] = attempt_jobs(PROVEN)

    sonar_main.main()

    assert output.read_text(encoding="utf-8") == "analyse=true\n"


def test_the_unproven_attempt_is_analysed_by_ci(
    landing: tuple[dict[str, Any], Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    responses, event, output = landing
    write_event(event)
    responses[f"{ATTEMPT}/1/jobs?per_page=100"] = attempt_jobs(dict.fromkeys(PROVEN, "success"))

    sonar_main.main()

    assert not output.exists()
    assert "did not skip coverage using a merge queue proof" in capsys.readouterr().out


@pytest.mark.parametrize("sonar", ["skipped", "success", "failure"])
def test_an_earlier_attempt_keeps_its_analysis_on_a_ci_rerun(
    landing: tuple[dict[str, Any], Path, Path], capsys: pytest.CaptureFixture[str], sonar: str
) -> None:
    responses, event, output = landing
    write_event(event, attempt=2)
    earlier = (
        PROVEN
        if sonar == "skipped"
        else dict.fromkeys(PROVEN, "success") | {"Sonar quality gate": sonar}
    )
    responses[f"{ATTEMPT}/1/jobs?per_page=100"] = attempt_jobs(earlier)
    responses[f"{ATTEMPT}/2/jobs?per_page=100"] = attempt_jobs(PROVEN)
    responses[f"{ATTEMPT}/1"] = {"conclusion": "success"}

    sonar_main.main()

    assert not output.exists()
    assert "CI attempt 1 owns the Sonar analysis" in capsys.readouterr().out


def test_a_cancelled_proven_attempt_leaves_ownership_to_its_rerun(
    landing: tuple[dict[str, Any], Path, Path],
) -> None:
    responses, event, output = landing
    write_event(event, attempt=2)
    for number in (1, 2):
        responses[f"{ATTEMPT}/{number}/jobs?per_page=100"] = attempt_jobs(PROVEN)
    responses[f"{ATTEMPT}/1"] = {"conclusion": "cancelled"}

    sonar_main.main()

    assert output.read_text(encoding="utf-8") == "analyse=true\n"


@pytest.mark.parametrize("conclusion", ["cancelled", "success"])
def test_a_cancelled_or_superseded_run_skips_with_a_notice(
    landing: tuple[dict[str, Any], Path, Path], capsys: pytest.CaptureFixture[str], conclusion: str
) -> None:
    responses, event, output = landing
    write_event(event, conclusion=conclusion)
    responses[TIP_REF] = {"object": {"sha": HEAD}}

    sonar_main.main()

    assert not output.exists()
    notice = f"main is now at {HEAD}" if conclusion == "success" else "CI was cancelled"
    assert notice in capsys.readouterr().out


def test_a_commit_superseded_during_report_preparation_cannot_scan(
    landing: tuple[dict[str, Any], Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    responses, _, output = landing

    sonar_main.confirm_tip(MAIN)
    assert output.read_text(encoding="utf-8") == "analyse=true\n"
    output.unlink()
    responses[TIP_REF] = {"object": {"sha": HEAD}}

    sonar_main.confirm_tip(MAIN)

    assert not output.exists()
    assert f"main is now at {HEAD}" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["Sonar quality gate", "Static checks", "Browser scenarios"])
def test_a_missing_ci_job_conclusion_fails_visibly(
    landing: tuple[dict[str, Any], Path, Path], name: str
) -> None:
    responses, event, output = landing
    write_event(event)
    responses[f"{ATTEMPT}/1/jobs?per_page=100"] = attempt_jobs(
        {job: result for job, result in PROVEN.items() if job != name}
    )

    with pytest.raises(SystemExit, match=f"Missing CI job conclusions: {name}"):
        sonar_main.main()

    assert not output.exists()


@pytest.mark.parametrize("name", ["Static checks", "Browser scenarios"])
def test_a_repeated_independent_ci_job_conclusion_fails_visibly(
    landing: tuple[dict[str, Any], Path, Path], name: str
) -> None:
    responses, event, output = landing
    write_event(event)
    responses[f"{ATTEMPT}/1/jobs?per_page=100"] = [
        *attempt_jobs(PROVEN),
        *attempt_jobs({name: "skipped"}),
    ]

    with pytest.raises(SystemExit, match=f"CI attempt lists {name} more than once"):
        sonar_main.main()

    assert not output.exists()


def test_a_repository_without_sonar_enabled_skips_before_api_requests(
    landing: tuple[dict[str, Any], Path, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, output = landing
    monkeypatch.delenv("SONAR_ENABLED")

    sonar_main.main()

    assert not output.exists()
    assert "SONAR_ENABLED is not true" in capsys.readouterr().out


@pytest.fixture
def facts() -> dict[str, Any]:
    jobs = [
        {
            "name": name,
            "conclusion": "success",
            "started_at": "2026-12-07T09:05:00Z",
            "completed_at": "2026-12-07T09:07:00Z",
        }
        for name in (
            "Browser scenarios",
            "CI result",
            "Dependency audit",
            "Deployment checks",
            "Production images",
            "Python coverage",
            "Scientific libraries",
            "Sonar quality gate",
            "Static checks",
            "Web coverage",
            "Web production build",
        )
    ]
    jobs.extend(
        {
            "name": name,
            "conclusion": "skipped",
            "started_at": "2026-12-07T09:01:00Z",
            "completed_at": "2026-12-07T09:01:00Z",
        }
        for name in ("Check each tree once", "Proof from merge queue run")
    )
    return {
        "sha": MAIN,
        "repository": REPOSITORY,
        "workflow_id": 4,
        "sonar_enabled": True,
        "landings": [{"id": 11, "created_at": "2026-12-07T09:15:00Z"}],
        "main_runs": [{"id": 5, "head_sha": BASE, "created_at": "2026-12-07T08:00:00Z"}],
        "runs": [
            {
                "run": {
                    "id": 10,
                    "run_attempt": 1,
                    "workflow_id": 4,
                    "path": ".github/workflows/ci.yml",
                    "repository": REPOSITORY,
                    "head_repository": REPOSITORY,
                    "head_branch": f"gh-readonly-queue/main/pr-7-{BASE}",
                    "head_sha": MAIN,
                    "event": "merge_group",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": "2026-12-07T09:00:00Z",
                    "run_started_at": "2026-12-07T09:00:00Z",
                },
                "jobs": jobs,
                "artifacts": [
                    {
                        "id": identifier,
                        "name": name,
                        "expired": False,
                        "head_sha": MAIN,
                        "created_at": created,
                    }
                    for identifier, name, created in (
                        (22, "coverage", "2026-12-07T09:05:02Z"),
                        (23, "web-coverage", "2026-12-07T09:06:32Z"),
                    )
                ],
            }
        ],
    }


@pytest.fixture
def landed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    paths = ["src/example.py"]
    monkeypatch.setattr(
        release_authorization,
        "landed_paths",
        lambda root, base, sha: paths if (root, base, sha) == (CHECKOUT, BASE, MAIN) else None,
    )
    return paths


@pytest.fixture
def command_output(
    facts: dict[str, Any],
    landed: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    (tmp_path / "merge-proof.json").write_text(json.dumps(facts), encoding="utf-8")
    output = tmp_path / "output"
    monkeypatch.setenv("MAIN_SHA", MAIN)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(CHECKOUT)
    return output


def test_reports_come_from_the_merge_queue_run_that_proved_the_landing(
    facts: dict[str, Any], landed: list[str]
) -> None:
    assert sonar_coverage.select_reports(facts, CHECKOUT, MAIN) == {
        "run": 10,
        "python": 22,
        "web": 23,
    }


def test_reports_come_from_the_pull_request_run_a_group_reused(
    facts: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    group = facts["runs"][0]
    tested = {
        "run": {"id": 8, "head_sha": HEAD},
        "jobs": group["jobs"],
        "artifacts": [artifact | {"head_sha": HEAD} for artifact in group["artifacts"]],
    }
    tested["artifacts"][0]["id"] = 32
    group["pull_request"] = {"runs": [tested]}
    monkeypatch.setattr(
        release_authorization,
        "prove_landing",
        lambda _root, _facts, _sha: release_authorization.Proof(10, 8),
    )

    assert sonar_coverage.select_reports(facts, CHECKOUT, MAIN) == {
        "run": 8,
        "python": 32,
        "web": 23,
    }


def test_the_step_hands_on_both_reports_and_their_run(command_output: Path) -> None:
    sonar_coverage.main()

    assert command_output.read_text(encoding="utf-8").splitlines() == [
        "run=10",
        "python=22",
        "web=23",
    ]


def test_lookup_failure_fails_the_step_without_exporting_reports(command_output: Path) -> None:
    proof_path = command_output.with_name("merge-proof.json")
    proof_path.write_text('{"error": "GitHub API unavailable"}', encoding="utf-8")

    with pytest.raises(SystemExit, match=r"Cannot analyse main.*GitHub API unavailable"):
        sonar_coverage.main()

    assert not command_output.exists()


def test_reports_cannot_be_used_for_a_landing_that_gained_a_pipeline_change(
    facts: dict[str, Any], landed: list[str]
) -> None:
    landed.append("deploy/x.sh")

    with pytest.raises(UnprovenError, match=r"pipeline change from .* \(deploy/x\.sh\)"):
        sonar_coverage.select_reports(facts, CHECKOUT, MAIN)


def test_reports_from_another_repositorys_run_cannot_be_used(
    facts: dict[str, Any], landed: list[str]
) -> None:
    facts["runs"][0]["run"]["head_repository"] = "fork/repository"

    with pytest.raises(UnprovenError, match="No merge queue run of this repository tested"):
        sonar_coverage.select_reports(facts, CHECKOUT, MAIN)


@pytest.mark.parametrize(
    "changes",
    [
        {"expired": True},
        {"head_sha": BASE},
        {"created_at": "2026-12-07T09:08:00Z"},
        {"id": True},
        {"id": 0},
    ],
)
def test_the_web_report_must_belong_to_its_successful_job(
    facts: dict[str, Any], landed: list[str], changes: dict[str, Any]
) -> None:
    facts["runs"][0]["artifacts"][1].update(changes)
    with pytest.raises(
        ValueError, match="Expected one live web-coverage artifact from Web coverage"
    ):
        sonar_coverage.select_reports(facts, CHECKOUT, MAIN)


def test_a_coverage_report_from_outside_its_job_is_not_selected(
    facts: dict[str, Any], landed: list[str]
) -> None:
    artifacts = facts["runs"][0]["artifacts"]
    artifacts.append(artifacts[0] | {"id": 21, "created_at": "2026-12-07T09:04:58Z"})

    assert sonar_coverage.select_reports(facts, CHECKOUT, MAIN)["python"] == 22


def test_ambiguous_python_coverage_is_refused(facts: dict[str, Any], landed: list[str]) -> None:
    artifacts = facts["runs"][0]["artifacts"]
    artifacts.append(artifacts[0] | {"id": 25})
    with pytest.raises(
        ValueError, match="Expected one live coverage artifact from Python coverage"
    ):
        sonar_coverage.select_reports(facts, CHECKOUT, MAIN)


@pytest.fixture
def downloaded_reports(tmp_path: Path) -> tuple[Path, Path]:
    downloads = tmp_path / "downloads"
    for language, member in (("python", "coverage.xml"), ("web", "lcov.info")):
        directory = downloads / f"sonar-{language}"
        directory.mkdir(parents=True)
        with ZipFile(directory / "artifact.zip", "w") as archive:
            archive.writestr(member, f"{language} report")
    return downloads, tmp_path / "checkout"


def test_staging_streams_the_reports_to_the_scanner_paths(
    downloaded_reports: tuple[Path, Path],
) -> None:
    downloads, checkout = downloaded_reports
    configuration = (WORKFLOWS.parents[1] / "sonar-project.properties").read_text(encoding="utf-8")
    properties = dict(line.split("=", 1) for line in configuration.splitlines())

    sonar_coverage.stage_reports(downloads, checkout)

    assert (
        checkout / properties["sonar.python.coverage.reportPaths"]
    ).read_bytes() == b"python report"
    assert (
        checkout / properties["sonar.javascript.lcov.reportPaths"]
    ).read_bytes() == b"web report"


@pytest.mark.parametrize(
    "entries",
    [
        {"coverage.xml": ""},
        {"coverage.xml": "report", "../unexpected": "payload"},
        {"nested/coverage.xml": "report"},
    ],
)
def test_staging_refuses_an_unexpected_or_empty_report(
    downloaded_reports: tuple[Path, Path], entries: dict[str, str]
) -> None:
    downloads, checkout = downloaded_reports
    with ZipFile(downloads / "sonar-python/artifact.zip", "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)

    with pytest.raises(SystemExit, match=r"Expected only a nonempty coverage\.xml in the archive"):
        sonar_coverage.stage_reports(downloads, checkout)

    assert not checkout.exists()
    assert not (checkout.parent / "unexpected").exists()


@pytest.mark.parametrize("extra_archive", [False, True])
def test_staging_refuses_an_invalid_or_ambiguous_download(
    downloaded_reports: tuple[Path, Path], extra_archive: bool
) -> None:
    downloads, checkout = downloaded_reports
    name = "another.zip" if extra_archive else "artifact.zip"
    (downloads / "sonar-python" / name).write_bytes(b"not a ZIP archive")

    with pytest.raises(SystemExit, match="Cannot stage Sonar coverage"):
        sonar_coverage.stage_reports(downloads, checkout)

    assert not checkout.exists()


def _routed_files(routing_checkout: Mapping[str, Any]) -> list[str]:
    return [
        pattern.removeprefix("/")
        for pattern in routing_checkout["with"]["sparse-checkout"].splitlines()
    ]


def _under_workspace(workspace: Path, relative: str) -> Path:
    resolved = (workspace / relative).resolve()
    if not resolved.is_relative_to(workspace.resolve()):
        raise ValueError(f"Repository path '{resolved}' is not under '{workspace.resolve()}'")
    return resolved


def _place_routed_files(workspace: Path, routing_checkout: Mapping[str, Any]) -> Path:
    routing_path = str(routing_checkout["with"]["path"])
    routing = _under_workspace(workspace, routing_path)
    copies = [
        (_under_workspace(CHECKOUT, path), _under_workspace(workspace, f"{routing_path}/{path}"))
        for path in _routed_files(routing_checkout)
    ]
    for source, destination in copies:
        destination.parent.mkdir(parents=True, exist_ok=True)
        copyfile(source, destination)
    return routing


def _check_out(workspace: Path, source: Path, sha: str, options: dict[str, Any]) -> Path:
    # The git sequence of the pinned checkout action, as its source and the hosted log show it.
    root = _under_workspace(workspace, str(options.get("path", ".")))
    if (root / ".git").is_dir():
        git(root, "clean", "-ffdx")
        git(root, "reset", "--hard", "HEAD")
    else:
        root.mkdir(parents=True, exist_ok=True)
        removed = Path(mkdtemp(dir=workspace.parent))
        for entry in root.iterdir():
            entry.rename(removed / entry.name)
        git(root, "init", "--quiet")
        git(root, "remote", "add", "origin", str(source))
    git(root, "fetch", "--quiet", "origin", sha)
    if "sparse-checkout" in options:
        assert options["sparse-checkout-cone-mode"] is False
        git(root, "config", "core.sparseCheckout", "true")
        patterns = root / git(root, "rev-parse", "--git-path", "info/sparse-checkout")
        patterns.parent.mkdir(exist_ok=True)
        with patterns.open("a", encoding="utf-8", newline="") as stream:
            stream.write("\n" + "\n".join(options["sparse-checkout"].splitlines()) + "\n")
    else:
        git(root, "sparse-checkout", "disable")
        git(root, "config", "--local", "--unset-all", "extensions.worktreeConfig", check=False)
    git(root, "checkout", "--quiet", "--force", sha)
    return root


def _working_tree(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


def test_the_analysed_checkout_holds_the_landed_tree_not_the_routing_patterns(
    tmp_path: Path,
) -> None:
    routing_checkout, route, checkout, *_ = workflow("sonar-main.yml")["jobs"]["sonar"]["steps"]
    routed = _routed_files(routing_checkout)
    landed = {*routed, "scripts/sonar_coverage.py", "sonar-project.properties"}
    source = tmp_path / "source"
    for path in landed:
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text(path, encoding="utf-8")
    git(source, "init", "--quiet")
    git(source, "add", "--all")
    git(source, "commit", "--quiet", "--message", "landing")
    sha = git(source, "rev-parse", "HEAD")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    _check_out(workspace, source, sha, routing_checkout["with"])
    assert _working_tree(workspace / route.get("working-directory", ".")) == set(routed)

    analysed = _check_out(workspace, source, sha, checkout["with"])
    assert analysed == workspace
    assert _working_tree(analysed) == landed


@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute"])
def test_the_checkout_replay_refuses_a_path_outside_its_workspace(
    tmp_path: Path, absolute: bool
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "landed.txt").write_text("landed", encoding="utf-8")
    git(source, "init", "--quiet")
    git(source, "add", "--all")
    git(source, "commit", "--quiet", "--message", "landing")
    sha = git(source, "rev-parse", "HEAD")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel.txt").write_text("kept", encoding="utf-8")
    entries = set(tmp_path.iterdir())

    with pytest.raises(ValueError, match="is not under"):
        _check_out(
            workspace,
            source,
            sha,
            {"path": str(outside) if absolute else "../outside", "persist-credentials": False},
        )

    assert (outside / "sentinel.txt").read_text(encoding="utf-8") == "kept"
    assert not (outside / ".git").exists()
    assert set(tmp_path.iterdir()) == entries


@pytest.mark.parametrize(
    ("path", "pattern"),
    [("../outside", "/scripts/sonar_main.py"), ("routing", "/../../outside.py")],
    ids=["routing-path", "sparse-pattern"],
)
def test_placing_the_routed_files_refuses_a_path_outside_the_workspace(
    tmp_path: Path, path: str, pattern: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    routing_checkout = {"with": {"path": path, "sparse-checkout": f"{pattern}\n"}}

    with pytest.raises(ValueError, match="is not under"):
        _place_routed_files(workspace, routing_checkout)

    assert [entry for entry in tmp_path.rglob("*") if not entry.is_relative_to(workspace)] == []


def test_sonar_main_routes_from_only_the_sparse_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    routing_checkout, route, *_ = workflow("sonar-main.yml")["jobs"]["sonar"]["steps"]
    routing = _place_routed_files(tmp_path, routing_checkout)

    monkeypatch.delenv("SONAR_ENABLED", raising=False)
    _, *arguments = route["run"].split()
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-E", "-S", *arguments],
        cwd=routing,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "::notice::Skipping Sonar main because SONAR_ENABLED is not true.\n"


def test_proven_main_analysis_runs_outside_release_ci_with_read_only_permissions() -> None:
    document = workflow("sonar-main.yml")
    assert document[True] == {
        "workflow_run": {"workflows": ["CI"], "types": ["completed"], "branches": ["main"]}
    }
    assert document["permissions"] == {
        "actions": "read",
        "contents": "read",
        "pull-requests": "read",
    }
    assert "concurrency" not in document
    job = document["jobs"]["sonar"]
    assert job["concurrency"] == {
        "group": "sonar-main",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert job["if"].split(" && ") == [
        "github.ref == 'refs/heads/main'",
        "github.event.workflow_run.event == 'push'",
        "github.event.workflow_run.path == '.github/workflows/ci.yml'",
        "github.event.workflow_run.repository.full_name == github.repository",
        "github.event.workflow_run.head_repository.full_name == github.repository",
        "github.event.workflow_run.head_branch == 'main'",
    ]
    routing_checkout, route, checkout, validate, *report_steps, confirm, scan = job["steps"]
    assert job["env"] == {"SONAR_ENABLED": "${{ vars.SONAR_ENABLED }}"}
    assert routing_checkout["uses"] == checkout["uses"]
    assert routing_checkout["with"] == {
        "ref": "${{ github.workflow_sha }}",
        "path": "routing",
        "persist-credentials": False,
        "sparse-checkout-cone-mode": False,
        "sparse-checkout": (
            "/deploy/__init__.py\n/deploy/isolated_git.py\n/deploy/release_authorization.py\n"
            "/scripts/__init__.py\n/scripts/sonar_main.py\n"
        ),
    }
    assert route["id"] == "landing"
    assert run_directory(document, job, route) == routing_checkout["with"]["path"]
    assert route["run"] == "python3 -m scripts.sonar_main"
    assert route["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert confirm["env"] == {**route["env"], "MAIN_SHA": SOURCE_SHA}
    assert checkout["with"] == {
        "ref": SOURCE_SHA,
        "fetch-depth": 0,
        "persist-credentials": False,
    }
    assert all(
        candidate.get("if") == PROVEN_ONLY
        for candidate in [checkout, validate, *report_steps, confirm]
    )
    run_steps = [
        candidate for candidate in [validate, *report_steps, confirm] if "run" in candidate
    ]
    assert {run_directory(document, job, candidate) for candidate in run_steps} == {"."}
    assert scan["with"].keys() == {"args"}
    assert report_steps[-1]["run"] == "python3 -m scripts.sonar_coverage --stage"
    assert confirm["run"] == 'python3 -m scripts.sonar_main --confirm-tip "$MAIN_SHA"'
    assert confirm["id"] == "tip"
    assert scan["if"] == "steps.tip.outputs.analyse == 'true'"
    assert "continue-on-error" not in str(job)


def test_ci_analyses_main_in_turn_with_sonar_main_and_only_at_its_tip() -> None:
    sonar = ci_jobs()["sonar"]
    confirm = step(sonar, "Confirm main has not moved before analysis")

    assert sonar["concurrency"] == workflow("sonar-main.yml")["jobs"]["sonar"]["concurrency"] | {
        "group": (
            "${{ github.ref == 'refs/heads/main' && 'sonar-main' || "
            "format('sonar-{0}', github.run_id) }}"
        )
    }
    assert confirm["id"] == "tip"
    assert confirm["if"] == "github.ref == 'refs/heads/main'"
    assert confirm["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert confirm["run"] == 'python3 -m scripts.sonar_main --confirm-tip "$GITHUB_SHA"'


def test_main_and_ci_scan_with_the_same_configuration_and_producer_names() -> None:
    ci = ci_jobs()
    main = workflow("sonar-main.yml")["jobs"]["sonar"]
    *prior, scan = main["steps"]
    ci_scan_first, ci_scan_retry = [
        candidate
        for candidate in ci["sonar"]["steps"]
        if candidate.get("uses", "").startswith("SonarSource/sonarqube-scan-action@")
    ]
    assert scan["uses"] == ci_scan_first["uses"] == ci_scan_retry["uses"]
    assert scan["env"] == ci_scan_first["env"] == ci_scan_retry["env"]
    assert scan["with"]["args"] == f"-Dsonar.branch.name=main -Dsonar.scm.revision={SOURCE_SHA}"
    validate = step(main, "Validate Sonar configuration")
    ci_validate = step(ci["sonar"], validate["name"])
    ci_first, *ci_rest = ci["sonar"]["steps"]
    assert ci_first == ci_validate
    assert [candidate for candidate in ci_rest if "SONAR_TOKEN" in str(candidate)] == [
        ci_scan_first,
        ci_scan_retry,
    ]
    assert validate["run"] == ci_validate["run"]
    assert "scripts/" not in validate["run"]
    assert validate["env"] == ci_validate["env"] == scan["env"]
    assert all("SONAR_TOKEN" not in str(candidate) for candidate in prior if candidate != validate)

    assert {
        job: ci[job]["name"]
        for job in (
            "merge_proof",
            "python_coverage",
            "web_coverage",
            "scientific",
            "static",
            "browser_scenarios",
            "sonar",
        )
    } == {
        "merge_proof": "Proof from merge queue run",
        "python_coverage": "Python coverage",
        "web_coverage": "Web coverage",
        "scientific": "Scientific libraries",
        "static": "Static checks",
        "browser_scenarios": "Browser scenarios",
        "sonar": "Sonar quality gate",
    }

    for language, artifact in (("python", "coverage"), ("web", "web-coverage")):
        (upload,) = [
            candidate
            for candidate in ci[f"{language}_coverage"]["steps"]
            if candidate.get("id") == artifact
        ]
        assert upload["with"]["name"] == artifact
        reference = f"${{{{ steps.reports.outputs.{language} }}}}"
        (download,) = [
            candidate["with"]
            for candidate in prior
            if candidate.get("with", {}).get("artifact-ids") == reference
        ]
        assert download["run-id"] == "${{ steps.reports.outputs.run }}"
        assert download["github-token"] == "${{ github.token }}"
        assert download["digest-mismatch"] == "error"
        assert download["skip-decompress"] is True
        assert download["path"] == f"${{{{ runner.temp }}}}/sonar-{language}"
