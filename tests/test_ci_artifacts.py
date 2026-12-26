import re
from typing import Any

from deploy import release_authorization
from tests.support.workflows import WORKFLOWS, ci_jobs, release_jobs, step, workflow

SONAR = WORKFLOWS.parents[1] / "sonar-project.properties"
UPLOAD = "actions/upload-artifact@"
DOWNLOAD = "actions/download-artifact@"
REPORTS = (
    "test-results",
    "test-durations",
    "playwright-results-",
    "playwright-production-results-",
)
GUARD = "Require the artifacts the producing jobs uploaded"
NEEDS_OUTPUT = re.compile(r"\$\{\{ needs\.(?P<job>[\w-]+)\.outputs\.(?P<key>[\w-]+) \}\}")
# A merge queue group that reuses its pull request run reads that run's reports instead.
REUSED_REPORT = re.compile(r"needs\.merge_proof\.outputs\.(?:web-)?coverage \|\| ")
ENV = re.compile(r"\$\{\{ env\.(?P<name>\w+) \}\}")
UPLOADED_ID = re.compile(r"steps\.(?P<step>[\w-]+)\.outputs\.artifact-id")
SHA = "a" * 40


def uses(candidate: dict[str, Any], action: str) -> bool:
    return str(candidate.get("uses", "")).startswith(action)


def uploads() -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (path.name, identifier, candidate)
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for identifier, job in workflow(path.name)["jobs"].items()
        for candidate in job["steps"]
        if uses(candidate, UPLOAD)
    ]


