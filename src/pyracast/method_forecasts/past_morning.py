"""Summarize the first comparison for each plant and target from the server log."""

import argparse
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import date


def report(morning: date, lines: Iterable[str]) -> Iterator[str]:
    first: dict[tuple[str, str], str] = {}
    ready: set[tuple[str, str]] = set()
    evidence = []
    for line in lines:
        if f"morning={morning} " not in line or "past_" not in line:
            continue
        _, _, entry = line.strip().rpartition(" past_")
        event, _, details = entry.partition(" ")
        fields = dict(part.split("=", 1) for part in details.split() if "=" in part)
        if fields.get("call", "morning") != "morning" or event not in (
            "issue",
            "changed",
            "ready",
            "judge",
            "wake",
            "withheld",
        ):
            continue
        evidence.append(f"{event} {details}")
        key = fields.get("plant", ""), fields.get("day", "")
        if event == "changed":
            ready.discard(key)
        elif event == "issue" and key not in first:
            first[key] = fields.get("comparison", "miss")
            if first[key] == "equal":
                ready.add(key)
    checked = Counter(plant for plant, _ in ready)
    compared = Counter(first.values())
    yield (
        f"morning={morning} plants={len({p for p, _ in first})} ready_plants={len(checked)} "
        f"all_three={sum(n == 3 for n in checked.values())} ready_days={len(ready)} "
        f"equal={compared['equal']} different={len(first) - compared['equal'] - compared['miss']} "
        f"miss={compared['miss']}"
    )
    yield from evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("morning", type=date.fromisoformat)
    for row in report(parser.parse_args().morning, sys.stdin):
        print(row)
