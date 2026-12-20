from datetime import timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any, cast

import pytest
from django.core.exceptions import ValidationError
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import ProductionObservation
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import (
    ObservationInput,
    ProductionAction,
    prepare_production_changes,
    production_change_warnings,
)
from tests.support.domain import declared_start
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, provider, revert_token, write
from tests.support.production_files import enter_observations
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)


def test_native_shifted_hour_keeps_bounds_originals_and_missing_remainders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)))
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot = start + timedelta(hours=10, minutes=30)
    saved = write(system, plant, [edit(slot, 7)])["ids"][0]
    result = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    rows = result["intervals"]
    correction = next(row for row in rows if row["revision_id"] == saved)
    assert correction["starts_at"] == slot
    assert correction["ends_at"] == slot + timedelta(hours=1)
    assert correction["effective"]["energy_mwh"] == 7
    assert correction["can_edit"]
    assert correction["can_revert"]
    assert [row["starts_at"] for row in correction["provider_originals"]] == [
        start + timedelta(hours=10),
        start + timedelta(hours=11),
    ]
    gaps = [row for row in rows if row["effective"] is None]
    assert [(row["starts_at"], row["ends_at"]) for row in gaps] == [
        (start + timedelta(hours=10), slot),
        (slot + timedelta(hours=1), start + timedelta(hours=12)),
    ]
    assert all(row["can_edit"] for row in gaps)
    assert all(before["ends_at"] == after["starts_at"] for before, after in pairwise(rows))
    assert result["days"][0]["total_mwh"] is None
    write(
        system,
        plant,
        [edit(gaps[0]["starts_at"], 2, minutes=30), edit(gaps[1]["starts_at"], 3, minutes=30)],
    )
    filled = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert filled["days"][0]["complete"]
    assert filled["days"][0]["total_mwh"] == 22 * 26 + 2 + 7 + 3
    assert (
        next(row for row in filled["intervals"] if row["revision_id"] == saved)["effective"][
            "energy_mwh"
        ]
        == 7
    )


def test_half_hours_are_native_and_hour_grid_only_sums_existing_manual_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot = start + timedelta(hours=10)
    write(
        system,
        plant,
        [
            edit(slot, 2, minutes=30),
            edit(slot + timedelta(minutes=30), 3, minutes=30, quality="outage"),
        ],
    )
    grid = production_history(plant, start_date=DAY, end_date=DAY)
    assert grid["intervals"][10]["effective"] == {
        "energy_mwh": 5,
        "quality": "mixed",
        "source": "multiple_manual",
        "source_kind": "manual",
        "provisional": False,
        "aggregated": True,
    }
    assert not grid["intervals"][10]["can_edit"]
    native = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    values = [row for row in native["intervals"] if row["effective"] is not None]
    assert [row["effective"]["energy_mwh"] for row in values] == [2, 3]
    assert all(row["can_edit"] for row in values)
    assert all(not row["effective"]["aggregated"] for row in values)


def test_csv_warns_only_when_proposed_native_rows_leave_provider_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)))
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot = start + timedelta(hours=10)

    def preview(observations: list[ObservationInput]) -> list[dict[str, Any]]:
        prepared = prepare_production_changes(
            config,
            "MWh",
            [
                edit(
                    o.starts_at,
                    o.energy,
                    minutes=int((o.ends_at - o.starts_at).total_seconds() / 60),
                )
                for o in observations
            ],
            capture_revisions=True,
        )
        return production_change_warnings(config, prepared)

    first = ObservationInput(slot, slot + timedelta(minutes=30), Decimal(1))
    second = ObservationInput(slot + timedelta(minutes=30), slot + timedelta(hours=1), Decimal(2))
    assert preview([first]) == [
        {
            "code": "provider_hour_incomplete",
            "starts_at": slot,
            "ends_at": slot + timedelta(hours=1),
        }
    ]
    assert preview([first, second]) == []
    following_hour = ObservationInput(
        slot + timedelta(hours=1), slot + timedelta(hours=2), Decimal(3)
    )
    assert preview([first, second, following_hour]) == []
    saved = write(system, plant, [edit(slot - timedelta(minutes=30), 3)])["ids"][0]
    # The existing shifted hour covers the start of this provider hour, even
    # though its native start precedes the preview's first input.
    complete = preview([second])
    assert complete == []
    correction = prepare_production_changes(
        config, "MWh", [edit(slot - timedelta(minutes=30), 4)], capture_revisions=True
    )[0]
    assert correction.previous is not None
    assert correction.previous.pk == saved
    assert correction.writes


