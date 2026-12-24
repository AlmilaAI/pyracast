from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any, cast

import pytest
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.forecasts.history import HISTORY_SELECTION_POLICY
from pyracast.forecasts.models import ForecastSnapshot, HistoricalReferenceImport
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.plants import measurements, training
from pyracast.plants.activation import activate_calibration, reset_calibration
from pyracast.plants.calibration_data import build_calibration_dataset
from pyracast.plants.calibration_runs import calibration_capacity
from pyracast.plants.forecasting import power_limit
from pyracast.plants.measurement_policy import LEGACY_MEASUREMENT_POLICY
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    Plant,
    PlantEvent,
    ProductionObservation,
)
from pyracast.plants.numerics import POLICY_VERSION, FitResult
from pyracast.plants.operations import request_calibration, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.preparation import prepare_calibration
from pyracast.plants.production_changes import ObservationInput
from pyracast.regions.models import Region
from tests.support.calibration_preparation import add_days
from tests.support.domain import NOW, ProviderSystem
from tests.support.invariants import stored_again
from tests.support.metering import connect
from tests.support.plant_operations import (
    add_capacity_row,
    make_provider_plant,
    ready_run,
    request_run,
)
from tests.support.plant_training import actual_snapshot_for
from tests.support.production_files import enter_observations

pytestmark = pytest.mark.django_db(transaction=True)


def test_seven_daylight_only_days_schedule_and_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7, daylight_only=True)
    run = CalibrationRun.objects.get()
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.result["valid_days"] == 7
    assert run.result["metric_scope"] == "daylight_intervals"
    assert run.dataset_manifest["metric_scope"] == "daylight_intervals"
    assert len(run.dataset_manifest["required_windows"]) == 7
    assert len(run.dataset_manifest["observations"]) == ProductionObservation.objects.count()
    assert ProductionObservation.objects.count() < 7 * 24


@pytest.mark.parametrize("slot", ["dawn", "noon", "dusk"])
def test_daylight_meter_gap_does_not_prepare_a_complete_day(
    monkeypatch: pytest.MonkeyPatch, slot: str
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7, daylight_only=True)
    CalibrationRun.objects.all().delete()
    start, end = local_day_bounds(date(2026, 11, 7), system.binding.timezone)
    observations = list(
        ProductionObservation.objects.filter(starts_at__gte=start, ends_at__lte=end).order_by(
            "starts_at"
        )
    )
    index = {"dawn": 0, "noon": len(observations) // 2, "dusk": -1}[slot]
    observations[index].delete()
    run = prepare_calibration(plant.pk)
    assert run is not None
    assert (run.window_start, run.window_end) == (date(2026, 11, 1), date(2026, 11, 6))
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "insufficient"
    assert run.result["included_day_dates"] == [f"2026-11-{day:02d}" for day in range(1, 7)]
    assert not CalibrationActivation.objects.exists()


@pytest.mark.parametrize("invalid", [False, True])
def test_six_day_diagnostics_wait_for_seven_complete_valid_days_before_fitting(
    monkeypatch: pytest.MonkeyPatch, invalid: bool
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 6)
    diagnostic = CalibrationRun.objects.get()
    assert training.run_calibration(diagnostic.pk, NOW)
    diagnostic.refresh_from_db()
    assert diagnostic.status == "insufficient"
    assert diagnostic.factor is None
    assert diagnostic.result["valid_days"] == 6
    assert diagnostic.result["derating"]["latest_matched_day"] == "2026-11-06"
    assert not CalibrationActivation.objects.exists()
    add_days(system, plant, 7, 1, invalid=invalid)
    if invalid:
        assert prepare_calibration(plant.pk) is None
        assert CalibrationRun.objects.count() == 1
        diagnostic.refresh_from_db()
        assert diagnostic.status == "insufficient"
        assert diagnostic.result["included_day_dates"] == [
            f"2026-11-{day:02d}" for day in range(1, 7)
        ]
        assert not CalibrationActivation.objects.exists()
        return
    run = CalibrationRun.objects.exclude(pk=diagnostic.pk).get()
    assert (run.status, run.window_start, run.window_end) == (
        "pending",
        date(2026, 11, 1),
        date(2026, 11, 7),
    )
    latest = ProductionObservation.objects.latest("pk")
    assert run.observation_id_cutoff == latest.pk
    assert prepare_calibration(plant.pk) is None
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.result["valid_days"] == 7
    assert not CalibrationActivation.objects.exists()


def test_preparation_pins_reset_and_refits_once_after_comparator_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    incumbent = ready_run(system, plant)
    active = activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, incumbent.pk
    )
    add_days(system, plant, 1, 7)
    run = CalibrationRun.objects.exclude(pk=incumbent.pk).get()
    assert run.comparison_activation_id == active.pk
    run.status, run.completed_at = "rejected", NOW
    run.result = {"policy_version": POLICY_VERSION}
    run.save(update_fields=("status", "completed_at", "result"))
    assert prepare_calibration(plant.pk) is None
    reset = reset_calibration(Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk)
    next_run = prepare_calibration(plant.pk)
    assert next_run is not None
    assert next_run.comparison_activation_id == reset.pk
    next_run.status, next_run.completed_at = "rejected", NOW
    next_run.result = {"policy_version": POLICY_VERSION}
    next_run.save(update_fields=("status", "completed_at", "result"))
    assert prepare_calibration(plant.pk) is None


