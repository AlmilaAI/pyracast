import struct
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace as dc_replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any, Self, cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.change_requests.operations import submit_production, withdraw_request
from pyracast.epias import EpiasPlant
from pyracast.errors import ConflictError, ErrorCode
from pyracast.incidents.operations import finish_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.plants import production as production_module
from pyracast.plants.activation import activate_calibration
from pyracast.plants.measurements import (
    MeasurementSelection,
    ProductionMeasurements,
    RevertPreviewIndex,
    latest_measurement_day,
    production_identity_current,
    select_measurements,
    select_plant_meter,
    select_production_measurements,
)
from pyracast.plants.meter_outages import NO_OUTAGES
from pyracast.plants.models import (
    Plant,
    PlantConfiguration,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.observations import effective_entries
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.performance import plant_production_comparison
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import (
    ObservationInput,
    change_production,
    prepare_production_changes,
)
from tests.support.change_request_boundaries import make_request_case, review_fingerprint
from tests.support.domain import NOW, System, declared_start
from tests.support.errors import raises_code
from tests.support.incident_calibration import incident
from tests.support.meter_periods import (
    OTHER_CODE,
    Meter,
    attach,
    record_settlement_identity,
    release,
)
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connect
from tests.support.plant_operations import make_plant, make_provider_plant, ready_run, saved_actuals
from tests.support.production_changes import edit, provider, revert_token, write
from tests.support.production_files import enter_observations, import_file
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
    start, end = local_day_bounds(DAY, system.region.timezone)
    slot = start + timedelta(hours=10)
    first = write(system, plant, [edit(slot, 3500)], unit="kWh")["ids"][0]
    newer = acquisition(source, minute=1, values=["30"] * 24)
    result = production_history(plant, start_date=DAY, end_date=DAY)
    row = result["intervals"][10]
    assert row["effective"]["energy_mwh"] == 3.5
    assert row["effective"]["source_kind"] == "manual"
    assert row["provider_originals"][0]["energy_mwh"] == 30
    assert row["provider_originals"] == [
        {
            "starts_at": slot,
            "ends_at": slot + timedelta(hours=1),
            "energy_mwh": 30,
            "quality": "valid",
            "source_kind": "realtime_generation",
            "provisional": True,
        }
    ]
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
    reverted = write(
        system,
        plant,
        [
            edit(
                slot,
                revision_id=second,
                action="revert",
                expected_revert_token=revert_token(plant, slot),
            )
        ],
    )["ids"][0]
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
    start, end = local_day_bounds(DAY, system.region.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    second = write(system, plant, [edit(start, 3, revision_id=first)])["ids"][0]
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=2))
    write(
        system,
        plant,
        [
            edit(
                start,
                revision_id=second,
                action="revert",
                expected_revert_token=revert_token(plant, start),
            )
        ],
    )
    assert select_measurements(config, start, end, NOW)[0][0].energy_mwh == 2
    assert select_measurements(config, start, end, NOW + timedelta(minutes=1))[0][0].energy_mwh == 3
    assert select_measurements(config, start, end, NOW + timedelta(minutes=2))[0] == []
    newest = ProductionObservation.objects.latest("pk").pk
    assert latest_measurement_day(config, end, NOW + timedelta(minutes=2), newest) is None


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


def test_settlement_original_wins_once_per_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    source = _current_cfg(plant), provider(system, plant)
    settled = acquisition(source, "settlement_injection", values=["12"] * 24)
    acquisition(source, minute=1)
    start, end = local_day_bounds(DAY, system.region.timezone)
    selected, _ = select_measurements(source[0], start, end, NOW)
    assert len(selected) == 24
    assert all(row.snapshot == settled for row in selected)
    history = production_history(plant, start_date=DAY, end_date=DAY)
    client, base = _production_api(system, plant)
    public = client.get(base, {"start_date": DAY.isoformat(), "end_date": DAY.isoformat()}).json()
    for result in (history, public):
        assert len(result["intervals"]) == 24
        for interval in result["intervals"]:
            assert interval["provider_originals"] == [
                {
                    "starts_at": interval["starts_at"],
                    "ends_at": interval["ends_at"],
                    "energy_mwh": 12,
                    "quality": "valid",
                    "source_kind": "settlement_injection",
                    "provisional": False,
                }
            ]


@pytest.mark.parametrize("change", ["equal", "energy", "quality", "settled", "revision"])
def test_review_and_reversal_follow_visible_meter_results(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    case = make_request_case(monkeypatch)
    system, plant = case.system, case.plant
    config = _current_cfg(plant)
    source = config, provider(system, plant)
    first = acquisition(source)
    start, _ = local_day_bounds(DAY, system.region.timezone)
    slot = start + timedelta(hours=10)
    hour = timedelta(hours=1)
    revision = write(system, plant, [edit(slot, 3)])["ids"][0]
    proposal = submit_production(
        *case.scope(case.proposer),
        configuration_id=config.pk,
        unit="MWh",
        changes=[edit(slot + hour, 4)],
        reason="Meter correction",
        idempotency_key=uuid4(),
    )
    fingerprint = review_fingerprint(case, proposal)
    client, base = _production_api(system, plant)
    dates = {"start_date": DAY.isoformat(), "end_date": DAY.isoformat()}
    before = client.get(base, dates)
    assert before.status_code == 200
    action = base + "changes/"
    approval = case.detail_path(proposal) + "approve/"
    correction = {
        "starts_at": (slot - hour).isoformat(),
        "ends_at": slot.isoformat(),
        "action": "set",
        "energy": 2,
        "expected_revision_id": None,
    }
    undo = {
        "starts_at": slot.isoformat(),
        "ends_at": (slot + hour).isoformat(),
        "action": "revert",
        "expected_revision_id": revision,
    }
    batch = {"configuration_id": config.pk, "unit": "MWh", "changes": [correction, undo]}
    preview = _post(client, action + "preview/", batch)
    token = preview["changes"][1]["revert_effective"]["token"]
    assert token == _shown(client, base, slot)["revert_effective"]["token"]
    payload: dict[str, Any] = batch | {
        "changes": [correction, undo | {"expected_revert_token": token}]
    }
    if change == "quality":
        incident(system, plant, slot, slot + 2 * hour)
    elif change == "revision":
        write(system, plant, [edit(slot, 5, revision_id=revision), edit(slot + hour, 6)])
    else:
        second = acquisition(
            source,
            "settlement_injection" if change == "settled" else "realtime_generation",
            minute=7,
            values=["30" if change == "energy" else "26"] * 24,
            raw_payload={"batch": 2},
            content_sha256="b" * 64,
        )
        assert first.pk != second.pk
        assert first.collected_at < second.collected_at
        assert first.available_at < second.available_at
    after = client.get(base, dates)
    assert after.status_code == 200
    rows = ProductionObservation.objects.filter(plant=plant)
    count = rows.count()
    if change != "equal":
        for url, body, code in (
            (action, payload, "production_revision_changed"),
            (approval, {"review_fingerprint": fingerprint}, "review_context_changed"),
        ):
            response = client.post(url, body, content_type="application/json")
            assert response.status_code == 409, response.content
            assert response.json()["code"] == code
            assert rows.count() == count
        refreshed = _shown(client, base, slot)
        payload["changes"][1].update(
            expected_revision_id=refreshed["revision_id"],
            expected_revert_token=refreshed["revert_effective"]["token"],
        )
        fingerprint = review_fingerprint(case, proposal)
    else:
        assert _post(client, action + "preview/", batch) == preview
        assert review_fingerprint(case, proposal) == fingerprint
    applied = _post(client, action, payload)
    assert applied["created"] == 2
    assert _post(client, action, payload)["ids"] == applied["ids"]
    assert rows.count() == count + 2
    if change == "revision":
        withdraw_request(Member(case.proposer), system.tenant.pk, proposal.pk)
        head = _shown(client, base, slot + hour)["revision_id"]
        proposal = submit_production(
            *case.scope(case.proposer),
            configuration_id=config.pk,
            unit="MWh",
            changes=[edit(slot + hour, 4, revision_id=head)],
            reason="Updated correction",
            idempotency_key=uuid4(),
        )
        approval = case.detail_path(proposal) + "approve/"
        fingerprint = review_fingerprint(case, proposal)
    _post(client, approval, {"review_fingerprint": fingerprint})
    assert rows.count() == count + 3
    if change == "equal":
        assert before.content == after.content


def test_correction_checks_the_manual_revision_after_a_meter_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = _current_cfg(plant)
    source = config, provider(system, plant)
    acquisition(source)
    client, base = _production_api(system, plant)
    start, _ = local_day_bounds(DAY, system.region.timezone)
    hour = timedelta(hours=1)
    row = {
        "action": "set",
        "starts_at": start.isoformat(),
        "ends_at": (start + hour).isoformat(),
        "expected_revision_id": _shown(client, base, start)["revision_id"],
        "energy": 4,
    }
    payload = {"configuration_id": config.pk, "unit": "MWh", "changes": [row]}
    acquisition(source, minute=9, values=["30"] * 24)
    url = base + "changes/"
    [revision] = _post(client, url, payload)["ids"]
    changes = [
        row | {"starts_at": (start + hour).isoformat(), "ends_at": (start + 2 * hour).isoformat()},
        row | {"energy": 5},
    ]
    write(system, plant, [edit(start, 6, revision_id=revision)])
    changes[1]["expected_revision_id"] = revision
    stale = client.post(url, payload | {"changes": changes}, content_type="application/json")
    assert stale.status_code == 409
    assert stale.json()["code"] == "production_revision_changed"
    assert ProductionObservation.objects.filter(plant=plant).count() == 2
    changes[1]["expected_revision_id"] = _shown(client, base, start)["revision_id"]
    assert _post(client, url, payload | {"changes": changes})["created"] == 2


def _upload(
    system: System, plant: Plant, rows: list[dict[str, Any]], unit: str = "MWh"
) -> dict[str, Any]:
    values = [
        ObservationInput(
            datetime.fromisoformat(r["starts_at"]),
            datetime.fromisoformat(r["ends_at"]),
            Decimal(str(r["energy"])),
            r["quality"],
            r["source"],
        )
        for r in rows
    ]
    job = import_file(system, plant, values, unit=unit)
    ids = list(
        ProductionObservation.objects.filter(
            plant=plant, starts_at__in=[r.starts_at for r in values], is_current=True
        ).values_list("pk", flat=True)
    )
    return {
        "created": job.progress["written"],
        "existing": job.progress["unchanged"],
        "count": len(ids),
        "ids": ids,
    }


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
    day_start, _ = local_day_bounds(DAY, system.region.timezone)
    slot = day_start + timedelta(hours=10)
    saved = write(system, plant, [edit(slot, 2)])["ids"][0]
    outage = incident(system, plant, slot - timedelta(hours=1), slot + timedelta(hours=2))
    client, base = _production_api(system, plant)
    shown = _shown(client, base, slot)
    assert shown["effective"]["quality"] == "outage"
    assert (shown["observation"]["quality"], shown["observation"]["source"]) == ("valid", "meter")
    unchanged = [_file_row(slot, 2, "valid", "meter")]
    expected = {"created": 0, "existing": 1, "count": 1, "ids": [saved]}
    assert _upload(system, plant, unchanged) == expected
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        cancel=True,
    )
    assert _upload(system, plant, unchanged) == expected
    after = _shown(client, base, slot)
    assert after["effective"]["quality"] == "valid"
    assert (after["observation"]["id"], after["observation"]["quality"]) == (saved, "valid")


@pytest.mark.parametrize("word", ["Entered", "Girilen"])
def test_status_and_source_cells_are_stored_as_written(
    monkeypatch: pytest.MonkeyPatch, word: str
) -> None:
    system, plant = make_plant(monkeypatch)
    day_start, _ = local_day_bounds(DAY, system.region.timezone)
    slot = day_start + timedelta(hours=10)
    saved = write(system, plant, [edit(slot, 2)])["ids"][0]
    client, base = _production_api(system, plant)
    relabelled = _upload(system, plant, [_file_row(slot, 3, "valid", word)])
    assert relabelled["created"] == 1
    stored = ProductionObservation.objects.get(pk=relabelled["ids"][0])
    assert (stored.energy_mwh, stored.source, stored.supersedes_id) == (Decimal(3), word, saved)
    again = _upload(system, plant, [_file_row(slot, 3, "valid", word)])
    assert again == {**relabelled, "created": 0, "existing": 1}
    assert ProductionObservation.objects.filter(pk=stored.pk, is_current=True).exists()
    curtailed = _upload(system, plant, [_file_row(slot, 2, "curtailed", word)])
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
            base + "changes/",
            batch | {"changes": [row | {"action": "set", "expected_revision_id": edited.pk}]},
            content_type="application/json",
        )
        assert response.status_code == 400


