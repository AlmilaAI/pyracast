import json
from collections.abc import Collection
from dataclasses import dataclass

from deploy import backup, host

# Outlasts the longest symptom a heal, or a release's or a reboot's catch-up, leaves behind
# (tests/test_deadline_ladder.py).
LASTING_SECONDS = 20 * 60
# Counted across releases, so releases that follow each other cannot hide a failure for good.
STANDING_SECONDS = 60 * 60


@dataclass(frozen=True)
class Marks:
    """Uptimes of this boot at which each failure was first seen: since the last release or
    stopped unit, and since the last report without it."""

    first_seen: dict[str, float]
    standing_since: dict[str, float]


@dataclass(frozen=True)
class Persistence:
    boot_id: str
    marks: Marks
    lasting: list[str]


def stored_marks(boot: str, uptime: float) -> Marks:
    # A record of another boot, or one that cannot be read, holds no marks, so a failure seen
    # before a reboot counts again from the first run after it.
    try:
        record = json.loads(host.DELIVERY_FAILURES.read_text())
    except (OSError, ValueError):
        return Marks({}, {})
    if not isinstance(record, dict) or record.get("boot_id") != boot:
        return Marks({}, {})
    first_seen = valid_marks(record.get("first_seen"), uptime)
    # A record without standing marks comes from an older release of this file.
    return Marks(first_seen, first_seen | valid_marks(record.get("standing_since"), uptime))


def valid_marks(marks: object, uptime: float) -> dict[str, float]:
    if not isinstance(marks, dict):
        return {}
    return {name: mark for name, mark in marks.items() if is_mark(mark, uptime)}


def is_mark(mark: object, uptime: float) -> bool:
    return isinstance(mark, int | float) and not isinstance(mark, bool) and 0 <= mark <= uptime


def observe(failing: Collection[str], *, keep_others: bool) -> Persistence:
    """Only failures this run observed can be lasting; keep_others keeps the marks of failures it
    could not see, as an unreadable report does."""
    boot, uptime = host.boot_clock()
    kept = stored_marks(boot, uptime)
    first_seen = {name: kept.first_seen.get(name, uptime) for name in failing}
    standing_since = {name: kept.standing_since.get(name, uptime) for name in failing}
    lasting = sorted(
        name
        for name in failing
        if uptime - first_seen[name] >= LASTING_SECONDS
        or uptime - standing_since[name] >= STANDING_SECONDS
    )
    if keep_others:
        first_seen = kept.first_seen | first_seen
        standing_since = kept.standing_since | standing_since
    return Persistence(boot, Marks(first_seen, standing_since), lasting)


def store(persistence: Persistence) -> None:
    marks = persistence.marks
    if not marks.standing_since:
        host.DELIVERY_FAILURES.unlink(missing_ok=True)
        return
    record = {
        "boot_id": persistence.boot_id,
        "first_seen": marks.first_seen,
        "standing_since": marks.standing_since,
    }
    backup.write_atomically(host.DELIVERY_FAILURES, json.dumps(record))


def restart_count() -> None:
    boot, uptime = host.boot_clock()
    store(Persistence(boot, Marks({}, stored_marks(boot, uptime).standing_since), []))
