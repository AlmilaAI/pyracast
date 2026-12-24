from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from django.utils import timezone

from pyracast.calculation import calculate
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.actuals import (
    ArchivedActualSource,
    replay_archived_actual_source,
    select_archived_actual_source,
)
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_data
from pyracast.irradiance import local_day_bounds
from tests.support.archived_actual_composition_api import DAY, acquired_actuals
from tests.support.domain import NOW, ProviderSystem, make_system, with_provider_site
from tests.support.historical_reference_import import archive, power_file, system_for_import
from tests.support.invariants import stored_again

pytestmark = pytest.mark.django_db(transaction=True)


def archived_system(monkeypatch: pytest.MonkeyPatch) -> ProviderSystem:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    return with_provider_site(make_system(approved=True))


def paired_pin(system: ProviderSystem) -> dict[str, Any]:
    acquired_actuals(system, 7, 12, 0.1)
    acquired_actuals(system, 12, 18, 0.2)
    source = select_archived_actual_source(system.binding, DAY, NOW)
    assert source is not None
    assert isinstance(source.pin, dict)
    return deepcopy(source.pin)


def calculated_actuals(
    binding: SiteBinding, target_date: date, source: ArchivedActualSource
) -> dict[str, object]:
    return calculate(
        binding, target_date, snapshot_data(source.snapshot, intervals=source.intervals)
    )


def test_pinned_actual_composition_replays_original_energy_after_new_correction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = archived_system(monkeypatch)
    pin = paired_pin(system)
    correction = acquired_actuals(system, 7, 18, 0.8)
    stored_again(
        ForecastSnapshot.objects.get(pk=correction.pk),
        collected_at=NOW - timedelta(minutes=1),
        available_at=NOW - timedelta(minutes=1),
    )
    current = select_archived_actual_source(system.binding, DAY, NOW)
    frozen = replay_archived_actual_source(system.binding, DAY, NOW, pin)
    assert current is not None
    assert frozen is not None
    current_result = calculated_actuals(system.binding, DAY, current)
    frozen_result = calculated_actuals(system.binding, DAY, frozen)
    assert cast(dict[str, Any], current_result["daylight"])["energy_kwh_m2"] == pytest.approx(8.4)
    assert cast(dict[str, Any], frozen_result["daylight"])["energy_kwh_m2"] == pytest.approx(1.65)
    assert frozen.pin == pin
    assert frozen.composition is not None
    assert correction.pk not in frozen.composition.snapshot_ids


@pytest.mark.parametrize("correction", ["missing", "null", "zero"])
def test_newer_actual_coverage_never_fills_corrected_missing_values_from_old_source(
    monkeypatch: pytest.MonkeyPatch, correction: str
) -> None:
    system = archived_system(monkeypatch)
    paired_pin(system)
    latest = acquired_actuals(system, 8, 9, 0)
    latest.collected_at = latest.available_at = NOW - timedelta(minutes=1)
    if correction == "missing":
        latest.normalized_intervals = []
    elif correction == "null":
        for row in latest.normalized_intervals:
            row["power_kw"] = None
    stored_again(latest)
    source = select_archived_actual_source(system.binding, DAY, NOW)
    assert source is not None
    result = calculated_actuals(system.binding, DAY, source)
    daylight = cast(dict[str, Any], result["daylight"])
    assert daylight["partial_energy_kwh_m2"] == pytest.approx(1.55)
    assert daylight["energy_kwh_m2"] is None
    assert daylight["complete"] is False
    if correction == "zero":
        assert daylight["input_coverage_fraction"] == 1
        assert "ambiguous_zero_power" in cast(list[str], result["quality_flags"])
    else:
        assert daylight["input_coverage_fraction"] < 1
    pin = source.pin
    assert isinstance(pin, dict)
    assert latest.pk in pin["snapshot_ids"]
    replay = replay_archived_actual_source(system.binding, DAY, NOW, pin)
    assert replay is not None
    assert calculated_actuals(system.binding, DAY, replay)["daylight"] == result["daylight"]


def test_complete_native_day_retains_legacy_pin_and_missing_history_stays_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = archived_system(monkeypatch)
    assert select_archived_actual_source(system.binding, DAY, NOW) is None
    assert replay_archived_actual_source(system.binding, DAY, NOW, None) is None
    assert replay_archived_actual_source(system.binding, DAY, NOW, 123456) is None
    snapshot = acquired_actuals(system, 0, 24, 0.1)
    source = select_archived_actual_source(system.binding, DAY, NOW)
    assert source is not None
    assert source.pin == snapshot.pk
    assert source.composition is None
    replay = replay_archived_actual_source(system.binding, DAY, NOW, source.pin)
    assert replay is not None
    assert replay.snapshot.pk == snapshot.pk
    result = calculated_actuals(system.binding, DAY, replay)
    assert result["energy_kwh_m2"] == pytest.approx(2.4)


