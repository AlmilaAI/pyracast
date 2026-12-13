import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from threading import Barrier
from typing import Any
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Tenant
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import (
    Plant,
    PlantEvent,
    PlantEventAction,
    ProductionObservation,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production import production_history
from pyracast.regions.models import Region
from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout
from tests.support.domain import System, declared_start
from tests.support.errors import raises_code
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, write
from tests.support.provisional_measurements import DAY

pytestmark = pytest.mark.django_db(transaction=True)


def production_url(system: System, plant: Plant) -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/"
    )


def admin(system: System) -> Client:
    client = Client()
    client.force_login(system.member)
    return client


def change(start: datetime, energy: float, revision: int | None, **extra: Any) -> dict[str, Any]:
    return {
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(hours=1)).isoformat(),
        "expected_revision_id": revision,
        "action": "set",
        "energy": energy,
        "source": "meter",
        **extra,
    }


def events(plant: Plant) -> list[dict[str, Any]]:
    return list(
        PlantEvent.objects.filter(plant=plant, action=PlantEventAction.PRODUCTION_CHANGED)
        .order_by("pk")
        .values_list("details", flat=True)
    )


def test_replayed_production_change_answers_exactly_as_the_first_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    client = admin(system)
    url = production_url(system, plant) + "changes/"
    payload = {
        "configuration_id": plant.current_configuration_id,
        "unit": "MWh",
        "changes": [change(start, 2, None)],
    }
    first = client.post(url, payload, content_type="application/json")
    replay = client.post(url, payload, content_type="application/json")
    assert first.status_code == replay.status_code == 200, replay.content
    assert replay.json() == first.json()
    assert first.json()["created"] == 1
    head = first.json()["ids"][0]
    history = client.get(
        production_url(system, plant),
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"},
    )
    assert history.status_code == 200
    token = history.json()["intervals"][0]["revert_effective"]["token"]
    revert = {
        "configuration_id": plant.current_configuration_id,
        "unit": "MWh",
        "changes": [
            {
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat(),
                "expected_revision_id": head,
                "action": "revert",
                "expected_revert_token": token,
            }
        ],
    }
    reverted = client.post(url, revert, content_type="application/json")
    replayed_revert = client.post(url, revert, content_type="application/json")
    assert reverted.status_code == replayed_revert.status_code == 200, replayed_revert.content
    assert replayed_revert.json() == reverted.json()
    assert ProductionObservation.objects.filter(plant=plant).count() == 2
    assert len(events(plant)) == 2
    different = client.post(
        url,
        payload | {"changes": [change(start, 3, None)]},
        content_type="application/json",
    )
    assert different.status_code == 409
    assert different.json()["code"] == "production_revision_changed"


def test_batch_mixing_an_applied_change_with_a_new_one_is_a_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    write(system, plant, [edit(start, 2)])
    with raises_code("production_revision_changed"):
        write(system, plant, [edit(start, 2), edit(start + timedelta(hours=1), 5)])
    assert ProductionObservation.objects.filter(plant=plant).count() == 1
    assert len(events(plant)) == 1


