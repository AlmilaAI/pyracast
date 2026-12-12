import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from threading import Barrier
from typing import Any, cast

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.epias import EpiasPlant
from pyracast.errors import ConflictError
from pyracast.incidents.operations import finish_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.plants.activation import activate_calibration
from pyracast.plants.measurements import (
    latest_measurement_day,
    production_identity_current,
    select_measurements,
    select_plant_meter,
    select_production_measurements,
)
from pyracast.plants.models import Plant, PlantConfiguration, ProductionObservation
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.performance import plant_production_comparison
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import (
    ObservationInput,
    ProductionChange,
    change_production,
    import_observations,
    preview_production,
)
from tests.support.domain import NOW, System, declared_start
from tests.support.errors import raises_code
from tests.support.incident_calibration import incident
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connect, disconnect
from tests.support.plant_operations import make_plant, ready_run, saved_actuals
from tests.support.production_changes import edit, provider, write
from tests.support.provisional_measurements import DAY, acquisition, hourly_readings
from tests.support.settlement_calibration import settlement

pytestmark = pytest.mark.django_db(transaction=True)


def test_correction_survives_imports_and_revert_uses_latest_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    source = (config, provider(system, plant))
    original = acquisition(source)
    start, end = local_day_bounds(DAY, system.binding.timezone)
    slot = start + timedelta(hours=10)
    first = write(system, plant, [edit(slot, 3500)], unit="kWh")["ids"][0]
    newer = acquisition(source, minute=1, values=["30"] * 24)
    result = production_history(plant, start_date=DAY, end_date=DAY)
    row = result["intervals"][10]
    assert row["effective"]["energy_mwh"] == 3.5
    assert row["effective"]["source_kind"] == "manual"
    assert row["provider_originals"][0]["energy_mwh"] == 30
    assert row["provider_originals"][0]["snapshot_id"] == newer.pk
    assert ProductionObservation.objects.get(pk=first).recorded_by_id == system.member.pk
    assert row["can_edit"]
    assert row["can_revert"]
    assert result["days"][0]["total_mwh"] == 23 * 30 + 3.5
    assert original.readings[10]["total_mwh"] == "26"
    second = write(system, plant, [edit(slot, 4, revision_id=first)])["ids"][0]
    assert ProductionObservation.objects.get(pk=first).energy_mwh == 3.5
    assert ProductionObservation.objects.get(pk=second).supersedes_id == first
    unchanged = write(system, plant, [edit(slot, 4, revision_id=second)])
    assert unchanged["created"] == 0
    assert unchanged["ids"] == [second]
    reverted = write(system, plant, [edit(slot, revision_id=second, action="revert")])["ids"][0]
    repeated = write(system, plant, [edit(slot, revision_id=reverted, action="revert")])
    assert repeated["created"] == 0
    assert repeated["ids"] == [reverted]
    rows, _ = select_measurements(config, start, end, NOW)
    assert rows[10].energy_mwh == 30
    assert rows[10].snapshot is not None
    assert rows[10].snapshot.pk == newer.pk
    result = production_history(plant, start_date=DAY, end_date=DAY)
    assert result["intervals"][10]["revision_id"] == reverted
    assert result["intervals"][10]["observation"] is None
    assert not result["intervals"][10]["can_revert"]
    assert ProductionObservation.objects.filter(plant=plant).count() == 3
    # Older fits retain the exact revision even when every write shares a timestamp.
    pinned, _ = select_measurements(config, start, end, NOW, observation_id_cutoff=first)
    assert pinned[10].energy_mwh == 3.5
    assert pinned[10].pk == first


def test_as_of_correction_and_revert_preserve_old_measurements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    start, end = local_day_bounds(DAY, system.binding.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    second = write(system, plant, [edit(start, 3, revision_id=first)])["ids"][0]
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=2))
    write(system, plant, [edit(start, revision_id=second, action="revert")])
    assert select_measurements(config, start, end, NOW)[0][0].energy_mwh == 2
    assert select_measurements(config, start, end, NOW + timedelta(minutes=1))[0][0].energy_mwh == 3
    assert select_measurements(config, start, end, NOW + timedelta(minutes=2))[0] == []
    assert latest_measurement_day(config, end, NOW + timedelta(minutes=2), 1000) is None


def _production_api(system: System, plant: Plant) -> tuple[Client, str]:
    client = Client()
    client.force_login(system.member)
    return client, (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/"
    )


def _shown(client: Client, base: str, start: datetime) -> dict[str, Any]:
    day = {"start_date": DAY.isoformat(), "end_date": DAY.isoformat()}
    return next(
        row
        for row in client.get(base, day).json()["intervals"]
        if datetime.fromisoformat(row["starts_at"]) == start
    )


def _post(client: Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post(path, body, content_type="application/json")
    assert response.status_code == 200, response.json()
    return cast(dict[str, Any], response.json())


def _preview(
    client: Client, base: str, plant: Plant, rows: list[dict[str, Any]], unit: str = "MWh"
) -> dict[str, Any]:
    batch = {"configuration_id": plant.current_configuration_id, "unit": unit}
    return _post(client, base + "preview/", batch | {"observations": rows})


def _upload(
    client: Client, base: str, plant: Plant, rows: list[dict[str, Any]], unit: str = "MWh"
) -> dict[str, Any]:
    changes = _preview(client, base, plant, rows, unit)["changes"]
    batch = {"configuration_id": plant.current_configuration_id, "unit": unit}
    return _post(client, base + "changes/", batch | {"changes": changes, "origin": "csv_import"})


def _file_row(start: datetime, energy: float, quality: str, source: str) -> dict[str, Any]:
    return {
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(hours=1)).isoformat(),
        "energy": energy,
        "quality": quality,
        "source": source,
    }


