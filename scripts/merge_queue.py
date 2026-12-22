import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from deploy.release_authorization import QUEUE_BRANCH

QUEUE_REF = re.compile(f"refs/heads/({QUEUE_BRANCH.pattern})")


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