def test_a_downloaded_day_of_provider_values_with_one_corrected_hour_writes_one_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    values: list[str | None] = ["0"] * 9
    values.extend(["24", "26", "28"] + ["0"] * 12)
    acquisition((config, provider(system, plant)), values=values)
    day_start, _ = local_day_bounds(DAY, system.region.timezone)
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
    unchanged = _upload(system, plant, downloaded)
    assert unchanged["created"] == 0
    assert unchanged["existing"] == 24
    downloaded[10]["energy"] = 30
    result = _upload(system, plant, downloaded)
    assert (result["created"], result["count"]) == (1, 1)
    stored = ProductionObservation.objects.get(pk=result["ids"][0])
    assert (stored.starts_at, stored.energy_mwh, stored.quality, stored.source) == (
        corrected,
        Decimal(30),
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
    day_start, _ = local_day_bounds(DAY, system.region.timezone)
    provided, entered = day_start + timedelta(hours=10), day_start + timedelta(hours=11)
    import_file(
        system,
        plant,
        [
            ObservationInput(
                entered, entered + timedelta(hours=1), Decimal("1.23456"), source="meter"
            )
        ],
    )
    acquisition((config, provider(system, plant)), values=["1.23456"] * 24)
    saved = ProductionObservation.objects.get(plant=plant, starts_at=entered, is_current=True).pk
    client, base = _production_api(system, plant)
    same = _upload(
        system, plant, [_file_row(provided, 1234.56, "valid", "Real-time (EPİAŞ)")], "kWh"
    )
    assert same["created"] == 0
    assert same["existing"] == 1
    kept = _upload(system, plant, [_file_row(entered, 1234.56, "valid", "meter")], "kWh")
    assert kept == {"created": 0, "existing": 1, "count": 1, "ids": [saved]}
    assert _shown(client, base, provided)["effective"]["source_kind"] == "realtime_generation"
    sub_wh = _file_row(provided, 1234.5600000000004, "valid", "Real-time (EPİAŞ)")
    still_same = _upload(system, plant, [sub_wh], "kWh")
    assert still_same["created"] == 0
    assert still_same["existing"] == 1
    one_wh = _file_row(provided, 1234.561, "valid", "Real-time (EPİAŞ)")
    changed = _upload(system, plant, [one_wh], "kWh")
    assert changed["created"] == 1
    stored = ProductionObservation.objects.get(pk=changed["ids"][0])
    assert stored.energy_mwh == Decimal("1.234561")
    assert _shown(client, base, provided)["effective"]["source_kind"] == "manual"


def test_batch_rejects_stale_and_overlap_without_partial_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.region.timezone)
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
    start, end = local_day_bounds(DAY, system.region.timezone)
    slot = start + timedelta(hours=10)
    saved = ProductionObservation.objects.create(
        plant=plant,
        configuration=config,
        code_run=config.code_run,
        measurement_basis=config.measurement_basis,
        starts_at=slot,
        ends_at=slot + timedelta(minutes=30),
        energy_mwh=Decimal("0.000000"),
        quality=quality,
        source="operator",
        recorded_by=system.member,
    ).pk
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
    with pytest.raises(ValidationError):
        production_history(plant, start_date=DAY, end_date=DAY, resolution_minutes=30)
    native = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert native["intervals"][10]["effective"]["energy_mwh"] == 0
    assert native["intervals"][11]["effective"] is None
    assert native["intervals"][10]["provider_originals"][0]["ends_at"] == slot + timedelta(hours=1)


def test_preview_units_stale_token_and_missing_are_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)), values=["0", None] + ["26"] * 22)
    start, _ = local_day_bounds(DAY, system.region.timezone)
    change = edit(start, 1500)
    prepared = prepare_production_changes(config, "kWh", [change])
    assert not ProductionObservation.objects.exists()
    assert change.expected_revision_id is None
    assert (
        production_history(plant, start_date=DAY, end_date=DAY)["intervals"][0]["effective"][
            "energy_mwh"
        ]
        == 0
    )
    assert prepared[0].energy_mwh == 1.5
    write(system, plant, [edit(start, 2)])
    with raises_code("production_revision_changed"):
        write(system, plant, [change], unit="kWh")
    history = production_history(plant, start_date=DAY, end_date=DAY)
    assert history["intervals"][1]["effective"] is None
    assert history["intervals"][1]["provider_originals"] == []


def test_current_configuration_and_meter_basis_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    old_config = plant.current_configuration
    assert old_config is not None
    acquisition((old_config, provider(system, plant)))
    start, end = local_day_bounds(DAY, system.region.timezone)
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
    [earlier] = history["intervals"][0]["other_basis_observations"]
    assert earlier["id"] == first
    assert earlier["measurement_basis"] == "net_export"
    assert history["intervals"][0]["edit_unavailable_reason"] is None
    assert history["intervals"][0]["provider_originals"] == []
    with pytest.raises(ConflictError) as basis_conflict:
        write(system, plant, [edit(start, 3, revision_id=first)])
    assert basis_conflict.value.code == ErrorCode.PRODUCTION_REVISION_CHANGED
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
    start, _ = local_day_bounds(DAY, system.region.timezone)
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
            base + "imports/",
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
    start, _ = local_day_bounds(DAY, system.region.timezone)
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
    start, _ = local_day_bounds(DAY, system.region.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    write(system, plant, [edit(start, 3, revision_id=first)])
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration_id=plant.current_configuration_id,
            measurement_basis="net_export",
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


def test_p21_run0_override_enter_observations_and_earlier_period_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_provider_plant(monkeypatch, label="p21-period")
    client = _SettledClient()
    conn = connect(plant, system.admin, client=client)
    plant.refresh_from_db()
    cfg1 = _current_cfg(plant)
    saved_actuals(system, DAY)
    rt_snap = _p21_snapshot(conn, cfg1, DAY, EpiasSourceKind.REALTIME_GENERATION)
    settled = _p21_snapshot(conn, cfg1, DAY, EpiasSourceKind.SETTLEMENT_INJECTION, minute=2)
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

    release(monkeypatch, plant, system.admin, NOW)
    other_sys, other_plant = make_provider_plant(monkeypatch, label="p21-other")
    connect(other_plant, other_sys.admin, client=client)
    release(monkeypatch, other_plant, other_sys.admin, NOW)
    connect(plant, system.admin, client=client)

    start, end = local_day_bounds(DAY, system.binding.timezone)
    kept, _ = select_plant_meter(plant, start, end, NOW)
    assert [row.snapshot for row in kept] == [settled] * 24
    history = production_history(plant, start_date=DAY, end_date=DAY)
    assert history["intervals"][10]["effective"]["energy_mwh"] == 26
    assert production_identity_current(cal_run)

    attach(monkeypatch, plant, system.admin, NOW, Meter(code=OTHER_CODE))
    connect(plant, system.admin, client=client)
    plant.refresh_from_db()
    assert select_plant_meter(plant, start, end, NOW)[0] == []
    hist_after = production_history(plant, start_date=DAY, end_date=DAY)
    assert hist_after["intervals"][10]["effective"] is None
    assert not production_identity_current(cal_run)

    # Run-0 entry stays after first connect, cannot be edited via expected_revision_id,
    # and a new run-1 entry overrides it cleanly across Production, Comparison and morning reader.
    sys2, plant2 = make_provider_plant(monkeypatch, label="p21-run0")
    saved_actuals(sys2, DAY)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)
    obs0_10_id = write(sys2, plant2, [edit(slot10, 2.0)])["ids"][0]
    obs0_11_id = write(sys2, plant2, [edit(slot11, 4.0)])["ids"][0]
    obs0_10 = ProductionObservation.objects.get(pk=obs0_10_id)
    obs0_11 = ProductionObservation.objects.get(pk=obs0_11_id)
    assert _attr(obs0_10, "code_run") == 0
    assert _attr(obs0_11, "code_run") == 0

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
    )
    assert sum(
        (h.actual_energy_mwh for h in comp_before.days[0].hours if h.actual_energy_mwh is not None),
        Decimal(0),
    ) == Decimal("6")
    meter_before, _ = select_plant_meter(plant2, start, end, NOW)
    before_by_slot = {r.starts_at: r.energy_mwh for r in meter_before}
    assert (before_by_slot[slot10], before_by_slot[slot11]) == (2.0, 4.0)
    assert all(v == 0.0 for k, v in before_by_slot.items() if k not in (slot10, slot11))

    # Editing the run-0 observation by its id is refused as a revision conflict.
    with pytest.raises(ConflictError) as run0_conflict:
        write(sys2, plant2, [edit(slot10, 7.0, revision_id=obs0_10.pk)])
    assert run0_conflict.value.code == ErrorCode.PRODUCTION_REVISION_CHANGED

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
    )
    assert sum(
        (
            h.actual_energy_mwh
            for h in comp_override.days[0].hours
            if h.actual_energy_mwh is not None
        ),
        Decimal(0),
    ) == Decimal("11")
    meter_override, _ = select_plant_meter(plant2, start, end, NOW)
    override_by_slot = {r.starts_at: r.energy_mwh for r in meter_override}
    assert (override_by_slot[slot10], override_by_slot[slot11]) == (7.0, 4.0)
    assert all(v == 0.0 for k, v in override_by_slot.items() if k not in (slot10, slot11))

    # enter_observations accepts a value at slot11 even though run 0 holds it.
    imported = enter_observations(
        Member(sys2.member),
        sys2.tenant.pk,
        sys2.region.pk,
        plant2.pk,
        configuration_id=cfg2.pk,
        unit="MWh",
        observations=[
            ObservationInput(slot11, slot11 + timedelta(hours=1), Decimal("9.0"), source="csv")
        ],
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
    start, end = local_day_bounds(DAY, system.region.timezone)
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
            edit(
                slot10,
                revision_id=saved[0],
                action="revert",
                expected_revert_token=row10["revert_effective"]["token"],
            ),
            edit(
                slot11,
                revision_id=saved[1],
                action="revert",
                expected_revert_token=row11["revert_effective"]["token"],
            ),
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
    other_start, _ = local_day_bounds(other_day, system.region.timezone)
    other_slot = other_start + timedelta(hours=10)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        measurement_basis=cfg.measurement_basis,
        code_run=0,
        starts_at=other_slot,
        ends_at=other_slot + timedelta(hours=1),
        energy_mwh=2.0,
        source="operator",
        recorded_by=system.member,
    )
    day_end = local_day_bounds(other_day + timedelta(days=1), system.region.timezone)[0]
    watermark_before = ProductionObservation.objects.latest("pk").pk
    assert latest_measurement_day(cfg, day_end, NOW, watermark_before) == other_day
    rev_id = write(system, plant, [edit(other_slot, 5.0)])["ids"][0]
    write(
        system,
        plant,
        [
            edit(
                other_slot,
                revision_id=rev_id,
                action="revert",
                expected_revert_token=revert_token(plant, other_slot),
            )
        ],
    )
    watermark_after = ProductionObservation.objects.latest("pk").pk
    assert latest_measurement_day(cfg, day_end, NOW, watermark_after) == other_day


def test_preview_counts_eligible_pre_meter_half_hours_for_provider_hour_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="s5-preview")
    start, _ = local_day_bounds(DAY, system.region.timezone)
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
    # 12:30-13:00 alone would partially mask the 12:00-13:00 provider hour and is refused.
    from pyracast.errors import DomainError

    with pytest.raises(DomainError) as err:
        prepare_production_changes(
            cfg,
            "MWh",
            [
                edit(item.starts_at, item.energy, minutes=30)
                for item in [
                    ObservationInput(h10_30, h11, Decimal("2.0"), source="csv"),
                    ObservationInput(h12_30, h13, Decimal("2.0"), source="csv"),
                ]
            ],
            capture_revisions=True,
        )
    assert err.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
    assert err.value.messages == ["Change both halves of this hour together."]

    # After saving 10:30-11:00 (completing run-0 10:00-10:30), both halves have effective values.
    write(system, plant, [edit(h10_30, 2.0, minutes=30)])
    hist = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    slots = {(row["starts_at"], row["ends_at"]): row["effective"] for row in hist["intervals"]}
    assert slots[(h10, h10_30)]["energy_mwh"] == 1.5
    assert slots[(h10_30, h11)]["energy_mwh"] == 2.0


def test_coverage_rule_refuses_half_hour_on_suppressed_straddling_pre_meter_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.errors import DomainError

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="t5-boundary")
    start, _ = local_day_bounds(DAY, system.region.timezone)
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

    # Legacy shifted pre-meter run-0 entries straddling 11:00, 15:00, and 18:00.
    cfg0 = _current_cfg(plant)
    for slot, energy in (
        (h10_30, Decimal("1.500000")),
        (h14_30, Decimal("1.600000")),
        (h17_30, Decimal("1.700000")),
    ):
        ProductionObservation.objects.create(
            plant=plant,
            configuration=cfg0,
            code_run=0,
            measurement_basis=cfg0.measurement_basis,
            starts_at=slot,
            ends_at=slot + timedelta(hours=1),
            energy_mwh=energy,
            quality="valid",
            source="operator",
            recorded_by=system.member,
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

    # Legacy active-run corrections suppress 10:30-11:30 (via 10:00-11:00)
    # and 14:30-15:30 (via 15:00-16:00).
    # A reverted correction at 17:00-18:00 does NOT suppress 17:30-18:30.
    for slot, energy in ((h10, Decimal("4.000000")), (h15, Decimal("4.100000"))):
        ProductionObservation.objects.create(
            plant=plant,
            configuration=cfg,
            code_run=cfg.code_run,
            measurement_basis=cfg.measurement_basis,
            starts_at=slot,
            ends_at=slot + timedelta(hours=1),
            energy_mwh=energy,
            quality="valid",
            source="operator",
            recorded_by=system.member,
        )
    h17_live = ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        code_run=cfg.code_run,
        measurement_basis=cfg.measurement_basis,
        starts_at=h17,
        ends_at=h18,
        energy_mwh=Decimal("4.200000"),
        quality="valid",
        source="operator",
        recorded_by=system.member,
        is_current=False,
    )
    ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        code_run=cfg.code_run,
        measurement_basis=cfg.measurement_basis,
        starts_at=h17,
        ends_at=h18,
        energy_mwh=Decimal("4.200000"),
        quality="valid",
        source="operator",
        recorded_by=system.member,
        supersedes=h17_live,
        is_current=True,
        is_reverted=True,
    )

    # Start boundary: 11:30-12:00 is refused because 10:00-11:00 suppresses 10:30-11:30.
    with pytest.raises(DomainError) as err_start:
        prepare_production_changes(
            cfg,
            "MWh",
            [edit(h11_30, 2.0, minutes=30)],
            capture_revisions=True,
        )
    assert err_start.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
    assert err_start.value.messages == ["Change both halves of this hour together."]

    # End mirror: 14:00-14:30 is refused because 15:00-16:00 suppresses 14:30-15:30.
    with pytest.raises(DomainError) as err_end:
        prepare_production_changes(
            cfg,
            "MWh",
            [edit(h14, 2.1, minutes=30)],
            capture_revisions=True,
        )
    assert err_end.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
    assert err_end.value.messages == ["Change both halves of this hour together."]

    # Control: reverted 17:00-18:00 leaves 17:30-18:30 eligible, completing 18:00-19:00.
    prepared_control = prepare_production_changes(
        cfg,
        "MWh",
        [edit(h18_30, 2.2, minutes=30)],
        capture_revisions=True,
    )
    assert len(prepared_control) == 1

    # Narrow-window readers still suppress straddling run-0 entries via boundary active heads.
    ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        code_run=cfg.code_run,
        measurement_basis=cfg.measurement_basis,
        starts_at=h11_30,
        ends_at=h12,
        energy_mwh=Decimal("2.000000"),
        quality="valid",
        source="operator",
        recorded_by=system.member,
    )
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
    start, _ = local_day_bounds(DAY, system.region.timezone)
    h10_30 = start + timedelta(hours=10, minutes=30)
    h11 = start + timedelta(hours=11)
    h12 = start + timedelta(hours=12)
    h14 = start + timedelta(hours=14)
    h14_30 = start + timedelta(hours=14, minutes=30)
    h15 = start + timedelta(hours=15)

    # Legacy shifted pre-meter run-0 entries straddling 11:00 (start) and 15:00 (end).
    cfg0 = _current_cfg(plant)
    for slot, energy in ((h10_30, Decimal("1.500000")), (h14_30, Decimal("1.600000"))):
        ProductionObservation.objects.create(
            plant=plant,
            configuration=cfg0,
            code_run=0,
            measurement_basis=cfg0.measurement_basis,
            starts_at=slot,
            ends_at=slot + timedelta(hours=1),
            energy_mwh=energy,
            quality="valid",
            source="operator",
            recorded_by=system.member,
        )
    connect(plant, system.admin)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)

    # Legacy active-run entries at the exact same straddling intervals must not be fetched twice.
    saved = [
        ProductionObservation.objects.create(
            plant=plant,
            configuration=cfg,
            code_run=cfg.code_run,
            measurement_basis=cfg.measurement_basis,
            starts_at=slot,
            ends_at=slot + timedelta(hours=1),
            energy_mwh=energy,
            quality="valid",
            source="operator",
            recorded_by=system.member,
        ).pk
        for slot, energy in ((h10_30, Decimal("4.000000")), (h14_30, Decimal("4.100000")))
    ]
    after_start = effective_manual_after_changes(cfg, h11, h12, NOW, [])
    assert [row.pk for row in after_start] == [saved[0]]
    after_end = effective_manual_after_changes(cfg, h14, h15, NOW, [])
    assert [row.pk for row in after_end] == [saved[1]]