def test_native_earlier_configuration_correction_is_shown_apart_and_reentry_after_revert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    tombstone = write(
        system,
        plant,
        [
            edit(
                start,
                revision_id=first,
                action="revert",
                expected_revert_token=revert_token(plant, start),
            )
        ],
    )["ids"][0]
    restored = write(system, plant, [edit(start, 3, revision_id=tombstone)])["ids"][0]
    assert ProductionObservation.objects.get(pk=restored).supersedes_id == tombstone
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
    result = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert result["intervals"][0]["observation"]["id"] == restored
    assert result["intervals"][0]["effective"]["energy_mwh"] == 3
    assert result["intervals"][0]["edit_unavailable_reason"] is None
    assert result["intervals"][0]["other_basis_observations"] == []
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
    switched = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert switched["intervals"][0]["observation"] is None
    assert switched["intervals"][0]["effective"] is None
    assert switched["intervals"][0]["edit_unavailable_reason"] is None
    [earlier] = switched["intervals"][0]["other_basis_observations"]
    assert earlier["id"] == restored


@pytest.mark.parametrize(
    ("unit", "changes", "message"),
    [
        ("W", "valid", "Something went wrong"),
        ("MWh", "empty", "Save 1 to 2,000 values"),
        ("MWh", "action", "Something went wrong"),
        ("MWh", "revert", "no entered value to remove"),
        ("MWh", "range", "at most 31 days at a time"),
    ],
)
def test_invalid_batches_fail_at_application_boundary(
    monkeypatch: pytest.MonkeyPatch,
    unit: str,
    changes: str,
    message: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    rows = [edit(start)]
    if changes == "empty":
        rows = []
    elif changes == "action":
        rows = [edit(start, action=cast(ProductionAction, "delete"))]
    elif changes == "revert":
        rows = [edit(start, action="revert")]
    elif changes == "range":
        rows = [edit(start - timedelta(days=31)), edit(start)]
    with pytest.raises(ValidationError, match=message):
        write(system, plant, rows, unit=unit)
    assert not ProductionObservation.objects.exists()


def test_native_api_preview_roundtrip_and_scope_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    base = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/"
    )
    client = Client()
    client.force_login(system.member)
    config = plant.current_configuration_id
    change = {
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(minutes=30)).isoformat(),
        "action": "set",
        "expected_revision_id": None,
        "energy": 1250,
        "source": "csv",
    }
    assert (
        client.post(
            base + "changes/",
            {"configuration_id": config, "unit": "kWh", "changes": [change]},
            content_type="application/json",
        ).status_code
        == 200
    )
    native = client.get(
        base,
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"},
    )
    assert native.status_code == 200
    assert native.json()["native_intervals"]
    assert native.json()["intervals"][0]["effective"]["energy_mwh"] == 1.25
    missing_energy: dict[str, Any] = {
        "configuration_id": config,
        "unit": "MWh",
        "changes": [
            {
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat(),
                "expected_revision_id": None,
                "action": "set",
            }
        ],
    }
    assert (
        client.post(base + "changes/", missing_energy, content_type="application/json").status_code
        == 400
    )
    missing_energy["configuration_id"] = 99999999
    missing_energy["changes"][0]["energy"] = 1
    assert (
        client.post(base + "changes/", missing_energy, content_type="application/json").status_code
        == 404
    )


