import subprocess
import sys

import pytest

from tests.support.workflows import WORKFLOWS, step, workflow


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
    _, *arguments = step(job, "Validate Sonar configuration")["run"].split()
    result = subprocess.run(  # noqa: S603
        [sys.executable, *arguments],
        cwd=WORKFLOWS.parents[1],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    if missing:
        assert result.returncode == 1
        assert result.stderr == "Missing Sonar configuration: " + ", ".join(missing) + "\n"
    else:
        assert result.returncode == 0, result.stderr