def test_production_interval_output_reports_revert_effective_for_all_three_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="s1-revert-output")
    start, _ = local_day_bounds(DAY, system.region.timezone)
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
    assert len(revert10["intervals"]) == 1
    assert (
        datetime.fromisoformat(revert10["intervals"][0]["starts_at"]),
        datetime.fromisoformat(revert10["intervals"][0]["ends_at"]),
        revert10["intervals"][0]["energy_mwh"],
        revert10["intervals"][0]["source_kind"],
    ) == (slot10, slot11, 2.0, "earlier_entered")
    revert11 = by_slot[(slot11, slot12)]["revert_effective"]
    assert revert11 is not None
    assert len(revert11["intervals"]) == 1
    assert (
        datetime.fromisoformat(revert11["intervals"][0]["starts_at"]),
        datetime.fromisoformat(revert11["intervals"][0]["ends_at"]),
        revert11["intervals"][0]["energy_mwh"],
        revert11["intervals"][0]["source_kind"],
    ) == (slot11, slot12, 2.5, "earlier_entered")

    # Outcome 2: meter reading applies when no pre-meter entry exists.
    revert12 = by_slot[(slot12, slot13)]["revert_effective"]
    assert revert12 is not None
    assert len(revert12["intervals"]) == 1
    assert (
        datetime.fromisoformat(revert12["intervals"][0]["starts_at"]),
        datetime.fromisoformat(revert12["intervals"][0]["ends_at"]),
        revert12["intervals"][0]["energy_mwh"],
        revert12["intervals"][0]["source_kind"],
        revert12["intervals"][0]["provisional"],
    ) == (slot12, slot13, 3.0, "meter", True)

    # Outcome 3: nothing remains when neither pre-meter nor meter exists, or sibling hides meter.
    revert13 = by_slot[(slot13, slot14)]["revert_effective"]
    assert revert13 is not None
    assert revert13["intervals"] == []
    revert14 = by_slot[(slot14, slot14_30)]["revert_effective"]
    assert revert14 is not None
    assert revert14["intervals"] == []

    # Reverting only one half over meter hour 14:00-15:00 is refused by the coverage rule.
    from pyracast.errors import DomainError

    with pytest.raises(DomainError) as err_half14:
        write(
            system,
            plant,
            [
                edit(
                    slot14,
                    revision_id=saved[4],
                    action="revert",
                    minutes=30,
                    expected_revert_token=revert14["token"],
                )
            ],
        )
    assert err_half14.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE

    # Applying the valid reverts (and removing both halves of 14:00-15:00 together) restores
    # each interval's projected effective value.
    write(
        system,
        plant,
        [
            edit(
                slot10,
                revision_id=saved[0],
                action="revert",
                expected_revert_token=revert10["token"],
            ),
            edit(
                slot11,
                revision_id=saved[1],
                action="revert",
                expected_revert_token=revert11["token"],
            ),
            edit(
                slot12,
                revision_id=saved[2],
                action="revert",
                expected_revert_token=revert12["token"],
            ),
            edit(
                slot13,
                revision_id=saved[3],
                action="revert",
                expected_revert_token=revert13["token"],
            ),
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

    def projected_from_history(slot: tuple[datetime, datetime]) -> dict[str, Any]:
        row = after_by_slot[slot]
        effective = row["effective"]
        assert effective is not None
        return {
            "starts_at": datetime.fromisoformat(row["starts_at"]),
            "ends_at": datetime.fromisoformat(row["ends_at"]),
            "energy_mwh": effective["energy_mwh"],
            "quality": effective["quality"],
            "source_kind": "earlier_entered" if effective["source_kind"] == "manual" else "meter",
            "provisional": effective["provisional"],
        }

    def projected_from_preview(outcome: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "starts_at": datetime.fromisoformat(item["starts_at"]),
                "ends_at": datetime.fromisoformat(item["ends_at"]),
                "energy_mwh": item["energy_mwh"],
                "quality": item["quality"],
                "source_kind": item["source_kind"],
                "provisional": item["provisional"],
            }
            for item in outcome["intervals"]
        ]

    # Post-write effective intervals match preview bounds, energy, quality, provisional flag
    # and mapped source category; history-only fields are asserted separately.
    assert [projected_from_history((slot10, slot11))] == projected_from_preview(revert10)
    assert [projected_from_history((slot11, slot12))] == projected_from_preview(revert11)
    assert [projected_from_history((slot12, slot13))] == projected_from_preview(revert12)
    assert (
        after_by_slot[(slot10, slot11)]["effective"]["source"],
        after_by_slot[(slot10, slot11)]["effective"]["source_kind"],
        after_by_slot[(slot10, slot11)]["effective"]["aggregated"],
    ) == ("meter", "manual", False)
    assert (
        after_by_slot[(slot11, slot12)]["effective"]["source"],
        after_by_slot[(slot11, slot12)]["effective"]["source_kind"],
        after_by_slot[(slot11, slot12)]["effective"]["aggregated"],
    ) == ("meter", "manual", False)
    assert (
        after_by_slot[(slot12, slot13)]["effective"]["source"],
        after_by_slot[(slot12, slot13)]["effective"]["source_kind"],
        after_by_slot[(slot12, slot13)]["effective"]["aggregated"],
    ) == ("realtime_generation", "realtime_generation", False)
    assert after_by_slot[(slot13, slot14)]["effective"] is None
    assert after_by_slot[(slot14, slot14_30)]["effective"]["energy_mwh"] == 1.4


def test_revert_effective_preserves_actual_bounds_for_half_hour_offset_and_partial_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="r1-s1-bounds")
    start, _ = local_day_bounds(DAY, system.region.timezone)
    h09 = start + timedelta(hours=9)
    h09_30 = h09 + timedelta(minutes=30)
    h10 = start + timedelta(hours=10)
    h10_30 = h10 + timedelta(minutes=30)
    h11 = start + timedelta(hours=11)
    h11_30 = h11 + timedelta(minutes=30)
    h12 = start + timedelta(hours=12)
    h12_30 = h12 + timedelta(minutes=30)
    h13 = start + timedelta(hours=13)
    h13_30 = h13 + timedelta(minutes=30)
    h14 = start + timedelta(hours=14)
    h14_30 = h14 + timedelta(minutes=30)
    h15 = start + timedelta(hours=15)
    h15_30 = h15 + timedelta(minutes=30)
    h16 = start + timedelta(hours=16)

    # Pre-meter run-0 entries: partial half-hour at 12:00-12:30, full hour at 13:00-14:00,
    # and adjacent half-hour 15:30-16:00 that keeps hiding the 15:00-16:00 meter hour.
    write(
        system,
        plant,
        [
            edit(h12, 1.25, minutes=30),
            edit(h13, 2.25, minutes=60),
            edit(h15_30, 1.75, minutes=30),
        ],
    )
    conn = connect(plant, system.admin)
    record_settlement_identity(conn, 77)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    assert cfg.code_run == 1

    meter_by_hour = {9: "3.0", 10: "4.0", 11: "3.5", 12: "2.5", 14: "5.0", 15: "4.5"}
    readings = hourly_readings(
        [meter_by_hour.get(hour) for hour in range(24)],
        DAY,
    )
    job = EpiasCollectionJob.objects.create(
        plant=plant,
        connection=conn,
        configuration=cfg,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant={"id": conn.settlement_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=job,
        connection=conn,
        configuration=cfg,
        attempt=1,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant=job.provider_plant,
        raw_payload={"items": []},
        readings=readings,
        content_sha256="s" * 64,
        collected_at=NOW,
        available_at=NOW,
    )

    # Seed legacy shifted and partial-hour observations directly in storage.
    legacy_rows = [
        ProductionObservation.objects.create(
            plant=plant,
            configuration=cfg,
            code_run=cfg.code_run,
            measurement_basis=cfg.measurement_basis,
            starts_at=begin,
            ends_at=begin + timedelta(minutes=minutes),
            energy_mwh=Decimal(energy),
            quality="valid",
            source="operator",
            recorded_by=system.member,
        )
        for begin, minutes, energy in (
            (h09_30, 60, "0.750000"),  # offset over 09:00-10:00 and 10:00-11:00
            (h11_30, 30, "0.500000"),  # half-hour under 11:00-12:00 meter
            (h13, 30, "0.600000"),  # half-hour under 13:00-14:00 pre-meter
        )
    ]
    written = write(
        system,
        plant,
        [
            edit(h12, 6.00, minutes=60),  # full hour over 12:00-12:30 pre-meter
            edit(h14, 1.40, minutes=30),  # half-hour with sibling hiding 14:00-15:00
            edit(h14_30, 1.60, minutes=30),
            edit(h15, 0.80, minutes=30),  # half-hour beside pre-meter 15:30-16:00
        ],
    )["ids"]
    saved = [
        legacy_rows[0].pk,
        legacy_rows[1].pk,
        written[0],
        legacy_rows[2].pk,
        written[1],
        written[2],
        written[3],
    ]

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

    def restored(slot: tuple[datetime, datetime]) -> list[tuple[Any, ...]]:
        outcome = by_slot[slot]["revert_effective"]
        assert outcome is not None
        return [
            (
                datetime.fromisoformat(item["starts_at"]),
                datetime.fromisoformat(item["ends_at"]),
                item["energy_mwh"],
                item["quality"],
                item["source_kind"],
                item["provisional"],
            )
            for item in outcome["intervals"]
        ]

    # Offset correction 09:30-10:30 restores both meter hours with their actual bounds.
    assert restored((h09_30, h10_30)) == [
        (h09, h10, 3.0, "valid", "meter", False),
        (h10, h11, 4.0, "valid", "meter", False),
    ]
    # Half-hour 11:30-12:00 restores full meter hour 11:00-12:00 without assigning it to the half.
    assert restored((h11_30, h12)) == [(h11, h12, 3.5, "valid", "meter", False)]
    # Full hour 12:00-13:00 restores partial pre-meter 12:00-12:30 (which still hides 12-13 meter).
    assert restored((h12, h13)) == [(h12, h12_30, 1.25, "valid", "earlier_entered", False)]
    # Half-hour 13:00-13:30 restores full pre-meter 13:00-14:00 with actual bounds.
    assert restored((h13, h13_30)) == [(h13, h14, 2.25, "valid", "earlier_entered", False)]
    # Half-hour 14:00-14:30 with live sibling 14:30-15:00 leaves nothing.
    assert restored((h14, h14_30)) == []
    # Half-hour 15:00-15:30 beside pre-meter 15:30-16:00 leaves nothing (pre-meter hides 15-16).
    assert restored((h15, h15_30)) == []

    # Direct removal of legacy shifted/partial rows restores the exact native intervals promised by
    # revert_effective; reverting 12:00-13:00 (which would re-expose legacy partial 12:00-12:30
    # masking meter 12:00-13:00) and single halves on 14:00-15:00 / 15:00-16:00 are refused.
    from pyracast.errors import DomainError

    for slot, rev_id, minutes in (
        (h12, saved[2], 60),
        (h14, saved[4], 30),
        (h15, saved[6], 30),
    ):
        with pytest.raises(DomainError) as err_half:
            write(
                system,
                plant,
                [
                    edit(
                        slot,
                        revision_id=rev_id,
                        action="revert",
                        minutes=minutes,
                        expected_revert_token=by_slot[(slot, slot + timedelta(minutes=minutes))][
                            "revert_effective"
                        ]["token"],
                    )
                ],
            )
        assert err_half.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE

    write(
        system,
        plant,
        [
            edit(
                h09_30,
                revision_id=saved[0],
                action="revert",
                minutes=60,
                expected_revert_token=by_slot[(h09_30, h10_30)]["revert_effective"]["token"],
            ),
            edit(
                h11_30,
                revision_id=saved[1],
                action="revert",
                minutes=30,
                expected_revert_token=by_slot[(h11_30, h12)]["revert_effective"]["token"],
            ),
            edit(
                h13,
                revision_id=saved[3],
                action="revert",
                minutes=30,
                expected_revert_token=by_slot[(h13, h13_30)]["revert_effective"]["token"],
            ),
        ],
    )
    after = client.get(
        base,
        {
            "start_date": DAY.isoformat(),
            "end_date": DAY.isoformat(),
            "native_intervals": "true",
        },
    )
    assert after.status_code == 200
    after_by_slot = {
        (datetime.fromisoformat(row["starts_at"]), datetime.fromisoformat(row["ends_at"])): row
        for row in after.json()["intervals"]
    }

    def post_write_tuple(slot: tuple[datetime, datetime]) -> tuple[Any, ...]:
        row = after_by_slot[slot]
        effective = row["effective"]
        assert effective is not None
        return (
            datetime.fromisoformat(row["starts_at"]),
            datetime.fromisoformat(row["ends_at"]),
            effective["energy_mwh"],
            effective["quality"],
            "earlier_entered" if effective["source_kind"] == "manual" else "meter",
            effective["provisional"],
        )

    assert [post_write_tuple((h09, h10)), post_write_tuple((h10, h11))] == restored(
        (h09_30, h10_30)
    )
    assert [post_write_tuple((h11, h12))] == restored((h11_30, h12))
    assert [post_write_tuple((h13, h14))] == restored((h13, h13_30))
    assert after_by_slot[(h12, h13)]["effective"]["energy_mwh"] == 6.0
    assert after_by_slot[(h13, h14)]["effective"]["source_kind"] == "manual"
    assert after_by_slot[(h15_30, h16)]["effective"]["energy_mwh"] == 1.75


def test_production_history_31_day_revert_preview_preserves_boundary_and_half_hour_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch, label="s7-31-day")
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.get_current_timezone())
    monkeypatch.setattr(timezone, "now", lambda: now)
    cfg0 = _current_cfg(plant)
    start_day = date(2026, 11, 1)
    end_day = date(2026, 12, 1)
    range_start, _ = local_day_bounds(start_day, cfg0.timezone)
    _, range_end = local_day_bounds(end_day, cfg0.timezone)
    total_hours = int((range_end - range_start) // timedelta(hours=1))
    assert total_hours == 744

    # 744 hourly run-0 pre-meter entries across 31 days (except hour 0 is a half-hour fallback).
    run0_rows = [
        ProductionObservation(
            plant=plant,
            configuration=cfg0,
            measurement_basis=cfg0.measurement_basis,
            code_run=0,
            starts_at=range_start + timedelta(hours=h),
            ends_at=range_start + timedelta(hours=h, minutes=30 if h == 0 else 60),
            energy_mwh=1.0 + h * 0.001,
            quality="valid",
            source="operator",
            recorded_by=system.member,
            is_current=True,
            is_reverted=False,
        )
        for h in range(total_hours)
    ]
    ProductionObservation.objects.bulk_create(run0_rows)

    connect(plant, system.admin)
    plant.refresh_from_db()
    cfg1 = _current_cfg(plant)
    assert cfg1.code_run == 1

    # 744 current-run corrections covering every hour (hour 1 is split into two half-hours
    # so reverting either alone still leaves the run-0 hour suppressed).
    run1_rows: list[ProductionObservation] = []
    for h in range(total_hours):
        slot = range_start + timedelta(hours=h)
        if h == 1:
            run1_rows.append(
                ProductionObservation(
                    plant=plant,
                    configuration=cfg1,
                    measurement_basis=cfg1.measurement_basis,
                    code_run=1,
                    starts_at=slot,
                    ends_at=slot + timedelta(minutes=30),
                    energy_mwh=2.0,
                    quality="valid",
                    source="operator",
                    recorded_by=system.member,
                    is_current=True,
                    is_reverted=False,
                )
            )
            run1_rows.append(
                ProductionObservation(
                    plant=plant,
                    configuration=cfg1,
                    measurement_basis=cfg1.measurement_basis,
                    code_run=1,
                    starts_at=slot + timedelta(minutes=30),
                    ends_at=slot + timedelta(hours=1),
                    energy_mwh=2.5,
                    quality="valid",
                    source="operator",
                    recorded_by=system.member,
                    is_current=True,
                    is_reverted=False,
                )
            )
        else:
            run1_rows.append(
                ProductionObservation(
                    plant=plant,
                    configuration=cfg1,
                    measurement_basis=cfg1.measurement_basis,
                    code_run=1,
                    starts_at=slot,
                    ends_at=slot + timedelta(hours=1),
                    energy_mwh=5.0,
                    quality="valid",
                    source="operator",
                    recorded_by=system.member,
                    is_current=True,
                    is_reverted=False,
                )
            )
    ProductionObservation.objects.bulk_create(run1_rows)

    result = production_history(
        plant, start_date=start_day, end_date=end_day, native_intervals=True
    )
    by_slot = {(row["starts_at"], row["ends_at"]): row for row in result["intervals"]}
    assert len(result["intervals"]) == 745

    # Day 1 hour 0: half-hour pre-meter fallback preserved with its actual 30-min bounds.
    first_outcome = by_slot[(range_start, range_start + timedelta(hours=1))]["revert_effective"]
    assert first_outcome is not None
    assert len(first_outcome["intervals"]) == 1
    assert (
        first_outcome["intervals"][0]["starts_at"],
        first_outcome["intervals"][0]["ends_at"],
        first_outcome["intervals"][0]["energy_mwh"],
        first_outcome["intervals"][0]["source_kind"],
    ) == (range_start, range_start + timedelta(minutes=30), 1.0, "earlier_entered")

    # Day 1 hour 1: each half-hour has a live sibling, so reverting one alone restores nothing.
    h1 = range_start + timedelta(hours=1)
    assert by_slot[(h1, h1 + timedelta(minutes=30))]["revert_effective"]["intervals"] == []
    assert (
        by_slot[(h1 + timedelta(minutes=30), h1 + timedelta(hours=1))]["revert_effective"][
            "intervals"
        ]
        == []
    )

    # Day 31 last hour: pre-meter fallback preserved at the end boundary.
    last_start = range_end - timedelta(hours=1)
    last_outcome = by_slot[(last_start, range_end)]["revert_effective"]
    assert last_outcome is not None
    assert len(last_outcome["intervals"]) == 1
    assert last_outcome["intervals"][0]["energy_mwh"] == pytest.approx(1.0 + 743 * 0.001)

    # Deterministic work-growth check: 8x larger window (3 -> 24 days) must scale sub-quadratically
    # rather than O(N^2) or O(N^3) per correction across production_history and RevertPreviewIndex.
    class _CountedDatetime(datetime):
        counter: list[int]

        @classmethod
        def wrap(cls, value: datetime, counter: list[int]) -> Self:
            wrapped = cls(
                value.year,
                value.month,
                value.day,
                value.hour,
                value.minute,
                value.second,
                value.microsecond,
                value.tzinfo,
                fold=value.fold,
            )
            wrapped.counter = counter
            return wrapped

        def __lt__(self, other: date) -> bool:
            if not isinstance(other, datetime):
                return NotImplemented
            self.counter[0] += 1
            return super().__lt__(other)

        def __le__(self, other: date) -> bool:
            if not isinstance(other, datetime):
                return NotImplemented
            self.counter[0] += 1
            return super().__le__(other)

        def __gt__(self, other: date) -> bool:
            if not isinstance(other, datetime):
                return NotImplemented
            self.counter[0] += 1
            return super().__gt__(other)

        def __ge__(self, other: date) -> bool:
            if not isinstance(other, datetime):
                return NotImplemented
            self.counter[0] += 1
            return super().__ge__(other)

        def __eq__(self, other: object) -> bool:
            if isinstance(other, datetime):
                self.counter[0] += 1
            return super().__eq__(other)

        def __ne__(self, other: object) -> bool:
            if isinstance(other, datetime):
                self.counter[0] += 1
            return super().__ne__(other)

        def __hash__(self) -> int:
            return super().__hash__()

    def counted_history_comparisons(days: int) -> int:
        counter = [0]

        def wrap_obs(obs: ProductionObservation) -> ProductionObservation:
            obs.starts_at = _CountedDatetime.wrap(obs.starts_at, counter)
            obs.ends_at = _CountedDatetime.wrap(obs.ends_at, counter)
            return obs

        def instrument_selection(
            p: Plant,
            cfg: PlantConfiguration | None,
            start: datetime,
            end: datetime,
            cutoff: datetime,
            **options: Any,
        ) -> ProductionMeasurements:
            raw = select_production_measurements(p, cfg, start, end, cutoff, **options)
            heads = [wrap_obs(row) for row in raw.heads]
            eligible = tuple(wrap_obs(row) for row in raw.eligible_manual)
            providers = [
                dc_replace(
                    row,
                    starts_at=_CountedDatetime.wrap(row.starts_at, counter),
                    ends_at=_CountedDatetime.wrap(row.ends_at, counter),
                )
                for row in raw.selection.providers
            ]
            effective = [
                dc_replace(
                    row,
                    starts_at=_CountedDatetime.wrap(row.starts_at, counter),
                    ends_at=_CountedDatetime.wrap(row.ends_at, counter),
                )
                for row in raw.selection.effective
            ]
            return ProductionMeasurements(
                heads,
                MeasurementSelection(effective, providers, raw.selection.snapshot_ids),
                eligible,
                raw.outages,
            )

        with monkeypatch.context() as scoped:
            scoped.setattr(
                production_module, "select_production_measurements", instrument_selection
            )
            counted = production_history(
                plant,
                start_date=start_day,
                end_date=start_day + timedelta(days=days - 1),
                native_intervals=True,
            )
            assert len(counted["intervals"]) == days * 24 + 1
        return counter[0]

    small_work = counted_history_comparisons(3)
    large_work = counted_history_comparisons(24)
    # 8x input growth: O(N log N) stays well under 18x; an O(N^2) per-slot scan exceeds 60x.
    assert large_work / small_work < 18

    def counted_index_and_entries(hours: int) -> int:
        counter = [0]
        obs_rows: list[ProductionObservation] = []
        for idx in range(hours):
            slot = range_start + timedelta(hours=idx)
            slot_end = slot + timedelta(hours=1)
            obs_rows.append(
                ProductionObservation(
                    id=idx + 1,
                    plant=plant,
                    configuration=cfg0,
                    measurement_basis=cfg0.measurement_basis,
                    code_run=0,
                    starts_at=_CountedDatetime.wrap(slot, counter),
                    ends_at=_CountedDatetime.wrap(slot_end, counter),
                    energy_mwh=1.0,
                    quality="valid",
                    source="operator",
                    recorded_by=system.member,
                    is_current=True,
                    is_reverted=False,
                )
            )
            obs_rows.append(
                ProductionObservation(
                    id=hours + idx + 1,
                    plant=plant,
                    configuration=cfg1,
                    measurement_basis=cfg1.measurement_basis,
                    code_run=1,
                    starts_at=_CountedDatetime.wrap(slot, counter),
                    ends_at=_CountedDatetime.wrap(slot_end, counter),
                    energy_mwh=5.0,
                    quality="valid",
                    source="operator",
                    recorded_by=system.member,
                    is_current=True,
                    is_reverted=False,
                )
            )
        assert len(effective_entries(obs_rows)) == hours
        index = RevertPreviewIndex(1, obs_rows, (), NO_OUTAGES)
        for row in obs_rows:
            if row.code_run == 1:
                assert len(index.overlapping_after_revert(row.id, row.starts_at, row.ends_at)) == 1
        return counter[0]

    assert counted_index_and_entries(512) / counted_index_and_entries(64) < 18


def test_direct_undo_refuses_when_settlement_changes_displayed_outcome_and_preserves_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="s3-direct-undo")
    start, _ = local_day_bounds(DAY, system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)

    conn = connect(plant, system.admin)
    record_settlement_identity(conn, 77)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)

    realtime_job = EpiasCollectionJob.objects.create(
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
        job=realtime_job,
        connection=conn,
        configuration=cfg,
        attempt=1,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant=realtime_job.provider_plant,
        raw_payload={"items": []},
        readings=hourly_readings(["3.0" if h == 10 else None for h in range(24)], DAY),
        content_sha256="a" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    rev = write(system, plant, [edit(h10, 5.0)])["ids"][0]

    client, base = _production_api(system, plant)
    preview = client.get(
        base,
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"},
    )
    assert preview.status_code == 200
    row10 = next(
        row
        for row in preview.json()["intervals"]
        if datetime.fromisoformat(row["starts_at"]) == h10
    )
    assert row10["revert_effective"]["intervals"][0]["energy_mwh"] == 3.0
    assert row10["revert_effective"]["intervals"][0]["provisional"] is True
    token_prov3 = row10["revert_effective"]["token"]

    # Settlement supplies 4.0 MWh for 10:00-11:00 while the correction revision stays the same.
    settlement_job = EpiasCollectionJob.objects.create(
        plant=plant,
        connection=conn,
        configuration=cfg,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant={"id": conn.settlement_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=settlement_job,
        connection=conn,
        configuration=cfg,
        attempt=1,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant=settlement_job.provider_plant,
        raw_payload={"items": []},
        readings=hourly_readings(["4.0" if h == 10 else None for h in range(24)], DAY),
        content_sha256="b" * 64,
        collected_at=NOW,
        available_at=NOW,
    )

    # Submitting with the stale provisional 3 MWh token is refused and writes nothing.
    stale_payload = {
        "configuration_id": cfg.pk,
        "unit": "MWh",
        "changes": [
            {
                "starts_at": h10.isoformat(),
                "ends_at": h11.isoformat(),
                "expected_revision_id": rev,
                "action": "revert",
                "expected_revert_token": token_prov3,
            }
        ],
    }
    stale = client.post(base + "changes/", stale_payload, content_type="application/json")
    assert stale.status_code == 409, stale.content
    assert stale.json()["code"] == "production_revision_changed"
    assert ProductionObservation.objects.get(pk=rev).is_current is True

    # Reloading shows settlement 4.0 MWh and a fresh token; confirming succeeds.
    refreshed = client.get(
        base,
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"},
    )
    row10_after = next(
        row
        for row in refreshed.json()["intervals"]
        if datetime.fromisoformat(row["starts_at"]) == h10
    )
    assert row10_after["revert_effective"]["intervals"][0]["energy_mwh"] == 4.0
    assert row10_after["revert_effective"]["intervals"][0]["provisional"] is False
    token_sett4 = row10_after["revert_effective"]["token"]
    assert token_sett4 != token_prov3

    fresh_payload = {
        "configuration_id": cfg.pk,
        "unit": "MWh",
        "changes": [
            {
                "starts_at": h10.isoformat(),
                "ends_at": h11.isoformat(),
                "expected_revision_id": rev,
                "action": "revert",
                "expected_revert_token": token_sett4,
            }
        ],
    }
    applied = client.post(base + "changes/", fresh_payload, content_type="application/json")
    assert applied.status_code == 200, applied.content
    assert select_measurements(cfg, h10, h11, NOW)[0][0].energy_mwh == 4.0

    # Another settlement reading arriving after the write must not break replay of the applied undo.
    EpiasSnapshot.objects.create(
        job=settlement_job,
        connection=conn,
        configuration=cfg,
        attempt=2,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant=settlement_job.provider_plant,
        raw_payload={"items": []},
        readings=hourly_readings(["4.5" if h == 10 else None for h in range(24)], DAY),
        content_sha256="c" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    replayed = client.post(base + "changes/", fresh_payload, content_type="application/json")
    assert replayed.status_code == 200, replayed.content
    assert replayed.json() == applied.json()
    assert ProductionObservation.objects.filter(plant=plant).count() == 2

    # Missing token on revert and unexpected token on set are rejected at the HTTP boundary.
    missing_token = client.post(
        base + "changes/",
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": h11.isoformat(),
                    "expected_revision_id": rev,
                    "action": "revert",
                }
            ],
        },
        content_type="application/json",
    )
    assert missing_token.status_code == 400
    extra_token = client.post(
        base + "changes/",
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": h11.isoformat(),
                    "expected_revision_id": applied.json()["ids"][0],
                    "action": "set",
                    "energy": 5.5,
                    "expected_revert_token": token_sett4,
                }
            ],
        },
        content_type="application/json",
    )
    assert extra_token.status_code == 400
    # Python boundary also refuses a writing revert without expected_revert_token.
    rev2 = write(system, plant, [edit(h10, 6.0, revision_id=applied.json()["ids"][0])])["ids"][0]
    with pytest.raises(ValidationError):
        write(system, plant, [edit(h10, revision_id=rev2, action="revert")])