def test_complete_native_fragments_conserve_full_day_energy_without_legacy_vintage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = archived_system(monkeypatch)
    acquired_actuals(system, 0, 12, 0.1)
    acquired_actuals(system, 12, 24, 0.2)
    source = select_archived_actual_source(system.binding, DAY, NOW)
    assert source is not None
    assert source.composition is not None
    result = calculated_actuals(system.binding, DAY, source)
    assert result["complete"] is True
    assert result["energy_kwh_m2"] == pytest.approx(3.6)
    assert result["coverage_seconds"] == 24 * 3600


@pytest.fixture
def complete_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[ProviderSystem, ForecastSnapshot]:
    system = system_for_import(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    path = power_file(
        tmp_path,
        [
            {
                "period_end": (start + timedelta(minutes=30 * (index + 1))).isoformat(),
                "period": "PT30M",
                "pv_power_rooftop": 0.3,
            }
            for index in range(48)
        ],
    )
    record = archive(system, path)
    return system, ForecastSnapshot.objects.get(job__reference_import=record)


def test_complete_authorized_import_keeps_its_whole_vintage_when_native_actuals_are_partial(
    complete_history: tuple[ProviderSystem, ForecastSnapshot],
) -> None:
    system, legacy = complete_history
    native = acquired_actuals(system, 8, 9, 0.6)
    source = select_archived_actual_source(system.binding, DAY, NOW)
    assert source is not None
    assert source.composition is None
    assert source.snapshot.pk == legacy.pk
    assert source.snapshot.pk != native.pk
    assert source.pin == source.snapshot.pk
    result = calculated_actuals(system.binding, DAY, source)
    assert result["energy_kwh_m2"] == pytest.approx(7.2)
    assert cast(dict[str, object], result["daylight"])["energy_kwh_m2"] == pytest.approx(3.15)


def test_native_composition_takes_precedence_when_it_covers_daylight(
    complete_history: tuple[ProviderSystem, ForecastSnapshot],
) -> None:
    system, legacy = complete_history
    morning = acquired_actuals(system, 7, 12, 0.1)
    afternoon = acquired_actuals(system, 12, 18, 0.2)

    source = select_archived_actual_source(system.binding, DAY, NOW)

    assert source is not None
    assert source.composition is not None
    assert source.snapshot.pk != legacy.pk
    assert isinstance(source.pin, dict)
    assert source.pin["format"] == "actual-composition-v1"
    assert set(source.pin["snapshot_ids"]) == {morning.pk, afternoon.pk}


@pytest.mark.parametrize(
    "damage",
    [
        "power",
        "duplicate_row",
        "overlap",
        "owner",
        "day",
        "unfinished_native",
        "duplicate_id",
        "bool_id",
        "format",
    ],
)
def test_replay_rejects_fabricated_or_ambiguous_native_contributions(
    monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    system = archived_system(monkeypatch)
    pin = paired_pin(system)
    first = pin["intervals"][0]
    if damage == "power":
        first["power_kw"] = 0.9
    elif damage == "duplicate_row":
        pin["intervals"].append(deepcopy(first))
    elif damage == "overlap":
        pin["intervals"][1]["start"] = first["start"]
    elif damage == "owner":
        first["source_snapshot_id"] = 123456
    elif damage == "day":
        first["start"] = (datetime.fromisoformat(first["start"]) - timedelta(days=1)).isoformat()
    elif damage == "unfinished_native":
        first["original_end"] = (NOW + timedelta(seconds=1)).isoformat()
    elif damage == "duplicate_id":
        pin["snapshot_ids"].append(pin["snapshot_ids"][0])
    elif damage == "bool_id":
        pin["snapshot_ids"][0] = True
    else:
        pin["format"] = "unrecognized"
    with pytest.raises(ValueError, match=r"(?i)archived actual|native estimated-actual"):
        replay_archived_actual_source(system.binding, DAY, NOW, pin)


@pytest.mark.parametrize(
    "ineligible", ["collected_at", "available_at", "issued_at", "binding", "day"]
)
def test_pinned_replay_requires_original_binding_and_knowledge_cutoff(
    monkeypatch: pytest.MonkeyPatch, ineligible: str
) -> None:
    system = archived_system(monkeypatch)
    pin = paired_pin(system)
    binding = system.binding
    day = DAY
    if ineligible == "binding":
        binding = SiteBinding.objects.create(
            region=system.region,
            provider_account=system.account,
            region_revision=system.region.revision + 1,
            site_id="other-revision",
            capacity_kw=1,
            latitude=40,
            longitude=29,
            timezone=system.binding.timezone,
        )
    elif ineligible == "day":
        day += timedelta(days=1)
    else:
        stored_again(
            ForecastSnapshot.objects.get(pk=pin["snapshot_ids"][0]),
            **{ineligible: NOW + timedelta(seconds=1)},
        )
    with pytest.raises(ValueError, match=r"(?i)archived actual|native estimated-actual"):
        replay_archived_actual_source(binding, day, NOW, pin)
