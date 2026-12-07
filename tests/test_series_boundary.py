from datetime import timedelta

import pytest
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.plants.issue_choice import chosen_days
from tests.support.domain import NOW
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_issue_selection_for_the_saved_range_uses_two_queries(
    series_reads: SeriesReads, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    older = series_reads.issue(1)
    series_reads.issue(1, issued_at=NOW + timedelta(seconds=1))
    series_reads.issue(2, mode="free")
    with django_assert_num_queries(2):
        selections = chosen_days(
            series_reads.plant, local_day(-7), local_day(2), now=NOW, production=lambda _: None
        )
    assert selections[local_day(1)].issue == older
    assert selections[local_day(2)].issue is None
    assert selections[local_day(0)].issue is None
    with django_assert_num_queries(0):
        assert (
            chosen_days(
                series_reads.plant, local_day(2), local_day(-7), now=NOW, production=lambda _: None
            )
            == {}
        )