def test_activating_candidate_does_not_repeat_the_same_dataset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 2, 7)
    run = ready_run(system, plant)
    activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
    )
    assert prepare_calibration(plant.pk) is None


@pytest.mark.parametrize("panels_added", [0, 1], ids=["same-capacity", "other-capacity"])
def test_an_active_fit_from_before_the_cutover_does_not_repeat_on_the_same_data(
    monkeypatch: pytest.MonkeyPatch, panels_added: int
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 2, 7)
    run = ready_run(system, plant)
    activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
    )
    capacity = calibration_capacity(run, run.configuration)
    CalibrationRun.objects.filter(pk=run.pk).update(
        capacity=None,
        dataset_manifest=run.dataset_manifest
        | {
            "dc_capacity_mw": capacity.dc_capacity_mw + panels_added,
            "limit_mw": power_limit(run.configuration, capacity),
        },
    )
    scheduled = PlantEvent.objects.filter(plant=plant, action="calibration_scheduled")
    before = scheduled.count()
    next_run = prepare_calibration(plant.pk)
    assert (next_run is not None) == bool(panels_added)
    assert scheduled.count() == before + panels_added


@pytest.mark.parametrize("old_status", ["ready", "rejected", "insufficient"])
def test_legacy_policy_does_not_block_one_current_policy_fit(
    monkeypatch: pytest.MonkeyPatch, old_status: str
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    old = CalibrationRun.objects.get()
    old.status, old.completed_at = old_status, NOW
    old.result = {"policy_version": "regularized-huber-v2"}
    old.save(update_fields=("status", "completed_at", "result"))
    current = prepare_calibration(plant.pk)
    assert current is not None
    assert current.pk != old.pk
    assert current.observation_id_cutoff == old.observation_id_cutoff
    assert training.run_calibration(current.pk, NOW)
    current.refresh_from_db()
    assert current.result["policy_version"] == POLICY_VERSION
    assert CalibrationRun.objects.count() == 2
    assert prepare_calibration(plant.pk) is None


@pytest.mark.parametrize("status", ["insufficient", "rejected", "failed"])
def test_current_policy_terminal_run_does_not_repeat_unchanged_data(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    run = CalibrationRun.objects.get()
    run.status, run.completed_at = status, NOW
    run.result = {} if status == "failed" else {"policy_version": POLICY_VERSION}
    run.save(update_fields=("status", "completed_at", "result"))
    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.count() == 1


@pytest.mark.parametrize("old_source", ["historical_import", "forecasts"])
def test_current_source_transition_refits_once_but_identical_native_reacquisition_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
    old_source: str,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    CalibrationRun.objects.all().delete()
    target = date(2026, 11, 7)
    old_snapshot = ForecastSnapshot.objects.get(job__target_date=target)
    old_snapshot.collected_at = old_snapshot.available_at = NOW - timedelta(minutes=5)
    stored_again(old_snapshot)
    if old_source == "historical_import":
        old_snapshot.job.reference_import = HistoricalReferenceImport.objects.create(
            binding=system.binding,
            content_sha256="a" * 64,
            source_name="authorized-export.json",
            source_settings={"product": "historical_rooftop_pv"},
            imported_by=system.admin,
            created_at=old_snapshot.collected_at,
            interval_count=48,
        )
    old_snapshot.job.endpoint = old_source
    old_snapshot.job.save()
    historical_run = prepare_calibration(plant.pk)
    assert historical_run is not None
    historical_run.status, historical_run.completed_at = "rejected", NOW
    historical_run.result = {"policy_version": POLICY_VERSION}
    historical_run.save()
    native = actual_snapshot_for(system, target, collected_at=NOW - timedelta(minutes=4))
    assert native.normalized_intervals == old_snapshot.normalized_intervals
    current_run = prepare_calibration(plant.pk)
    assert current_run is not None
    assert current_run.input_sha256 != historical_run.input_sha256
    assert current_run.reference_snapshot_ids is not None
    assert current_run.reference_snapshot_ids[target.isoformat()] == native.pk
    current_run.status, current_run.completed_at = "rejected", NOW
    current_run.result = {"policy_version": POLICY_VERSION}
    current_run.save()
    reacquired = actual_snapshot_for(system, target, collected_at=NOW - timedelta(minutes=3))
    assert reacquired.normalized_intervals == native.normalized_intervals
    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.count() == 2
    current_run.refresh_from_db()
    assert current_run.reference_snapshot_ids[target.isoformat()] == native.pk


def test_reference_selection_policy_upgrade_refits_unchanged_values_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    monkeypatch.setattr(
        measurements, "HISTORY_SELECTION_POLICY", "latest-complete-estimated-actuals-v2"
    )
    add_days(system, plant, 1, 7)
    previous = CalibrationRun.objects.get()
    previous.status, previous.completed_at = "rejected", NOW
    previous.result = {"policy_version": POLICY_VERSION}
    previous.save()
    monkeypatch.setattr(measurements, "HISTORY_SELECTION_POLICY", HISTORY_SELECTION_POLICY)
    current = prepare_calibration(plant.pk)
    assert current is not None
    assert current.input_sha256 != previous.input_sha256
    assert current.reference_snapshot_ids == previous.reference_snapshot_ids
    current.status, current.completed_at = "rejected", NOW
    current.result = {"policy_version": POLICY_VERSION}
    current.save()
    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.count() == 2


def test_unavailable_configuration_or_reference_does_not_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    region = Region.objects.create(
        tenant=system.tenant, name="Unconfigured", latitude=41, longitude=29, timezone="UTC"
    )
    empty = Plant.objects.create(region=region, name="Unconfigured")
    assert prepare_calibration(empty.pk) is None
    Region.objects.filter(pk=system.region.pk).update(status="suspended")
    assert prepare_calibration(plant.pk) is None
    assert not CalibrationRun.objects.exists()


def test_missing_actual_history_does_not_count_as_a_matched_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    CalibrationRun.objects.all().delete()
    source = ForecastSnapshot.objects.order_by("pk").first()
    assert source is not None
    stored_again(ForecastSnapshot.objects.get(pk=source.pk), source_kind="forecast")
    run = prepare_calibration(plant.pk)
    assert run is not None
    assert (run.window_start, run.window_end) == (date(2026, 11, 2), date(2026, 11, 7))
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "insufficient"
    assert run.result["included_day_dates"] == [f"2026-11-{day:02d}" for day in range(2, 8)]
    assert not CalibrationActivation.objects.exists()


def test_narrow_manual_run_does_not_suppress_wider_automatic_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 8)
    CalibrationRun.objects.all().delete()
    assert plant.current_configuration_id is not None
    manual = request_calibration(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 8),
    )
    assert training.run_calibration(manual.pk, NOW)
    automatic = CalibrationRun.objects.exclude(pk=manual.pk).get()
    assert (automatic.window_start, automatic.window_end) == (
        date(2026, 11, 1),
        date(2026, 11, 8),
    )
    assert automatic.status == "pending"