def test_direct_quality_edit_preserves_mwh_energy_bit_for_bit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = h10 + timedelta(hours=1)
    exact_energy = Decimal("0.001005")
    import_file(system, plant, [ObservationInput(h10, h11, exact_energy, source="meter")])
    initial_rev = ProductionObservation.objects.get(
        plant=plant, starts_at=h10, ends_at=h11, is_current=True
    ).pk

    client = Client()
    client.force_login(system.member)
    base = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/production/changes/"
    )
    response = client.post(
        base,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": h11.isoformat(),
                    "expected_revision_id": initial_rev,
                    "action": "set",
                    "energy": float(exact_energy),
                    "quality": "curtailed",
                    "source": "operator",
                }
            ],
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    saved = ProductionObservation.objects.get(pk=response.json()["ids"][0])
    assert saved.quality == "curtailed"
    assert saved.energy_mwh == exact_energy
    assert struct.pack("!d", float(saved.energy_mwh)) == struct.pack("!d", float(exact_energy))


def _upload_csv(system: System, plant: Plant, text: str, name: str = "readings.csv") -> Any:
    from django.core.files.uploadedfile import SimpleUploadedFile

    from pyracast.plants.production_import_jobs import review_action, upload
    from pyracast.plants.production_import_runtime import deliver_production_import

    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    job, created = upload(*scope, SimpleUploadedFile(name, text.encode()))
    assert isinstance(job, ProductionImportJob)
    if created:
        deliver_production_import(
            job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        job.refresh_from_db()
        if job.status == "review" and job.review.get("writable", 0) > 0:
            review_action(*scope, job.pk, "confirm", {"review_version": job.review_version})
            deliver_production_import(
                job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
            )
            job.refresh_from_db()
    return job


def _tiered_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dc_mw: float,
    licence_kind: str,
    label: str,
) -> tuple[System, Plant]:
    from pyracast.plants.capacity import Values
    from pyracast.plants.models import LicenceKind, MeasurementBasis, SellerKind
    from pyracast.plants.operations import create_plant
    from pyracast.plants.regime import InitialRegime
    from tests.support.domain import make_system

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True, label=label)
    regime = (
        InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        )
        if licence_kind == LicenceKind.UNLICENSED
        else InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF)
    )
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW - timedelta(days=100))
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(
                production_start=date(2025, 10, 23),
                name=f"Plant {label}",
                measurement_basis=MeasurementBasis.NET_EXPORT,
            ),
            Values(dc_mw, dc_mw, date(2025, 10, 23), mounting_type="fixed"),
            regime=regime,
        )
    assert plant.current_configuration is not None
    return system, plant


