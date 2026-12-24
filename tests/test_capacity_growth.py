from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from django.test import Client

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.capacity import (
    Add,
    CapacityStation,
    Correct,
    Row,
    capacity_rows,
    record_capacity,
)
from pyracast.plants.models import CapacityOrigin, MeasurementBasis, PlantConfiguration
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import read_file
from pyracast.plants.registration_rules import (
    MountCard,
    RegistrationAnswers,
    RegistrationLicenceChoice,
    SiteEquipmentChoice,
    ZeroExportDevice,
    build_registration,
)
from tests.support.method_issues import HISTORY_FROM, capacity_of, enrol_capacity, fake_version
from tests.support.morning import DAY, HOUR, REFERENCE, TICK, TODAY, TOMORROW, Morning
from tests.support.morning import morning as morning
from tests.support.plant_api import layout_codes

pytestmark = pytest.mark.django_db(transaction=True)

ASSUMED = {"inverter_capacity_mw": "assumed", "export_limit_mw": "assumed"}


def _extend_own_site_plant(morning: Morning) -> tuple[Row, ...]:
    """Registration's own-site row (inverter power assumed from the agreement), then doubled."""
    configuration_id = morning.plant.current_configuration_id
    assert configuration_id is not None
    PlantConfiguration.objects.filter(pk=configuration_id).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    registered = Row(1, HISTORY_FROM, 0.8, 1.0, inverter_capacity_mw=0.8, provenance=ASSUMED)
    enrol_capacity(morning.plant, morning.system.admin, REFERENCE - 3 * DAY, (registered,))
    morning.now = REFERENCE - HOUR
    save_capacity(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        capacity_of(morning.plant).revision,
        Add(Row(0, TOMORROW, 1.6, 2.0)),
    )
    return capacity_rows(capacity_of(morning.plant))


def test_the_forecast_of_an_extended_own_site_plant_is_not_cut_to_the_old_size(
    morning: Morning,
) -> None:
    rows = _extend_own_site_plant(morning)
    assert [(row.dc_capacity_mw, row.export_limit_mw) for row in rows] == [(1.0, 0.8), (2.0, 1.6)]
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)

    tomorrow = morning.rows().get(target_date=TOMORROW)
    assert tomorrow.status == "issued"
    assert tomorrow.payloads is not None
    assert tomorrow.payloads["60"]["limit_mw"] == 1.6


def test_the_production_file_of_an_extended_own_site_plant_is_read(morning: Morning) -> None:
    rows = _extend_own_site_plant(morning)
    bell = {8: 300, 9: 700, 10: 1100, 11: 1400, 12: 1550, 13: 1500, 14: 1200, 15: 800, 16: 350}
    start = datetime(2027, 5, 1)
    lines = [
        f"{start + timedelta(hours=hour):%Y-%m-%d %H:%M},{bell.get(hour % 24, 0)}"
        for hour in range(20 * 24)
    ]

    def read(capacities: tuple[Row, ...]) -> Analysis:
        return analyse_file(
            read_file("\n".join(["time,kWh", *lines]).encode(), "csv"),
            {"timestamp_edge": "start"},
            zone="Europe/Istanbul",
            latitude=39,
            longitude=35,
            basis="ac_generation",
            capacities=capacities,
            cutoff=datetime(2027, 6, 1, tzinfo=UTC),
        )

    control = read((rows[0], replace(rows[1], inverter_capacity_mw=1.6)))
    assert {row.quality for row in control.rows} == {"valid"}

    result = read(rows)
    assert result.review.get("refusal_code") in (None, "")
    assert {row.quality for row in result.rows} == {"valid"}


@pytest.mark.parametrize("operation", ["add", "correct"])
@pytest.mark.parametrize(
    ("limit", "inverter", "provenance", "new_limit", "kept"),
    [
        (0.8, 0.8, ASSUMED, 1.6, (1.6, "assumed")),
        (0.8, 0.9, {}, 1.6, (0.9, None)),
        (None, 0.8, {"inverter_capacity_mw": "assumed"}, 0.3, (0.8, "assumed")),
        (0.0, 0.8, {"inverter_capacity_mw": "assumed"}, 0.3, (0.8, "assumed")),
    ],
    ids=["assumed", "declared", "first-known-surplus-limit", "first-surplus-limit"],
)
def test_only_an_assumed_inverter_power_follows_the_permitted_power(
    morning: Morning,
    operation: str,
    limit: float | None,
    inverter: float,
    provenance: dict[str, str],
    new_limit: float,
    kept: tuple[float, str | None],
) -> None:
    stations = tuple(CapacityStation(number, ac_capacity_mw=inverter / 2) for number in (1, 2))
    registered = Row(1, HISTORY_FROM, limit, 1.0, 2, inverter, (), stations, provenance=provenance)
    enrol_capacity(morning.plant, morning.system.admin, REFERENCE - 3 * DAY, (registered,))
    change = Row(1, HISTORY_FROM, new_limit, 2.0, 2)
    save_capacity(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        capacity_of(morning.plant).revision,
        Correct(change) if operation == "correct" else Add(replace(change, first_day=TOMORROW)),
    )
    row = capacity_rows(capacity_of(morning.plant))[-1]
    assert (row.inverter_capacity_mw, row.provenance.get("inverter_capacity_mw")) == kept
    if operation == "correct":
        by_station = None if kept[0] != inverter else inverter / 2
        assert {station.ac_capacity_mw for station in row.stations} == {by_station}


