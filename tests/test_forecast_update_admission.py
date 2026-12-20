from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from django.apps import apps
from django.conf import LazySettings
from dramatiq.brokers.stub import StubBroker

from pyracast import update_clock
from pyracast.background import admission
from pyracast.forecasts.models import CollectionJob, CollectionJobStatus
from pyracast.irradiance import local_day_bounds
from pyracast.metering.collection_models import MeterRequirement, RequirementState
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    ScheduleDiscoveryJob,
)
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.orchestration.background import dispatch_forward_forecast_updates
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import FORECAST_UPDATE_FORWARD, register_actors
from pyracast.plants.models import (
    MeasurementBasis,
    ProductionImportFormat,
    ProductionImportJob,
    ProductionImportJobStatus,
    ProductionImportUnit,
)
from tests.support.forecast_replay import replay_plant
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

    # Occupy the ordinary background slot with a running ProductionImportJob and save an outage.
    now = datetime(2026, 11, 28, 5, 50, tzinfo=UTC)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(
        today_start,
        None,
        recorded_at=now - timedelta(minutes=1),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(now)
    ProductionImportJob.objects.create(
        plant=rp.plant,
        configuration=rp.configuration,
        actor=rp.system.member,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        code_run=0,
        capacity_revision=1,
        file_name="meter.csv",
        file_sha256="f" * 64,
        file_size=10,
        file_format=ProductionImportFormat.CSV,
        file_unit=ProductionImportUnit.MWH,
        status=ProductionImportJobStatus.ANALYSING,
        cutoff_at=now,
        expires_at=now + timedelta(hours=24),
        available_at=now,
        lease_token=uuid4(),
        lease_expires_at=now + timedelta(minutes=5),
    )

    broker = StubBroker()
    actors = register_actors(broker)

    # While live Solcast/EPİAŞ bindings schedule live jobs during the cycle, live_work_open blocks
    # the forward lane cleanly.
    dispatch_cycle(actors, now)
    assert live_work_open(now) is True
    forward_states = list(state_model.objects.filter(plant=rp.plant, lane="forward"))
    assert forward_states
    assert all(s.dispatched_at is None for s in forward_states)

    # Once the morning's live collection/metering jobs have finished:
    CollectionJob.objects.update(
        status=CollectionJobStatus.SUCCEEDED,
        lease_token=None,
        lease_expires_at=None,
    )
    EpiasCollectionJob.objects.update(
        status=EpiasJobStatus.SUCCEEDED,
        lease_token=None,
        lease_expires_at=None,
    )
    MeterRequirement.objects.update(
        status=RequirementState.COMPLETE,
        lease_token=None,
        lease_expires_at=None,
    )
    ScheduleDiscoveryJob.objects.update(
        status=EpiasJobStatus.SUCCEEDED,
        lease_token=None,
        lease_expires_at=None,
    )
    rp.connection.enabled = False
    rp.connection.save(update_fields=("enabled",))
    assert live_work_open(now) is False

    # In QUIET_BEFORE (05:35 UTC), the forward lane yields even with no live work open.
    pre_quiet = datetime(2026, 11, 28, 5, 35, tzinfo=UTC)
    rp.at(pre_quiet)
    assert (
        dispatch_forward_forecast_updates(actors[FORECAST_UPDATE_FORWARD.actor], now=pre_quiet) == 0
    )

    # At 05:50 UTC (QUIET_AFTER), forward lane dispatches while ordinary background is busy.
    rp.at(now)
    reconcile_forecast_updates(now)
    dispatch_cycle(actors, now)
    forward_states = list(state_model.objects.filter(plant=rp.plant, lane="forward"))
    assert forward_states
    assert any(s.dispatched_at is not None for s in forward_states)
