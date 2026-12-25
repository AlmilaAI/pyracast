import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tests.support.series_reads import SeriesReads, add_method_history, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
PAYLOAD_CEILING_BYTES = 64_000


def _costs(read: SeriesReads, offsets: range) -> dict[int, tuple[int, int]]:
    costs = {}
    for offset in offsets:
        with CaptureQueriesContext(connection) as queries:
            response = read.client.get(
                read.path("forecast"), {"date": local_day(offset).isoformat()}
            )
        assert response.status_code == 200
        assert response.json()["issue"] is not None
        costs[offset] = (len(queries), len(response.content))
    return costs


def test_forecast_reads_cost_the_same_at_ten_times_the_history(series_reads: SeriesReads) -> None:
    read = series_reads
    offsets = range(-3, 3)
    for offset in offsets:
        read.issue(offset)
    add_method_history(read, offsets, range(1))
    read.forecast(0)
    small = _costs(read, offsets)
    add_method_history(read, offsets, range(1, 10))
    large = _costs(read, offsets)
    for offset in offsets:
        queries, size = large[offset]
        assert queries == small[offset][0]
        assert small[offset][1] < size <= PAYLOAD_CEILING_BYTES
# Run once beside this change.
