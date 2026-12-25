import json
import subprocess
import tempfile
from pathlib import Path

from deploy.release_authorization import CI_WORKFLOW_PATH
from scripts.check import write_json
from scripts.pytest_shard import DURATIONS, module_of, valid_seconds

ARTIFACT = "test-durations"
ACTIONS = "repos/{owner}/{repo}/actions"


def _gh(*arguments: str) -> str:
    return subprocess.run(  # noqa: S603 -- Fixed commands with run IDs GitHub returned.
        ["gh", *arguments],  # noqa: S607 -- The developer's own GitHub CLI.
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        timeout=120,
    ).stdout


def newest_full_run() -> int:
    listed = f"{ACTIONS}/artifacts?name={ARTIFACT}&per_page=100"
    pages = json.loads(_gh("api", listed, "--paginate", "--slurp"))
    live = [artifact for page in pages for artifact in page["artifacts"] if not artifact["expired"]]
    for artifact in sorted(live, key=lambda artifact: artifact["created_at"], reverse=True):
        run = json.loads(_gh("api", f"{ACTIONS}/runs/{artifact['workflow_run']['id']}"))
        if (
            run["path"] == CI_WORKFLOW_PATH
            and run["conclusion"] == "success"
            and run["head_repository"]
            and run["head_repository"]["full_name"] == run["repository"]["full_name"]
        ):
            return int(run["id"])
    raise SystemExit("No successful CI run still holds its test durations.")


def measured_durations(run: int) -> dict[str, float]:
    with tempfile.TemporaryDirectory() as directory:
        _gh("run", "download", str(run), "--name", ARTIFACT, "--dir", directory)
        measured = json.loads((Path(directory) / f"{ARTIFACT}.json").read_text(encoding="utf-8"))
    if (
        not isinstance(measured, dict)
        or not measured
        or not all(module_of(name).endswith(".py") for name in measured)
        or not all(valid_seconds(seconds) for seconds in measured.values())
    ):
        raise SystemExit(f"CI run {run} holds no readable test durations.")
    return measured


def main(root: Path) -> None:
    run = newest_full_run()
    measured = measured_durations(run)
    write_json(root / DURATIONS, measured)
    print(f"{DURATIONS}: {len(set(map(module_of, measured)))} modules measured by CI run {run}.")


if __name__ == "__main__":
    main(Path(__file__).resolve().parents[1])