@pytest.mark.parametrize(
    ("limit", "kept"), [(0.3, 0.8), (1.6, 1.6)], ids=["surplus-limit", "grown-before"]
)
def test_a_later_edit_tells_a_surplus_limit_from_a_permitted_power(
    morning: Morning, limit: float, kept: float
) -> None:
    provenance = {"inverter_capacity_mw": "assumed"}
    held = Row(1, HISTORY_FROM, limit, 1.0, inverter_capacity_mw=0.8, provenance=provenance)
    enrol_capacity(morning.plant, morning.system.admin, REFERENCE - 3 * DAY, (held,))
    save_capacity(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        capacity_of(morning.plant).revision,
        Correct(Row(1, HISTORY_FROM, limit, 2.0)),
    )
    (row,) = capacity_rows(capacity_of(morning.plant))
    assert (row.inverter_capacity_mw, row.provenance) == (kept, provenance)


@pytest.mark.parametrize(
    ("operation", "confirmed_in_settings"), [("add", False), ("correct", False), ("add", True)]
)
def test_a_raised_permitted_power_lifts_the_forecast_past_the_assumed_inverter_power(
    morning: Morning, operation: str, confirmed_in_settings: bool
) -> None:
    built = build_registration(
        RegistrationAnswers(
            name="Factory",
            mount_card=MountCard.TRACKER,
            licence_choice=RegistrationLicenceChoice.UNLICENSED_OWN_SITE,
            dc_capacity_mw=12.0,
            permitted_power_mw=10.0,
            production_start=HISTORY_FROM,
            site_equipment=SiteEquipmentChoice.NONE,
            zero_export_device=ZeroExportDevice.NO,
        ),
        latitude=39.0,
        today=TODAY,
    )
    assert built.candidate_row.provenance["inverter_capacity_mw"] == "assumed"
    plant = morning.plant
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        measurement_basis=built.measurement_basis
    )
    plant.refresh_from_db()
    stored = record_capacity(
        plant,
        (built.candidate_row,),
        actor=morning.system.admin,
        origin=CapacityOrigin.WORKSPACE,
        recorded_at=REFERENCE - 3 * DAY,
        revision=capacity_of(plant).revision + 1,
    )
    morning.now = REFERENCE - HOUR
    client = Client()
    client.force_login(morning.system.member)
    day: date = HISTORY_FROM if operation == "correct" else TODAY
    response = client.post(
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}/"
        f"plants/{plant.pk}/capacity/",
        {
            "operation": operation,
            "revision": stored.revision,
            **({"entry": 1} if operation == "correct" else {}),
            "first_day": day.isoformat(),
            "dc_capacity_mw": 18.0,
            "export_limit_mw": 15.0,
            "inverter_station_count": None,
        },
        content_type="application/json",
    )
    if response.status_code == 400:
        assert "inverter_capacity_mw" in str(response.json())
        return
    assert response.status_code == 200, response.content
    assert layout_codes(response.json()["parameters"]) == []
    if confirmed_in_settings:
        settings = client.put(
            f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}/"
            f"plants/{plant.pk}/",
            {
                "name": plant.name,
                "production_start": HISTORY_FROM.isoformat(),
                "measurement_basis": built.measurement_basis,
                "inverter_capacity_mw": 15.0,
                "expected_revision": response.json()["parameters_revision"],
            },
            content_type="application/json",
        )
        assert settings.status_code == 200, settings.content
        assert layout_codes(settings.json()["parameters"]) == []

    morning.meter_day(TODAY - 2 * DAY, 3.0)
    morning.meter_day(TODAY - DAY, 3.0)
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)
    row = morning.rows().get(target_date=TOMORROW)
    assert row.status == "issued"
    assert row.payloads is not None
    assert row.payloads["60"]["limit_mw"] == 15.0