def test_file_import_stores_watt_hour_decimals_removes_sum_tail_and_compares_on_grid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from pyracast.plants.models import LicenceKind

    system, plant = _tiered_plant(
        monkeypatch, dc_mw=14.0, licence_kind=LicenceKind.LICENSED, label="imp14"
    )
    day_text = DAY.isoformat()
    csv_text = "\n".join(
        [
            "Start,End,Actual (kW),Status,Source",
            f"{day_text} 10:00,{day_text} 10:15,127.17,valid,meter",
            f"{day_text} 10:15,{day_text} 10:30,0.006,valid,meter",
            f"{day_text} 10:30,{day_text} 10:45,0.0016,valid,meter",
            f"{day_text} 10:45,{day_text} 11:00,-0.0,valid,meter",
            f"{day_text} 11:00,{day_text} 11:15,3647.07,valid,meter",
            f"{day_text} 11:15,{day_text} 11:30,3647.03,valid,meter",
            f"{day_text} 11:30,{day_text} 11:45,3647.05,valid,meter",
            f"{day_text} 11:45,{day_text} 12:00,3647.09,valid,meter",
        ]
    )
    job = _upload_csv(system, plant, csv_text, "quarters.csv")
    assert job.status == "succeeded", job.review
    stored = list(ProductionObservation.objects.filter(plant=plant).order_by("starts_at"))
    assert all(isinstance(row.energy_mwh, Decimal) for row in stored)
    assert [row.energy_mwh for row in stored] == [
        Decimal("0.031793"),
        Decimal("0.000002"),
        Decimal("0.000000"),
        Decimal("0.000000"),
        Decimal("0.911768"),
        Decimal("0.911758"),
        Decimal("0.911763"),
        Decimal("0.911773"),
    ]
    assert not stored[3].energy_mwh.is_signed()

    history = production_history(plant, start_date=DAY, end_date=DAY)
    start, _ = local_day_bounds(DAY, system.region.timezone)
    h11 = start + timedelta(hours=11)
    h11_slot = next(row for row in history["intervals"] if row["starts_at"] == h11)
    assert h11_slot["effective"]["energy_mwh"] == 3.647062

    h12_csv = (
        "Start,End,Actual (MWh),Status,Source\n"
        f"{day_text} 12:00,{day_text} 13:00,1.23456,valid,meter\n"
    )
    first_h12 = _upload_csv(system, plant, h12_csv, "h12_mwh.csv")
    assert first_h12.status == "succeeded", first_h12.review
    count_before = ProductionObservation.objects.filter(plant=plant).count()

    sub_wh_csv = (
        "Start,End,Actual (kWh),Status,Source\n"
        f"{day_text} 12:00,{day_text} 13:00,1234.5600004,valid,meter\n"
    )
    sub_wh_job = _upload_csv(system, plant, sub_wh_csv, "h12_sub_wh.csv")
    assert sub_wh_job.review["unchanged"] == 1
    assert sub_wh_job.review["writable"] == 0
    assert ProductionObservation.objects.filter(plant=plant).count() == count_before
    from pyracast.plants.production_import_jobs import review_action

    review_action(
        Member(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        sub_wh_job.pk,
        "cancel",
        {"review_version": sub_wh_job.review_version},
    )

    one_wh_csv = (
        "Start,End,Actual (kWh),Status,Source\n"
        f"{day_text} 12:00,{day_text} 13:00,1234.561,valid,meter\n"
    )
    one_wh_job = _upload_csv(system, plant, one_wh_csv, "h12_one_wh.csv")
    assert one_wh_job.status == "succeeded", one_wh_job.review
    assert one_wh_job.review["writable"] == 1
    h12 = start + timedelta(hours=12)
    latest = ProductionObservation.objects.get(plant=plant, starts_at=h12, is_current=True)
    assert latest.energy_mwh == Decimal("1.234561")


def test_hand_entry_enforces_plant_step_in_mwh_refuses_overflow_and_normalizes_negative_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from pyracast.plants.models import LicenceKind

    def post_change(
        system: System,
        plant: Plant,
        start: datetime,
        *,
        unit: str,
        energy: object,
        lang: str = "en",
        confirm_implausible: bool = False,
    ) -> Any:
        cfg = plant.current_configuration
        assert cfg is not None
        client = Client()
        client.force_login(system.member)
        return client.post(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/changes/",
            {
                "configuration_id": cfg.pk,
                "unit": unit,
                "confirm_implausible": confirm_implausible,
                "changes": [
                    {
                        "starts_at": start.isoformat(),
                        "ends_at": (start + timedelta(hours=1)).isoformat(),
                        "expected_revision_id": None,
                        "action": "set",
                        "energy": energy,
                    }
                ],
            },
            content_type="application/json",
            headers={"Accept-Language": lang},
        )

    sys800, p800 = _tiered_plant(
        monkeypatch, dc_mw=0.8, licence_kind=LicenceKind.UNLICENSED, label="step800"
    )
    start800, _ = local_day_bounds(DAY, sys800.region.timezone)
    h10 = start800 + timedelta(hours=10)
    for unit, bad in (
        ("kWh", 123.4),
        ("kWh", 123.0004),
        ("MWh", 0.1234),
        ("kWh", "123." + "0" * 35 + "1"),
    ):
        en = post_change(sys800, p800, h10, unit=unit, energy=bad, lang="en")
        assert en.status_code == 400, (unit, bad, en.content)
        assert "Enter a whole number." in str(en.json())
        tr = post_change(sys800, p800, h10, unit=unit, energy=bad, lang="tr")
        assert tr.status_code == 400, (unit, bad, tr.content)
        assert "Tam say\u0131 girin." in str(tr.json())
    ok1 = post_change(sys800, p800, h10, unit="kWh", energy=123)
    assert ok1.status_code == 200, ok1.content
    assert ProductionObservation.objects.get(pk=ok1.json()["ids"][0]).energy_mwh == Decimal(
        "0.123000"
    )
    ok2 = post_change(sys800, p800, h10 + timedelta(hours=1), unit="kWh", energy=123.0)
    assert ok2.status_code == 200, ok2.content
    assert ProductionObservation.objects.get(pk=ok2.json()["ids"][0]).energy_mwh == Decimal(
        "0.123000"
    )
    neg_zero = post_change(sys800, p800, h10 + timedelta(hours=2), unit="kWh", energy=-0.0)
    assert neg_zero.status_code == 200, neg_zero.content
    zero_row = ProductionObservation.objects.get(pk=neg_zero.json()["ids"][0])
    assert zero_row.energy_mwh == Decimal("0.000000")
    assert not zero_row.energy_mwh.is_signed()

    sys30, p30 = _tiered_plant(
        monkeypatch, dc_mw=0.03, licence_kind=LicenceKind.UNLICENSED, label="step30"
    )
    start30, _ = local_day_bounds(DAY, sys30.region.timezone)
    h10_30 = start30 + timedelta(hours=10)
    for bad in (24.45, 1234.0004):
        en = post_change(sys30, p30, h10_30, unit="kWh", energy=bad, lang="en")
        assert en.status_code == 400, (bad, en.content)
        assert "Enter up to 1 decimal place." in str(en.json())
        tr = post_change(sys30, p30, h10_30, unit="kWh", energy=bad, lang="tr")
        assert tr.status_code == 400, (bad, tr.content)
        assert "En fazla 1 ondal\u0131k basamak girin." in str(tr.json())
    ok30 = post_change(sys30, p30, h10_30, unit="kWh", energy=24.4)
    assert ok30.status_code == 200, ok30.content
    assert ProductionObservation.objects.get(pk=ok30.json()["ids"][0]).energy_mwh == Decimal(
        "0.024400"
    )

    sys15, p15 = _tiered_plant(
        monkeypatch, dc_mw=15.0, licence_kind=LicenceKind.LICENSED, label="step15"
    )
    start15, _ = local_day_bounds(DAY, sys15.region.timezone)
    h10_15 = start15 + timedelta(hours=10)
    for bad in (1.2345, 1.2340004, "1.234" + "0" * 35 + "1"):
        en = post_change(sys15, p15, h10_15, unit="MWh", energy=bad, lang="en")
        assert en.status_code == 400, (bad, en.content)
        assert "Enter up to 3 decimal places." in str(en.json())
        tr = post_change(sys15, p15, h10_15, unit="MWh", energy=bad, lang="tr")
        assert tr.status_code == 400, (bad, tr.content)
        assert "En fazla 3 ondal\u0131k basamak girin." in str(tr.json())
    ok15 = post_change(sys15, p15, h10_15, unit="MWh", energy=1.234)
    assert ok15.status_code == 200, ok15.content
    assert ProductionObservation.objects.get(pk=ok15.json()["ids"][0]).energy_mwh == Decimal(
        "1.234000"
    )

    for huge in (1000000000, 999999999.9999995, "1e26", "1e1000"):
        en = post_change(
            sys15,
            p15,
            h10_15 + timedelta(hours=1),
            unit="MWh",
            energy=huge,
            lang="en",
            confirm_implausible=True,
        )
        assert en.status_code == 400, (huge, en.content)
        assert "This value is too large." in str(en.json())
        tr = post_change(
            sys15,
            p15,
            h10_15 + timedelta(hours=1),
            unit="MWh",
            energy=huge,
            lang="tr",
            confirm_implausible=True,
        )
        assert tr.status_code == 400, (huge, tr.content)
        assert "Bu değer çok büyük." in str(tr.json())


def test_hand_entry_exempts_untouched_stored_energy_and_preserves_replay_after_tier_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from pyracast.method_forecasts.capacity_save import save_capacity
    from pyracast.plants.capacity import Correct, capacity_rows
    from pyracast.plants.models import LicenceKind
    from tests.support.method_issues import capacity_of

    sys800, p800 = _tiered_plant(
        monkeypatch, dc_mw=0.8, licence_kind=LicenceKind.UNLICENSED, label="qual800"
    )
    start, _ = local_day_bounds(DAY, sys800.region.timezone)
    h10, h11, h12 = (start + timedelta(hours=h) for h in (10, 11, 12))
    day_text = DAY.isoformat()

    # Seed pre-meter (code_run == 0) imported reading at h12 before connecting EPİAŞ
    early_job = _upload_csv(
        sys800,
        p800,
        "Start,End,Actual (MWh),Status,Source\n"
        f"{day_text} 12:00,{day_text} 13:00,0.123456,valid,meter\n",
        "early_run0.csv",
    )
    assert early_job.status == "succeeded", early_job.review

    # Connect EPİAŞ (moves to code_run == 1) and record provider reading at h11
    conn = connect(p800, sys800.admin)
    p800.refresh_from_db()
    cfg = p800.current_configuration
    assert cfg is not None
    assert cfg.code_run > 0
    settlement(
        conn,
        cfg,
        DAY,
        source_kind="realtime_generation",
        hours=range(11, 12),
        by_hour=cast(Any, {11: "0.123456"}),
        identity={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
    )

    # Import a live manual head at h10 on the active code_run
    live_job = _upload_csv(
        sys800,
        p800,
        "Start,End,Actual (MWh),Status,Source\n"
        f"{day_text} 10:00,{day_text} 11:00,0.123456,valid,meter\n",
        "live_run1.csv",
    )
    assert live_job.status == "succeeded", live_job.review
    live_head = ProductionObservation.objects.get(
        plant=p800, starts_at=h10, code_run=cfg.code_run, is_current=True
    )

    client = Client()
    client.force_login(sys800.member)
    url = (
        f"/api/tenants/{sys800.tenant.pk}/regions/{sys800.region.pk}/"
        f"plants/{p800.pk}/production/changes/"
    )

    # Sub-Wh tail over live manual head must be refused
    tail = client.post(
        url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": (h10 + timedelta(hours=1)).isoformat(),
                    "expected_revision_id": live_head.pk,
                    "action": "set",
                    "energy": 0.1234564,
                    "quality": "curtailed",
                }
            ],
        },
        content_type="application/json",
    )
    assert tail.status_code == 400
    assert "Enter a whole number." in str(tail.json())

    # Quality-only edits on live manual head, provider reading, and code_run==0 reading
    for slot_start, rev_id, unit, energy in (
        (h10, live_head.pk, "MWh", 0.123456),
        (h11, None, "kWh", 123.456),
        (h12, None, "MWh", 0.123456),
    ):
        resp = client.post(
            url,
            {
                "configuration_id": cfg.pk,
                "unit": unit,
                "changes": [
                    {
                        "starts_at": slot_start.isoformat(),
                        "ends_at": (slot_start + timedelta(hours=1)).isoformat(),
                        "expected_revision_id": rev_id,
                        "action": "set",
                        "energy": energy,
                        "quality": "curtailed",
                    }
                ],
            },
            content_type="application/json",
        )
        assert resp.status_code == 200, (slot_start, resp.content)
        saved = ProductionObservation.objects.get(pk=resp.json()["ids"][0])
        assert saved.quality == "curtailed"
        assert saved.energy_mwh == Decimal("0.123456")

    # Replay & mixed-batch after capacity tier change (30 kW -> 800 kW)
    sys30, p30 = _tiered_plant(
        monkeypatch, dc_mw=0.03, licence_kind=LicenceKind.UNLICENSED, label="tier30"
    )
    start30, _ = local_day_bounds(DAY, sys30.region.timezone)
    h10_30 = start30 + timedelta(hours=10)
    h11_30 = start30 + timedelta(hours=11)
    cfg30 = p30.current_configuration
    assert cfg30 is not None
    c30 = Client()
    c30.force_login(sys30.member)
    url30 = (
        f"/api/tenants/{sys30.tenant.pk}/regions/{sys30.region.pk}/"
        f"plants/{p30.pk}/production/changes/"
    )
    first_change: dict[str, Any] = {
        "starts_at": h10_30.isoformat(),
        "ends_at": (h10_30 + timedelta(hours=1)).isoformat(),
        "expected_revision_id": None,
        "action": "set",
        "energy": 24.4,
    }
    first_payload: dict[str, Any] = {
        "configuration_id": cfg30.pk,
        "unit": "kWh",
        "changes": [first_change],
    }
    applied = c30.post(url30, first_payload, content_type="application/json")
    assert applied.status_code == 200, applied.content
    count_after = ProductionObservation.objects.filter(plant=p30).count()

    # Grow plant from 30 kW (1 decimal) to 800 kW (0 decimals)
    row0 = capacity_rows(capacity_of(p30))[0]
    save_capacity(
        Member(sys30.member),
        sys30.tenant.pk,
        sys30.region.pk,
        p30.pk,
        capacity_of(p30).revision,
        Correct(dc_replace(row0, dc_capacity_mw=0.8, inverter_capacity_mw=0.8)),
    )
    replayed = c30.post(url30, first_payload, content_type="application/json")
    assert replayed.status_code == 200, replayed.content
    assert replayed.json() == applied.json()
    assert ProductionObservation.objects.filter(plant=p30).count() == count_after

    mixed = c30.post(
        url30,
        {
            "configuration_id": cfg30.pk,
            "unit": "kWh",
            "changes": [
                first_change,
                {
                    "starts_at": h11_30.isoformat(),
                    "ends_at": (h11_30 + timedelta(hours=1)).isoformat(),
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": 12,
                },
            ],
        },
        content_type="application/json",
    )
    assert mixed.status_code == 409, mixed.content


