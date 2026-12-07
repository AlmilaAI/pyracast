import json
from datetime import datetime, time
from itertools import product
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.regions.models import Region
from tests.support.method_email import prepared_message
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.notifications import member_set
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _api_answer(read: SeriesReads, endpoint: str, *, issue_queries: int, **query: str) -> bytes:
    with CaptureQueriesContext(connection) as queries:
        response = read.client.get(read.path(endpoint), query)
    assert response.status_code == 200, response.content
    assert b'"retrospective"' not in response.content
    statements = [row["sql"] for row in queries.captured_queries]
    plan_queries = [sql for sql in statements if 'FROM "plants_plantproductionplan"' in sql]
    assert len(plan_queries) == int(endpoint == "performance")
    assert (
        sum('FROM "plants_methodissue"' in sql for sql in statements if sql not in plan_queries)
        == issue_queries
    )
    return response.content


def test_estimates_during_live_history_preserve_comparison_saved_days_and_both_emails(
    series_reads: SeriesReads, stable_workbook: None
) -> None:
    read = series_reads
    system = read.system
    zone = ZoneInfo(system.region.timezone)
    for offset in range(-10, 3):
        for clock in (time(8, 50), time(9, 50)):
            slot = datetime.combine(local_day(offset - 1), clock, zone)
            read.issue(offset, slot_at=slot, issued_at=slot, frozen=offset == -3)
        if offset < 0:
            read.meter(offset)
    read.outage()

    schedule_start = datetime.combine(local_day(-1), time(0), zone)
    Region.objects.filter(pk=system.region.pk).update(approved_at=schedule_start)
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["operator@example.com"],
        times=["09:00", "10:00"],
        now=schedule_start,
    )
    sends = tuple(datetime.combine(local_day(-1), time(hour), zone) for hour in (9, 10))
    enqueue_due(sends[-1])
    deliveries = [
        NotificationDelivery.objects.get(schedule=schedule, scheduled_for=send) for send in sends
    ]

    def answers() -> tuple[bytes, ...]:
        comparisons = []
        for period, chosen in product((10, 90), (None, "09:50")):
            answer = _api_answer(
                read,
                "performance",
                issue_queries=3,
                start_date=local_day(-period).isoformat(),
                end_date=local_day(-1).isoformat(),
                **({"forecast_time": chosen} if chosen else {}),
            )
            assert set(json.loads(answer)["forecast_times"]) == {"08:50", "09:50"}
            comparisons.append(answer)
        emails = [
            prepared_message(delivery.pk, send)
            for delivery, send in zip(deliveries, sends, strict=True)
        ]
        for email in emails:
            message = json.loads(email)
            assert all(message[key] for key in ("subject", "body", "html", "attachment_base64"))
        return (*comparisons, _api_answer(read, "days", issue_queries=2), *emails)

    before = answers()
    for offset in range(-10, 0):
        for clock in (time(8, 51), time(9, 51)):
            read.retrospective(
                offset, clock, calculated_at=datetime.combine(local_day(offset), time(7), zone)
            )
    assert answers() == before