def test_huge_finite_energy_is_refused_at_entry_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    for huge in (Decimal("1000000000"), Decimal("1e308")):
        with pytest.raises(ValidationError, match=r"This value is too large\."):
            write(system, plant, [edit(start, huge)], confirm_implausible=True)


def test_reentry_reads_only_the_live_head_and_can_replace_a_withdrawal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    original = write(system, plant, [edit(start, 2)])["ids"][0]
    replacement = write(system, plant, [edit(start, 3, revision_id=original)])["ids"][0]

    def enter(energy: float) -> Any:
        return enter_observations(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=plant.current_configuration_id or 0,
            unit="MWh",
            observations=[
                ObservationInput(
                    start, start + timedelta(hours=1), Decimal(str(energy)), source="meter"
                )
            ],
        )

    assert enter(3)["ids"] == [replacement]
    with pytest.raises(ValidationError, match="overlap in time"):
        write(system, plant, [edit(start, 2, minutes=30)])
    write(
        system,
        plant,
        [
            edit(
                start,
                revision_id=replacement,
                action="revert",
                expected_revert_token=revert_token(plant, start),
            )
        ],
    )
    assert enter(3)["created"] == 1


def test_sum_tiled_energy_snaps_to_watt_hour_grid_without_negative_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import math

    from pyracast.plants.compared_hours import compared_hours
    from pyracast.plants.intervals import sum_tiled_energy
    from pyracast.plants.production import native_production_days
    from tests.support.domain import NOW

    assert sum_tiled_energy([0.1, 0.2]) == 0.3
    assert sum_tiled_energy([0.911761875] * 4) == 3.647048
    zero = sum_tiled_energy([-0.0])
    assert zero == 0.0
    assert math.copysign(1.0, zero) == 1.0

    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    h10 = start + timedelta(hours=10)
    write(
        system,
        plant,
        [
            edit(h10, 0.1, minutes=30),
            edit(h10 + timedelta(minutes=30), 0.2, minutes=30),
        ],
    )
    history = production_history(plant, start_date=DAY, end_date=DAY)
    slot = next(row for row in history["intervals"] if row["starts_at"] == h10)
    assert slot["effective"]["energy_mwh"] == 0.3
    day_rows = native_production_days(plant, DAY, DAY, NOW).days[0]
    hours = compared_hours(
        [
            {
                "start": h10.isoformat(),
                "end": (h10 + timedelta(hours=1)).isoformat(),
                "energy_mwh": 0.4,
            }
        ],
        day_rows,
        daylight_only=False,
    )
    assert len(hours) == 1
    assert hours[0].measured_energy_mwh == 0.3

    # Complete covered day whose raw float sum carries an IEEE-754 tail (0.5551280000000001).
    from pyracast.plants.production_changes import ObservationInput
    from tests.support.production_files import import_file

    other_hours = [
        (
            h,
            Decimal("0.031793") + Decimal("0.000008") * h if 8 <= h <= 16 else Decimal("0.000000"),
        )
        for h in range(24)
        if h != 10
    ]
    expected_exact = (
        Decimal("0.100000") + Decimal("0.200000") + sum((v for _, v in other_hours), Decimal(0))
    )
    expected_float = float(expected_exact)
    raw_float_sum = math.fsum([0.1, 0.2, *(float(v) for _, v in other_hours)])
    assert raw_float_sum != expected_float
    assert expected_float == 0.555128
    import_file(
        system,
        plant,
        [
            ObservationInput(
                start + timedelta(hours=h),
                start + timedelta(hours=h + 1),
                value,
                source="meter",
            )
            for h, value in other_hours
        ],
    )
    full_history = production_history(plant, start_date=DAY, end_date=DAY)
    [day_summary] = full_history["days"]
    assert day_summary["date"] == DAY
    assert day_summary["complete"] is True
    assert day_summary["total_mwh"] == expected_float
    full_day_rows = native_production_days(plant, DAY, DAY, NOW).days[0]
    assert full_day_rows.total_mwh == expected_float