def test_decimal_write_replay_equality_and_json_number_observation_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    system, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    day_text = DAY.isoformat()

    imported = _upload_csv(
        system,
        plant,
        "Start,End,Actual (MWh),Status,Source\n"
        f"{day_text} 10:00,{day_text} 11:00,0.0317925,valid,meter\n",
        "p4_import.csv",
    )
    assert imported.status == "succeeded", imported.review
    obs_imp = ProductionObservation.objects.get(plant=plant, starts_at=h10, is_current=True)
    assert isinstance(obs_imp.energy_mwh, Decimal)
    assert obs_imp.energy_mwh == Decimal("0.031793")

    client = Client()
    client.force_login(system.member)
    base = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/"
    )
    hand_change: dict[str, Any] = {
        "starts_at": h11.isoformat(),
        "ends_at": (h11 + timedelta(hours=1)).isoformat(),
        "expected_revision_id": None,
        "action": "set",
        "energy": 1.234,
    }
    hand_payload: dict[str, Any] = {
        "configuration_id": cfg.pk,
        "unit": "MWh",
        "changes": [hand_change],
    }
    first = client.post(base + "changes/", hand_payload, content_type="application/json")
    assert first.status_code == 200, first.content
    obs_hand = ProductionObservation.objects.get(pk=first.json()["ids"][0])
    assert isinstance(obs_hand.energy_mwh, Decimal)
    assert obs_hand.energy_mwh == Decimal("1.234000")

    same = client.post(
        base + "changes/",
        {
            **hand_payload,
            "changes": [{**hand_change, "expected_revision_id": obs_hand.pk}],
        },
        content_type="application/json",
    )
    assert same.status_code == 200
    assert same.json()["created"] == 0
    assert same.json()["existing"] == 1

    replay = client.post(base + "changes/", hand_payload, content_type="application/json")
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert ProductionObservation.objects.filter(plant=plant, starts_at=h11).count() == 1

    got = client.get(base, {"start_date": day_text, "end_date": day_text})
    assert got.status_code == 200
    for hour in (h10, h11):
        slot = next(
            row
            for row in got.json()["intervals"]
            if datetime.fromisoformat(row["starts_at"]) == hour
        )
        obs_energy = slot["observation"]["energy_mwh"]
        assert isinstance(obs_energy, int | float)
        assert not isinstance(obs_energy, bool)


