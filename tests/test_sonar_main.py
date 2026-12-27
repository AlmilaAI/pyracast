import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from deploy import release_authorization
from deploy.release_authorization import UnprovenError
from scripts import sonar_coverage, sonar_main
from tests.support.workflows import WORKFLOWS, ci_jobs, step, workflow

MAIN = "a" * 40
BASE = "b" * 40
HEAD = "d" * 40
REPOSITORY = "owner/repository"
CHECKOUT = Path(__file__).resolve().parents[1]
TIP_REF = f"repos/{REPOSITORY}/git/ref/heads/main"


@pytest.fixture
def analysis_of(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], str]:
    """The step output of the analysis of MAIN while main is at the given commit."""

    def analysis(tip: str) -> str:
        def request(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            assert command == ["gh", "api", TIP_REF]
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(answer))

        answer = {"object": {"sha": tip}}
        output = tmp_path / "output"
        output.write_text("", encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", request)
        monkeypatch.setenv("GITHUB_SHA", MAIN)
        monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        sonar_main.main()
        return output.read_text(encoding="utf-8")

    return analysis


def test_only_the_tip_of_main_is_analysed(
    analysis_of: Callable[[str], str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert analysis_of(MAIN) == "analyse=true\n"
    assert capsys.readouterr().out == ""

    assert analysis_of(HEAD) == ""
    assert f"main is now at {HEAD}" in capsys.readouterr().out


def test_an_unreadable_tip_fails_visibly(analysis_of: Callable[[str], str]) -> None:
    with pytest.raises(SystemExit, match="did not return a commit SHA"):
        analysis_of("main")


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
            "Web static checks",
        )
    ]
    jobs.extend(
        {
            "name": name,
            "conclusion": "skipped",
            "started_at": "2026-12-07T09:01:00Z",
            "completed_at": "2026-12-07T09:01:00Z",
        }
        for name in ("Proof from pull request run",)
    )
    return {
        "sha": MAIN,
        "repository": REPOSITORY,
        "workflow_id": 4,
        "sonar_enabled": True,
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
                    for identifier, name, created in ((23, "web-coverage", "2026-12-07T09:06:32Z"),)
                ],
            }
        ],
    }


