from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from pyracast.accounts.authorization import Member
from pyracast.change_requests.operations import submit_production
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import Plant, PlantEvent, PlantEventAction, ProductionObservation
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import ProductionChange, preview_production_changes
from tests.support.change_request_boundaries import approve, make_request_case
from tests.support.domain import NOW, System
from tests.support.meter_periods import OTHER_CODE, Meter, attach
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, write
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
QUARTER = timedelta(minutes=15)
TEN = datetime(DAY.year, DAY.month, DAY.day, 7, tzinfo=UTC)
# `acquisition` stores readings of real-time plant 2.
NEW_METER = Meter(2, code=OTHER_CODE)


def meter_reports(plant: Plant, ten_o_clock: str | None) -> None:
    plant.refresh_from_db()
    assert plant.current_configuration is not None
    acquisition(
        (plant.current_configuration, plant.epiasconnection),
        values=["1"] * 10 + [ten_o_clock] + ["1"] * 13,
    )


def shown(plant: Plant, start: datetime = TEN) -> dict[str, Any]:
    history = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    return next(dict(row) for row in history["intervals"] if row["starts_at"] == start)


def energy(plant: Plant) -> float | None:
    effective = shown(plant)["effective"]
    return None if effective is None else effective["energy_mwh"]


def removal(row: dict[str, Any]) -> ProductionChange:
    return ProductionChange(
        row["starts_at"],
        row["ends_at"],
        row["revision_id"],
        "revert",
        expected_revert_token=row["revert_effective"]["token"],
    )


def type_then_change_the_code(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant, *, had_a_meter: bool
) -> int:
    if had_a_meter:
        attach(monkeypatch, plant, system.admin, NOW)
        plant.refresh_from_db()
    typed: int = write(system, plant, [edit(TEN, 5)])["ids"][0]
    attach(monkeypatch, plant, system.admin, NOW, NEW_METER)
    plant.refresh_from_db()
    return typed


@pytest.mark.parametrize("had_a_meter", [False, True], ids=["no meter before", "another code"])
@pytest.mark.parametrize(("reported", "restored"), [("3", 3.0), (None, None)])
def test_an_hour_typed_before_the_meter_code_changed_returns_to_the_meter(
    monkeypatch: pytest.MonkeyPatch, had_a_meter: bool, reported: str | None, restored: float | None
) -> None:
    system, plant = make_plant(monkeypatch)
    typed = type_then_change_the_code(monkeypatch, system, plant, had_a_meter=had_a_meter)
    meter_reports(plant, reported)

    row = shown(plant)
    assert (row["can_revert"], row["revision_id"], row["observation"]["id"]) == (True, typed, typed)
    assert [part["energy_mwh"] for part in row["revert_effective"]["intervals"]] == (
        [] if restored is None else [restored]
    )
    saved = write(system, plant, [removal(row)])

    assert energy(plant) == restored
    learnt, _ = select_plant_meter(plant, TEN, TEN + HOUR, NOW)
    assert [hour.energy_mwh for hour in learnt] == ([] if restored is None else [restored])
    before, after = ProductionObservation.objects.order_by("pk")
    assert (before.pk, before.is_current, before.energy_mwh) == (typed, False, Decimal(5))
    assert (after.supersedes_id, after.is_reverted, after.recorded_by) == (
        typed,
        True,
        system.member,
    )
    event = PlantEvent.objects.filter(action=PlantEventAction.PRODUCTION_CHANGED).latest("pk")
    assert event.details["created_ids"] == saved["ids"] == [after.pk]

    repeated = write(system, plant, [removal(row)])
    assert repeated == saved
    assert ProductionObservation.objects.count() == 2
    write(system, plant, [edit(TEN, 4)])
    assert energy(plant) == 4
    with pytest.raises(ConflictError):
        write(system, plant, [removal(row)])


def test_a_correction_over_an_earlier_entry_is_taken_back_before_that_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    typed = type_then_change_the_code(monkeypatch, system, plant, had_a_meter=True)
    meter_reports(plant, "3")
    correction = edit(TEN, 6, revision_id=typed)
    saved = write(system, plant, [correction])
    repeated = write(system, plant, [correction])
    assert repeated == saved
    corrected = shown(plant)
    assert (energy(plant), corrected["revision_id"]) == (6, saved["ids"][0])
    with pytest.raises(ConflictError):
        write(system, plant, [edit(TEN, 7, revision_id=typed)])

    write(system, plant, [removal(corrected)])
    assert energy(plant) == 5
    write(system, plant, [removal(shown(plant))])
    assert energy(plant) == 3
    write(system, plant, [removal(corrected)])
    assert energy(plant) == 3


def test_a_removed_entry_cannot_be_named_for_another_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    typed = type_then_change_the_code(monkeypatch, system, plant, had_a_meter=True)
    taken_back = removal(shown(plant))
    write(system, plant, [taken_back])

    with pytest.raises(ConflictError):
        write(system, plant, [replace(taken_back, ends_at=TEN + QUARTER)])
    assert ProductionObservation.objects.filter(supersedes=typed).count() == 1


def test_quarters_typed_before_the_meter_code_changed_are_taken_back_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    quarters = [TEN + index * QUARTER for index in range(4)]
    write(system, plant, [edit(start, 1, minutes=15) for start in quarters])
    attach(monkeypatch, plant, system.admin, NOW, NEW_METER)
    meter_reports(plant, "3")
    removals = [removal(shown(plant, start)) for start in quarters]

    with pytest.raises(DomainError) as refused:
        write(system, plant, removals[:1])
    assert refused.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE

    assert plant.current_configuration_id is not None
    preview = preview_production_changes(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        changes=removals,
    )
    write(
        system,
        plant,
        [
            replace(change, expected_revert_token=row["revert_effective"]["token"])
            for change, row in zip(removals, preview["changes"], strict=True)
        ],
    )
    assert energy(plant) == 3


def test_a_member_proposes_to_take_back_an_hour_of_an_earlier_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    type_then_change_the_code(monkeypatch, case.system, case.plant, had_a_meter=True)
    meter_reports(case.plant, "3")
    assert case.plant.current_configuration_id is not None

    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=case.plant.current_configuration_id,
        unit="MWh",
        changes=[removal(shown(case.plant))],
        idempotency_key=uuid4(),
    )
    assert energy(case.plant) == 5
    assert request.production_items.get().baseline_energy_mwh == Decimal(5)
    approve(case, request)

    assert energy(case.plant) == 3
