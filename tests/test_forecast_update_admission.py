from collections.abc import Iterator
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
from pyracast.metering.models import (
    EpiasConnectionRevision,
    EpiasJobStatus,
    ScheduleDiscoveryJob,
)
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.orchestration.background import dispatch_forward_forecast_updates
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import FORECAST_UPDATE_FORWARD, register_actors
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    MeasurementBasis,
    MethodIssueVersion,
    ProductionImportFormat,
    ProductionImportJob,
    ProductionImportJobStatus,
    ProductionImportUnit,
)
from tests.support.customer_ranks import only_pyracast_looks
from tests.support.forecast_replay import replay_plant, without_reconcile_time_budget
from tests.support.metering import connect
from tests.support.method_issues import LIVE_SLOT, pending_slot
from tests.support.plant_operations import make_plant

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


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
    rp.connection.enabled = False
    rp.connection.save(update_fields=("enabled",))

    # Save an outage before QUIET_BEFORE (05:35 UTC) and occupy the ordinary background slot.
    pre_quiet = datetime(2026, 11, 28, 5, 35, tzinfo=UTC)
    now = datetime(2026, 11, 28, 5, 50, tzinfo=UTC)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(
        today_start,
        None,
        recorded_at=pre_quiet - timedelta(minutes=1),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(pre_quiet)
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
        available_at=pre_quiet,
        lease_token=uuid4(),
        lease_expires_at=now + timedelta(minutes=5),
    )

    broker = StubBroker()
    actors = register_actors(broker)

    # Reconcile at 05:35 UTC (QUIET_BEFORE): forward lane must yield even with no live work open.
    CollectionJob.objects.update(
        status=CollectionJobStatus.SUCCEEDED,
        lease_token=None,
        lease_expires_at=None,
    )
    reconcile_forecast_updates(pre_quiet)
    assert live_work_open(pre_quiet) is False
    assert (
        dispatch_forward_forecast_updates(actors[FORECAST_UPDATE_FORWARD.actor], now=pre_quiet) == 0
    )

    # At 05:50 UTC (QUIET_AFTER) it runs beside the import and other live collection.
    rp.at(now)
    CollectionJob.objects.update(status=CollectionJobStatus.PENDING)
    assert live_work_open(now) is True
    dispatch_cycle(actors, now)
    forward_states = state_model.objects.filter(plant=rp.plant, lane="forward")
    assert forward_states.filter(dispatched_at=now).count() == 1


def test_an_outage_reaches_the_forecast_beside_market_work_and_lower_ranked_forecasts(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    now = LIVE_SLOT + timedelta(minutes=10)
    neighbour, plant = make_plant(monkeypatch, label="neighbour")
    ScheduleDiscoveryJob.objects.create(
        connection_revision=EpiasConnectionRevision.objects.get(
            connection=connect(plant, neighbour.admin)
        ),
        status=EpiasJobStatus.PENDING,
        available_at=now,
    )
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    rp.outage(
        local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)[0],
        None,
        recorded_at=now,
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(now)
    reconcile_forecast_updates(now)
    actor = register_actors(StubBroker())[FORECAST_UPDATE_FORWARD.actor]
    forecast = MethodSlotJob.objects.filter(pk=pending_slot(plant).pk)

    def updated_days() -> set[int]:
        dispatch_forward_forecast_updates(actor, now=now)
        for reserved in ForecastUpdateState.objects.filter(dispatched_at=now):
            deliver_forecast_update(reserved.pk, lane=ForecastUpdateLane.FORWARD)
        updated = MethodIssueVersion.objects.filter(issue__plant=rp.plant)
        days = updated.values_list("issue__target_date", flat=True)
        return {(day - LIVE_SLOT.date()).days for day in days}

    # Customers open both plants, so the neighbour's forecast goes first once it is due.
    assert updated_days() == set()
    forecast.update(available_at=now + timedelta(minutes=5))
    assert updated_days() == {1, 2}
    forecast.update(available_at=now)
    only_pyracast_looks(neighbour)
    assert updated_days() == {0, 1, 2}