@pytest.mark.parametrize("running", [False, True])
def test_new_observations_during_active_run_are_queued_once_after_completion(
    monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 3)
    add_days(system, plant, 5, 4)
    first = CalibrationRun.objects.get()
    lease = training._claim(first.pk, NOW) if running else None
    if running:
        assert lease is not None
    add_days(system, plant, 4, 1)
    new_ids = set(
        ProductionObservation.objects.filter(pk__gt=first.observation_id_cutoff).values_list(
            "pk", flat=True
        )
    )
    assert new_ids
    assert CalibrationRun.objects.count() == 1
    if lease is None:
        assert training.run_calibration(first.pk, NOW)
    else:
        dataset = build_calibration_dataset(lease.run, lease.configuration)
        assert dataset.samples
        assert training._publish(
            lease, FitResult("insufficient", None, "insufficient", {}), dataset.manifest, NOW
        )
    first.refresh_from_db()
    second = CalibrationRun.objects.exclude(pk=first.pk).get()
    assert second.status == "pending"
    assert second.observation_id_cutoff is not None
    assert first.observation_id_cutoff is not None
    assert second.observation_id_cutoff > first.observation_id_cutoff
    selected = {entry["observation_id"] for entry in first.dataset_manifest["observations"]}
    assert not selected.intersection(new_ids)
    assert max(selected) <= first.observation_id_cutoff
    assert all(row.created_at == first.cutoff_at for row in ProductionObservation.objects.all())
    assert training.run_calibration(second.pk, NOW + timedelta(seconds=1))
    second.refresh_from_db()
    selected = {entry["observation_id"] for entry in second.dataset_manifest["observations"]}
    assert new_ids <= selected
    assert CalibrationRun.objects.count() == 2
    assert not CalibrationActivation.objects.exists()


