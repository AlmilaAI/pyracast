from datetime import UTC, datetime

import pytest

from pyracast.forecast_method.contract import Member
from pyracast.orchestration.forecast_arrivals import _rung


@pytest.mark.parametrize(
    ("selected", "used", "expected"),
    [
        ("2026-12-03T00:00:00+00:00", True, "gate"),
        ("2026-12-02T18:00:00+00:00", True, "previous_cycle"),
        ("2026-12-02T00:00:00+00:00", True, "held_older"),
        ("2026-12-03T00:00:00+00:00", False, "without"),
    ],
)
def test_arrival_rung_uses_members_actually_used(selected: str, used: bool, expected: str) -> None:
    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    assert (
        _rung(
            Member.ICON_GLOBAL,
            reference,
            {Member.ICON_GLOBAL: {"initialised_at": selected}},
            [Member.ICON_GLOBAL] if used else [],
        )
        == expected
    )
# Run once beside this change.