def test_a_saved_status_uploaded_unchanged_under_an_outage_and_after_its_cancellation_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    day_start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot = day_start + timedelta(hours=10)
    saved = write(system, plant, [edit(slot, 2)])["ids"][0]
    outage = incident(system, plant, slot - timedelta(hours=1), slot + timedelta(hours=2))
    client, base = _production_api(system, plant)
    shown = _shown(client, base, slot)
    assert shown["effective"]["quality"] == "outage"
    assert (shown["observation"]["quality"], shown["observation"]["source"]) == ("valid", "meter")
    unchanged = [_file_row(slot, 2, "valid", "meter")]
    expected = {"created": 0, "existing": 1, "count": 1, "ids": [saved]}
    assert _upload(client, base, plant, unchanged) == expected
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        cancel=True,
    )
    assert _upload(client, base, plant, unchanged) == expected
    after = _shown(client, base, slot)
    assert after["effective"]["quality"] == "valid"
    assert (after["observation"]["id"], after["observation"]["quality"]) == (saved, "valid")


@pytest.mark.parametrize("word", ["Entered", "Girilen"])
def test_status_and_source_cells_are_stored_as_written(
    monkeypatch: pytest.MonkeyPatch, word: str
) -> None:
    system, plant = make_plant(monkeypatch)
    day_start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot = day_start + timedelta(hours=10)
    saved = write(system, plant, [edit(slot, 2)])["ids"][0]
    client, base = _production_api(system, plant)
    relabelled = _upload(client, base, plant, [_file_row(slot, 2, "valid", word)])
    assert relabelled["created"] == 1
    stored = ProductionObservation.objects.get(pk=relabelled["ids"][0])
    assert (stored.energy_mwh, stored.source, stored.supersedes_id) == (2, word, saved)
    again = _upload(client, base, plant, [_file_row(slot, 2, "valid", word)])
    assert (again["created"], again["ids"]) == (0, [stored.pk])
    curtailed = _upload(client, base, plant, [_file_row(slot, 2, "curtailed", word)])
    assert curtailed["created"] == 1
    assert ProductionObservation.objects.get(pk=curtailed["ids"][0]).quality == "curtailed"
    direct = _post(
        client,
        base + "changes/",
        {
            "configuration_id": plant.current_configuration_id,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": slot.isoformat(),
                    "ends_at": (slot + timedelta(hours=1)).isoformat(),
                    "expected_revision_id": curtailed["ids"][0],
                    "action": "set",
                    "energy": 2,
                    "quality": "curtailed",
                    "source": "meter C",
                }
            ],
        },
    )
    assert direct["created"] == 1
    edited = ProductionObservation.objects.get(pk=direct["ids"][0])
    assert (edited.source, edited.supersedes_id) == ("meter C", curtailed["ids"][0])
    batch = {"configuration_id": plant.current_configuration_id, "unit": "MWh"}
    for field, value in (("quality_label", True), ("source_label", "manual")):
        row = _file_row(slot, 2, "curtailed", word) | {field: value}
        response = client.post(
            base + "preview/", batch | {"observations": [row]}, content_type="application/json"
        )
        assert response.status_code == 400


def test_a_downloaded_day_of_provider_values_with_one_corrected_hour_writes_one_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)))
    day_start, _ = local_day_bounds(DAY, system.binding.timezone)
    corrected = day_start + timedelta(hours=10)
    incident(system, plant, corrected - timedelta(hours=1), corrected + timedelta(hours=2))
    client, base = _production_api(system, plant)
    day = {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"}
    intervals = client.get(base, day).json()["intervals"]
    assert {row["effective"]["quality"] for row in intervals} == {"valid", "outage"}
    downloaded = [
        _file_row(
            datetime.fromisoformat(row["starts_at"]),
            row["effective"]["energy_mwh"],
            row["provider_originals"][0]["quality"],
            "Real-time (EPİAŞ)",
        )
        for row in intervals
    ]
    assert len(downloaded) == 24
    batch = {"configuration_id": plant.current_configuration_id, "unit": "MWh"}
    unchanged = client.post(
        base + "preview/",
        batch | {"observations": downloaded},
        content_type="application/json",
    )
    assert unchanged.status_code == 400
    assert "This file changes no value." in unchanged.content.decode()
    downloaded[10]["energy"] = 30
    result = _upload(client, base, plant, downloaded)
    assert (result["created"], result["count"]) == (1, 1)
    stored = ProductionObservation.objects.get(pk=result["ids"][0])
    assert (stored.starts_at, stored.energy_mwh, stored.quality, stored.source) == (
        corrected,
        30,
        "valid",
        "Real-time (EPİAŞ)",
    )
    after = client.get(base, day).json()["intervals"]
    assert [row["effective"]["source_kind"] for row in after] == [
        "manual" if index == 10 else "realtime_generation" for index in range(24)
    ]


def test_an_energy_in_kilowatt_hours_equals_the_same_energy_in_megawatt_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)), values=["1.23456"] * 24)
    day_start, _ = local_day_bounds(DAY, system.binding.timezone)
    provided, entered = day_start + timedelta(hours=10), day_start + timedelta(hours=11)
    saved = write(system, plant, [edit(entered, 1.23456)])["ids"][0]
    client, base = _production_api(system, plant)
    batch = {"configuration_id": plant.current_configuration_id, "unit": "kWh"}
    same = client.post(
        base + "preview/",
        batch | {"observations": [_file_row(provided, 1234.56, "valid", "Real-time (EPİAŞ)")]},
        content_type="application/json",
    )
    assert same.status_code == 400
    assert "This file changes no value." in same.content.decode()
    kept = _upload(client, base, plant, [_file_row(entered, 1234.56, "valid", "meter")], "kWh")
    assert kept == {"created": 0, "existing": 1, "count": 1, "ids": [saved]}
    assert _shown(client, base, provided)["effective"]["source_kind"] == "realtime_generation"
    last_digit = _file_row(provided, 1234.5600000000004, "valid", "Real-time (EPİAŞ)")
    changed = _upload(client, base, plant, [last_digit], "kWh")
    assert changed["created"] == 1
    stored = ProductionObservation.objects.get(pk=changed["ids"][0])
    assert stored.energy_mwh == math.nextafter(1.23456, 2)
    assert _shown(client, base, provided)["effective"]["source_kind"] == "manual"