def downloads(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [candidate for candidate in job["steps"] if uses(candidate, DOWNLOAD)]


def needed(job: dict[str, Any]) -> list[str]:
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else list(value)


def artifact_references(job: dict[str, Any], download: dict[str, Any]) -> list[str]:
    match = ENV.fullmatch(str(download["with"].get("artifact-ids", "")))
    if match is None:
        return []
    return REUSED_REPORT.sub("", str(job.get("env", {}).get(match["name"], ""))).split(",")


def upload_behind(producer: dict[str, Any], key: str) -> dict[str, Any]:
    (identifier,) = [match["step"] for match in UPLOADED_ID.finditer(producer["outputs"][key])]
    steps: list[dict[str, Any]] = producer["steps"]
    (upload,) = [candidate for candidate in steps if candidate.get("id") == identifier]
    assert uses(upload, UPLOAD)
    return upload


def matrix_uploads_behind(producer: dict[str, Any], keys: list[str]) -> None:
    (handed,) = [candidate for candidate in producer["steps"] if uses(candidate, UPLOAD)]
    made = step(producer, "Name the archive and its digest")
    legs = [leg["image"] for leg in producer["strategy"]["matrix"]["include"]]

    assert keys == legs
    assert producer["outputs"] == {
        key: f"${{{{ steps.{made['id']}.outputs.{key} }}}}"
        for leg in legs
        for key in (leg, f"{leg}-digest")
    }
    assert made["env"] == {
        "IMAGE": "${{ matrix.image }}",
        "ARTIFACT": f"${{{{ steps.{handed['id']}.outputs.artifact-id }}}}",
        "DIGEST": "${{ steps.build.outputs.digest }}",
    }
    assert made["run"].splitlines() == [
        'digest=${DIGEST:-$(cat "$RUNNER_TEMP/image/$IMAGE.digest")}',
        """printf '%s\\n' "$IMAGE=$ARTIFACT" "$IMAGE-digest=$digest" >> "$GITHUB_OUTPUT\"""",
    ]


def outputs_read_by_downloads() -> set[tuple[str, str]]:
    read: set[tuple[str, str]] = set()
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job in workflow(path.name)["jobs"].values():
            for download in downloads(job):
                for reference in artifact_references(job, download):
                    if match := NEEDS_OUTPUT.fullmatch(reference):
                        read.add((match["job"], match["key"]))
    return read


def test_every_uploaded_artifact_has_a_consumer_or_is_a_report() -> None:
    read = outputs_read_by_downloads()

    for source, identifier, upload in uploads():
        name = upload["with"]["name"]
        if name.startswith(REPORTS):
            producer = workflow(source)["jobs"][identifier]
            if "id" in upload:
                assert all(
                    f"steps.{upload['id']}.outputs.artifact-id" not in value
                    for value in producer.get("outputs", {}).values()
                ), name
        elif name.startswith("release-images-"):
            assert (source, identifier) == ("ci.yml", "images")
            assert (identifier, "artifact") in read
        elif name.startswith("${{ steps.support.outputs."):
            assert (source, identifier) == ("release.yml", "deploy")
        elif name.startswith("production-image-"):
            assert (source, identifier) == ("ci.yml", "image_build")
            legs = ci_jobs()[identifier]["strategy"]["matrix"]["include"]
            assert {(identifier, leg["image"]) for leg in legs} <= read
        elif name.startswith("ci-tree-"):
            assert (source, identifier) == ("ci.yml", "same_tree")
            assert "listArtifactsForRepo" in str(ci_jobs()[identifier]["steps"])
        elif name.startswith(release_authorization.REUSED_RUN_PREFIX):
            assert (source, identifier) == ("ci.yml", "merge_proof")
        elif name.startswith(("python-part-", "web-part-")):
            suite = name.split("-")[0]
            assert (source, identifier) == ("ci.yml", f"{suite}_part")
            assert any(
                step["with"].get("pattern") == f"{suite}-part-*"
                for step in downloads(ci_jobs()[f"{suite}_coverage"])
            )
        else:
            outputs = workflow(source)["jobs"][identifier].get("outputs", {})
            keys = {
                key
                for key, value in outputs.items()
                if f"steps.{upload.get('id')}.outputs.artifact-id" in value
            }
            assert keys, name
            assert {(identifier, key) for key in keys} <= read, name


def test_every_ci_download_reads_the_artifact_ids_its_producers_uploaded() -> None:
    jobs = ci_jobs()
    consumers = {identifier: job for identifier, job in jobs.items() if downloads(job)}
    # It reads an artifact of a Release run, not of this one.
    assert len(downloads(consumers.pop("image_build"))) == 1

    assert set(consumers) == {"sonar", "python_coverage", "web_coverage", "images", "image_checks"}
    for identifier, job in consumers.items():
        for download in downloads(job):
            options = download["with"]
            if "pattern" in options:
                assert set(options) == {
                    "pattern",
                    "path",
                    "merge-multiple",
                    "github-token",
                    "run-id",
                    "digest-mismatch",
                }
                assert options["merge-multiple"] is True
                assert options["github-token"] == "${{ github.token }}"
                assert options["run-id"] == "${{ github.run_id }}"
                assert options["digest-mismatch"] == "error"
                continue
            assert set(options) - {"path", "merge-multiple", "skip-decompress"} == {
                "artifact-ids",
                "github-token",
                "run-id",
                "digest-mismatch",
            }, identifier
            assert options["github-token"] == "${{ github.token }}"
            assert options["run-id"] == (
                "${{ env.COVERAGE_RUN }}" if identifier == "sonar" else "${{ github.run_id }}"
            )
            assert options["digest-mismatch"] == "error"
            variable = ENV.fullmatch(options["artifact-ids"])
            assert variable, identifier
            references = artifact_references(job, download)
            assert options.get("merge-multiple", False) is (len(references) > 1)
            read = [NEEDS_OUTPUT.fullmatch(reference) for reference in references]
            assert all(match and match["job"] in needed(job) for match in read), references
            if identifier == "images":
                matrix_uploads_behind(
                    jobs["image_build"], [match["key"] for match in read if match]
                )
            else:
                for match in filter(None, read):
                    upload_behind(jobs[match["job"]], match["key"])
            more = f"(,[0-9]+){{{len(references) - 1}}}" if len(references) > 1 else ""
            guard = step(job, GUARD)
            assert f"[[ ${variable['name']} =~ ^[0-9]+{more}$ ]]" in guard["run"].splitlines()
            assert job["steps"].index(guard) < job["steps"].index(download)
        assert job.get("permissions") == {"contents": "read", "actions": "read"}, identifier


def test_sonar_reads_both_reports_and_their_run_from_the_same_source() -> None:
    sonar = ci_jobs()["sonar"]

    assert sonar["env"] == {
        "COVERAGE_RUN": "${{ needs.merge_proof.outputs.run || github.run_id }}",
        "COVERAGE_ARTIFACT": (
            "${{ needs.merge_proof.outputs.coverage || needs.python_coverage.outputs.coverage }}"
        ),
        "WEB_COVERAGE_ARTIFACT": (
            "${{ needs.merge_proof.outputs.web-coverage || "
            "needs.web_coverage.outputs.web-coverage }}"
        ),
    }
    assert "[[ $COVERAGE_RUN =~ ^[0-9]+$ ]]" in step(sonar, GUARD)["run"].splitlines()


def test_sonar_stages_the_archive_of_each_report_its_producer_uploaded() -> None:
    jobs = ci_jobs()
    sonar = jobs["sonar"]
    delivered: dict[str, str] = {}
    for download in downloads(sonar):
        (reference,) = artifact_references(sonar, download)
        match = NEEDS_OUTPUT.fullmatch(reference)
        assert match, reference
        assert download["with"]["skip-decompress"] is True
        report = upload_behind(jobs[match["job"]], match["key"])["with"]["path"]
        delivered[download["with"]["path"]] = report

    assert delivered == {
        "${{ runner.temp }}/sonar-python": "coverage.xml",
        "${{ runner.temp }}/sonar-web": "web/coverage/lcov.info",
    }
    stage = step(sonar, "Stage only the coverage reports")
    assert stage["run"] == "python3 -m scripts.sonar_coverage --stage"
    assert sonar["steps"].index(stage) == sonar["steps"].index(downloads(sonar)[-1]) + 1


def test_sonar_project_identity_comes_from_the_repository_variables() -> None:
    properties = SONAR.read_text(encoding="utf-8").splitlines()
    sonar = ci_jobs()["sonar"]
    first_scan, retry_scan = [
        candidate for candidate in sonar["steps"] if uses(candidate, "SonarSource/")
    ]
    assert "sonar.projectKey=${env.SONAR_PROJECT_KEY}" in properties
    assert "sonar.organization=${env.SONAR_ORGANIZATION}" in properties
    expected_env = {
        "SONAR_TOKEN": "${{ secrets.SONAR_TOKEN }}",
        "SONAR_PROJECT_KEY": "${{ vars.SONAR_PROJECT_KEY }}",
        "SONAR_ORGANIZATION": "${{ vars.SONAR_ORGANIZATION }}",
    }
    expected_with = {
        "args": "${{ github.event_name == 'merge_group' && "
        "format('-Dsonar.pullrequest.key={0} -Dsonar.pullrequest.branch={1} "
        "-Dsonar.pullrequest.base=main', steps.queued.outputs.pull_request, "
        "steps.queued.outputs.branch) || '' }}"
    }
    assert first_scan["env"] == retry_scan["env"] == expected_env
    assert first_scan["with"] == retry_scan["with"] == expected_with


def test_no_consumer_derives_an_artifact_from_the_run_attempt() -> None:
    for identifier, job in ci_jobs().items():
        for download in downloads(job):
            assert "github.run_attempt" not in str(download), identifier


PART_TESTS = {"python": "tests", "web": "build_and_test"}


def test_only_a_closing_job_gathers_what_the_parts_of_its_matrix_uploaded() -> None:
    jobs = ci_jobs()
    patterns = {}
    for name, job in jobs.items():
        for download in downloads(job):
            if pattern := download["with"].get("pattern"):
                assert name not in patterns
                patterns[name] = pattern
                assert download["with"]["merge-multiple"] is True
                assert download["with"]["digest-mismatch"] == "error"
    assert patterns == {
        "python_coverage": "python-part-*",
        "web_coverage": "web-part-*",
    }

    for suite in ("python", "web"):
        job = jobs[f"{suite}_part"]
        (evidence,) = [
            candidate
            for candidate in job["steps"]
            if uses(candidate, UPLOAD) and candidate["with"]["name"].startswith(f"{suite}-part-")
        ]
        tests = PART_TESTS[suite]
        assert evidence["if"] == (
            f"${{{{ !cancelled() && (steps.{tests}.outcome == 'success' || "
            f"steps.{tests}.outcome == 'failure') }}}}"
        )
        assert evidence["with"]["name"] == f"{suite}-part-${{{{ matrix.part }}}}"
        assert all(
            f"{suite}-part-*/" in line
            for line in evidence["with"]["path"].splitlines()
            if line.strip()
        )
        assert evidence["with"]["if-no-files-found"] == "error"
        assert evidence["with"]["overwrite"] is True
        assert evidence["with"]["retention-days"] == 1


def test_the_release_reads_the_attempt_from_the_image_artifact_name_ci_uploads() -> None:
    (upload,) = [candidate for candidate in uploads() if candidate[1] == "images"]
    name = (
        upload[2]["with"]["name"]
        .replace("${{ github.sha }}", SHA)
        .replace("${{ github.run_attempt }}", "3")
    )
    match = release_authorization.IMAGE_ARTIFACT.fullmatch(name)

    assert match
    assert (match["sha"], match["attempt"]) == (SHA, "3")


def test_the_release_downloads_and_verifies_the_images_its_authorization_selected() -> None:
    jobs = release_jobs()

    for identifier in ("deploy",):
        (download,) = downloads(jobs[identifier])
        (verify,) = [
            candidate
            for candidate in jobs[identifier]["steps"]
            if "deploy/ci_images.py verify" in candidate.get("run", "")
        ]
        assert download["with"]["artifact-ids"] == "${{ needs.authorize.outputs.artifact_id }}"
        assert download["with"]["run-id"] == "${{ needs.authorize.outputs.ci_run_id }}"
        assert verify["env"] == {
            "CI_RUN_ID": "${{ needs.authorize.outputs.ci_run_id }}",
            "CI_RUN_ATTEMPT": "${{ needs.authorize.outputs.ci_run_attempt }}",
        }
        attempt_readers = [
            candidate.get("env")
            for candidate in jobs[identifier]["steps"]
            if "github.run_attempt" in str(candidate)
        ]
        assert "github.run_attempt" not in str(
            {key: value for key, value in jobs[identifier].items() if key != "steps"}
        )
        assert attempt_readers == (
            [
                {
                    "AUTOMATIC_RELEASE": (
                        "${{ github.event_name == 'workflow_run' && github.run_attempt == 1 }}"
                    )
                }
            ]
            if identifier == "deploy"
            else []
        )


def test_the_release_judges_the_ci_attempt_that_triggered_it() -> None:
    collect = step(release_jobs()["authorize"], "Collect the CI run of the commit to release")
    script = " ".join(collect["with"]["script"].split())

    assert (
        "const source = context.eventName === 'workflow_run' ? context.payload.workflow_run : null;"
    ) in script
    assert (
        "github.rest.actions.getWorkflowRunAttempt({ ...repository, "
        "run_id: Number(source.id), attempt_number: Number(source.run_attempt), })"
    ) in script
    assert "await runFacts(github, repository, run)" in script
    run_facts = " ".join(
        (WORKFLOWS.parent / "scripts/run_facts.cjs").read_text(encoding="utf-8").split()
    )
    assert (
        "github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, { ...repository, "
        "run_id: run.id, attempt_number: run.run_attempt, per_page: 100, })"
    ) in run_facts
    assert "getWorkflowRun(" not in script
    assert "listJobsForWorkflowRun," not in script
