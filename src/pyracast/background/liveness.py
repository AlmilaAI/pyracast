import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from time import monotonic

RECORD_SUFFIX = ".json"


def busy_record(directory: Path, thread: int) -> Path:
    return directory / f"{thread}{RECORD_SUFFIX}"


def mark_busy(directory: Path, thread: int, actor: str, deadline: float) -> None:
    record = busy_record(directory, thread)
    written = record.with_name(f"{record.name}.tmp")
    written.write_text(json.dumps({"actor": actor, "deadline": deadline}))
    os.replace(written, record)


def mark_idle(directory: Path, thread: int) -> None:
    busy_record(directory, thread).unlink(missing_ok=True)


def stuck_actors(directory: Path, now: float) -> list[str]:
    """Deadlines and `now` are on the monotonic clock, which every process of one boot shares."""
    with os.scandir(directory) as entries:
        records = sorted(
            entry.name
            for entry in entries
            if entry.name.endswith(RECORD_SUFFIX) and not entry.name.startswith(".")
        )
    stuck: list[str] = []
    for name in records:
        try:
            busy = json.loads((directory / name).read_text())
        except FileNotFoundError:
            continue
        if busy["deadline"] < now:
            stuck.append(str(busy["actor"]))
    return stuck


def main(arguments: Sequence[str] | None = None) -> int:
    (directory,) = sys.argv[1:] if arguments is None else arguments
    try:
        stuck = stuck_actors(Path(directory), monotonic())
    except FileNotFoundError:
        print("no liveness directory: the worker records no busy threads")
        return 1
    for actor in stuck:
        print(actor)
    return 1 if stuck else 0


if __name__ == "__main__":
    raise SystemExit(main())
