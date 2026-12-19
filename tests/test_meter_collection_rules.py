from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

from pyracast.metering.collection_models import Fault
from pyracast.metering.directory_reconcile import directory_fault
from pyracast.metering.requirements import _fully_withdrawn_from_rows, supersedes_generation


@pytest.mark.parametrize(
    ("matched_ids", "provider_match_key", "expected"),
    [
        ((101,), "40W0000000000014", None),
        ((101,), "", None),
        ((101,), None, None),
        ((), None, Fault.OMITTED),
        ((), "", Fault.OMITTED),
        ((), "   ", Fault.OMITTED),
        ((202,), "", Fault.CONTRADICTION),
        ((202,), None, Fault.CONTRADICTION),
        ((202,), "   ", Fault.CONTRADICTION),
        ((202, 303), "", Fault.AMBIGUOUS),
        ((101, 202), "", Fault.AMBIGUOUS),
        ((101, 202), "40W0000000000014", Fault.AMBIGUOUS),
        ((), "40W0000000000999", Fault.CONTRADICTION),
        ((202, 303), "40W0000000000999", Fault.CONTRADICTION),
        ((202,), "40W0000000000999", Fault.CONTRADICTION),
    ],
)
def test_directory_fault_decision_matrix(
    matched_ids: Sequence[int],
    provider_match_key: str | None,
    expected: Fault | None,
) -> None:
    assert directory_fault("40W0000000000014", 101, matched_ids, provider_match_key) == expected


@pytest.mark.parametrize(
    ("candidate", "current", "admitted", "fully_withdrawn", "expected"),
    [
        (2, 1, True, False, True),
        (2, 1, True, True, False),
        (2, 1, False, False, False),
        (2, 1, False, True, False),
        (1, 1, True, False, False),
        (0, 1, True, False, False),
    ],
)
def test_supersedes_generation_decision_matrix(
    candidate: int,
    current: int,
    admitted: bool,
    fully_withdrawn: bool,
    expected: bool,
) -> None:
    assert (
        supersedes_generation(
            candidate, current, admitted=admitted, fully_withdrawn=fully_withdrawn
        )
        is expected
    )


def test_fully_withdrawn_from_rows_handles_adjoining_overlapping_and_gapped_spans() -> None:
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    mid = start + timedelta(hours=12)
    end = start + timedelta(hours=24)
    rows = [
        # Adjoining spans cover the full period -> fully withdrawn.
        (1, start, end, mid, end),
        (1, start, end, start, mid),
        # Overlapping spans cover the full period -> fully withdrawn.
        (2, start, end, start, start + timedelta(hours=14)),
        (2, start, end, start + timedelta(hours=10), end),
        # Gapped spans leave hour 12..13 uncovered -> not fully withdrawn.
        (3, start, end, start, mid),
        (3, start, end, mid + timedelta(hours=1), end),
        # Span starting late leaves hour 0..1 uncovered -> not fully withdrawn.
        (4, start, end, start + timedelta(hours=1), end),
        # Exact single full span -> fully withdrawn.
        (5, start, end, start, end),
    ]
    assert _fully_withdrawn_from_rows(rows) == {1, 2, 5}
    assert _fully_withdrawn_from_rows([]) == set()
