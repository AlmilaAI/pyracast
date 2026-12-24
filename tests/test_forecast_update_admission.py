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
from tests.support.forecast_replay import replay_plant, without_reconcile_time_budget
from tests.support.metering import connect
from tests.support.method_issues import LIVE_SLOT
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

    # Advance to 05:50 UTC (QUIET_AFTER): while live collection work is open, forward lane yields.
    rp.at(now)
    dispatch_cycle(actors, now)
    assert live_work_open(now) is True
    forward_states = list(state_model.objects.filter(plant=rp.plant, lane="forward"))
    assert forward_states
    assert all(s.dispatched_at is None for s in forward_states)

    # Once live collection jobs finish, forward lane dispatches during QUIET_AFTER beside import.
    CollectionJob.objects.update(
        status=CollectionJobStatus.SUCCEEDED,
        lease_token=None,
        lease_expires_at=None,
    )
    assert live_work_open(now) is False
    reconcile_forecast_updates(now)
    dispatch_cycle(actors, now)
    forward_states = list(state_model.objects.filter(plant=rp.plant, lane="forward"))
    assert forward_states
    assert any(s.dispatched_at is not None for s in forward_states)


def test_an_outage_reaches_the_forecast_beside_another_plants_market_work(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    # 09:12 local, before the daily email.
    now = datetime(2026, 11, 28, 6, 12, tzinfo=UTC)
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
    CollectionJob.objects.update(status=CollectionJobStatus.SUCCEEDED)
    rp.outage(
        local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)[0],
        None,
        recorded_at=now,
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(now)
    assert live_work_open(now) is True
    assert live_work_open(now, market=False) is False
    reconcile_forecast_updates(now)

    actor = register_actors(StubBroker())[FORECAST_UPDATE_FORWARD.actor]
    for _ in ("ahead", "today"):
        assert dispatch_forward_forecast_updates(actor, now=now) == 1
        reserved = ForecastUpdateState.objects.get(dispatched_at=now)
        deliver_forecast_update(reserved.pk, lane=ForecastUpdateLane.FORWARD)

    assert set(
        MethodIssueVersion.objects.filter(issue__plant=rp.plant).values_list(
            "issue__target_date", flat=True
        )
    ) == {LIVE_SLOT.date() + timedelta(days=ahead) for ahead in range(3)}
