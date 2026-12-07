from copy import deepcopy
from datetime import date, timedelta
from typing import Any

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from pyracast.connections.models import SiteBinding
from pyracast.forecasts.capacity_normalization import normalize_reference_capacity
from pyracast.forecasts.history import select_actual_snapshot
from pyracast.forecasts.models import ForecastSnapshot, ReferenceCapacityNormalization
from pyracast.plants.availability import actual_power_intervals
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.numerics import MODEL_VERSION
from tests.support.capacity_normalization import normalize, scaled_system
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.plant_operations import publish_snapshot, snapshot_for
from tests.support.plant_training import actual_snapshot_for

pytestmark = pytest.mark.django_db(transaction=True)


def test_old_hobby_history_becomes_available_at_the_new_scale_without_rewriting_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, target = scaled_system(monkeypatch)
    day = date(2026, 11, 7)
    original = actual_snapshot_for(system, day, power_kw=0.6)
    original.raw_payload = {"estimated_actuals": [{"pv_estimate": 0.6}]}
    original.normalized_intervals[0]["power_kw"] = None
    original.normalized_intervals[1]["power_kw"] = 0
    original.normalized_intervals[2]["sunlight"] = "day"
    stored_again(original)
    before = deepcopy(original.normalized_intervals)
    attempts = system.account.requestattempt_set.count()
    assert select_actual_snapshot(target, day, NOW) is None
    ids = normalize(system, target)
    selected = select_actual_snapshot(target, day, NOW)
    assert selected is not None
    assert ids == (selected.pk,)
    assert selected.normalized_intervals[0]["power_kw"] is None
    assert selected.normalized_intervals[1]["power_kw"] == 0
    assert selected.normalized_intervals[2] == before[2] | {"power_kw": 600}
    assert selected.raw_payload == original.raw_payload
    assert selected.collected_at == original.collected_at
    assert selected.available_at == NOW
    assert select_actual_snapshot(target, day, NOW - timedelta(microseconds=1)) is None
    original.refresh_from_db()
    assert original.normalized_intervals == before
    system.binding.refresh_from_db()
    assert system.binding.capacity_kw == 1
    assert system.binding.dc_capacity_kw == 1
    record = ReferenceCapacityNormalization.objects.get(snapshot=selected)
    assert record.source_snapshot == original
    assert record.factor == 1000
    assert record.source_capacity_kw == 1
    assert record.target_capacity_kw == 1000
    assert record.authorized_by == system.admin
    assert record.authorization_reference.startswith("User confirms")
    assert selected.job.status == "succeeded"
    assert selected.job.attempts == 0
    assert system.account.requestattempt_set.count() == attempts
    old_configuration = PlantConfiguration.objects.get(binding=system.binding)
    target_configuration = deepcopy(old_configuration)
    target_configuration.binding = target
    old_power = actual_power_intervals(original, old_configuration, model_version=MODEL_VERSION)
    new_power = actual_power_intervals(selected, target_configuration, model_version=MODEL_VERSION)
    assert [row.power_mw for row in new_power] == pytest.approx([row.power_mw for row in old_power])
    assert normalize(system, target) == ids
    assert ReferenceCapacityNormalization.objects.count() == 1


def test_forecast_copy_recalculates_results_and_never_backdates_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, target = scaled_system(monkeypatch)
    original = publish_snapshot(snapshot_for(system, date(2026, 11, 9), power_kw=0.6))
    original_result = original.forecastresult
    original_payload = deepcopy(original_result.payload)
    original_daily_payloads = deepcopy(original_result.daily_payloads)
    original_published_at = original_result.published_at
    ids = normalize(system, target)
    assert len(ids) == 1
    copied = ForecastSnapshot.objects.get(pk=ids[0])
    assert copied.normalized_intervals[0]["power_kw"] == 600
    assert copied.available_at == NOW
    assert copied.collected_at == original.collected_at
    assert copied.forecastresult.published_at == NOW
    assert copied.forecastresult.published_at > original_published_at
    assert copied.forecastresult.payload["partial_energy_kwh_m2"] == pytest.approx(14.4)
    assert copied.forecastresult.payload["vintage"]["binding_revision"] == (
        f"{target.pk}:{target.region_revision}"
    )
    assert (
        original_payload["vintage"]["binding_revision"]
        != (copied.forecastresult.payload["vintage"]["binding_revision"])
    )
    original_result.refresh_from_db()
    assert original_result.payload == original_payload
    assert original_result.daily_payloads == original_daily_payloads
    assert original_result.published_at == original_published_at


def test_scale_change_copies_only_snapshots_that_were_made_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, target = scaled_system(monkeypatch)
    original = publish_snapshot(snapshot_for(system, date(2026, 11, 9), power_kw=0.6))
    stored_again(ForecastSnapshot.objects.get(pk=original.pk), available_at=None)
    assert normalize(system, target) == ()
    assert not ReferenceCapacityNormalization.objects.exists()


@pytest.mark.parametrize("reference", ["", " " * 3, "x" * 1001])
def test_scale_change_requires_an_explicit_bounded_authorization(
    monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    system, target = scaled_system(monkeypatch)
    with pytest.raises(ValidationError, match="authorization"):
        normalize_reference_capacity(
            system.admin,
            system.tenant.pk,
            system.region.pk,
            system.binding.pk,
            target.pk,
            reference,
        )
    assert not ReferenceCapacityNormalization.objects.exists()


@pytest.mark.parametrize("patch", [{"site_id": "another-site"}, {"losses_percent": 5}])
def test_scale_change_rejects_changes_to_model_inputs(
    monkeypatch: pytest.MonkeyPatch, patch: dict[str, Any]
) -> None:
    system, target = scaled_system(monkeypatch)
    SiteBinding.objects.filter(pk=target.pk).update(**patch)
    with pytest.raises(ValidationError):
        normalize(system, target)
    assert not ReferenceCapacityNormalization.objects.exists()


def test_non_admin_cannot_relabel_archived_reference_power(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, target = scaled_system(monkeypatch)
    with pytest.raises(PermissionDenied):
        normalize_reference_capacity(
            system.member,
            system.tenant.pk,
            system.region.pk,
            system.binding.pk,
            target.pk,
            "Same model, changed scale",
        )