def test_batch_rejects_stale_and_overlap_without_partial_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    with raises_code("production_revision_changed"):
        write(system, plant, [edit(start + timedelta(hours=1)), edit(start, 3)])
    assert ProductionObservation.objects.count() == 1
    with pytest.raises(ValidationError, match="overlap in time"):
        write(system, plant, [edit(start, 3, revision_id=first), edit(start, minutes=30)])
    with pytest.raises(ValidationError, match="overlap in time"):
        write(system, plant, [edit(start + timedelta(minutes=30), minutes=30)])
    assert ProductionObservation.objects.get(pk=first).is_current
    assert ProductionObservation.objects.count() == 1


@pytest.mark.parametrize("quality", ["invalid", "outage", "curtailed"])
def test_half_hour_manual_quality_suppresses_whole_provider_hour(
    monkeypatch: pytest.MonkeyPatch,
    quality: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)))
    start, end = local_day_bounds(DAY, system.binding.timezone)
    slot = start + timedelta(hours=10)
    saved = write(system, plant, [edit(slot, 0, minutes=30, quality=quality)])["ids"][0]
    rows, _ = select_measurements(config, start, end, NOW)
    chosen = [
        row for row in rows if row.starts_at >= slot and row.starts_at < slot + timedelta(hours=1)
    ]
    assert len(chosen) == 1
    assert chosen[0].pk == saved
    assert chosen[0].quality == quality
    result = production_history(plant, start_date=DAY, end_date=DAY)
    assert result["intervals"][10]["edit_unavailable_reason"] == "observation_overlap"
    assert result["days"][0]["total_mwh"] is None
    half = production_history(plant, start_date=DAY, end_date=DAY, resolution_minutes=30)
    assert half["intervals"][20]["effective"]["energy_mwh"] == 0
    assert half["intervals"][21]["effective"] is None
    assert half["intervals"][20]["provider_originals"][0]["ends_at"] == slot + timedelta(hours=1)


def test_preview_units_stale_token_and_missing_are_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)), values=["0", None] + ["26"] * 22)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    result = preview_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=config.pk,
        unit="kWh",
        observations=[ObservationInput(start, start + timedelta(hours=1), 1500, source="csv")],
    )
    assert not ProductionObservation.objects.exists()
    assert result["changes"][0]["expected_revision_id"] is None
    assert result["preview"][0]["current_energy_mwh"] == 0
    assert result["preview"][0]["new_energy_mwh"] == 1.5
    write(system, plant, [edit(start, 2)])
    with raises_code("production_revision_changed"):
        write(system, plant, [ProductionChange(**result["changes"][0])], unit="kWh")
    history = production_history(plant, start_date=DAY, end_date=DAY)
    assert history["intervals"][1]["effective"] is None
    assert history["intervals"][1]["provider_originals"] == []


def test_current_configuration_and_meter_basis_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    old_config = plant.current_configuration
    assert old_config is not None
    acquisition((old_config, provider(system, plant)))
    start, end = local_day_bounds(DAY, system.binding.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            name="New",
            measurement_basis="ac_generation",
        ),
    )
    plant.refresh_from_db()
    config = plant.current_configuration
    assert config is not None
    assert select_measurements(config, start, end, NOW)[0] == []
    history = production_history(plant, start_date=DAY, end_date=DAY)
    [earlier] = history["intervals"][0]["previous_configuration_observations"]
    assert earlier["id"] == first
    assert history["intervals"][0]["edit_unavailable_reason"] == "configuration_mismatch"
    assert history["intervals"][0]["provider_originals"] == []
    with pytest.raises(ValidationError, match="earlier technical details"):
        write(system, plant, [edit(start, 3, revision_id=first)])
    with pytest.raises(ValidationError, match="changed after these values were entered"):
        change_production(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=old_config.pk,
            unit="MWh",
            changes=[edit(start, 3, revision_id=first)],
        )


