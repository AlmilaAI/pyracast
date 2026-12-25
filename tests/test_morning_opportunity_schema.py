from datetime import datetime
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction

from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.method_forecasts.morning_schedule import opportunity, prune_old_morning_opportunities
from pyracast.openmeteo.access import Mode
from pyracast.orchestration.reconcile import reconcile
from tests.support.hosted_weather import POINT
from tests.support.morning import DAY, HOUR, TICK

pytestmark = pytest.mark.django_db(transaction=True)


def database_time() -> datetime:
    with connection.cursor() as cursor:
        cursor.execute("SELECT statement_timestamp()")
        now = cursor.fetchone()[0]
        assert isinstance(now, datetime)
        return now


def opening(at: datetime) -> MorningOpportunity:
    return opportunity(POINT, Mode.PAID, "Europe/Istanbul", at, at)


def test_only_a_valid_unique_point_check_can_start_and_seal() -> None:
    now = database_time()
    pending = opening(now)
    pending.save()
    for invalid in (
        {},
        {"feed_contract_sha256": "abc"},
        {"available_at": now + TICK},
        {"attempts": 1},
        {"weather_ids": [1]},
        {"check_at": now - TICK},
        {"lease_token": uuid4()},
        {"status": "running"},
        {"status": "sealed"},
    ):
        row = opening(now if not invalid else now + HOUR)
        for name, value in invalid.items():
            setattr(row, name, value)
        with pytest.raises(IntegrityError), transaction.atomic():
            row.save()
    rows = MorningOpportunity.objects.filter(pk=pending.pk)
    with pytest.raises(IntegrityError), transaction.atomic():
        rows.update(latitude=37, status="superseded")
    rows.update(
        status="running",
        attempts=1,
        lease_token=uuid4(),
        lease_expires_at=now + HOUR,
        started_at=now,
        paid_budget_spent=True,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        rows.update(started_at=now + TICK)
    with pytest.raises(IntegrityError), transaction.atomic():
        rows.delete()
    invalid_seals: tuple[dict[str, object], ...] = (
        {"weather_ids": ["private"]},
        {"runs": [0]},
        {"outcomes": []},
        {"snapshot_at": now - TICK},
    )
    for data in invalid_seals:
        values = dict(
            status="sealed",
            weather_ids=[],
            runs=[],
            outcomes={},
            snapshot_at=now,
            sealed_at=now,
            all_gates_settled=False,
            lease_token=None,
            lease_expires_at=None,
        )
        with pytest.raises(IntegrityError), transaction.atomic():
            rows.update(**(values | data))
    rows.update(
        status="sealed",
        weather_ids=[],
        runs=[],
        outcomes={},
        snapshot_at=now,
        sealed_at=now,
        all_gates_settled=False,
        lease_token=None,
        lease_expires_at=None,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        rows.update(weather_ids=[1])


@pytest.mark.parametrize("state", ["sealed", "superseded"])
def test_only_old_terminal_views_can_be_pruned_in_bounded_batches(state: str) -> None:
    now = database_time().replace(hour=12, minute=0)
    for age in (0, 3, 6, 7, 8, 9):
        row = opening(now - age * DAY)
        if age != 9:
            row.status = state
            if state == "sealed":
                row.started_at = row.snapshot_at = row.sealed_at = row.check_at
                row.runs = []
                row.weather_ids = []
                row.outcomes = {}
                row.all_gates_settled = True
        row.save()
    rows = MorningOpportunity.objects.all()
    for age in (0, 9):
        with pytest.raises(IntegrityError), transaction.atomic():
            rows.filter(reference_at=now - age * DAY).delete()
    with pytest.raises(IntegrityError), transaction.atomic():
        rows.filter(reference_at=now - 3 * DAY).update(status="pending")
    deleted, _ = rows.filter(reference_at=now - 3 * DAY).delete()
    assert deleted == 1
    pruned = prune_old_morning_opportunities(now, limit=1)
    assert pruned == 1
    assert not rows.filter(reference_at=now - 8 * DAY).exists()
    reconcile(now.replace(hour=5, minute=45) + DAY)
    assert rows.count() == 4
    rows.filter(status="pending").update(status="superseded")
    reconcile(now)
    assert not rows.filter(reference_at=now - 9 * DAY).exists()
    assert set(rows.values_list("reference_at", flat=True)) == {now, now - 6 * DAY}
# Run once beside this change.
