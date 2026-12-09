import json
from collections.abc import Iterable

from deploy import backup, host

# The runtime rate policy already reads three restarts within an hour as one that keeps crashing.
RESTART_CAP = 3
RESTART_WINDOW_SECONDS = 3600


def heals_in_window() -> dict[str, list[float]]:
    # Marks are uptimes of this boot, so a wall-clock step neither hides nor fakes a heal; a record
    # of another boot, or one that cannot be read, counts none, since a reboot restarts everything.
    boot, uptime = host.boot_clock()
    try:
        record = json.loads(host.RESTART_BUDGET.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("boot_id") != boot:
        return {}
    heals = record.get("heals")
    if not isinstance(heals, dict):
        return {}
    return {
        service: [mark for mark in marks if in_window(mark, uptime)]
        for service, marks in heals.items()
        if isinstance(marks, list)
    }


def in_window(mark: object, uptime: float) -> bool:
    return (
        isinstance(mark, int | float)
        and not isinstance(mark, bool)
        and 0 <= uptime - mark < RESTART_WINDOW_SECONDS
    )


def spent() -> dict[str, int]:
    return {service: len(marks) for service, marks in heals_in_window().items()}


def spend(services: Iterable[str]) -> None:
    heals = heals_in_window()
    boot, uptime = host.boot_clock()
    for service in services:
        heals.setdefault(service, []).append(uptime)
    backup.write_atomically(host.RESTART_BUDGET, json.dumps({"boot_id": boot, "heals": heals}))