def test_concurrent_preparation_creates_one_durable_run(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    CalibrationRun.objects.all().delete()
    barrier = Barrier(2)

    def prepare() -> int | None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            run = prepare_calibration(plant.pk)
            return None if run is None else run.pk
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: prepare(), range(2)))
    assert sum(value is not None for value in results) == 1
    assert CalibrationRun.objects.count() == 1


def test_legacy_run_without_watermark_preserves_timestamp_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 3)
    diagnostic = CalibrationRun.objects.get()
    assert training.run_calibration(diagnostic.pk, NOW)
    diagnostic.refresh_from_db()
    assert diagnostic.status == "insufficient"
    add_days(system, plant, 5, 4)
    run = CalibrationRun.objects.exclude(pk=diagnostic.pk).get()
    assert (run.window_start, run.window_end) == (date(2026, 11, 1), date(2026, 11, 8))
    CalibrationRun.objects.filter(pk=run.pk).update(
        observation_id_cutoff=None, reference_snapshot_ids=None
    )
    add_days(system, plant, 4, 1)
    new_rows = ProductionObservation.objects.filter(pk__gt=run.observation_id_cutoff)
    first_new = new_rows.order_by("pk").first()
    last_new = new_rows.order_by("-pk").first()
    assert first_new is not None
    assert last_new is not None
    assert first_new.created_at == run.cutoff_at
    last_new.delete()
    monkeypatch.setattr(timezone, "now", lambda: run.cutoff_at + timedelta(seconds=1))
    last_new.save()
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    lease = training._claim(run.pk, NOW)
    assert lease is not None
    dataset = build_calibration_dataset(lease.run, lease.configuration)
    entries = cast(list[dict[str, Any]], dataset.manifest["observations"])
    selected = {entry["observation_id"] for entry in entries}
    assert first_new.pk in selected
    assert last_new.pk not in selected