def test_api_permissions_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    base = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/"
    )
    client = Client()
    client.force_login(system.member)
    payload: dict[str, Any] = {
        "configuration_id": plant.current_configuration_id,
        "unit": "MWh",
        "changes": [
            {
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat(),
                "expected_revision_id": None,
                "action": "set",
                "energy": 2,
            }
        ],
    }
    response = client.post(base + "changes/", payload, content_type="application/json")
    assert response.status_code == 200
    replay = client.post(base + "changes/", payload, content_type="application/json")
    assert (replay.status_code, replay.json()) == (200, response.json())
    payload["changes"][0]["energy"] = True
    assert (
        client.post(base + "changes/", payload, content_type="application/json").status_code == 400
    )
    payload["changes"][0]["energy"] = 2
    payload["changes"] *= 2001
    assert (
        client.post(base + "changes/", payload, content_type="application/json").status_code == 400
    )
    reader = User.objects.create(username="reader")
    Membership.objects.create(user=reader, tenant=system.tenant)
    client.force_login(reader)
    readonly = client.get(base, {"start_date": DAY.isoformat(), "end_date": DAY.isoformat()})
    assert readonly.status_code == 200
    assert all(not row["can_edit"] for row in readonly.json()["intervals"])
    payload["changes"] = payload["changes"][:1]
    assert (
        client.post(base + "changes/", payload, content_type="application/json").status_code == 403
    )
    assert (
        client.post(
            base + "preview/",
            {
                "configuration_id": plant.current_configuration_id,
                "unit": "MWh",
                "observations": [
                    {
                        "starts_at": start.isoformat(),
                        "ends_at": (start + timedelta(hours=1)).isoformat(),
                        "energy": 1,
                        "source": "csv",
                    }
                ],
            },
            content_type="application/json",
        ).status_code
        == 403
    )
    stranger = User.objects.create(username="stranger")
    Membership.objects.create(
        user=stranger, tenant=Tenant.objects.create(name="Other"), role=WorkspaceRole.ADMIN
    )
    client.force_login(stranger)
    assert client.get(base).status_code == 403
    assert (
        client.post(base + "changes/", payload, content_type="application/json").status_code == 403
    )
    with pytest.raises(PermissionDenied):
        change_production(
            Member(reader),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=plant.current_configuration_id or 0,
            unit="MWh",
            changes=[edit(start)],
        )


def test_concurrent_corrections_have_one_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    barrier = Barrier(2)

    def update(value: int) -> str:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            write(system, plant, [edit(start, value, revision_id=first)])
            return "saved"
        except ConflictError as conflict:
            return conflict.code
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(update, value) for value in (3, 4)]
        assert sorted(future.result(timeout=20) for future in futures) == [
            "production_revision_changed",
            "saved",
        ]
    assert ProductionObservation.objects.count() == 2
    assert ProductionObservation.objects.filter(is_current=True).count() == 1


def test_database_current_overlap_and_revision_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    write(system, plant, [edit(start, 3, revision_id=first)])
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration_id=plant.current_configuration_id,
            starts_at=start,
            ends_at=start + timedelta(minutes=30),
            energy_mwh=1,
            quality="valid",
            source="bad writer",
            recorded_by=system.member,
        )
    assert ProductionObservation.objects.filter(plant=plant).delete()[0] == 2


def _p21_snapshot(
    conn: EpiasConnection,
    cfg: PlantConfiguration,
    day: date,
    kind: str,
    *,
    minute: int = 0,
) -> EpiasSnapshot:
    _, end = local_day_bounds(day, "Europe/Istanbul")
    stamp = end + timedelta(hours=2, minutes=minute)
    pid = (
        conn.settlement_plant_id
        if kind == EpiasSourceKind.SETTLEMENT_INJECTION
        else conn.provider_plant_id
    )
    assert pid is not None
    identity = {"id": pid, "eic": conn.eic, "name": conn.name}
    job = EpiasCollectionJob.objects.create(
        plant_id=conn.plant_id,
        connection=conn,
        configuration=cfg,
        connection_revision=conn.revision,
        provider_plant=identity,
        source_kind=kind,
        target_date=day,
        scheduled_for=stamp,
        available_at=stamp,
        status=EpiasJobStatus.SUCCEEDED,
    )
    return EpiasSnapshot.objects.create(
        job=job,
        attempt=1,
        connection=conn,
        configuration=cfg,
        target_date=day,
        source_kind=kind,
        provider_plant=identity,
        collected_at=stamp,
        available_at=stamp,
        readings=hourly_readings(["26"] * 24, day),
        raw_payload={},
        content_sha256="a" * 64,
        complete=True,
    )


class _SettledClient(FixtureClient):
    def resolve_settlement_plant(self, eic: str) -> EpiasPlant | None:
        return EpiasPlant(77, eic, PROVIDER_PLANT.name, PROVIDER_PLANT.short_name)

    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        assert PROVIDER_PLANT.eic is not None
        return (EpiasPlant(77, PROVIDER_PLANT.eic, PROVIDER_PLANT.name, PROVIDER_PLANT.short_name),)


def _attr(obj: Any, name: str) -> Any:
    return getattr(obj, name)


def _current_cfg(plant: Plant) -> PlantConfiguration:
    cfg_id = plant.current_configuration_id
    assert cfg_id is not None
    return PlantConfiguration.objects.get(pk=cfg_id)


