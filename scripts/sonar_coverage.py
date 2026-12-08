import argparse
import json
import os
import shutil
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from deploy import release_authorization
from deploy.release_authorization import UnprovenError


def _artifact_id(candidate: Mapping[str, Any], name: str, producer: str) -> int:
    (job,) = [job for job in candidate["jobs"] if job["name"] == producer]
    started = datetime.fromisoformat(job["started_at"])
    completed = datetime.fromisoformat(job["completed_at"])
    head = candidate["run"]["head_sha"]
    ids = [
        artifact["id"]
        for artifact in candidate["artifacts"]
        if artifact["name"] == name
        and not artifact["expired"]
        and artifact["head_sha"] == head
        and started <= datetime.fromisoformat(artifact["created_at"]) <= completed
    ]
    if len(ids) != 1 or type(ids[0]) is not int or ids[0] < 1:
        raise ValueError(f"Expected one live {name} artifact from {producer}")
    return ids[0]


def select_reports(facts: Mapping[str, Any], root: Path, sha: str) -> dict[str, int]:
    proof = release_authorization.prove_landing(root, facts, sha)
    (candidate,) = [candidate for candidate in facts["runs"] if candidate["run"]["id"] == proof.run]
    return {
        "run": proof.run,
        "python": _artifact_id(candidate, "coverage", "Python coverage"),
        "web": _artifact_id(candidate, "web-coverage", "Web coverage"),
    }


def main() -> None:
    sha = os.environ["MAIN_SHA"]
    proof_path = Path(os.environ["RUNNER_TEMP"]) / "merge-proof.json"
    facts = json.loads(proof_path.read_text(encoding="utf-8"))
    try:
        reports = select_reports(facts, Path.cwd(), sha)
    except (UnprovenError, ValueError) as error:
        raise SystemExit(f"Cannot analyse main at {sha}: {error}") from error
    print(
        f"Using Python artifact {reports['python']} and web artifact {reports['web']} "
        f"from CI run {reports['run']} for main at {sha}."
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for name, identifier in reports.items():
            print(f"{name}={identifier}", file=output)


def _stage_report(directory: Path, target: Path) -> None:
    archives = list(directory.iterdir())
    if len(archives) != 1:
        raise ValueError(f"Expected one downloaded archive for {target.name}")
    with ZipFile(archives[0]) as archive:
        if archive.namelist() != [target.name] or archive.getinfo(target.name).file_size == 0:
            raise ValueError(f"Expected only a nonempty {target.name} in the archive")
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(target.name) as source, target.open("wb") as output:
            shutil.copyfileobj(source, output)


def stage_reports(downloads: Path, root: Path) -> None:
    try:
        _stage_report(downloads / "sonar-python", root / "coverage.xml")
        _stage_report(downloads / "sonar-web", root / "web/coverage/lcov.info")
    except (BadZipFile, OSError, ValueError) as error:
        raise SystemExit(f"Cannot stage Sonar coverage: {error}") from error


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", action="store_true")
    if parser.parse_args().stage:
        stage_reports(Path(os.environ["RUNNER_TEMP"]), Path.cwd())
    else:
        main()