def test_concurrent_identical_replays_store_one_revision_and_answer_alike(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    barrier = Barrier(2)

    def replay() -> Any:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return write(system, plant, [edit(start, 3, revision_id=first)])
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = [future.result(timeout=20) for future in [pool.submit(replay) for _ in "ab"]]
    assert answers[0] == answers[1]
    assert answers[0]["created"] == 1
    assert ProductionObservation.objects.filter(plant=plant).count() == 2
    assert len(events(plant)) == 2


@pytest.mark.parametrize("model", [Tenant, Region, Plant])
def test_production_preview_does_not_wait_for_row_locks_held_elsewhere(
    monkeypatch: pytest.MonkeyPatch, model: type[Tenant] | type[Region] | type[Plant]
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    client = admin(system)
    pk = {Tenant: system.tenant.pk, Region: system.region.pk, Plant: plant.pk}[model]
    body = {
        "configuration_id": plant.current_configuration_id,
        "unit": "MWh",
        "observations": [
            {
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat(),
                "energy": 2,
                "source": "csv",
            }
        ],
    }
    with row_locked_elsewhere(model, pk), short_lock_timeout():
        response = client.post(
            production_url(system, plant) + "preview/", body, content_type="application/json"
        )
    assert response.status_code == 200, response.content
    assert response.json()["changes"][0]["expected_revision_id"] is None


def test_month_of_half_hours_commits_with_a_bounded_statement_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    first, _ = local_day_bounds(date(2026, 10, 8), system.binding.timezone)
    _, last = local_day_bounds(date(2026, 11, 7), system.binding.timezone)
    rows = []
    cursor = first
    while cursor < last:
        rows.append(edit(cursor, 0.5, minutes=30))
        cursor += timedelta(minutes=30)
    assert len(rows) == 1488
    with transaction.atomic(), CaptureQueriesContext(connection) as queries:
        result = write(system, plant, rows)
    assert result["created"] == 1488
    assert len(queries) <= 30
    assert ProductionObservation.objects.filter(plant=plant, is_current=True).count() == 1488


def test_production_change_event_records_origin_counts_and_file_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    kept = write(system, plant, [edit(start, 2)])["ids"][0]
    client = admin(system)
    response = client.post(
        production_url(system, plant) + "changes/",
        {
            "configuration_id": plant.current_configuration_id,
            "unit": "MWh",
            "origin": "csv_import",
            "file_name": "meter.csv",
            "file_sha256": "a" * 64,
            "import_key": str(uuid4()),
            "changes": [
                change(start, 2, kept),
                change(start + timedelta(hours=1), 4, None),
            ],
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    created = response.json()["ids"][1]
    assert events(plant)[-1] == {
        "origin": "csv_import",
        "configuration_id": plant.current_configuration_id,
        "created_ids": [created],
        "unchanged": 1,
        "file_name": "meter.csv",
        "file_sha256": "a" * 64,
    }
    assert events(plant)[0]["origin"] == "editor"


def test_energy_above_plant_capacity_needs_confirmation_and_is_previewed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    client = admin(system)
    base = production_url(system, plant)
    preview = client.post(
        base + "preview/",
        {
            "configuration_id": plant.current_configuration_id,
            "unit": "MWh",
            "observations": [
                {
                    "starts_at": start.isoformat(),
                    "ends_at": (start + timedelta(hours=1)).isoformat(),
                    "energy": 4200,
                    "source": "csv",
                },
                {
                    "starts_at": (start + timedelta(hours=1)).isoformat(),
                    "ends_at": (start + timedelta(hours=2)).isoformat(),
                    "energy": 110,
                    "source": "csv",
                },
            ],
        },
        content_type="application/json",
    )
    assert preview.status_code == 200, preview.content
    assert preview.json()["warnings"] == [
        {
            "code": "energy_exceeds_capacity",
            "starts_at": start.isoformat().replace("+00:00", "Z"),
            "ends_at": (start + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        }
    ]
    payload = {
        "configuration_id": plant.current_configuration_id,
        "unit": "MWh",
        "changes": [change(start, 4200, None)],
    }
    refused = client.post(base + "changes/", payload, content_type="application/json")
    assert refused.status_code == 400, refused.content
    assert refused.json()["code"] == "production_implausible"
    assert not ProductionObservation.objects.exists()
    confirmed = client.post(
        base + "changes/", payload | {"confirm_implausible": True}, content_type="application/json"
    )
    assert confirmed.status_code == 200, confirmed.content
    plausible = write(system, plant, [edit(start + timedelta(hours=1), 110)])
    assert plausible["created"] == 1
    with raises_code("production_implausible"):
        write(system, plant, [edit(start + timedelta(hours=2), 63, minutes=30)])


def test_earlier_configuration_correction_stays_visible_without_entering_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    declared = plant.current_configuration
    assert declared is not None
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    saved = write(system, plant, [edit(start, 2)])["ids"][0]
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="New",
        ),
    )
    plant.refresh_from_db()
    for native in (True, False):
        result = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=native)
        row = result["intervals"][0]
        assert row["effective"]["energy_mwh"] == 2
        assert row["edit_unavailable_reason"] is None
        assert row["other_basis_observations"] == []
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
    for native in (True, False):
        result = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=native)
        row = result["intervals"][0]
        assert row["effective"] is None
        assert row["edit_unavailable_reason"] is None
        [earlier] = row["other_basis_observations"]
        assert earlier["id"] == saved
        assert earlier["configuration_id"] == declared.pk
        assert earlier["measurement_basis"] == "net_export"
        assert earlier["energy_mwh"] == 2
        assert result["days"][0]["total_mwh"] is None
    client = admin(system)
    response = client.get(
        production_url(system, plant),
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"},
    )
    [earlier] = response.json()["intervals"][0]["other_basis_observations"]
    assert earlier["id"] == saved


def test_production_history_payload_holds_only_declared_fields_within_a_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    write(system, plant, [edit(start, 2)])
    client = admin(system)
    response = client.get(
        production_url(system, plant),
        {
            "start_date": (DAY - timedelta(days=30)).isoformat(),
            "end_date": DAY.isoformat(),
            "resolution_minutes": "30",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert {"observations", "revisions"}.isdisjoint(body)
    assert len(body["intervals"]) == 31 * 48
    assert {
        "reference_available",
        "can_enter",
        "unavailable_reason",
        "provider_original",
    }.isdisjoint(body["intervals"][0])
    assert len(json.dumps(body)) <= 1_100_000


def test_database_enforces_basis_scoped_keys_concurrent_dual_basis_and_import_fk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid4

    from django.db import IntegrityError
    from psycopg.errors import CheckViolation, ExclusionViolation, ForeignKeyViolation

    from pyracast.plants.models import MeasurementBasis, ProductionImport
    from tests.support.trash_operations import sibling_plant

    system, plant = make_plant(monkeypatch)
    other_plant = sibling_plant(system)
    c1 = plant.current_configuration
    assert c1 is not None
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    end = start + timedelta(hours=1)

    # Concurrent dual-basis writes on the same (plant, code_run, interval) both commit.
    barrier = Barrier(2)

    def insert_basis(basis: str) -> int:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            row = ProductionObservation.objects.create(
                plant_id=plant.pk,
                configuration_id=c1.pk,
                code_run=c1.code_run,
                measurement_basis=basis,
                starts_at=start,
                ends_at=end,
                energy_mwh=1.5 if basis == MeasurementBasis.NET_EXPORT else 2.5,
                source="operator",
                recorded_by_id=system.member.pk,
            )
            return row.pk
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        net_id, ac_id = list(
            pool.map(insert_basis, (MeasurementBasis.NET_EXPORT, MeasurementBasis.AC_GENERATION))
        )
    assert ProductionObservation.objects.filter(pk__in=(net_id, ac_id)).count() == 2

    # Overlapping live row on the SAME basis fails exclusion constraint.
    with pytest.raises(IntegrityError) as overlap_err, transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration=c1,
            code_run=c1.code_run,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            starts_at=start,
            ends_at=start + timedelta(minutes=30),
            energy_mwh=0.5,
            source="operator",
            recorded_by=system.member,
        )
    assert isinstance(overlap_err.value.__cause__, ExclusionViolation)

    # Superseding across measurement_basis fails guard_productionobservation_revision.
    with transaction.atomic():
        ProductionObservation.objects.filter(pk=net_id).update(is_current=False)
        with pytest.raises(IntegrityError) as cross_err, transaction.atomic():
            ProductionObservation.objects.create(
                plant=plant,
                configuration=c1,
                code_run=c1.code_run,
                measurement_basis=MeasurementBasis.AC_GENERATION,
                starts_at=start,
                ends_at=end,
                energy_mwh=3.0,
                source="operator",
                recorded_by=system.member,
                supersedes_id=net_id,
            )
        transaction.set_rollback(True)
    assert isinstance(cross_err.value.__cause__, CheckViolation)

    # Updating measurement_basis or production_import_id on a stored row is refused.
    own_import = ProductionImport.objects.create(
        plant=plant,
        import_key=uuid4(),
        file_sha256="b" * 64,
        file_name="own.csv",
        unit="MWh",
        interval_minutes=60,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        imported_by=system.member,
    )
    with pytest.raises(IntegrityError) as basis_mut, transaction.atomic():
        ProductionObservation.objects.filter(pk=net_id).update(
            measurement_basis=MeasurementBasis.AC_GENERATION
        )
    assert isinstance(basis_mut.value.__cause__, CheckViolation)
    with pytest.raises(IntegrityError) as import_mut, transaction.atomic():
        ProductionObservation.objects.filter(pk=net_id).update(production_import=own_import)
    assert isinstance(import_mut.value.__cause__, CheckViolation)

    # Composite FK refuses a ProductionImport belonging to another basis or another plant.
    other_plant_import = ProductionImport.objects.create(
        plant=other_plant,
        import_key=uuid4(),
        file_sha256="c" * 64,
        file_name="other.csv",
        unit="MWh",
        interval_minutes=60,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        imported_by=system.member,
    )
    slot2 = start + timedelta(hours=2)
    with pytest.raises(IntegrityError) as wrong_basis_fk, transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration=c1,
            code_run=c1.code_run,
            measurement_basis=MeasurementBasis.AC_GENERATION,
            production_import=own_import,
            starts_at=slot2,
            ends_at=slot2 + timedelta(hours=1),
            energy_mwh=1.0,
            source="operator",
            recorded_by=system.member,
        )
    assert isinstance(wrong_basis_fk.value.__cause__, ForeignKeyViolation)
    with pytest.raises(IntegrityError) as wrong_plant_fk, transaction.atomic():
        ProductionObservation.objects.create(
            plant=plant,
            configuration=c1,
            code_run=c1.code_run,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            production_import=other_plant_import,
            starts_at=slot2,
            ends_at=slot2 + timedelta(hours=1),
            energy_mwh=1.0,
            source="operator",
            recorded_by=system.member,
        )
    assert isinstance(wrong_plant_fk.value.__cause__, ForeignKeyViolation)


def test_fifteen_minute_observation_stored_in_database_but_rejected_by_writers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.exceptions import ValidationError

    from pyracast.plants.models import MeasurementBasis
    from pyracast.plants.production_changes import (
        ObservationInput,
        ProductionChange,
        change_production,
        import_observations,
        preview_production,
    )

    system, plant = make_plant(monkeypatch)
    c1 = plant.current_configuration
    assert c1 is not None
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    quarter_end = start + timedelta(minutes=15)

    stored = ProductionObservation.objects.create(
        plant=plant,
        configuration=c1,
        code_run=c1.code_run,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        starts_at=start,
        ends_at=quarter_end,
        energy_mwh=0.25,
        source="logger",
        recorded_by=system.member,
    )
    assert stored.ends_at - stored.starts_at == timedelta(minutes=15)

    next_slot = start + timedelta(hours=1)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    with pytest.raises(ValidationError):
        change_production(
            *scope,
            configuration_id=c1.pk,
            unit="MWh",
            changes=[
                ProductionChange(next_slot, next_slot + timedelta(minutes=15), None, "set", 0.25)
            ],
        )
    with pytest.raises(ValidationError):
        preview_production(
            *scope,
            configuration_id=c1.pk,
            unit="MWh",
            observations=[ObservationInput(next_slot, next_slot + timedelta(minutes=15), 0.25)],
        )
    with pytest.raises(ValidationError):
        import_observations(
            *scope,
            configuration_id=c1.pk,
            unit="MWh",
            observations=[ObservationInput(next_slot, next_slot + timedelta(minutes=15), 0.25)],
        )


def test_csv_import_and_command_record_immutable_production_imports(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    import hashlib
    from pathlib import Path
    from uuid import uuid4

    from django.core.management import call_command
    from django.db import IntegrityError
    from psycopg.errors import CheckViolation

    from pyracast.plants.models import MeasurementBasis, ProductionImport
    from pyracast.platform_admin.production_review import _imported_days
    from pyracast.trash import RETENTION, purge_expired, trash_region
    from tests.support.domain import NOW
    from tests.support.plant_operations import saved_actuals
    from tests.support.production_changes import revert_token

    system, plant = make_plant(monkeypatch)
    c1 = plant.current_configuration
    assert c1 is not None
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    saved_actuals(system, DAY)
    client = admin(system)
    url = production_url(system, plant) + "changes/"

    # Missing import_key on csv_import or stray import_key on editor returns 400.
    missing_key = client.post(
        url,
        {
            "configuration_id": c1.pk,
            "unit": "MWh",
            "origin": "csv_import",
            "file_name": "meter.csv",
            "file_sha256": "a" * 64,
            "changes": [change(start, 2, None)],
        },
        content_type="application/json",
    )
    assert missing_key.status_code == 400
    stray_key = client.post(
        url,
        {
            "configuration_id": c1.pk,
            "unit": "MWh",
            "origin": "editor",
            "import_key": str(uuid4()),
            "changes": [change(start, 2, None)],
        },
        content_type="application/json",
    )
    assert stray_key.status_code == 400

    # Valid CSV import creates one ProductionImport linked to every created observation.
    key_one = str(uuid4())
    payload_one = {
        "configuration_id": c1.pk,
        "unit": "MWh",
        "origin": "csv_import",
        "file_name": "meter.csv",
        "file_sha256": "a" * 64,
        "import_key": key_one,
        "changes": [change(start, 2, None)],
    }
    first = client.post(url, payload_one, content_type="application/json")
    assert first.status_code == 200, first.content
    assert ProductionImport.objects.filter(plant=plant).count() == 1
    batch_one = ProductionImport.objects.get(plant=plant, import_key=key_one)
    assert batch_one.interval_minutes == 60
    assert batch_one.measurement_basis == MeasurementBasis.NET_EXPORT
    obs_one = ProductionObservation.objects.get(pk=first.json()["ids"][0])
    assert obs_one.production_import_id == batch_one.pk

    # Identical retry returns 200 without creating a second ProductionImport.
    retry = client.post(url, payload_one, content_type="application/json")
    assert retry.status_code == 200, retry.content
    assert retry.json() == first.json()
    assert ProductionImport.objects.filter(plant=plant).count() == 1

    # Second sequential batch with the SAME import_key and matching metadata reuses batch_one.
    second_batch = client.post(
        url,
        payload_one | {"changes": [change(start + timedelta(hours=1), 3, None)]},
        content_type="application/json",
    )
    assert second_batch.status_code == 200, second_batch.content
    assert ProductionImport.objects.filter(plant=plant).count() == 1
    assert (
        ProductionObservation.objects.get(pk=second_batch.json()["ids"][0]).production_import_id
        == batch_one.pk
    )

    # Mismatched metadata with the same import_key returns 409.
    mismatch = client.post(
        url,
        payload_one
        | {
            "file_sha256": "b" * 64,
            "changes": [change(start + timedelta(hours=2), 4, None)],
        },
        content_type="application/json",
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "production_revision_changed"

    # Reverting and re-uploading the same file_sha256 under a new import_key creates a second row.
    reverted = write(
        system,
        plant,
        [
            edit(
                start,
                0,
                revision_id=obs_one.pk,
                action="revert",
                expected_revert_token=revert_token(plant, start),
            )
        ],
    )["ids"][0]
    key_two = str(uuid4())
    reupload = client.post(
        url,
        payload_one
        | {
            "import_key": key_two,
            "changes": [change(start, 2, reverted)],
        },
        content_type="application/json",
    )
    assert reupload.status_code == 200, reupload.content
    assert ProductionImport.objects.filter(plant=plant).count() == 2

    # ProductionImport rows are immutable on UPDATE.
    with pytest.raises(IntegrityError) as immut_err, transaction.atomic():
        ProductionImport.objects.filter(pk=batch_one.pk).update(file_name="tampered.csv")
    assert isinstance(immut_err.value.__cause__, CheckViolation)

    # import_production records ProductionImport (with interval_minutes=None for mixed 30/60 CSV).
    monkeypatch.chdir(tmp_path)
    csv_path = Path(tmp_path) / "mixed.csv"
    s3 = start + timedelta(hours=3)
    s4 = start + timedelta(hours=4)
    csv_bytes = (
        "starts_at,ends_at,energy,quality,source\n"
        f"{s3.isoformat()},{(s3 + timedelta(minutes=30)).isoformat()},0.5,valid,logger\n"
        f"{s4.isoformat()},{(s4 + timedelta(hours=1)).isoformat()},1.2,valid,logger\n"
    ).encode()
    csv_path.write_bytes(csv_bytes)
    expected_sha = hashlib.sha256(csv_bytes).hexdigest()
    call_command(
        "import_production",
        username=system.member.username,
        plant_id=plant.pk,
        configuration_id=c1.pk,
        unit="MWh",
        file=csv_path,
    )
    assert ProductionImport.objects.filter(plant=plant).count() == 3
    cmd_batch = ProductionImport.objects.get(plant=plant, file_sha256=expected_sha)
    assert cmd_batch.file_name == "mixed.csv"
    assert cmd_batch.interval_minutes is None
    assert cmd_batch.unit == "MWh"
    assert cmd_batch.imported_by_id == system.member.pk
    assert ProductionObservation.objects.filter(production_import=cmd_batch).count() == 2
    # Re-running import_production on identical rows creates no additional ProductionImport.
    call_command(
        "import_production",
        username=system.member.username,
        plant_id=plant.pk,
        configuration_id=c1.pk,
        unit="MWh",
        file=csv_path,
    )
    assert ProductionImport.objects.filter(plant=plant).count() == 3

    # _imported_days survives same-scope re-approval and clears on basis switch.
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="Same basis",
        ),
    )
    plant.refresh_from_db()
    assert _imported_days(plant) == 1
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            name="Other basis",
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    plant.refresh_from_db()
    assert _imported_days(plant) == 0

    # Purging the trashed region removes observations then ProductionImport rows cleanly.
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    purge_expired(NOW + RETENTION + timedelta(seconds=1))
    assert not ProductionObservation.objects.filter(plant_id=plant.pk).exists()
    assert not ProductionImport.objects.filter(plant_id=plant.pk).exists()


def test_production_import_validation_batch_dedup_and_run_override_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.exceptions import ValidationError

    from pyracast.plants.models import ProductionImport
    from pyracast.plants.observations import select_manual_observations
    from pyracast.plants.production_changes import (
        AuditContext,
        ObservationInput,
        ProductionChange,
        ProductionImportMetadata,
        change_production,
        import_observations,
    )
    from pyracast.platform_admin.production_review import _imported_days
    from tests.support.domain import NOW
    from tests.support.metering import connect
    from tests.support.plant_operations import saved_actuals

    system, plant = make_plant(monkeypatch)
    c1 = plant.current_configuration
    assert c1 is not None
    day1 = DAY - timedelta(days=1)
    saved_actuals(system, day1)
    saved_actuals(system, DAY)
    start1, _ = local_day_bounds(day1, system.binding.timezone)
    start2, _ = local_day_bounds(DAY, system.binding.timezone)
    client = admin(system)
    url = production_url(system, plant) + "changes/"

    # Missing or blank file_name or file_sha256 on csv_import returns 400.
    for bad in (
        {"file_sha256": "a" * 64, "import_key": str(uuid4())},
        {"file_name": "   ", "file_sha256": "a" * 64, "import_key": str(uuid4())},
        {"file_name": "meter.csv", "import_key": str(uuid4())},
    ):
        response = client.post(
            url,
            {
                "configuration_id": c1.pk,
                "unit": "MWh",
                "origin": "csv_import",
                "changes": [change(start1, 1.0, None)],
                **bad,
            },
            content_type="application/json",
        )
        assert response.status_code == 400

    # Direct Python calls also enforce AuditContext and ProductionImportMetadata validation.
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    for bad_audit in (
        AuditContext("csv_import", "meter.csv", "a" * 64, None),
        AuditContext("csv_import", " ", "a" * 64, uuid4()),
        AuditContext("editor", "", "", uuid4()),
    ):
        with pytest.raises(ValidationError):
            change_production(
                *scope,
                configuration_id=c1.pk,
                unit="MWh",
                changes=[ProductionChange(start1, start1 + timedelta(hours=1), None, "set", 1.0)],
                audit=bad_audit,
            )

    # In-batch identical duplicate is deduplicated; conflicting in-batch overlap is refused.
    dup = ObservationInput(start1, start1 + timedelta(hours=1), 1.5, source="csv")
    conflict = ObservationInput(
        start1 + timedelta(minutes=30), start1 + timedelta(hours=1), 2.0, source="csv"
    )
    with pytest.raises(ValidationError, match="overlap"):
        import_observations(
            *scope,
            configuration_id=c1.pk,
            unit="MWh",
            observations=[dup, conflict],
        )
    dedup = import_observations(
        *scope,
        configuration_id=c1.pk,
        unit="MWh",
        observations=[dup, dup],
        import_metadata=ProductionImportMetadata(uuid4(), "e" * 64, "day1.csv", "MWh"),
    )
    assert dedup["created"] == 1
    assert dedup["existing"] == 1
    batch = ProductionImport.objects.get(plant=plant)
    assert "day1.csv" in str(batch)

    # Also import a second day on run 0, then connect (code_run 0 -> 1) and override day1
    # with an editor entry so _imported_days drops day1 while retaining day2.
    import_observations(
        *scope,
        configuration_id=c1.pk,
        unit="MWh",
        observations=[ObservationInput(start2, start2 + timedelta(hours=1), 2.5, source="csv")],
        import_metadata=ProductionImportMetadata(uuid4(), "f" * 64, "day2.csv", "MWh"),
    )
    assert _imported_days(plant) == 2
    connect(plant, system.admin)
    plant.refresh_from_db()
    c_run1 = plant.current_configuration
    assert c_run1 is not None
    assert c_run1.code_run == 1
    write(system, plant, [edit(start1, 9.0)])
    assert _imported_days(plant) == 1

    # Unbounded select_manual_observations returns active run and non-overridden run-0 fallback.
    unbounded = select_manual_observations(plant.pk, c_run1.measurement_basis, 1, NOW)
    assert [(row.starts_at, row.energy_mwh) for row in unbounded] == [
        (start1, 9.0),
        (start2, 2.5),
    ]


def test_import_observations_replays_live_half_hour_over_earlier_reverted_hour_after_reapproval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.exceptions import ValidationError

    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from pyracast.plants.production_changes import (
        ObservationInput,
        ProductionChange,
        change_production,
        import_observations,
    )
    from tests.support.domain import declared_start
    from tests.support.plant_operations import saved_actuals
    from tests.support.production_changes import revert_token

    system, plant = make_plant(monkeypatch)
    c1 = plant.current_configuration
    assert c1 is not None
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    hour_start = start + timedelta(hours=8)
    half = timedelta(minutes=30)
    hour = timedelta(hours=1)
    saved_actuals(system, DAY)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)

    # Save [08:00, 09:00), revert it, then save a live [08:00, 08:30) replacement.
    created_hour = change_production(
        *scope,
        configuration_id=c1.pk,
        unit="MWh",
        changes=[ProductionChange(hour_start, hour_start + hour, None, "set", 2.0)],
    )
    reverted = change_production(
        *scope,
        configuration_id=c1.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                hour_start,
                hour_start + hour,
                created_hour["ids"][0],
                "revert",
                expected_revert_token=revert_token(plant, hour_start),
            )
        ],
    )
    live_half = change_production(
        *scope,
        configuration_id=c1.pk,
        unit="MWh",
        changes=[ProductionChange(hour_start, hour_start + half, None, "set", 1.2, source="csv")],
    )
    assert reverted["ids"][0] < live_half["ids"][0]

    # Re-approve on the same basis and code run.
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="Same basis reapproved",
        ),
    )
    assert revised.current_configuration_id is not None
    assert revised.current_configuration_id != c1.pk

    # Re-importing the identical live half-hour must replay cleanly instead of hitting the
    # lower-id reverted full-hour head.
    replayed = import_observations(
        *scope,
        configuration_id=revised.current_configuration_id,
        unit="MWh",
        observations=[ObservationInput(hour_start, hour_start + half, 1.2, source="csv")],
    )
    assert replayed == {"created": 0, "existing": 1, "count": 1, "ids": live_half["ids"]}

    # Differing value on the live half-hour and importing into the reverted-only second half
    # both remain rejected as overlapping.
    with pytest.raises(ValidationError, match="overlap in time"):
        import_observations(
            *scope,
            configuration_id=revised.current_configuration_id,
            unit="MWh",
            observations=[ObservationInput(hour_start, hour_start + half, 1.5, source="csv")],
        )
    with pytest.raises(ValidationError, match="overlap in time"):
        import_observations(
            *scope,
            configuration_id=revised.current_configuration_id,
            unit="MWh",
            observations=[
                ObservationInput(hour_start + half, hour_start + hour, 0.9, source="csv")
            ],
        )