def test_p21_run0_override_import_observations_and_earlier_period_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="p21-period")
    client = _SettledClient()
    conn = connect(plant, system.admin, client=client)
    plant.refresh_from_db()
    cfg1 = _current_cfg(plant)
    saved_actuals(system, DAY)
    rt_snap = _p21_snapshot(conn, cfg1, DAY, EpiasSourceKind.REALTIME_GENERATION)
    _p21_snapshot(conn, cfg1, DAY, EpiasSourceKind.SETTLEMENT_INJECTION, minute=2)
    cal_run = ready_run(system, plant)
    cal_run.production_snapshot_ids = [rt_snap.pk]
    cal_run.save(update_fields=("production_snapshot_ids",))
    activate_calibration(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        calibration_id=cal_run.pk,
    )
    assert production_identity_current(cal_run)

    # Handover through another plant starts a new meter period and new code run for the same ids.
    disconnect(plant, system.admin)
    EpiasConnection.objects.filter(pk=conn.pk).update(reconnect_required=False)
    other_sys, other_plant = make_plant(monkeypatch, label="p21-other")
    other_conn = connect(other_plant, other_sys.admin, client=client)
    disconnect(other_plant, other_sys.admin)
    EpiasConnection.objects.filter(pk=other_conn.pk).update(reconnect_required=False)
    connect(plant, system.admin, client=client)

    start, end = local_day_bounds(DAY, system.binding.timezone)
    assert select_plant_meter(plant, start, end, NOW)[0] == []
    hist_after = production_history(plant, start_date=DAY, end_date=DAY)
    assert hist_after["intervals"][10]["effective"] is None
    assert not production_identity_current(cal_run)

    # Run-0 entry stays after first connect, cannot be edited via expected_revision_id,
    # and a new run-1 entry overrides it cleanly across Production, Comparison and morning reader.
    sys2, plant2 = make_plant(monkeypatch, label="p21-run0")
    saved_actuals(sys2, DAY)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)
    obs0_10_id = write(sys2, plant2, [edit(slot10, 2.0)])["ids"][0]
    obs0_11_id = write(sys2, plant2, [edit(slot11, 4.0)])["ids"][0]
    obs0_10 = ProductionObservation.objects.get(pk=obs0_10_id)
    obs0_11 = ProductionObservation.objects.get(pk=obs0_11_id)
    assert _attr(obs0_10, "code_run") == 0
    assert _attr(obs0_11, "code_run") == 0

    EpiasConnection.objects.filter(plant=plant).update(enabled=False, reconnect_required=False)
    conn2 = connect(plant2, sys2.admin)
    plant2.refresh_from_db()
    cfg2 = _current_cfg(plant2)
    assert _attr(cfg2, "code_run") == 1
    assert PROVIDER_PLANT.eic is not None
    assert cfg2.eic == PROVIDER_PLANT.eic
    settlement(
        conn2,
        cfg2,
        DAY,
        source_kind="realtime_generation",
        value=0,
        identity={"id": conn2.provider_plant_id, "eic": conn2.eic, "name": conn2.name},
    )

    # Both run-0 entries still count after first connect.
    hist_before = production_history(plant2, start_date=DAY, end_date=DAY)
    assert hist_before["intervals"][10]["effective"]["energy_mwh"] == 2.0
    assert hist_before["intervals"][11]["effective"]["energy_mwh"] == 4.0
    comp_before = plant_production_comparison(
        Member(sys2.member),
        sys2.tenant.pk,
        sys2.region.pk,
        plant2.pk,
        start_date=DAY,
        end_date=DAY,
        verify_plan_replays=verified_plan_replays,
    )
    assert comp_before["days"][0]["measured_energy_mwh"] == 6.0
    meter_before, _ = select_plant_meter(plant2, start, end, NOW)
    before_by_slot = {r.starts_at: r.energy_mwh for r in meter_before}
    assert (before_by_slot[slot10], before_by_slot[slot11]) == (2.0, 4.0)
    assert all(v == 0.0 for k, v in before_by_slot.items() if k not in (slot10, slot11))

    # Editing the run-0 observation by its id is refused with the earlier-technical-details text.
    with pytest.raises(ValidationError, match="earlier technical details"):
        write(sys2, plant2, [edit(slot10, 7.0, revision_id=obs0_10.pk)])

    # New run-1 correction (expected_revision_id=None) is accepted and overrides slot10.
    new_id = write(sys2, plant2, [edit(slot10, 7.0)])["ids"][0]
    new_obs = ProductionObservation.objects.get(pk=new_id)
    assert new_obs.supersedes_id is None
    assert _attr(new_obs, "code_run") == 1
    hist_override = production_history(plant2, start_date=DAY, end_date=DAY)
    assert hist_override["intervals"][10]["effective"]["energy_mwh"] == 7.0
    assert hist_override["intervals"][11]["effective"]["energy_mwh"] == 4.0
    comp_override = plant_production_comparison(
        Member(sys2.member),
        sys2.tenant.pk,
        sys2.region.pk,
        plant2.pk,
        start_date=DAY,
        end_date=DAY,
        verify_plan_replays=verified_plan_replays,
    )
    assert comp_override["days"][0]["measured_energy_mwh"] == 11.0
    meter_override, _ = select_plant_meter(plant2, start, end, NOW)
    override_by_slot = {r.starts_at: r.energy_mwh for r in meter_override}
    assert (override_by_slot[slot10], override_by_slot[slot11]) == (7.0, 4.0)
    assert all(v == 0.0 for k, v in override_by_slot.items() if k not in (slot10, slot11))

    # import_observations accepts a value at slot11 even though run 0 holds it.
    imported = import_observations(
        Member(sys2.member),
        sys2.tenant.pk,
        sys2.region.pk,
        plant2.pk,
        configuration_id=cfg2.pk,
        unit="MWh",
        observations=[ObservationInput(slot11, slot11 + timedelta(hours=1), 9.0, source="csv")],
    )
    assert imported["created"] == 1
    imp_obs = ProductionObservation.objects.get(pk=imported["ids"][0])
    assert _attr(imp_obs, "code_run") == 1
    meter_imported, _ = select_plant_meter(plant2, start, end, NOW)
    imported_by_slot = {r.starts_at: r.energy_mwh for r in meter_imported}
    assert (imported_by_slot[slot10], imported_by_slot[slot11]) == (7.0, 9.0)
    assert all(v == 0.0 for k, v in imported_by_slot.items() if k not in (slot10, slot11))


