"""Summarize kept-past and full morning issues from the server log."""

import argparse
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import date


def report(morning: date, lines: Iterable[str]) -> Iterator[str]:
    kept = 0
    full = 0
    kept_s = 0.0
    full_s = 0.0
    reasons: Counter[str] = Counter()
    differences: list[str] = []
    seen_diffs: set[tuple[str, str]] = set()
    day_text = morning.isoformat()
    for line in lines:
        if " past_" not in line:
            continue
        _, _, entry = line.strip().rpartition(" past_")
        event, _, details = entry.partition(" ")
        fields = dict(part.split("=", 1) for part in details.split() if "=" in part)
        if event == "difference":
            if fields.get("morning") not in (None, day_text):
                continue
            key = fields.get("plant", ""), fields.get("day", "")
            if key not in seen_diffs:
                seen_diffs.add(key)
                differences.append(f"{event} {details}")
            continue
        if fields.get("morning") != day_text:
            continue
        if event == "judge":
            if fields.get("comparison") not in (None, "equal"):
                key = fields.get("plant", ""), fields.get("day", "")
                if key not in seen_diffs:
                    seen_diffs.add(key)
                    differences.append(f"{event} {details}")
        elif event == "issue" and fields.get("call", "morning") == "morning":
            state = fields.get("state", "unknown")
            seconds = float(fields.get("seconds", "0"))
            if state == "kept":
                kept += 1
                kept_s += seconds
            else:
                full += 1
                full_s += seconds
                reasons[state] += 1
    summary = (
        f"morning={morning} kept={kept} full={full} kept_s={kept_s:.2f} full_s={full_s:.2f} "
        f"differences={len(differences)}"
    )
    if reasons:
        breakdown = ",".join(f"{reason}:{count}" for reason, count in sorted(reasons.items()))
        summary = f"{summary} reasons={breakdown}"
    yield summary
    yield from differences


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("morning", type=date.fromisoformat)
    for row in report(parser.parse_args().morning, sys.stdin):
        print(row)