@pytest.fixture
def command_output(
    facts: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    (tmp_path / "merge-proof.json").write_text(json.dumps(facts), encoding="utf-8")
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_SHA", MAIN)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(CHECKOUT)
    return output


def test_reports_come_from_the_merge_queue_run_that_proved_the_landing(
    facts: dict[str, Any],
) -> None:
    assert sonar_coverage.select_reports(facts, CHECKOUT, MAIN) == {
        "run": 10,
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

    assert sonar_coverage.select_reports(facts, CHECKOUT, MAIN) == {"run": 8, "web": 32}


def test_the_step_hands_on_the_web_report_and_its_run(command_output: Path) -> None:
    sonar_coverage.main()

    assert command_output.read_text(encoding="utf-8").splitlines() == [
        "run=10",
        "web=23",
    ]


def test_lookup_failure_fails_the_step_without_exporting_reports(command_output: Path) -> None:
    proof_path = command_output.with_name("merge-proof.json")
    proof_path.write_text('{"error": "GitHub API unavailable"}', encoding="utf-8")

    with pytest.raises(SystemExit, match=r"Cannot analyse main.*GitHub API unavailable"):
        sonar_coverage.main()

    assert not command_output.exists()


def test_reports_from_another_repositorys_run_cannot_be_used(facts: dict[str, Any]) -> None:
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
    facts: dict[str, Any], changes: dict[str, Any]
) -> None:
    facts["runs"][0]["artifacts"][0].update(changes)
    with pytest.raises(
        ValueError, match="Expected one live web-coverage artifact from Web coverage"
    ):
        sonar_coverage.select_reports(facts, CHECKOUT, MAIN)


def test_a_coverage_report_from_outside_its_job_is_not_selected(facts: dict[str, Any]) -> None:
    artifacts = facts["runs"][0]["artifacts"]
    artifacts.append(artifacts[0] | {"id": 21, "created_at": "2026-12-07T09:04:58Z"})

    assert sonar_coverage.select_reports(facts, CHECKOUT, MAIN)["web"] == 23


def test_ambiguous_web_coverage_is_refused(facts: dict[str, Any]) -> None:
    artifacts = facts["runs"][0]["artifacts"]
    artifacts.append(artifacts[0] | {"id": 25})
    with pytest.raises(
        ValueError, match="Expected one live web-coverage artifact from Web coverage"
    ):
        sonar_coverage.select_reports(facts, CHECKOUT, MAIN)


@pytest.fixture
def downloaded_report(tmp_path: Path) -> tuple[Path, Path]:
    downloads = tmp_path / "downloads"
    directory = downloads / "sonar-web"
    directory.mkdir(parents=True)
    with ZipFile(directory / "artifact.zip", "w") as archive:
        archive.writestr("lcov.info", "web report")
    return downloads, tmp_path / "checkout"


def test_staging_streams_the_report_to_the_scanner_path(
    downloaded_report: tuple[Path, Path],
) -> None:
    downloads, checkout = downloaded_report
    configuration = (WORKFLOWS.parents[1] / "sonar-project.properties").read_text(encoding="utf-8")
    properties = dict(
        line.split("=", 1) for line in configuration.splitlines() if not line.startswith("#")
    )

    sonar_coverage.stage_report(downloads, checkout)

    assert (
        checkout / properties["sonar.javascript.lcov.reportPaths"]
    ).read_bytes() == b"web report"
    assert "sonar.python.coverage.reportPaths" not in properties


@pytest.mark.parametrize(
    "entries",
    [
        {"lcov.info": ""},
        {"lcov.info": "report", "../unexpected": "payload"},
        {"nested/lcov.info": "report"},
    ],
)
def test_staging_refuses_an_unexpected_or_empty_report(
    downloaded_report: tuple[Path, Path], entries: dict[str, str]
) -> None:
    downloads, checkout = downloaded_report
    with ZipFile(downloads / "sonar-web/artifact.zip", "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)

    with pytest.raises(SystemExit, match=r"Expected only a nonempty lcov\.info in the archive"):
        sonar_coverage.stage_report(downloads, checkout)

    assert not checkout.exists()
    assert not (checkout.parent / "unexpected").exists()


@pytest.mark.parametrize("extra_archive", [False, True])
def test_staging_refuses_an_invalid_or_ambiguous_download(
    downloaded_report: tuple[Path, Path], extra_archive: bool
) -> None:
    downloads, checkout = downloaded_report
    name = "another.zip" if extra_archive else "artifact.zip"
    (downloads / "sonar-web" / name).write_bytes(b"not a ZIP archive")

    with pytest.raises(SystemExit, match="Cannot stage Sonar coverage"):
        sonar_coverage.stage_report(downloads, checkout)

    assert not checkout.exists()


def test_each_landing_starts_the_analysis_of_its_proven_reports_with_read_only_permissions() -> (
    None
):
    document = workflow("sonar-main.yml")
    job = document["jobs"]["sonar"]
    names = [
        candidate.get("name", candidate.get("uses", "").split("@")[0]) for candidate in job["steps"]
    ]

    assert document[True] == {"push": {"branches": ["main"]}}
    assert document["permissions"] == {
        "actions": "read",
        "contents": "read",
        "pull-requests": "read",
    }
    assert "concurrency" not in document
    assert job["concurrency"] == {
        "group": "sonar-main",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert job["if"] == "vars.SONAR_ENABLED == 'true'"
    assert names == [
        "actions/checkout",
        "Validate Sonar configuration",
        "Collect the merge queue proof for this landing",
        "Select the web report from the verified tree",
        "actions/download-artifact",
        "Stage only the coverage report",
        "Confirm main has not moved before analysis",
        "SonarSource/sonarqube-scan-action",
    ]
    checkout, _, collect, select, _, stage, confirm, scan = job["steps"]
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert collect["env"] == {"SONAR_ENABLED": "${{ vars.SONAR_ENABLED }}"}
    assert "landedFacts({ github, context })" in collect["with"]["script"]
    assert select["run"] == "python3 -m scripts.sonar_coverage"
    assert stage["run"] == "python3 -m scripts.sonar_coverage --stage"
    assert confirm["id"] == "tip"
    assert confirm["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert confirm["run"] == "python3 -m scripts.sonar_main"
    assert scan["if"] == "steps.tip.outputs.analyse == 'true'"
    assert scan["with"].keys() == {"args"}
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
    assert confirm["run"] == "python3 -m scripts.sonar_main"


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
    assert scan["with"]["args"] == "-Dsonar.branch.name=main -Dsonar.scm.revision=${{ github.sha }}"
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
            "web_static",
            "sonar",
        )
    } == {
        "merge_proof": "Proof from pull request run",
        "python_coverage": "Python coverage",
        "web_coverage": "Web coverage",
        "scientific": "Scientific libraries",
        "static": "Static checks",
        "web_static": "Web static checks",
        "sonar": "Sonar quality gate",
    }

    (upload,) = [
        candidate
        for candidate in ci["web_coverage"]["steps"]
        if candidate.get("id") == "web-coverage"
    ]
    assert upload["with"]["name"] == "web-coverage"
    (download,) = [
        candidate["with"] for candidate in prior if "artifact-ids" in candidate.get("with", {})
    ]
    assert download["artifact-ids"] == "${{ steps.reports.outputs.web }}"
    assert download["run-id"] == "${{ steps.reports.outputs.run }}"
    assert download["github-token"] == "${{ github.token }}"
    assert download["digest-mismatch"] == "error"
    assert download["skip-decompress"] is True
    assert download["path"] == "${{ runner.temp }}/sonar-web"
