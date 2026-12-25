from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import MethodIssue
from tests.support.method_issues import (
    fake_version,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.morning import weather
from tests.support.series_reads import SeriesReads, days_by_date
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)


def update_at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, ZoneInfo("Europe/Istanbul")).astimezone(UTC)


@pytest.mark.parametrize("fail_later", [False, True])
def test_today_uses_the_latest_successful_update_and_past_days_use_pre_cutoff_values(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    fail_later: bool,
) -> None:
    read = series_reads
    day = read.facts.recorded_at.date() + 10 * DAY
    early, late = update_at(day, time(8, 40)), update_at(day, time(9, 25))
    approved_at = early - 3 * DAY
    read.system.region.approved_at = approved_at
    read.system.region.save(update_fields=("approved_at",))
    prior_early = read.issue(0, issued_at=early - DAY)
    prior_late = read.issue(0, issued_at=late - DAY)
    recorded_access(monkeypatch, settings)
    now = early

    def answer(request: httpx.Request) -> httpx.Response:
        run = datetime.fromisoformat(request.url.params["run"]).replace(tzinfo=UTC)
        if (
            request.url.params["models"] == Member.ICON_GLOBAL
            and run == gate_run(Member.ICON_GLOBAL, early)
            and now < late
        ):
            return httpx.Response(400)
        return weather(request)

    weather_transport(monkeypatch, answer)
    calls = fake_version(monkeypatch)

    def fail_same_day() -> None:
        if calls[-1].target_days == (day,):
            raise ArithmeticError("Calculation failed")

    job = pending_slot(read.plant, early)
    for minute in range(0, 15, 5):
        now = early + timedelta(minutes=minute)
        monkeypatch.setattr(timezone, "now", lambda now=now: now)
        deliver_method_issue(job.pk)

    for slot in (early, late):
        if slot == late and fail_later:
            calls = fake_version(monkeypatch, before_return=fail_same_day)
        now = late if slot == late else early + timedelta(minutes=15)
        monkeypatch.setattr(timezone, "now", lambda now=now: now)
        deliver_method_issue(job.pk)
        shown = read.forecast(0)
        assert shown["selection"]["forecast_id"] not in (prior_early.pk, prior_late.pk)
        same_day = list(
            MethodIssue.objects.filter(
                plant=read.plant, target_date=day, slot_at__gte=early, status="issued"
            ).order_by("-slot_at")
        )
        assert [row.slot_at for row in same_day] == (
            [late, early] if slot == late and not fail_later else [early]
        )
        assert shown["selection"]["rule"] == "latest"
        assert [option["forecast_id"] for option in shown["selection"]["options"]] == [
            row.pk for row in (*same_day, prior_late, prior_early)
        ]
        assert shown["selection"]["forecast_id"] == same_day[0].pk
        assert days_by_date(read)[day.isoformat()]["issue"] == shown["issue"]
        assert issued_days(read.plant.pk, day, day, known_by=now)[day].issue == same_day[0]

    tomorrow = day + DAY
    next_day = read.forecast(1)
    selected = issued_days(read.plant.pk, tomorrow, tomorrow, known_by=now)[tomorrow].issue
    assert selected is not None
    assert (selected.slot_at, selected.reference_at) == (late, early)
    assert next_day["selection"]["forecast_id"] == selected.pk
    assert datetime.fromisoformat(next_day["issue"]["slot_at"]) == late

    read.meter(0)
    _, midnight = local_day_bounds(day, read.system.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: midnight + timedelta(minutes=1))
    past = read.forecast(0)
    assert past["selection"]["forecast_id"] == prior_late.pk
    assert [option["forecast_id"] for option in past["selection"]["options"]] == [
        prior_late.pk,
        prior_early.pk,
    ]
    offline_day = days_by_date(read)[day.isoformat()]
    assert offline_day["freshness"] == "archived"
    assert offline_day["issue"] == past["issue"]
    assert read.compare(0, 0)[0]["forecast_slot_at"] == past["issue"]["slot_at"]
    assert read.forecast(0, selection_mode="best")["issue"] == past["issue"]
    for issue in (prior_late, prior_early):
        manual = read.forecast(0, forecast_id=issue.pk)
        assert manual["selection"]["forecast_id"] == issue.pk
    for issue in same_day:
        response = read.client.get(
            read.path("forecast"), {"date": day.isoformat(), "forecast_id": str(issue.pk)}
        )
        assert response.status_code == 400
        assert set(response.json()["fields"]) == {"forecast_id"}
# Run once beside this change.
