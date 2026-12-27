import json
import os
import subprocess
from pathlib import Path

from deploy.release_authorization import SHA


def tip_of_main(repository: str) -> str:
    response = subprocess.run(  # noqa: S603 -- The repository name goes into a REST GET argument.
        ["gh", "api", f"repos/{repository}/git/ref/heads/main"],  # noqa: S607 -- The hosted runner supplies gh.
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        timeout=60,
    )
    tip: str = json.loads(response.stdout)["object"]["sha"]
    if not SHA.fullmatch(tip):
        raise SystemExit("GitHub did not return a commit SHA for main")
    return tip


def main() -> None:
    sha = os.environ["GITHUB_SHA"]
    tip = tip_of_main(os.environ["GITHUB_REPOSITORY"])
    if sha != tip:
        print(f"::notice::Skipping Sonar analysis for {sha} because main is now at {tip}.")
        return
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print("analyse=true", file=output)


if __name__ == "__main__":
    main()