def test_reverting_a_correction_over_a_pre_meter_entry_restores_the_pre_meter_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="s1-revert")
    start, end = local_day_bounds(DAY, system.binding.timezone)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)

    # Pre-meter run-0 entries on two hours: slot10 will have a meter reading, slot11 will not.
    write(system, plant, [edit(slot10, 2.0), edit(slot11, 2.5)])

    conn = connect(plant, system.admin)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    assert cfg.code_run == 1

    # Meter reports 3.0 MWh for slot10 only; slot11 has no meter reading.
    readings = hourly_readings(["3.0" if hour != 11 else None for hour in range(24)], DAY)
    job = EpiasCollectionJob.objects.create(
        plant=plant,
        connection=conn,
        configuration=cfg,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=job,
        connection=conn,
        configuration=cfg,
        attempt=1,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant=job.provider_plant,
        raw_payload={"items": []},
        readings=readings,
        content_sha256="s" * 64,
        collected_at=NOW,
        available_at=NOW,
    )

    # Operator enters 4.0 MWh (slot10) and 4.5 MWh (slot11) corrections under run 1.
    saved = write(system, plant, [edit(slot10, 4.0), edit(slot11, 4.5)])["ids"]
    before = production_history(plant, start_date=DAY, end_date=DAY)
    row10 = before["intervals"][10]
    row11 = before["intervals"][11]
    assert row10["can_revert"] is True
    assert [orig["energy_mwh"] for orig in row10["provider_originals"]] == [3.0]
    assert row11["can_revert"] is True
    assert row11["provider_originals"] == []

    # Reverting run-1 corrections restores the pre-meter run-0 entries on both hours.
    write(
        system,
        plant,
        [
            edit(slot10, revision_id=saved[0], action="revert"),
            edit(slot11, revision_id=saved[1], action="revert"),
        ],
    )
    after = production_history(plant, start_date=DAY, end_date=DAY)
    assert after["intervals"][10]["effective"]["energy_mwh"] == 2.0
    assert after["intervals"][10]["effective"]["source_kind"] == "manual"
    assert after["intervals"][11]["effective"]["energy_mwh"] == 2.5
    assert after["intervals"][11]["effective"]["source_kind"] == "manual"

    selected, _ = select_measurements(cfg, start, end, NOW)
    by_slot = {row.starts_at: row for row in selected}
    assert by_slot[slot10].energy_mwh == 2.0
    assert by_slot[slot10].snapshot is None
    assert by_slot[slot11].energy_mwh == 2.5
    assert by_slot[slot11].snapshot is None

    meter_rows, _ = select_plant_meter(plant, start, end, NOW)
    meter_by_slot = {row.starts_at: row for row in meter_rows}
    assert meter_by_slot[slot10].energy_mwh == 2.0
    assert meter_by_slot[slot11].energy_mwh == 2.5

    # On a day with a pre-meter entry overridden and reverted in run 1, the entry remains effective.
    other_day = DAY - timedelta(days=1)
    other_start, _ = local_day_bounds(other_day, system.binding.timezone)
    other_slot = other_start + timedelta(hours=10)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        code_run=0,
        starts_at=other_slot,
        ends_at=other_slot + timedelta(hours=1),
        energy_mwh=2.0,
        source="operator",
        recorded_by=system.member,
    )
    day_end = local_day_bounds(other_day + timedelta(days=1), system.binding.timezone)[0]
    watermark_before = ProductionObservation.objects.latest("pk").pk
    assert latest_measurement_day(cfg, day_end, NOW, watermark_before) == other_day
    rev_id = write(system, plant, [edit(other_slot, 5.0)])["ids"][0]
    write(system, plant, [edit(other_slot, revision_id=rev_id, action="revert")])
    watermark_after = ProductionObservation.objects.latest("pk").pk
    assert latest_measurement_day(cfg, day_end, NOW, watermark_after) == other_day


