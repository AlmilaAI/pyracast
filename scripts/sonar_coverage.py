import argparse
import json
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from deploy import release_authorization
from deploy.release_authorization import UnprovenError


def select_reports(facts: Mapping[str, Any], root: Path, sha: str) -> dict[str, int]:
    proof = release_authorization.prove_landing(root, facts, sha)
    candidate = release_authorization.covering_run(facts, proof)
    python, web = release_authorization.coverage_artifacts(candidate)
    return {"run": int(candidate["run"]["id"]), "python": python, "web": web}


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
