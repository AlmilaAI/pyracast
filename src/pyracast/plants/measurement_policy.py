import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

LEGACY_MEASUREMENT_POLICY = "manual-over-settlement-over-provisional-hour-v2"
V3_MEASUREMENT_POLICY = "manual-over-settlement-over-provisional-hour-v3"
MEASUREMENT_POLICY = "manual-over-settlement-over-provisional-hour-v4"
LINKED_POLICY = "manual-over-settlement-over-linked-over-provisional-hour-v5"
MEASUREMENT_POLICIES = frozenset(
    {LEGACY_MEASUREMENT_POLICY, V3_MEASUREMENT_POLICY, MEASUREMENT_POLICY, LINKED_POLICY}
)


def uses_scoped_manual_policy(policy: str) -> bool:
    return policy in {V3_MEASUREMENT_POLICY, MEASUREMENT_POLICY, LINKED_POLICY}


def prefers_complete_meter_snapshots(policy: str) -> bool:
    return policy in {MEASUREMENT_POLICY, LINKED_POLICY}


@dataclass(frozen=True)
class LinkedPin:
    decision: int
    revision: int
    start: datetime
    cutoff: datetime
    # One row per UTC hour, then grant and quarter in order. A missing slot is explicit.
    ids: tuple[tuple[int | None, ...], ...]

    def window(self, end: datetime, *, start: datetime | None = None) -> LinkedPin:
        hour = timedelta(hours=1)
        first = max(0, (start - self.start) // hour) if start else 0
        last = max(0, (end - self.start) // hour)
        return replace(self, start=self.start + first * hour, ids=self.ids[first:last])

    def record(self) -> dict[str, object]:
        values: dict[str, object] = {
            "decision": self.decision,
            "revision": self.revision,
            "start": self.start.astimezone(UTC).isoformat(),
            "cutoff": self.cutoff.astimezone(UTC).isoformat(),
            "ids": [list(hour) for hour in self.ids],
        }
        digest = sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
        return values | {"sha256": digest}

    @classmethod
    def recorded(cls, value: object) -> LinkedPin:
        if not isinstance(value, dict):
            raise ValueError("Missing linked hour pins")
        try:
            pin = cls(
                value["decision"],
                value["revision"],
                datetime.fromisoformat(value["start"]),
                datetime.fromisoformat(value["cutoff"]),
                tuple(tuple(hour) for hour in value["ids"]),
            )
        except (KeyError, TypeError) as error:
            raise ValueError("Invalid linked hour pins") from error
        if pin.record() != value:
            raise ValueError("Changed linked hour pins")
        return pin
