import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

# GitHub names a merge group's branch from the pull request number and the base commit.
QUEUE_REF = re.compile(r"refs/heads/(gh-readonly-queue/main/[0-9A-Za-z][0-9A-Za-z._-]{0,199})")


def queue_branch(ref: str) -> str:
    match = QUEUE_REF.fullmatch(ref)
    if match is None:
        raise ValueError(f"Not a merge queue ref of main: {ref}")
    return match[1]


def main(environ: Mapping[str, str] = os.environ) -> int:
    try:
        branch = queue_branch(environ.get("GITHUB_REF", ""))
    except ValueError as refused:
        print(refused, file=sys.stderr)
        return 1
    with Path(environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"branch={branch}", file=output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
