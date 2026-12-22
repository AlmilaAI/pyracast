import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import refresh_test_durations
from scripts.pytest_shard import DURATIONS

OURS = {"full_name": "owner/pyracast"}
MEASURED = {"tests/test_a.py": 12.5, "tests/test_b.py": 0.0}


def ci_run(run_id: int, **changes: Any) -> dict[str, Any]:
    return {
        "id": run_id,
        "path": ".github/workflows/ci.yml",
        "conclusion": "success",
        "repository": OURS,
        "head_repository": OURS,
        **changes,
    }


def artifact(run_id: int, hour: int, *, expired: bool = False) -> dict[str, Any]:
    created = f"2026-12-22T{hour:02}:00:00Z"
    return {"created_at": created, "expired": expired, "workflow_run": {"id": run_id}}


@pytest.fixture
def table(tmp_path: Path) -> Path:
    path = tmp_path / DURATIONS
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


def serve(
    monkeypatch: pytest.MonkeyPatch,
    artifacts: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    content: object = MEASURED,
) -> list[str]:
    downloaded: list[str] = []

    def gh(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        assert command[0] == "gh"
        if command[1] == "run":
            downloaded.append(command[3])
            directory = Path(command[command.index("--dir") + 1])
            (directory / "test-durations.json").write_text(json.dumps(content), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="")
        endpoint = command[2].removeprefix("repos/{owner}/{repo}/actions/")
        answers: dict[str, Any] = {f"runs/{run['id']}": run for run in runs}
        if endpoint == "artifacts?name=test-durations&per_page=100":
            assert command[3:] == ["--paginate", "--slurp"]
            answers[endpoint] = [{"artifacts": [listed]} for listed in artifacts]
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(answers[endpoint]))

    monkeypatch.setattr(subprocess, "run", gh)
    return downloaded


def test_the_table_takes_the_newest_successful_run_that_still_holds_its_durations(
    monkeypatch: pytest.MonkeyPatch, table: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    artifacts = [
        *(artifact(run_id, run_id) for run_id in range(1, 7)),
        artifact(7, 7, expired=True),
    ]
    runs = [
        ci_run(1),
        ci_run(2),
        ci_run(3, conclusion="failure"),
        ci_run(4, head_repository={"full_name": "fork/pyracast"}),
        ci_run(5, path=".github/workflows/other.yml"),
        ci_run(6, head_repository=None),
    ]
    downloaded = serve(monkeypatch, artifacts, runs)

    refresh_test_durations.main(tmp_path)

    assert downloaded == ["2"]
    assert json.loads(table.read_text(encoding="utf-8")) == MEASURED
    assert "2 modules measured by CI run 2" in capsys.readouterr().out


@pytest.mark.parametrize(
    "content",
    [{}, [], {"tests/test_a.py": -1}, {"tests/test_a.py": "12"}, {"total": 3}],
    ids=["empty", "no table", "negative", "text", "no module"],
)
def test_unreadable_durations_leave_the_table_alone(
    monkeypatch: pytest.MonkeyPatch, table: Path, tmp_path: Path, content: object
) -> None:
    serve(monkeypatch, [artifact(1, 1)], [ci_run(1)], content)

    with pytest.raises(SystemExit, match="CI run 1 holds no readable test durations"):
        refresh_test_durations.main(tmp_path)

    assert table.read_text(encoding="utf-8") == "{}\n"


def test_no_successful_run_leaves_the_table_alone(
    monkeypatch: pytest.MonkeyPatch, table: Path, tmp_path: Path
) -> None:
    serve(monkeypatch, [artifact(1, 1)], [ci_run(1, conclusion="cancelled")])

    with pytest.raises(SystemExit, match="No successful CI run"):
        refresh_test_durations.main(tmp_path)

    assert table.read_text(encoding="utf-8") == "{}\n"
