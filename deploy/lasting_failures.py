import json
from collections.abc import Collection
from dataclasses import dataclass

from deploy import backup, host

# Outlasts the longest symptom a heal, or a release's or a reboot's catch-up, leaves behind
# (tests/test_deadline_ladder.py).
LASTING_SECONDS = 20 * 60


@dataclass(frozen=True)
class Persistence:
    boot_id: str
    first_seen: dict[str, float]
    lasting: list[str]


def first_seen_marks(boot: str, uptime: float) -> dict[str, float]:
    # Marks are uptimes of this boot; a record of another boot, or one that cannot be read, holds
    # none, so a failure seen before a reboot counts again from the first run after it.
    try:
        record = json.loads(host.DELIVERY_FAILURES.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("boot_id") != boot:
        return {}
    marks = record.get("first_seen")
    if not isinstance(marks, dict):
        return {}
    return {name: mark for name, mark in marks.items() if is_mark(mark, uptime)}


def is_mark(mark: object, uptime: float) -> bool:
    return isinstance(mark, int | float) and not isinstance(mark, bool) and 0 <= mark <= uptime


def observe(failing: Collection[str], *, keep_others: bool) -> Persistence:
    """Only failures this run observed can be lasting; keep_others keeps the marks of failures it
    could not see, as an unreadable report does."""
    boot, uptime = host.boot_clock()
    kept = first_seen_marks(boot, uptime)
    observed = {name: kept.get(name, uptime) for name in failing}
    lasting = sorted(name for name, mark in observed.items() if uptime - mark >= LASTING_SECONDS)
    return Persistence(boot, kept | observed if keep_others else observed, lasting)


def store(persistence: Persistence) -> None:
    if not persistence.first_seen:
        forget()
        return
    record = {"boot_id": persistence.boot_id, "first_seen": persistence.first_seen}
    backup.write_atomically(host.DELIVERY_FAILURES, json.dumps(record))


def forget() -> None:
    host.DELIVERY_FAILURES.unlink(missing_ok=True)