@pytest.mark.parametrize("terminal", ["retry", "exhausted"])
def test_failed_work_schedules_new_data_only_at_terminal_state(
    monkeypatch: pytest.MonkeyPatch, terminal: str
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    first = CalibrationRun.objects.get()
    add_days(system, plant, 8, 1)
    if terminal == "exhausted":
        CalibrationRun.objects.filter(pk=first.pk).update(attempts=3)
        assert not training.run_calibration(first.pk, NOW)
    else:

        def fail(*args: Any, **kwargs: Any) -> FitResult:
            raise ValueError("invalid")

        monkeypatch.setattr(training, "fit_calibration", fail)
        for attempt in range(3):
            assert not training.run_calibration(first.pk, NOW + timedelta(seconds=attempt))
            assert CalibrationRun.objects.count() == (1 if attempt < 2 else 2)
    first.refresh_from_db()
    assert first.status == "failed"
    assert CalibrationRun.objects.exclude(pk=first.pk).get().status == "pending"


def test_old_complete_history_uses_window_ending_at_latest_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    CalibrationRun.objects.all().delete()
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=120))
    run = prepare_calibration(plant.pk)
    assert run is not None
    assert run.window_start == date(2026, 11, 1)
    assert run.window_end == date(2026, 11, 7)


def record_a_sixty_day_pool(system: ProviderSystem, plant: Plant) -> None:
    assert plant.current_configuration_id is not None
    for day in (date(2026, 9, 8), date(2026, 9, 9)):
        actual_snapshot_for(system, day)
        start, _ = local_day_bounds(day, system.binding.timezone)
        enter_observations(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=plant.current_configuration_id,
            unit="MWh",
            observations=[
                ObservationInput(
                    start + timedelta(hours=hour), start + timedelta(hours=hour + 1), Decimal(26)
                )
                for hour in range(24)
            ],
        )
        diagnostic = CalibrationRun.objects.get(status="pending")
        assert training.run_calibration(diagnostic.pk, NOW)
        diagnostic.refresh_from_db()
        assert diagnostic.status == "insufficient"
    add_days(system, plant, 1, 7)


def test_automatic_pool_keeps_sixty_days_ending_on_the_latest_recorded_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    record_a_sixty_day_pool(system, plant)
    run = CalibrationRun.objects.get(status="pending")
    assert (run.window_start, run.window_end) == (date(2026, 9, 9), date(2026, 11, 7))
    assert run.reference_snapshot_ids is not None
    assert len(run.reference_snapshot_ids) == 8
    assert "2026-09-08" not in run.reference_snapshot_ids


TODAYS_ROW = {"first_day": NOW.date().isoformat(), "export_limit_mw": 100, "dc_capacity_mw": 130}


@pytest.mark.parametrize(
    ("change", "window"),
    [
        ({"inverter_station_count": 28}, (date(2026, 9, 9), date(2026, 11, 7))),
        ({"dc_capacity_mw": 131}, None),
    ],
    ids=["station-count", "panel-capacity"],
)
def test_a_station_count_from_today_keeps_the_automatic_calibration_window(
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, object],
    window: tuple[date, date] | None,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    record_a_sixty_day_pool(system, plant)
    held = CalibrationRun.objects.get(status="pending")
    assert (held.window_start, held.window_end) == (date(2026, 9, 9), date(2026, 11, 7))
    response = add_capacity_row(system, plant, **(TODAYS_ROW | change))
    assert response.status_code == 200, response.content
    held.refresh_from_db()
    assert held.status == "superseded"
    run = prepare_calibration(plant.pk)
    assert (None if run is None else (run.window_start, run.window_end)) == window