def test_database_check_constraints_reject_negative_and_overflow_observation_energy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from django.db import DataError

    from pyracast.db import violated_constraint

    system, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, system.region.timezone)
    h10 = start + timedelta(hours=10)

    def create_raw(value: Decimal, offset: int) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO plants_productionobservation (
                    plant_id, configuration_id, code_run, measurement_basis,
                    starts_at, ends_at, energy_mwh, quality, source,
                    recorded_by_id, created_at, is_current, is_reverted
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'valid', 'meter', %s, %s, true, false)
                """,
                [
                    plant.pk,
                    cfg.pk,
                    cfg.code_run,
                    cfg.measurement_basis,
                    h10 + timedelta(hours=offset),
                    h10 + timedelta(hours=offset + 1),
                    value,
                    system.member.pk,
                    NOW,
                ],
            )

    with pytest.raises(IntegrityError) as neg_err, transaction.atomic():
        create_raw(Decimal("-0.000001"), 0)
    assert violated_constraint(neg_err.value) == "productionobservation_energy_mwh_chk"

    with pytest.raises((IntegrityError, DataError)), transaction.atomic():
        create_raw(Decimal("1000000000"), 1)

    create_raw(Decimal("0.000000"), 2)
    create_raw(Decimal("999999999.999999"), 3)
    saved = list(
        ProductionObservation.objects.filter(plant=plant)
        .order_by("starts_at")
        .values_list("energy_mwh", flat=True)
    )
    assert saved == [Decimal("0.000000"), Decimal("999999999.999999")]


def test_effective_energy_mwh_tiles_subintervals_and_guards_overflow() -> None:
    from datetime import UTC
    from zoneinfo import ZoneInfo

    from pyracast.plants.measurements import Measurement
    from pyracast.plants.production_changes import _effective_energy_mwh, normalize_observation

    start = datetime(2026, 6, 1, 7, tzinfo=UTC)
    mid = start + timedelta(minutes=30)
    end = start + timedelta(hours=1)
    zone = ZoneInfo("Europe/Istanbul")

    assert normalize_observation(
        ObservationInput(start, end, Decimal("31.7925"), "valid", " meter "),
        "kWh",
        zone,
        end + timedelta(hours=1),
    ) == (start, end, Decimal("0.0317925"), Decimal("0.031793"), "valid", "meter")
    with pytest.raises(ValidationError):
        normalize_observation(
            ObservationInput(start, end, Decimal("1"), "valid", "meter"),
            "Wh",
            zone,
            end + timedelta(hours=1),
        )
    with pytest.raises(ValidationError):
        normalize_observation(
            ObservationInput(start, end, Decimal("1"), "bogus", "meter"),
            "MWh",
            zone,
            end + timedelta(hours=1),
        )
    with pytest.raises(ValidationError):
        normalize_observation(
            ObservationInput(start, end, Decimal("1"), "valid", "   "),
            "MWh",
            zone,
            end + timedelta(hours=1),
        )

    def m(s: datetime, e: datetime, energy: float, quality: str = "valid") -> Measurement:
        return Measurement(s, e, energy, quality, "manual", 1, end)

    assert _effective_energy_mwh([m(start, end, 0.123456)], start, end) == Decimal("0.123456")
    assert _effective_energy_mwh([m(start, end, 0.123456, quality="invalid")], start, end) is None
    assert _effective_energy_mwh(
        [m(start, mid, 0.061728), m(mid, end, 0.061728)], start, end
    ) == Decimal("0.123456")
    assert _effective_energy_mwh([m(start, mid, 0.1)], start, end) is None
    assert (
        _effective_energy_mwh([m(start, mid, 0.1, quality="invalid"), m(mid, end, 0.1)], start, end)
        is None
    )
    assert (
        _effective_energy_mwh(
            [m(start, mid, 600_000_000.0), m(mid, end, 600_000_000.0)], start, end
        )
        is None
    )


@pytest.mark.parametrize(
    ("language", "duration_msg", "unfinished_msg", "alignment_msg"),
    [
        (
            "en",
            "Only whole 15-minute, half-hour or hourly intervals can be changed.",
            "Enter values only for intervals that have already ended.",
            "Start and end each value on the hour, half hour or quarter hour that fits its length.",
        ),
        (
            "tr",
            "Yaln\u0131zca tam 15 dakikal\u0131k, yar\u0131m saatlik veya saatlik aral\u0131klar "
            "değiştirilebilir.",
            "Yaln\u0131zca bitmiş aral\u0131klar için değer girin.",
            "Her değeri uzunluğuna uygun saat baş\u0131, buçuk veya çeyrek saatte "
            "başlat\u0131p bitirin.",
        ),
    ],
)
def test_interval_alignment_validates_bounds_against_each_intervals_own_duration(
    language: str, duration_msg: str, unfinished_msg: str, alignment_msg: str
) -> None:
    from datetime import UTC
    from zoneinfo import ZoneInfo

    from django.utils import translation

    from pyracast.plants.intervals import (
        EDITABLE_INTERVAL_MINUTES,
        aligned,
        validate_interval_bounds,
    )

    istanbul = ZoneInfo("Europe/Istanbul")
    berlin = ZoneInfo("Europe/Berlin")
    kolkata = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 11, 10, 12, tzinfo=UTC)

    assert EDITABLE_INTERVAL_MINUTES == (15, 30, 60)
    assert (
        aligned(
            datetime(2026, 11, 9, 8, 0, tzinfo=istanbul),
            datetime(2026, 11, 9, 8, 20, tzinfo=istanbul),
            istanbul,
            EDITABLE_INTERVAL_MINUTES,
        )
        is False
    )

    # Aligned 15m, 30m, 60m in Istanbul, DST transitions in Berlin, and UTC+5:30 in Kolkata.
    valid_cases = [
        (datetime(2026, 11, 9, 8, 0, tzinfo=istanbul), 15, istanbul),
        (datetime(2026, 11, 9, 8, 15, tzinfo=istanbul), 15, istanbul),
        (datetime(2026, 11, 9, 8, 30, tzinfo=istanbul), 15, istanbul),
        (datetime(2026, 11, 9, 8, 45, tzinfo=istanbul), 15, istanbul),
        (datetime(2026, 11, 9, 8, 0, tzinfo=istanbul), 30, istanbul),
        (datetime(2026, 11, 9, 8, 30, tzinfo=istanbul), 30, istanbul),
        (datetime(2026, 11, 9, 8, 0, tzinfo=istanbul), 60, istanbul),
        (datetime(2026, 3, 29, 0, 45, tzinfo=UTC), 15, berlin),
        (datetime(2026, 10, 25, 0, 45, tzinfo=UTC), 15, berlin),
        (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 60, berlin),
        (datetime(2026, 11, 9, 8, 0, tzinfo=kolkata), 60, kolkata),
        (datetime(2026, 11, 9, 8, 15, tzinfo=kolkata), 15, kolkata),
    ]
    for begin, minutes, zone in valid_cases:
        finish = begin + timedelta(minutes=minutes)
        assert aligned(begin, finish, zone, EDITABLE_INTERVAL_MINUTES) is True
        assert validate_interval_bounds(begin, finish, zone, now=now) == (
            begin.astimezone(UTC),
            finish.astimezone(UTC),
        )

    with translation.override(language):
        # Off-grid starts for each duration.
        off_grid = [
            (datetime(2026, 11, 9, 8, 15, tzinfo=istanbul), 60),
            (datetime(2026, 11, 9, 8, 30, tzinfo=istanbul), 60),
            (datetime(2026, 11, 9, 8, 15, tzinfo=istanbul), 30),
            (datetime(2026, 11, 9, 8, 5, tzinfo=istanbul), 15),
        ]
        for begin, minutes in off_grid:
            finish = begin + timedelta(minutes=minutes)
            assert aligned(begin, finish, istanbul, EDITABLE_INTERVAL_MINUTES) is False
            with pytest.raises(ValidationError) as err:
                validate_interval_bounds(begin, finish, istanbul, now=now)
            assert err.value.messages == [alignment_msg]

        # Unsupported durations (20m, 45m).
        for minutes in (20, 45):
            begin = datetime(2026, 11, 9, 8, 0, tzinfo=istanbul)
            with pytest.raises(ValidationError) as err:
                validate_interval_bounds(
                    begin, begin + timedelta(minutes=minutes), istanbul, now=now
                )
            assert err.value.messages == [duration_msg]

        # Unfinished intervals.
        for minutes in (15, 60):
            begin = now
            with pytest.raises(ValidationError) as err:
                validate_interval_bounds(
                    begin, begin + timedelta(minutes=minutes), istanbul, now=now
                )
            assert err.value.messages == [unfinished_msg]


def test_legacy_off_grid_hourly_observation_can_be_reverted_but_not_edited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="legacy-offgrid")
    cfg = _current_cfg(plant)
    start, _ = local_day_bounds(DAY, cfg.timezone)
    h08_30 = start + timedelta(hours=8, minutes=30)
    h09_30 = h08_30 + timedelta(hours=1)

    legacy = ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        code_run=cfg.code_run,
        measurement_basis=cfg.measurement_basis,
        starts_at=h08_30,
        ends_at=h09_30,
        energy_mwh=Decimal("1.500000"),
        quality="valid",
        source="operator",
        recorded_by=system.member,
    )

    # Setting a new value at 08:30-09:30 is refused by alignment.
    with pytest.raises(ValidationError, match="fits its length"):
        write(system, plant, [edit(h08_30, 2.0, minutes=60, revision_id=legacy.pk)])

    admin_hist = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    admin_row = next(
        row
        for row in admin_hist["intervals"]
        if row["starts_at"] == h08_30 and row["ends_at"] == h09_30
    )
    assert admin_row["can_edit"] is False
    assert admin_row["edit_unavailable_reason"] == "unsupported_interval"
    assert admin_row["can_revert"] is True
    assert admin_row["revert_effective"] is not None

    from pyracast.accounts.authorization import Authority

    viewer_authority = Authority(
        tenant_id=system.tenant.pk,
        user=system.member,
        administrator=False,
        membership=None,
    )
    viewer_hist = production_history(
        plant,
        start_date=DAY,
        end_date=DAY,
        native_intervals=True,
        authority=viewer_authority,
    )
    viewer_row = next(
        row
        for row in viewer_hist["intervals"]
        if row["starts_at"] == h08_30 and row["ends_at"] == h09_30
    )
    assert viewer_row["can_propose"] is False
    assert viewer_row["proposal_unavailable_reason"] == "unsupported_interval"
    assert viewer_row["can_propose_revert"] is True
    assert viewer_row["revert_effective"] is not None

    reverted = write(
        system,
        plant,
        [
            edit(
                h08_30,
                revision_id=legacy.pk,
                action="revert",
                minutes=60,
                expected_revert_token=admin_row["revert_effective"]["token"],
            )
        ],
    )
    assert reverted["created"] == 1
    assert ProductionObservation.objects.get(pk=reverted["ids"][0]).is_reverted is True


def test_revert_past_midnight_is_refused_with_midnight_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.utils import translation

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="revert-midnight")
    cfg = _current_cfg(plant)
    start, _ = local_day_bounds(DAY, cfg.timezone)
    h23_30 = start + timedelta(hours=23, minutes=30)

    for lang, expected in (
        ("en", "A value cannot run past midnight in plant time."),
        ("tr", "Bir değer santral saatine göre gece yar\u0131s\u0131n\u0131 aşamaz."),
    ):
        with translation.override(lang), pytest.raises(ValidationError) as err:
            write(system, plant, [edit(h23_30, action="revert", minutes=60)])
        assert err.value.messages == [expected]


def test_quarter_hour_coverage_rule_enforces_whole_hour_over_provider_and_earlier_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.utils import translation

    from pyracast.errors import DomainError

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="quarter-coverage")
    start, _ = local_day_bounds(DAY, system.region.timezone)
    q = timedelta(minutes=15)
    h08 = start + timedelta(hours=8)
    h09 = start + timedelta(hours=9)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    h12 = start + timedelta(hours=12)
    h13 = start + timedelta(hours=13)
    h15 = start + timedelta(hours=15)

    # Pre-meter run-0 entries:
    # - h08: 4 quarters
    # - h10: 60m hour
    # - h11: 4 quarters (to test 60m active-run masking over run0 quarters)
    # - h12: Q2 only (to test Case 3c revert restoring run0 Q2 underneath)
    write(
        system,
        plant,
        [
            *(edit(h08 + i * q, 0.25, minutes=15) for i in range(4)),
            edit(h10, 2.0, minutes=60),
            *(edit(h11 + i * q, 0.30, minutes=15) for i in range(4)),
            edit(h12 + q, 0.40, minutes=15),
        ],
    )

    # Connect meter -> code_run = 1. Provider has hourly readings on h08..h14 (not h15).
    conn = connect(plant, system.admin)
    record_settlement_identity(conn, 77)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    assert cfg.code_run == 1
    readings = hourly_readings(
        ["3.0" if 8 <= hr <= 14 else None for hr in range(24)],
        DAY,
    )
    job = EpiasCollectionJob.objects.create(
        plant=plant,
        connection=conn,
        configuration=cfg,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant={"id": conn.settlement_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=job,
        connection=conn,
        configuration=cfg,
        attempt=1,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant=job.provider_plant,
        raw_payload={"items": []},
        readings=readings,
        content_sha256="c" * 64,
        collected_at=NOW,
        available_at=NOW,
    )

    # Case 1a: Edit 1Q over 4 run-0 quarters (with 60m provider underneath) is allowed.
    q8_edit = write(system, plant, [edit(h08 + q, 0.50, minutes=15)])
    assert q8_edit["created"] == 1

    # Case 2a: Set 1Q over 60m provider (h09) is refused with exact EN/TR 4-quarter message.
    for lang, expected in (
        ("en", "Change all four quarters of this hour together."),
        ("tr", "Bu saatin dört çeyreğini birlikte değiştirin."),
    ):
        with translation.override(lang), pytest.raises(DomainError) as err:
            write(system, plant, [edit(h09, 0.5, minutes=15)])
        assert err.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
        assert err.value.messages == [expected]

    # Case 2b: Set 1Q over 60m run-0 (h10) is refused.
    with pytest.raises(DomainError) as err_r0:
        write(system, plant, [edit(h10, 0.5, minutes=15)])
    assert err_r0.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE

    # Case 2c: Set all 4Q together over 60m provider (h09) and 60m run-0 (h10) succeeds.
    h09_ids = write(system, plant, [edit(h09 + i * q, 0.5, minutes=15) for i in range(4)])["ids"]
    h10_ids = write(system, plant, [edit(h10 + i * q, 0.6, minutes=15) for i in range(4)])["ids"]
    assert len(h09_ids) == 4
    assert len(h10_ids) == 4

    # Case 1a (active-run): Edit 1Q over 4 active-run quarters succeeds.
    h09_q1_v2 = write(system, plant, [edit(h09 + q, 0.75, minutes=15, revision_id=h09_ids[1])])[
        "ids"
    ][0]
    assert h09_q1_v2 != h09_ids[1]

    # Case 4a [Guard]: 60m over live same-run quarters is refused with OVERLAPPING.
    with pytest.raises(ValidationError, match="overlap in time"):
        write(system, plant, [edit(h09, 2.5, minutes=60)])

    # Case 4b: 60m over run-0 quarters (h11) is allowed.
    h11_over_r0 = write(system, plant, [edit(h11, 2.4, minutes=60)])
    assert h11_over_r0["created"] == 1

    # Case 3b: Revert 1 of 4 active-run quarters over 60m provider (h09)
    # or 60m run-0 (h10) is refused.
    with pytest.raises(DomainError) as err_rev_p:
        write(
            system,
            plant,
            [
                edit(
                    h09,
                    revision_id=h09_ids[0],
                    action="revert",
                    minutes=15,
                    expected_revert_token=revert_token(plant, h09, minutes=15),
                )
            ],
        )
    assert err_rev_p.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE

    with pytest.raises(DomainError) as err_rev_r0:
        write(
            system,
            plant,
            [
                edit(
                    h10,
                    revision_id=h10_ids[0],
                    action="revert",
                    minutes=15,
                    expected_revert_token=revert_token(plant, h10, minutes=15),
                )
            ],
        )
    assert err_rev_r0.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE

    # Case 3d: Revert all 4 active-run quarters together over 60m provider (h09) succeeds.
    from pyracast.plants.production_changes import ProductionChange, preview_production_changes

    h09_revs = [h09_ids[0], h09_q1_v2, h09_ids[2], h09_ids[3]]
    preview_h09 = preview_production_changes(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[
            ProductionChange(h09 + i * q, h09 + (i + 1) * q, h09_revs[i], "revert")
            for i in range(4)
        ],
    )
    tokens_h09 = [row["revert_effective"]["token"] for row in preview_h09["changes"]]
    reverted_h09 = write(
        system,
        plant,
        [
            edit(
                h09 + i * q,
                revision_id=h09_revs[i],
                action="revert",
                minutes=15,
                expected_revert_token=tokens_h09[i],
            )
            for i in range(4)
        ],
    )
    assert reverted_h09["created"] == 4

    # Case 3c: Revert 1 of 4 active-run quarters when run-0 Q2 exists underneath
    # over 60m provider (h12) succeeds.
    h12_ids = write(system, plant, [edit(h12 + i * q, 0.5, minutes=15) for i in range(4)])["ids"]
    reverted_q2 = write(
        system,
        plant,
        [
            edit(
                h12 + q,
                revision_id=h12_ids[1],
                action="revert",
                minutes=15,
                expected_revert_token=revert_token(plant, h12 + q, minutes=15),
            )
        ],
    )
    assert reverted_q2["created"] == 1

    # Case 3a & 1b: No provider / no run-0 (h15): revert 1 of 4 quarters leaves a gap;
    # setting 1Q fills the gap.
    h15_ids = write(system, plant, [edit(h15 + i * q, 0.5, minutes=15) for i in range(4)])["ids"]
    rev_h15 = write(
        system,
        plant,
        [
            edit(
                h15 + q,
                revision_id=h15_ids[1],
                action="revert",
                minutes=15,
                expected_revert_token=revert_token(plant, h15 + q, minutes=15),
            )
        ],
    )["ids"][0]
    refilled_h15 = write(system, plant, [edit(h15 + q, 0.6, minutes=15, revision_id=rev_h15)])
    assert refilled_h15["created"] == 1

    # Case 6: Partial 30m set and revert over 60m provider (h13) refused with
    # exact 2-half EN/TR wording.
    for lang, expected in (
        ("en", "Change both halves of this hour together."),
        ("tr", "Bu saatin iki yar\u0131s\u0131n\u0131 birlikte değiştirin."),
    ):
        with translation.override(lang), pytest.raises(DomainError) as err_half:
            write(system, plant, [edit(h13, 1.0, minutes=30)])
        assert err_half.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
        assert err_half.value.messages == [expected]

    h13_ids = write(
        system, plant, [edit(h13, 1.0, minutes=30), edit(h13 + 2 * q, 1.0, minutes=30)]
    )["ids"]
    with pytest.raises(DomainError) as err_half_rev:
        write(
            system,
            plant,
            [
                edit(
                    h13,
                    revision_id=h13_ids[0],
                    action="revert",
                    minutes=30,
                    expected_revert_token=revert_token(plant, h13, minutes=30),
                )
            ],
        )
    assert err_half_rev.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
    assert err_half_rev.value.messages == ["Change both halves of this hour together."]

    # Case 7 [Guard]: No-op / idempotent replay passes.
    replay = write(system, plant, [edit(h13, 1.0, minutes=30, revision_id=h13_ids[0])])
    assert replay["created"] == 0
    assert replay["existing"] == 1


def test_non_integer_hour_timezone_uses_local_hour_for_coverage_and_revert_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.errors import DomainError
    from pyracast.plants.production_changes import ProductionChange, batch_revert_outcomes

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_provider_plant(monkeypatch, label="kolkata-tz")
    system.region.timezone = "Asia/Kolkata"
    system.binding.save(update_fields=("timezone",))
    PlantConfiguration.objects.filter(plant=plant).update(timezone="Asia/Kolkata")
    plant.refresh_from_db()

    start, _ = local_day_bounds(DAY, "Asia/Kolkata")
    h08 = start + timedelta(hours=8)  # 02:30 UTC (half-hour UTC offset!)
    q = timedelta(minutes=15)

    # Pre-meter 60m entry at 08:00-09:00 IST (02:30-03:30 UTC).
    write(system, plant, [edit(h08, 2.0, minutes=60)])
    connect(plant, system.admin)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    assert cfg.code_run == 1

    # Single quarter at 08:15-08:30 IST must be refused against 08:00-09:00 IST run-0 entry.
    with pytest.raises(DomainError) as err:
        write(system, plant, [edit(h08 + q, 0.5, minutes=15)])
    assert err.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE

    # All four quarters of 08:00-09:00 IST succeed, and batch_revert_outcomes finds
    # the 08:00-09:00 IST run-0 row.
    ids = write(system, plant, [edit(h08 + i * q, 0.5, minutes=15) for i in range(4)])["ids"]
    prepared = prepare_production_changes(
        cfg,
        "MWh",
        [ProductionChange(h08 + i * q, h08 + (i + 1) * q, ids[i], "revert") for i in range(4)],
    )
    outcomes = batch_revert_outcomes(cfg, prepared)
    assert len(outcomes) == 4
    for i in range(4):
        restored = outcomes[(h08 + i * q, h08 + (i + 1) * q)]["intervals"]
        assert [(item["starts_at"], item["ends_at"], item["energy_mwh"]) for item in restored] == [
            (h08, h08 + timedelta(hours=1), 2.0)
        ]


def test_import_classify_and_manual_projection_agree_on_coverage_violations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.production_changes import (
        ProductionChange,
        _coverage_violations,
        _project_manual_state,
    )
    from pyracast.plants.production_import_analysis import Reading
    from pyracast.plants.production_import_reader import Record
    from pyracast.plants.production_import_writes import _classify_projection, chunks

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="proj-parity")
    start, _ = local_day_bounds(DAY, system.region.timezone)
    h08 = start + timedelta(hours=8)
    h08_30 = h08 + timedelta(minutes=30)
    h09 = start + timedelta(hours=9)
    h09_30 = h09 + timedelta(minutes=30)
    h10 = start + timedelta(hours=10)

    # Seed 60m run-0 at h09-h10.
    write(system, plant, [edit(h09, 2.0, minutes=60)])
    conn = connect(plant, system.admin)
    record_settlement_identity(conn, 77)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    settlement(
        conn,
        cfg,
        DAY,
        source_kind="settlement_injection",
        value=3,
        identity={"id": conn.settlement_plant_id, "eic": conn.eic, "name": conn.name},
    )
    # Seed legacy partial halves: 08:00-08:30 (over provider) and 09:00-09:30 (over run-0).
    for slot in (h08, h09):
        ProductionObservation.objects.create(
            plant=plant,
            configuration=cfg,
            code_run=cfg.code_run,
            measurement_basis=cfg.measurement_basis,
            starts_at=slot,
            ends_at=slot + timedelta(minutes=30),
            energy_mwh=Decimal("1.000000"),
            quality="valid",
            source="operator",
            recorded_by=system.member,
        )

    def reading(begin: datetime, energy: str) -> Reading:
        return Reading(
            Record("", 2, ()),
            begin.isoformat(),
            energy,
            begin,
            begin + timedelta(minutes=30),
            DAY,
            Decimal(energy),
            "valid",
            "meter",
        )

    run = ProductionImportJob(code_run=cfg.code_run, measurement_basis=cfg.measurement_basis)
    for rows in (
        [reading(h08, "1.500000"), reading(h09, "1.500000")],
        [
            reading(h08, "1.500000"),
            reading(h08_30, "1.500000"),
            reading(h09, "1.500000"),
            reading(h09_30, "1.500000"),
        ],
    ):
        (chunk,) = chunks(rows)
        selected = select_production_measurements(plant, cfg, h08, h10, NOW)
        c_touched, c_run0, c_active, c_manual = _classify_projection(
            run, selected, chunk, blocked=set(), now=NOW
        )
        c_violations = _coverage_violations(
            c_touched,
            c_run0,
            selected.selection.providers,
            c_active,
            c_manual,
        )
        prepared = prepare_production_changes(
            cfg,
            "MWh",
            [
                ProductionChange(
                    r.starts_at, r.ends_at, None, "set", r.energy_mwh, r.quality, r.source
                )
                for r in rows
            ],
            capture_revisions=True,
            allow_replay=False,
            check_coverage=False,
        )
        p_active, p_run0, p_manual = _project_manual_state(cfg, h08, h10, NOW, prepared)
        p_violations = _coverage_violations(
            sorted((r.starts_at, r.ends_at) for r in prepared if r.writes),
            p_run0,
            selected.selection.providers,
            sorted((r.starts_at, r.ends_at) for r in p_active),
            sorted((r.starts_at, r.ends_at) for r in p_manual),
        )
        assert [(v[0].starts_at, v[0].ends_at) for v in c_violations] == [
            (v[0].starts_at, v[0].ends_at) for v in p_violations
        ]


def test_production_endpoints_parse_raw_json_decimals_strictly_and_refuse_extreme_exponents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import LicenceKind

    sys800, p800 = _tiered_plant(
        monkeypatch, dc_mw=0.8, licence_kind=LicenceKind.UNLICENSED, label="raw800"
    )
    cfg = p800.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, sys800.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)

    client = Client()
    client.force_login(sys800.member)
    commit_url = (
        f"/api/tenants/{sys800.tenant.pk}/regions/{sys800.region.pk}/"
        f"plants/{p800.pk}/production/changes/"
    )
    preview_url = f"{commit_url}preview/"

    def raw_body(slot: datetime, unit: str, energy_token: str) -> str:
        return (
            "{"
            f'"configuration_id": {cfg.pk}, '
            f'"unit": "{unit}", '
            '"changes": [{'
            f'"starts_at": "{slot.isoformat()}", '
            f'"ends_at": "{(slot + timedelta(hours=1)).isoformat()}", '
            '"expected_revision_id": null, '
            '"action": "set", '
            f'"energy": {energy_token}'
            "}]"
            "}"
        )

    for bad_token in ("123.000000000000001", "1.2300000000000001e2"):
        refused = client.post(
            commit_url, raw_body(h10, "kWh", bad_token), content_type="application/json"
        )
        assert refused.status_code == 400, (bad_token, refused.content)
        assert "Enter a whole number." in str(refused.json())

    accepted_exp = client.post(
        commit_url, raw_body(h10, "kWh", "1.23e2"), content_type="application/json"
    )
    assert accepted_exp.status_code == 200, accepted_exp.content
    assert ProductionObservation.objects.get(pk=accepted_exp.json()["ids"][0]).energy_mwh == (
        Decimal("0.123000")
    )

    baseline = client.post("/api/session/language/", "{", content_type="application/json")
    assert baseline.status_code == 400
    assert baseline.json() == {
        "code": "bad_request",
        "message": "Something went wrong. Try again.",
    }

    for endpoint in (commit_url, preview_url):
        huge = client.post(
            endpoint, raw_body(h11, "MWh", "1e1000000"), content_type="application/json"
        )
        assert huge.status_code == 400, (endpoint, huge.content)
        assert "This value is too large." in str(huge.json())

        for payload in (
            '{"configuration_id": ',
            raw_body(h11, "MWh", "1e99999999999999999999"),
            raw_body(h11, "MWh", "NaN"),
            raw_body(h11, "MWh", "Infinity"),
        ):
            invalid = client.post(endpoint, payload, content_type="application/json")
            assert invalid.status_code == baseline.status_code == 400, (
                endpoint,
                payload,
                invalid.content,
            )
            assert invalid.json() == baseline.json()
            text = invalid.content.decode("utf-8")
            for leaked in (
                "line ",
                "column ",
                "char ",
                "configuration_id",
                "NaN",
                "Infinity",
                "1e99999999999999999999",
                "JSONDecodeError",
                "InvalidOperation",
                "DecimalException",
                "ValueError",
                "ParseError",
                "Malformed JSON",
            ):
                assert leaked not in text, (endpoint, payload, leaked, text)

    # Preview uses exact decimal parsing: 999999999.99999949 rounds to 999999999.999999 (< 1e9),
    # whereas float decoding rounds it up to 999999999.9999995 -> 1e9 overflow.
    preview_ok = client.post(
        preview_url, raw_body(h11, "MWh", "999999999.99999949"), content_type="application/json"
    )
    assert preview_ok.status_code == 200, preview_ok.content


def test_invalid_earlier_run_single_row_never_earns_off_step_exemption_on_direct_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import LicenceKind

    sys800, p800 = _tiered_plant(
        monkeypatch, dc_mw=0.8, licence_kind=LicenceKind.UNLICENSED, label="invrun0"
    )
    start, _ = local_day_bounds(DAY, sys800.region.timezone)
    h12 = start + timedelta(hours=12)
    day_text = DAY.isoformat()

    early_job = _upload_csv(
        sys800,
        p800,
        "Start,End,Actual (MWh),Status,Source\n"
        f"{day_text} 12:00,{day_text} 13:00,0.123456,invalid,meter\n",
        "invalid_run0.csv",
    )
    assert early_job.status == "succeeded", early_job.review

    connect(p800, sys800.admin)
    p800.refresh_from_db()
    cfg = p800.current_configuration
    assert cfg is not None
    assert cfg.code_run > 0

    client = Client()
    client.force_login(sys800.member)
    url = (
        f"/api/tenants/{sys800.tenant.pk}/regions/{sys800.region.pk}/"
        f"plants/{p800.pk}/production/changes/"
    )
    refused = client.post(
        url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h12.isoformat(),
                    "ends_at": (h12 + timedelta(hours=1)).isoformat(),
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": 0.123456,
                    "quality": "curtailed",
                }
            ],
        },
        content_type="application/json",
    )
    assert refused.status_code == 400, refused.content
    assert "Enter a whole number." in str(refused.json())


def test_three_entered_quarters_with_gap_over_provider_hour_can_be_previewed_and_removed_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.errors import DomainError
    from pyracast.plants.production_changes import ProductionChange, preview_production_changes

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch, label="gap-group-revert")
    start, _ = local_day_bounds(DAY, system.region.timezone)
    q = timedelta(minutes=15)
    h08 = start + timedelta(hours=8)

    # Connect meter first so entries belong to active code_run=1 before provider readings arrive.
    conn = connect(plant, system.admin)
    record_settlement_identity(conn, 77)
    plant.refresh_from_db()
    cfg = _current_cfg(plant)
    assert cfg.code_run == 1

    # Enter three quarters (leaving Q4 as a gap) while no provider reading exists yet.
    ids = write(system, plant, [edit(h08 + i * q, 0.3, minutes=15) for i in range(3)])["ids"]
    assert len(ids) == 3

    # Provider reading for h08 arrives later.
    settlement(
        conn,
        cfg,
        DAY,
        source_kind="settlement_injection",
        value=2,
        identity={"id": conn.settlement_plant_id, "eic": conn.eic, "name": conn.name},
    )

    # Removing a single quarter is refused by the coverage rule.
    with pytest.raises(DomainError) as err:
        write(
            system,
            plant,
            [
                edit(
                    h08,
                    revision_id=ids[0],
                    action="revert",
                    minutes=15,
                    expected_revert_token=revert_token(plant, h08, minutes=15),
                )
            ],
        )
    assert err.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE

    # Previewing removal of all 3 entered quarters together returns the restored provider hour
    # and 3 tokens; removing all 3 restores the 60m provider reading as effective.
    preview = preview_production_changes(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[
            ProductionChange(h08 + i * q, h08 + (i + 1) * q, ids[i], "revert") for i in range(3)
        ],
    )
    assert len(preview["changes"]) == 3
    for row in preview["changes"]:
        restored = row["revert_effective"]["intervals"]
        assert [(item["starts_at"], item["ends_at"], item["energy_mwh"]) for item in restored] == [
            (h08, h08 + timedelta(hours=1), 2.0)
        ]
    tokens = [row["revert_effective"]["token"] for row in preview["changes"]]
    removed = write(
        system,
        plant,
        [
            edit(
                h08 + i * q,
                revision_id=ids[i],
                action="revert",
                minutes=15,
                expected_revert_token=tokens[i],
            )
            for i in range(3)
        ],
    )
    assert removed["created"] == 3
    after = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    h08_rows = [
        row for row in after["intervals"] if h08 <= row["starts_at"] < h08 + timedelta(hours=1)
    ]
    assert len(h08_rows) == 1
    assert h08_rows[0]["ends_at"] == h08 + timedelta(hours=1)
    assert h08_rows[0]["effective"]["source_kind"] == "settlement_injection"
    assert h08_rows[0]["effective"]["energy_mwh"] == 2.0


def test_only_hours_a_plant_stood_still_or_may_have_are_shown_as_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = _current_cfg(plant)
    acquisition((config, provider(system, plant)), values=["1"] * 24)
    start, end = local_day_bounds(DAY, system.region.timezone)
    hour = timedelta(hours=1)
    corrected, stopped, unknown = (start + n * hour for n in (8, 11, 14))
    correction = write(system, plant, [edit(corrected, 2)])["ids"][0]
    incident(system, plant, start, end, effect="reduced_capacity", available_dc_mw=1)
    incident(system, plant, stopped, stopped + hour)
    incident(system, plant, unknown, unknown + hour, effect="unknown")

    history = production_history(plant, start_date=DAY, end_date=DAY)
    shown = [
        row["starts_at"] for row in history["intervals"] if row["effective"]["quality"] == "outage"
    ]
    assert shown == [stopped, unknown]

    # Every other reader still sees the partial loss.
    read, _ = select_measurements(config, start, end, NOW)
    selected = select_production_measurements(plant, config, start, end, NOW).selection.effective
    for rows in (read, selected):
        assert [row.quality for row in rows] == ["outage"] * 24

    # The outcome shown for a removal is the one its save is checked against.
    write(
        system,
        plant,
        [
            edit(
                corrected,
                revision_id=correction,
                action="revert",
                expected_revert_token=revert_token(plant, corrected),
            )
        ],
    )