def test_preview_counts_eligible_pre_meter_half_hours_for_provider_hour_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="s5-preview")
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    h10 = start + timedelta(hours=10)
    h10_30 = h10 + timedelta(minutes=30)
    h11 = h10 + timedelta(hours=1)
    h12 = start + timedelta(hours=12)
    h12_30 = h12 + timedelta(minutes=30)
    h13 = h12 + timedelta(hours=1)

    # Pre-meter entry covers 10:00-10:30 only; 12:00-12:30 has no pre-meter entry.
    write(system, plant, [edit(h10, 1.5, minutes=30)])

    conn = connect(plant, system.admin)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    settlement(
        conn,
        cfg,
        DAY,
        source_kind="realtime_generation",
        value=3,
        identity={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
    )

    # File supplies 10:30-11:00 (adjacent to run-0 10:00-10:30) and 12:30-13:00 (empty half).
    preview = preview_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg.pk,
        unit="MWh",
        observations=[
            ObservationInput(h10_30, h11, 2.0, source="csv"),
            ObservationInput(h12_30, h13, 2.0, source="csv"),
        ],
    )
    assert preview["warnings"] == [
        {"code": "provider_hour_incomplete", "starts_at": h12, "ends_at": h13}
    ]

    # After saving 10:30-11:00, both half hours of 10:00-11:00 have effective values.
    write(system, plant, [edit(h10_30, 2.0, minutes=30)])
    hist = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    slots = {(row["starts_at"], row["ends_at"]): row["effective"] for row in hist["intervals"]}
    assert slots[(h10, h10_30)]["energy_mwh"] == 1.5
    assert slots[(h10_30, h11)]["energy_mwh"] == 2.0


def test_preview_warns_when_boundary_active_correction_suppresses_straddling_pre_meter_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="t5-boundary")
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    h10 = start + timedelta(hours=10)
    h10_30 = h10 + timedelta(minutes=30)
    h11 = h10 + timedelta(hours=1)
    h11_30 = h11 + timedelta(minutes=30)
    h12 = h11 + timedelta(hours=1)
    h14 = start + timedelta(hours=14)
    h14_30 = h14 + timedelta(minutes=30)
    h15 = h14 + timedelta(hours=1)
    h17 = start + timedelta(hours=17)
    h17_30 = h17 + timedelta(minutes=30)
    h18 = h17 + timedelta(hours=1)
    h18_30 = h18 + timedelta(minutes=30)
    h19 = h18 + timedelta(hours=1)

    # Pre-meter entries straddling 11:00 (start), 15:00 (end mirror), and 18:00 (reverted control).
    write(
        system,
        plant,
        [
            edit(h10_30, 1.5),
            edit(h14_30, 1.6),
            edit(h17_30, 1.7),
        ],
    )
    conn = connect(plant, system.admin)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    settlement(
        conn,
        cfg,
        DAY,
        source_kind="realtime_generation",
        value=3,
        identity={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
    )

    # Live corrections suppress 10:30-11:30 (via 10:00-11:00) and 14:30-15:30 (via 15:00-16:00).
    # A reverted correction at 17:00-18:00 does NOT suppress 17:30-18:30.
    rev_id = write(
        system,
        plant,
        [edit(h10, 4.0), edit(h15, 4.1), edit(h17, 4.2)],
    )["ids"][2]
    write(system, plant, [edit(h17, revision_id=rev_id, action="revert")])

    # Start boundary: previewing 11:30-12:00 warns because 10:00-11:00 suppresses 10:30-11:30.
    preview_start = preview_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg.pk,
        unit="MWh",
        observations=[ObservationInput(h11_30, h12, 2.0, source="csv")],
    )
    assert preview_start["warnings"] == [
        {"code": "provider_hour_incomplete", "starts_at": h11, "ends_at": h12}
    ]

    # End mirror: previewing 14:00-14:30 warns because 15:00-16:00 suppresses 14:30-15:30.
    preview_end = preview_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg.pk,
        unit="MWh",
        observations=[ObservationInput(h14, h14_30, 2.1, source="csv")],
    )
    assert preview_end["warnings"] == [
        {"code": "provider_hour_incomplete", "starts_at": h14, "ends_at": h15}
    ]

    # Control: reverted 17:00-18:00 leaves 17:30-18:30 eligible, completing 18:00-19:00.
    preview_control = preview_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg.pk,
        unit="MWh",
        observations=[ObservationInput(h18_30, h19, 2.2, source="csv")],
    )
    assert preview_control["warnings"] == []

    # After saving both half hours, full-day history confirms the uncovered halves are empty.
    write(system, plant, [edit(h11_30, 2.0, minutes=30), edit(h14, 2.1, minutes=30)])
    hist = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    slots = {(row["starts_at"], row["ends_at"]): row["effective"] for row in hist["intervals"]}
    assert slots[(h11, h11_30)] is None
    assert slots[(h11_30, h12)]["energy_mwh"] == 2.0
    assert slots[(h14, h14_30)]["energy_mwh"] == 2.1
    assert slots[(h14_30, h15)] is None

    # Narrow-window readers must also suppress straddling run-0 entries via boundary active heads.
    narrow_selected, _ = select_measurements(cfg, h11, h12, NOW)
    assert [row.starts_at for row in narrow_selected] == [h11_30]
    narrow_prod = select_production_measurements(plant, cfg, h11, h12, NOW)
    assert [row.starts_at for row in narrow_prod.selection.effective] == [h11_30]


