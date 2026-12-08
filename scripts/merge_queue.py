import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# GitHub names a merge group's branch pr-<number>-<commit> after the pull request it tests.
QUEUE_REF = re.compile(r"refs/heads/(gh-readonly-queue/main/pr-([1-9][0-9]{0,9})-[0-9a-f]{40})")


@dataclass(frozen=True)
class QueueEntry:
    branch: str
    pull_request: int


def queue_entry(ref: str) -> QueueEntry:
    match = QUEUE_REF.fullmatch(ref)
    if match is None:
        raise ValueError(f"Not a merge queue ref of main: {ref}")
    return QueueEntry(match[1], int(match[2]))


def main(environ: Mapping[str, str] = os.environ) -> int:
    try:
        entry = queue_entry(environ.get("GITHUB_REF", ""))
    except ValueError as refused:
        print(refused, file=sys.stderr)
        return 1
    with Path(environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"branch={entry.branch}", file=output)
        print(f"pull_request={entry.pull_request}", file=output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
