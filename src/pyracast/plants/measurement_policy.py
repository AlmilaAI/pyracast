from dataclasses import dataclass
from datetime import UTC, datetime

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
    decisions: tuple[int, ...]
    cutoff: datetime
    grants: tuple[tuple[int, int], ...]
    stops: tuple[tuple[int, datetime], ...] = ()

    def record(self) -> dict[str, object]:
        values: dict[str, object] = {
            "decisions": list(self.decisions),
            "cutoff": self.cutoff.astimezone(UTC).isoformat(),
            "grants": [list(pair) for pair in self.grants],
        }
        if self.stops:
            values["stops"] = [[pk, at.astimezone(UTC).isoformat()] for pk, at in self.stops]
        return values

    @classmethod
    def recorded(cls, value: object) -> LinkedPin:
        if not isinstance(value, dict):
            raise ValueError("Missing linked hour pins")
        try:
            pin = cls(
                tuple(value["decisions"]),
                datetime.fromisoformat(value["cutoff"]),
                tuple((pk, number) for pk, number in value["grants"]),
                tuple((pk, datetime.fromisoformat(at)) for pk, at in value.get("stops", ())),
            )
        except (KeyError, TypeError) as error:
            raise ValueError("Invalid linked hour pins") from error
        if not pin.decisions or pin.record() != value:
            raise ValueError("Invalid linked hour pins")
        return pin
