from collections.abc import Sequence

import pytest

from pyracast.metering.collection_models import Fault
from pyracast.metering.directory_reconcile import directory_fault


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
