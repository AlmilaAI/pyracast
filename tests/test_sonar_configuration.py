import subprocess

import pytest

from tests.support.workflows import step, workflow


@pytest.mark.parametrize("workflow_name", ["ci.yml", "sonar-main.yml"])
@pytest.mark.parametrize(
    "missing",
    [
        (),
        ("SONAR_TOKEN",),
        ("SONAR_PROJECT_KEY",),
        ("SONAR_ORGANIZATION",),
        ("SONAR_TOKEN", "SONAR_PROJECT_KEY", "SONAR_ORGANIZATION"),
    ],
)
def test_enabled_sonar_workflows_require_all_settings(
    workflow_name: str, monkeypatch: pytest.MonkeyPatch, missing: tuple[str, ...]
) -> None:
    monkeypatch.setenv("SONAR_ENABLED", "true")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    for name in ("SONAR_TOKEN", "SONAR_PROJECT_KEY", "SONAR_ORGANIZATION"):
        monkeypatch.setenv(name, "" if name in missing else "configured")

    job = workflow(workflow_name)["jobs"]["sonar"]
    result = subprocess.run(  # noqa: S603 -- a tracked workflow step.
        ["/usr/bin/bash", "-e", "-c", step(job, "Validate Sonar configuration")["run"]],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    if missing:
        assert result.returncode == 1
        assert result.stdout == f"::error::Missing Sonar configuration: {' '.join(missing)}\n"
    else:
        assert result.returncode == 0, result.stderr