def test_straddling_active_and_pre_meter_entries_do_not_duplicate_boundary_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.production_changes import effective_manual_after_changes

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="t5-straddle-dedup")
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    h10_30 = start + timedelta(hours=10, minutes=30)
    h11 = start + timedelta(hours=11)
    h12 = start + timedelta(hours=12)
    h14 = start + timedelta(hours=14)
    h14_30 = start + timedelta(hours=14, minutes=30)
    h15 = start + timedelta(hours=15)

    # Pre-meter run-0 entries straddling 11:00 (start) and 15:00 (end).
    write(system, plant, [edit(h10_30, 1.5), edit(h14_30, 1.6)])
    connect(plant, system.admin)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)

    # Active-run entries at the exact same straddling intervals must not be fetched twice.
    saved = write(system, plant, [edit(h10_30, 4.0), edit(h14_30, 4.1)])["ids"]
    after_start = effective_manual_after_changes(cfg, h11, h12, NOW, [])
    assert [row.pk for row in after_start] == [saved[0]]
    after_end = effective_manual_after_changes(cfg, h14, h15, NOW, [])
    assert [row.pk for row in after_end] == [saved[1]]


def test_production_interval_output_reports_revert_effective_for_all_three_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="s1-revert-output")
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot09 = start + timedelta(hours=9)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)
    slot12 = start + timedelta(hours=12)
    slot13 = start + timedelta(hours=13)
    slot14 = start + timedelta(hours=14)
    slot14_30 = slot14 + timedelta(minutes=30)

    # Pre-meter run-0 entries on slot10 (will also have meter) and slot11 (no meter).
    write(system, plant, [edit(slot10, 2.0), edit(slot11, 2.5)])
    conn = connect(plant, system.admin)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    assert cfg.code_run == 1

    # Meter readings on slot09, slot10, slot12 and slot14 (missing on slot11 and slot13).
    readings = hourly_readings(
        ["3.0" if hour not in (11, 13) else None for hour in range(24)],
        DAY,
    )
    job = EpiasCollectionJob.objects.create(
        plant=plant,
        connection=conn,
        configuration=cfg,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=job,
        connection=conn,
        configuration=cfg,
        attempt=1,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant=job.provider_plant,
        raw_payload={"items": []},
        readings=readings,
        content_sha256="r" * 64,
        collected_at=NOW,
        available_at=NOW,
    )

    saved = write(
        system,
        plant,
        [
            edit(slot10, 4.0),
            edit(slot11, 4.5),
            edit(slot12, 5.0),
            edit(slot13, 5.5),
            edit(slot14, 1.4, minutes=30),
            edit(slot14_30, 1.6, minutes=30),
        ],
    )["ids"]

    client, base = _production_api(system, plant)
    response = client.get(
        base,
        {
            "start_date": DAY.isoformat(),
            "end_date": DAY.isoformat(),
            "native_intervals": "true",
        },
    )
    assert response.status_code == 200
    by_slot = {
        (datetime.fromisoformat(row["starts_at"]), datetime.fromisoformat(row["ends_at"])): row
        for row in response.json()["intervals"]
    }

    # Un-edited meter interval cannot be reverted and reports revert_effective = None.
    assert by_slot[(slot09, slot10)]["can_revert"] is False
    assert by_slot[(slot09, slot10)]["revert_effective"] is None

    # Outcome 1: earlier entered (pre-meter) value applies (both with and without a meter reading).
    revert10 = by_slot[(slot10, slot11)]["revert_effective"]
    assert revert10 is not None
    assert (revert10["energy_mwh"], revert10["source_kind"]) == (2.0, "manual")
    revert11 = by_slot[(slot11, slot12)]["revert_effective"]
    assert revert11 is not None
    assert (revert11["energy_mwh"], revert11["source_kind"]) == (2.5, "manual")

    # Outcome 2: meter reading applies when no pre-meter entry exists.
    revert12 = by_slot[(slot12, slot13)]["revert_effective"]
    assert revert12 is not None
    assert (revert12["energy_mwh"], revert12["source_kind"]) == (3.0, "realtime_generation")

    # Outcome 3: nothing remains when neither pre-meter nor meter exists, or sibling hides meter.
    assert by_slot[(slot13, slot14)]["revert_effective"] is None
    assert by_slot[(slot14, slot14_30)]["revert_effective"] is None

    # Applying the reverts makes each interval's effective value match what revert_effective showed.
    write(
        system,
        plant,
        [
            edit(slot10, revision_id=saved[0], action="revert"),
            edit(slot11, revision_id=saved[1], action="revert"),
            edit(slot12, revision_id=saved[2], action="revert"),
            edit(slot13, revision_id=saved[3], action="revert"),
            edit(slot14, revision_id=saved[4], action="revert", minutes=30),
        ],
    )
    after_response = client.get(
        base,
        {
            "start_date": DAY.isoformat(),
            "end_date": DAY.isoformat(),
            "native_intervals": "true",
        },
    )
    assert after_response.status_code == 200
    after_by_slot = {
        (datetime.fromisoformat(row["starts_at"]), datetime.fromisoformat(row["ends_at"])): row
        for row in after_response.json()["intervals"]
    }
    assert after_by_slot[(slot10, slot11)]["effective"] == revert10
    assert after_by_slot[(slot11, slot12)]["effective"] == revert11
    assert after_by_slot[(slot12, slot13)]["effective"] == revert12
    assert after_by_slot[(slot13, slot14)]["effective"] is None
    assert after_by_slot[(slot14, slot14_30)]["effective"] is None