@pytest.mark.parametrize(
    ("change", "accepted"),
    [({"inverter_station_count": 28}, True), ({"dc_capacity_mw": 131}, False)],
    ids=["station-count", "panel-capacity"],
)
def test_a_station_count_from_today_keeps_the_requested_calibration_period(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, object], accepted: bool
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    response = add_capacity_row(system, plant, **(TODAYS_ROW | change))
    assert response.status_code == 200, response.content
    if accepted:
        assert request_run(system, plant).window_start == date(2026, 11, 2)
        return
    with pytest.raises(ValidationError, match=r"Choose a period that starts on 2026-11-09"):
        request_run(system, plant)


@pytest.mark.parametrize("first_day", [NOW.date(), date(2026, 11, 4)], ids=["today", "mid-window"])
def test_a_calibration_after_a_station_count_fits_every_day_before_the_count(
    monkeypatch: pytest.MonkeyPatch, first_day: date
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    counted = TODAYS_ROW | {"first_day": first_day.isoformat(), "inverter_station_count": 28}
    assert add_capacity_row(system, plant, **counted).status_code == 200
    run = prepare_calibration(plant.pk)
    assert run is not None
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.result["included_day_dates"] == [f"2026-11-{day:02d}" for day in range(1, 8)]


def test_queued_calibration_preserves_manual_observation_scope_across_first_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    cfg1 = plant.current_configuration
    assert cfg1 is not None
    assert cfg1.code_run == 0

    # Record an eligible matching-basis observation on cfg1 before a physical edit.
    old_day = date(2026, 11, 4)
    actual_snapshot_for(system, old_day)
    old_start, _ = local_day_bounds(old_day, system.binding.timezone)
    obs_old_id = enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg1.pk,
        unit="MWh",
        observations=[
            ObservationInput(
                old_start + timedelta(hours=12), old_start + timedelta(hours=13), Decimal(26)
            )
        ],
    )["ids"][0]
    CalibrationRun.objects.filter(plant=plant).delete()

    # Technical change creates cfg2 (still code_run == 0, same measurement_basis).
    base_params = PlantParameters.of(plant.name, cfg1)
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=base_params.name,
            production_start=base_params.production_start - timedelta(days=1),
            measurement_basis=base_params.measurement_basis,
        ),
        expected_revision=plant.parameters_revision,
    )
    plant.refresh_from_db()
    cfg2 = plant.current_configuration
    assert cfg2 is not None
    assert cfg2.pk != cfg1.pk
    assert cfg2.code_run == 0

    # Add observations on cfg2 around old_day so watermark > obs_old_id.
    add_days(system, plant, 1, 3)
    CalibrationRun.objects.filter(plant=plant).delete()
    add_days(system, plant, 5, 3)
    run = CalibrationRun.objects.get(plant=plant, status="pending")
    assert run.observation_id_cutoff is not None
    assert obs_old_id < run.observation_id_cutoff

    before_entries = cast(
        list[dict[str, Any]], build_calibration_dataset(run, cfg2).manifest["observations"]
    )
    before_ids = [entry["observation_id"] for entry in before_entries]
    assert obs_old_id in before_ids
    v2_run = CalibrationRun.objects.get(pk=run.pk)
    v2_run.measurement_selection_policy = LEGACY_MEASUREMENT_POLICY
    v2_before_ids = [
        entry["observation_id"]
        for entry in cast(
            list[dict[str, Any]], build_calibration_dataset(v2_run, cfg2).manifest["observations"]
        )
    ]
    assert obs_old_id not in v2_before_ids

    # First Connect mutates cfg2.code_run in place from 0 to 1 (even at the same timestamp NOW).
    connect(plant, system.admin)
    cfg2.refresh_from_db()
    assert cfg2.code_run == 1

    after_entries = cast(
        list[dict[str, Any]], build_calibration_dataset(run, cfg2).manifest["observations"]
    )
    after_ids = [entry["observation_id"] for entry in after_entries]
    assert after_ids == before_ids
    assert obs_old_id in after_ids
    v2_after_ids = [
        entry["observation_id"]
        for entry in cast(
            list[dict[str, Any]], build_calibration_dataset(v2_run, cfg2).manifest["observations"]
        )
    ]
    assert v2_after_ids == v2_before_ids
    assert obs_old_id not in v2_after_ids

    # Historical reads strictly before connected_at also resolve code_run == 0.
    plant2_system, plant2 = make_provider_plant(monkeypatch, label="s6-cutoff")
    p2_cfg1 = plant2.current_configuration
    assert p2_cfg1 is not None
    actual_snapshot_for(plant2_system, old_day)
    p2_old_id = enter_observations(
        Member(plant2_system.member),
        plant2_system.tenant.pk,
        plant2_system.region.pk,
        plant2.pk,
        configuration_id=p2_cfg1.pk,
        unit="MWh",
        observations=[
            ObservationInput(
                old_start + timedelta(hours=12), old_start + timedelta(hours=13), Decimal(26)
            )
        ],
    )["ids"][0]
    CalibrationRun.objects.filter(plant=plant2).delete()
    p2_base = PlantParameters.of(plant2.name, p2_cfg1)
    revise_plant(
        Member(plant2_system.member),
        plant2_system.tenant.pk,
        plant2_system.region.pk,
        plant2.pk,
        PlantParameters(
            name=p2_base.name,
            production_start=p2_base.production_start - timedelta(days=1),
            measurement_basis=p2_base.measurement_basis,
        ),
        expected_revision=plant2.parameters_revision,
    )
    plant2.refresh_from_db()
    p2_cfg2 = plant2.current_configuration
    assert p2_cfg2 is not None
    add_days(plant2_system, plant2, 1, 3)
    p2_watermark = ProductionObservation.objects.filter(plant=plant2).latest("pk").pk
    assert p2_old_id < p2_watermark
    start, _ = local_day_bounds(date(2026, 11, 1), plant2_system.binding.timezone)
    _, end = local_day_bounds(date(2026, 11, 7), plant2_system.binding.timezone)
    p2_before, _ = measurements.select_measurements(p2_cfg2, start, end, NOW)
    assert p2_old_id in [row.pk for row in p2_before]
    p2_v2_before, _ = measurements.select_measurements(
        p2_cfg2, start, end, NOW, policy=LEGACY_MEASUREMENT_POLICY
    )
    assert p2_old_id not in [row.pk for row in p2_v2_before]

    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=1))
    EpiasConnection.objects.filter(plant=plant).update(enabled=False, reconnect_required=False)
    connect(plant2, plant2_system.admin)
    p2_cfg2.refresh_from_db()
    assert p2_cfg2.code_run == 1

    p2_after, _ = measurements.select_measurements(p2_cfg2, start, end, NOW)
    assert [row.pk for row in p2_after] == [row.pk for row in p2_before]
    p2_v2_after, _ = measurements.select_measurements(
        p2_cfg2, start, end, NOW, policy=LEGACY_MEASUREMENT_POLICY
    )
    assert [row.pk for row in p2_v2_after] == [row.pk for row in p2_v2_before]
    assert (
        measurements.latest_measurement_day(
            p2_cfg2,
            local_day_bounds(date(2026, 11, 5), plant2_system.binding.timezone)[0],
            NOW,
            p2_watermark,
        )
        == old_day
    )
    assert measurements.latest_measurement_day(
        p2_cfg2,
        local_day_bounds(date(2026, 11, 5), plant2_system.binding.timezone)[0],
        NOW,
        p2_watermark,
        policy=LEGACY_MEASUREMENT_POLICY,
    ) == date(2026, 11, 3)
