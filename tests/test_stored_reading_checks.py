from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from math import inf
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from pyracast.plants import reading_checks
from pyracast.plants.models import (
    Plant,
    PlantEvent,
    ProductionImport,
    ProductionObservation,
)
from pyracast.plants.production_changes import ObservationInput
from pyracast.plants.reading_checks import DayConditions
from pyracast.plants.stored_reading_checks import StoredReading, _batches
from tests.support.domain import System
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, write
from tests.support.production_files import import_file

pytestmark = pytest.mark.django_db(transaction=True)
FIRST = datetime(2026, 10, 1, tzinfo=ZoneInfo("Europe/Istanbul"))
SPIKE_HOURS = (12, 36, 828)
SPIKE, TYPED_SPIKE, LATER_SPIKE = (FIRST + timedelta(hours=hour) for hour in SPIKE_HOURS)


def judged_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    """Three days uploaded before spikes were judged; a person has since saved the second spike."""
    system, plant = make_plant(monkeypatch)
    readings = [
        ObservationInput(
            start := FIRST + timedelta(hours=hour),
            start + timedelta(hours=1),
            Decimal(80)
            if hour in SPIKE_HOURS
            else Decimal(10 + hour % 5)
            if 7 <= hour % 24 < 18
            else Decimal(0),
            source="logger",
        )
        for hour in (*range(48), *range(816, 840))
    ]
    with monkeypatch.context() as earlier:
        earlier.setattr(reading_checks, "SPIKE_RISE", inf)
        import_file(system, plant, readings)
    replaced = ProductionObservation.objects.get(starts_at=TYPED_SPIKE)
    write(system, plant, [edit(TYPED_SPIKE, 79, revision_id=replaced.pk)])
    return system, plant


def run(system: System, plant: Plant, *options: str) -> str:
    output = StringIO()
    call_command(
        "check_stored_readings",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        *options,
        stdout=output,
    )
    return output.getvalue()


def stored() -> list[Any]:
    return list(ProductionObservation.objects.order_by("pk").values())


def test_the_check_only_counts_until_it_is_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = judged_plant(monkeypatch)
    before = stored()
    assert run(system, plant) == (
        "spike: 2 values on 2 days\n"
        "  2026-10-01: 1\n"
        "  2026-11-04: 1\n"
        f"Plant {plant.pk}: 2 values to mark invalid; nothing was changed.\n"
    )
    assert stored() == before


def test_applying_adds_an_invalid_revision_of_the_same_upload_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = judged_plant(monkeypatch)
    original = ProductionObservation.objects.get(starts_at=SPIKE)
    assert f"Plant {plant.pk}: 2 values marked invalid." in run(system, plant, "--apply")
    marked = ProductionObservation.objects.get(starts_at=SPIKE, is_current=True)
    assert (marked.energy_mwh, marked.quality, marked.source) == (Decimal(80), "invalid", "logger")
    assert marked.supersedes_id == original.pk
    assert marked.production_import == ProductionImport.objects.get()
    assert marked.recorded_by == system.admin
    typed = ProductionObservation.objects.get(starts_at=TYPED_SPIKE, is_current=True)
    assert typed.quality == "valid"
    later = ProductionObservation.objects.get(starts_at=LATER_SPIKE, is_current=True)
    assert later.quality == "invalid"
    events = PlantEvent.objects.filter(details__origin="reading_check").order_by("pk")
    assert [event.details["created_ids"] for event in events] == [[marked.pk], [later.pk]]
    after = stored()
    assert f"Plant {plant.pk}: 0 values marked invalid." in run(system, plant, "--apply")
    assert stored() == after


def test_marked_readings_have_their_stops_judged_again(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = judged_plant(monkeypatch)
    Plant.objects.filter(pk=plant.pk).update(
        stops_unjudged_since=None, stop_judgement_due_at=None, stop_evidence_changed_since=None
    )
    run(system, plant, "--apply")
    plant.refresh_from_db()
    assert plant.stops_unjudged_since == plant.stop_evidence_changed_since == SPIKE


def test_a_solar_night_is_left_to_the_readers_that_take_it_as_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = judged_plant(monkeypatch)
    night = FIRST + timedelta(hours=2)
    with monkeypatch.context() as earlier:
        earlier.setattr(DayConditions, "is_dark", lambda *_: False)
        earlier.setattr(reading_checks, "MOST_SOLAR_CAPACITY_FACTOR", inf)
        import_file(
            system,
            plant,
            [ObservationInput(night, night + timedelta(hours=1), Decimal(115), source="logger")],
        )
    assert ProductionObservation.objects.get(starts_at=night, is_current=True).energy_mwh == 115
    assert "above_capacity" not in run(system, plant)


def test_a_batch_never_spans_more_local_days_than_one_save_allows() -> None:
    zone = ZoneInfo("Europe/Berlin")
    readings = [
        StoredReading(
            ProductionObservation(starts_at=start, ends_at=start + timedelta(minutes=15)),
            start.date(),
        )
        for start in (
            datetime(2026, 3, 1, 23, 45, tzinfo=zone),
            datetime(2026, 3, 31, 23, 45, tzinfo=zone),
            datetime(2026, 4, 1, tzinfo=zone),
        )
    ]
    assert list(_batches(readings)) == [readings[:2], readings[2:]]


def test_only_a_platform_administrator_checks_stored_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    with pytest.raises(CommandError):
        call_command(
            "check_stored_readings",
            "--username",
            system.member.username,
            "--plant-id",
            str(plant.pk),
            "--apply",
        )


def test_a_plant_without_an_approved_configuration_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    with pytest.raises(CommandError, match="no approved configuration"):
        run(system, plant)
