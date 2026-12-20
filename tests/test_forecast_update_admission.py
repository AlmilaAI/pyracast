from datetime import UTC, date, datetime, timedelta

import pytest
from django.apps import apps
from django.conf import LazySettings
from dramatiq.brokers.stub import StubBroker

from pyracast import update_clock
from pyracast.background import admission
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import (
    ProductionImportJob,
    ProductionImportJobStatus,
    ProductionImportUnit,
)
from tests.support.forecast_replay import FIRST, replay_plant
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


def test_forward_lane_yields_in_pre_morning_quiet_and_runs_during_quiet_after_beside_import(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    assert hasattr(update_clock, "in_pre_morning_quiet"), "in_pre_morning_quiet missing"
    assert hasattr(admission, "try_forward_update_lock"), "try_forward_update_lock missing"
    assert hasattr(BackgroundKind, "FORECAST_UPDATE"), "BackgroundKind.FORECAST_UPDATE missing"

    in_pre_morning_quiet = update_clock.in_pre_morning_quiet
    # 05:35 UTC is inside QUIET_BEFORE (05:30-05:40 UTC) -> must yield.
    assert in_pre_morning_quiet(datetime(2026, 11, 28, 5, 35, tzinfo=UTC)) is True
    # 05:50 UTC is inside QUIET_AFTER (05:40-06:10 UTC) -> forward lane MUST NOT yield.
    assert in_pre_morning_quiet(datetime(2026, 11, 28, 5, 50, tzinfo=UTC)) is False

    state_model = apps.get_model("plants", "ForecastUpdateState")
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)

    # Occupy the ordinary background slot with a running ProductionImportJob.
    now = datetime(2026, 11, 28, 5, 50, tzinfo=UTC)
    rp.at(now)
    ProductionImportJob.objects.create(
        plant=rp.plant,
        configuration=rp.configuration,
        uploaded_by=rp.system.member,
        filename="meter.csv",
        sha256="f" * 64,
        content_type="text/csv",
        size_bytes=10,
        unit=ProductionImportUnit.MWH,
        status=ProductionImportJobStatus.ANALYSING,
        expires_at=now + timedelta(hours=24),
        available_at=now,
        lease_expires_at=now + timedelta(minutes=5),
    )
    state = state_model.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope="ahead",
        lane="forward",
        priority_band=0,
        focus_date=FIRST,
        automatic_candidate=True,
        target_call_fingerprint="a" * 64,
        due_since=now - timedelta(minutes=1),
        status="pending",
        available_at=now - timedelta(minutes=1),
    )

    # At 05:50 UTC, forward lane dispatches while background is busy and in QUIET_AFTER.
    broker = StubBroker()
    actors = register_actors(broker)
    dispatch_cycle(actors, now)
    state.refresh_from_db()
    assert state.dispatched_at is not None
