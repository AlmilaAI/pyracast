from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from pyracast.incidents.stop_readings import Output, daylight_hours
from pyracast.method_forecasts.weather_history_eligibility import (
    MeterEvidenceWindow,
    batched_meter_evidence,
)
from pyracast.plants.measurements import (
    latest_measurement_day,
    select_measurements,
    select_plant_meter,
)
from pyracast.plants.models import PlantConfiguration, ProductionObservation
from pyracast.plants.production import native_production_days, production_history
from pyracast.platform_admin.production_review import _imported_days
from tests.support.domain import NOW
from tests.support.meter_periods import OTHER_CODE, Meter, attach
from tests.support.production_files import Screen

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)
FIRST = datetime(2026, 11, 1, 12, tzinfo=ZoneInfo("Europe/Istanbul"))
FILE = "\n".join(
    [
        "Start,End,MW",
        *(
            f"{(FIRST + i * HOUR).isoformat()},{(FIRST + (i + 1) * HOUR).isoformat()},{10 + i}"
            for i in range(5)
        ),
    ]
).encode()
UPLOADED = [10.0, 11.0, 12.0, 13.0, 14.0]


def save_file(screen: Screen) -> int:
    screen.upload(FILE)
    assert screen.deliver().status == "review"
    written: int = screen.finish().progress["written"]
    return written


def connect(monkeypatch: pytest.MonkeyPatch, screen: Screen, minute: int, meter: Meter) -> None:
    at = NOW + timedelta(minutes=minute)
    monkeypatch.setattr(timezone, "now", lambda: at)
    attach(monkeypatch, screen.plant, screen.system.admin, at, meter)
    screen.plant.refresh_from_db()


def configuration_of(screen: Screen) -> PlantConfiguration:
    configuration = screen.plant.current_configuration
    assert configuration is not None
    return configuration


def assert_every_reader_sees(screen: Screen, expected: list[float]) -> None:
    plant, configuration, now = screen.plant, configuration_of(screen), timezone.now()
    end = FIRST + 5 * HOUR
    day = FIRST.date()
    learning, _ = select_plant_meter(plant, FIRST, end, now)
    calibration, _ = select_measurements(configuration, FIRST, end, now)
    page = production_history(plant, start_date=day, end_date=day, native_intervals=True)
    comparison = native_production_days(plant, day, day, now).days[0].slots
    shown = [row["effective"] for row in page["intervals"] if row["effective"]]
    assert [row.energy_mwh for row in learning] == expected
    assert [row.energy_mwh for row in calibration] == expected
    assert [value["energy_mwh"] for value in shown] == expected
    assert [slot.effective["energy_mwh"] for slot in comparison if slot.effective] == expected
    judged = daylight_hours(plant, configuration, FIRST, now)
    assert len([hour for hour in judged if hour.output is not Output.UNKNOWN]) == len(expected)
    midnight = (end + timedelta(days=1)).replace(hour=0)
    newest = ProductionObservation.objects.latest("pk").pk
    assert latest_measurement_day(configuration, midnight, now, newest) == day
    window = MeterEvidenceWindow(
        configuration.pk, configuration.measurement_basis, day, day, FIRST, end
    )
    assert batched_meter_evidence({plant.pk: window}, now, {plant.pk: plant})[
        plant.pk
    ].has_live_observation
    assert _imported_days(plant) == 1


@pytest.mark.parametrize("file_first", [False, True])
def test_uploaded_hours_stay_while_the_plant_code_is_corrected_and_changed_back(
    monkeypatch: pytest.MonkeyPatch, file_first: bool
) -> None:
    screen = Screen(monkeypatch)
    if file_first:
        save_file(screen)
    connect(monkeypatch, screen, 1, Meter(11))
    if not file_first:
        save_file(screen)
    assert_every_reader_sees(screen, UPLOADED)
    connect(monkeypatch, screen, 11, Meter(12, code=OTHER_CODE))
    assert_every_reader_sees(screen, UPLOADED)
    connect(monkeypatch, screen, 12, Meter(11))
    assert_every_reader_sees(screen, UPLOADED)
    assert save_file(screen) == 0
    assert ProductionObservation.objects.count() == 5
