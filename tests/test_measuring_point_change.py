"""What a plant that has forecasts sees after its meter point is corrected in Settings."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.utils import timezone
from django.utils.formats import date_format

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.errors import DomainError
from pyracast.forecast_method import levels
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.method_forecasts.capacity_save import revise_plant_declaration, save_capacity
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.capacity import (
    Add,
    CapacityStation,
    Correct,
    DeclareLayout,
    Row,
    capacity_rows,
    current_capacity,
)
from pyracast.plants.models import MeasurementBasis, MethodIssue, Plant, ProductionObservation
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters, declared_parameters
from pyracast.regions.operations import correct_location
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.delivery_health import answering_broker
from tests.support.method_issues import TRACKING_ARRAYS, enrol_capacity
from tests.support.morning_history import (
    DAY,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    make_tracker_site,
    run_morning_schedule,
    seed_meter_days,
    seed_weather_history,
    solar_transport,
)
from tests.support.notifications import LOCAL_MAIL, member_set

pytestmark = pytest.mark.django_db(transaction=True)

FIRST_DAY = TODAY - 30 * DAY
MAIL_AFTER_MORNING = timedelta(minutes=20)


@dataclass
class ForecastPlant:
    """30 days of production at the grid connection, a forecast this morning and the daily email."""

    member: User
    plant: Plant
    monkeypatch: pytest.MonkeyPatch

    def at(self, moment: datetime) -> None:
        self.monkeypatch.setattr(timezone, "now", lambda: moment)

    def scope(self) -> tuple[WorkspaceMember, int, int, int]:
        region = self.plant.region
        return WorkspaceMember(self.member), region.tenant_id, region.pk, self.plant.pk

    def parameters(self, **changes: Any) -> PlantParameters:
        self.plant.refresh_from_db()
        parameters = declared_parameters(self.plant)
        assert parameters is not None
        return replace(parameters, **changes)

    def revise(self, **changes: Any) -> None:
        revise_plant(*self.scope(), self.parameters(**changes))
        self.plant.refresh_from_db()

    def forecast(self, day: date) -> dict[str, Any]:
        client = Client()
        client.force_login(self.member)
        answer: dict[str, Any] = client.get(
            f"/api/tenants/{self.plant.region.tenant_id}/regions/{self.plant.region_id}"
            f"/plants/{self.plant.pk}/forecast/",
            {"date": day.isoformat()},
        ).json()
        return answer

    def reasons(self, day: date) -> list[str]:
        answer = self.forecast(day)
        assert answer["result"] is None
        return [reason["code"] for reason in answer["forecast_reasons"]]

    def morning(self, day: date) -> list[str]:
        """The outcomes of the morning forecast of `day`."""
        reference = REFERENCE + (day - TODAY)
        run_morning_schedule(self.plant, self.monkeypatch, reference=reference)
        issues = MethodIssue.objects.filter(plant=self.plant, reference_at=reference)
        return [issue.status for issue in issues.order_by("target_date")]

    def daily_email(self, day: date) -> tuple[NotificationDelivery, str]:
        due = REFERENCE + (day - TODAY) + MAIL_AFTER_MORNING
        self.at(due)
        mail.outbox.clear()
        for pk in enqueue_due(due):
            process_notification(pk, due)
        delivery = NotificationDelivery.objects.get(scheduled_for=due)
        return delivery, str(mail.outbox[0].body) if mail.outbox else ""

    def health(self) -> tuple[int, int]:
        counts = delivery_health(timezone.now()).counts
        return counts["forecasts_stopped"], counts["tomorrow_missing"]


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> ForecastPlant:
    settings.MAILERS = LOCAL_MAIL
    answering_broker(monkeypatch)
    solar_transport(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    member, admin, _, _, plant = make_tracker_site(label="meter-point", first_day=FIRST_DAY)
    enrol_capacity(
        plant,
        admin,
        REFERENCE - 2 * HOUR,
        (Row(1, FIRST_DAY, 80, 100, inverter_capacity_mw=80, arrays=TRACKING_ARRAYS),),
    )
    seed_weather_history(39.0, 35.0, FIRST_DAY, TODAY + 8 * DAY)
    WeatherFeed.objects.update(
        entry_complete_at=REFERENCE - HOUR,
        entry_remaining_items=0,
        recent_entry_complete_at=REFERENCE - HOUR,
    )
    seed_meter_days(plant, member, FIRST_DAY, TODAY - DAY)
    member.email = "forecast@example.com"
    member.save(update_fields=("email",))
    EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)
    tenant_id = plant.region.tenant_id
    configure_reminders(
        WorkspaceMember(member),
        tenant_id,
        plant.region_id,
        expected_member_set=member_set(tenant_id),
        language="en",
        enabled=True,
        recipients=[member.email],
        now=REFERENCE - HOUR,
    )
    plant_with_forecast = ForecastPlant(member, plant, monkeypatch)
    assert plant_with_forecast.morning(TODAY) == ["issued"] * 3
    plant_with_forecast.at(REFERENCE + 4 * HOUR)
    assert plant_with_forecast.forecast(TOMORROW)["result"] is not None
    assert plant_with_forecast.health() == (0, 0)
    return plant_with_forecast


def test_a_changed_meter_point_says_why_and_alarms_until_its_record_is_long_enough(
    served: ForecastPlant,
) -> None:
    served.revise(measurement_basis=MeasurementBasis.AC_GENERATION)

    assert served.reasons(TOMORROW) == ["no_production_data"]
    assert served.health() == (1, 0)
    console, _ = verified_admin()
    listing = console.get("/admin/plants/", {"issue": "forecasts_stopped"}).content.decode()
    assert served.plant.name in listing
    assert "No production data yet (no uploaded file)." in listing

    assert served.morning(TOMORROW) == ["short_meter_history"] * 3
    delivery, body = served.daily_email(TOMORROW)
    assert (delivery.status, delivery.forecast_kind) == ("sent", "unavailable")
    assert (
        "This email has no forecast for tomorrow. Upload your past production file. "
        "For a first forecast, include at least the last 7 days of hourly production "
        "(ideally 3 weeks)."
    ) in body
    assert f"/plants/{served.plant.region_id}/production/" in body
    assert "If it is ready" not in body

    seed_meter_days(served.plant, served.member, TODAY, TODAY + 2 * DAY)
    third = TODAY + 3 * DAY
    assert served.morning(third) == ["short_meter_history"] * 3
    _, body = served.daily_email(third)
    assert (
        "This email has no forecast for tomorrow. Forecasts return after 7 days of production "
        "(3 so far). This email carries them again after 14 days."
    ) in body
    assert f"/plants/{served.plant.region_id}/production/" in body
    assert served.reasons(third + DAY) == ["gathering_history"]
    assert served.health() == (1, 0)

    seed_meter_days(served.plant, served.member, third, TODAY + 6 * DAY)
    seventh = TODAY + 7 * DAY
    assert served.morning(seventh)[1:] == ["issued"] * 2
    served.at(REFERENCE + 7 * DAY + 4 * HOUR)
    assert served.forecast(seventh + DAY)["provisional_record_days"] == 7
    assert served.health() == (0, 0)


def test_days_with_too_few_daylight_hours_are_said_in_hours(served: ForecastPlant) -> None:
    served.revise(measurement_basis=MeasurementBasis.AC_GENERATION)
    seed_meter_days(served.plant, served.member, TODAY, TODAY + 7 * DAY)
    ProductionObservation.objects.exclude(starts_at__hour__in=range(8, 12)).delete()
    day = TODAY + 9 * DAY
    assert set(served.morning(day)) == {"short_meter_history"}

    _, body = served.daily_email(day)

    assert (
        "This email has no forecast for tomorrow. Forecasts return after 40 daylight hours of "
        "production (32 so far). This email carries them again after 14 days."
    ) in body
    assert f"/plants/{served.plant.region_id}/production/" in body


def test_a_long_enough_record_is_not_called_short(served: ForecastPlant) -> None:
    served.revise(measurement_basis=MeasurementBasis.AC_GENERATION)
    seed_meter_days(served.plant, served.member, TODAY, TODAY + 2 * DAY)
    day = TODAY + 3 * DAY
    assert set(served.morning(day)) == {"short_meter_history"}
    served.monkeypatch.setattr(levels, "MIN_METER_DAYS", 2)
    served.monkeypatch.setattr(levels, "MIN_METER_HOURS", 10)

    _, body = served.daily_email(day)

    assert served.reasons(day + DAY) == ["gathering_history"]
    assert "This email has no forecast for tomorrow; the latest is in Pyracast." in body
    assert "Forecasts return" not in body


def test_a_full_record_at_the_new_meter_point_is_not_asked_for_more_days(
    served: ForecastPlant,
) -> None:
    served.revise(measurement_basis=MeasurementBasis.AC_GENERATION)
    seed_meter_days(served.plant, served.member, FIRST_DAY, TODAY)

    delivery, body = served.daily_email(TOMORROW)
    assert (delivery.status, body) == ("pending", "")
    served.at(delivery.preparation_deadline)
    process_notification(delivery.pk, delivery.preparation_deadline)
    body = str(mail.outbox[0].body)

    assert served.reasons(TOMORROW + DAY) == ["gathering_history"]
    assert "Tomorrow's forecast is being prepared. If it is ready" in body
    assert "days of production" not in body


def test_a_new_configuration_at_the_same_meter_point_stops_nothing(
    served: ForecastPlant,
) -> None:
    before = served.plant.current_configuration_id

    served.revise(production_start=FIRST_DAY - DAY)

    assert served.plant.current_configuration_id != before
    assert served.forecast(TOMORROW)["result"] is not None
    assert served.health() == (0, 0)
    assert served.morning(TOMORROW) == ["issued"] * 3
    delivery, _ = served.daily_email(TOMORROW)
    assert (delivery.status, delivery.forecast_kind) == ("sent", "current")


def test_a_meter_point_changed_back_the_same_day_brings_the_forecast_back(
    served: ForecastPlant,
) -> None:
    issued = served.forecast(TOMORROW)["result"]["energy_mwh"]

    served.revise(measurement_basis=MeasurementBasis.AC_GENERATION)
    assert served.health() == (1, 0)
    served.revise(measurement_basis=MeasurementBasis.NET_EXPORT)

    assert served.forecast(TOMORROW)["result"]["energy_mwh"] == issued
    assert served.health() == (0, 0)
    assert served.morning(TOMORROW) == ["issued"] * 3
    delivery, _ = served.daily_email(TOMORROW)
    assert (delivery.status, delivery.forecast_kind) == ("sent", "current")


def test_a_moved_plant_without_a_forecast_alarms_from_the_next_morning(
    served: ForecastPlant,
) -> None:
    region = served.plant.region
    region.refresh_from_db()
    admin = User.objects.get(is_superuser=True)
    correct_location(
        Platform(admin),
        region.pk,
        expected_revision=region.revision,
        latitude=37.0,
        longitude=35.0,
        reason="Wrong pin",
    )
    approve_region(admin, region.pk, timezone.now(), verified_market_code=False)
    assert served.health() == (0, 0)

    _, body = served.daily_email(TOMORROW)

    assert (
        "This email has no forecast for tomorrow. The forecast follows once the weather data at "
        "the plant's location is complete."
    ) in body
    assert served.health() == (1, 0)


def test_a_meter_point_the_layout_cannot_serve_alarms(served: ForecastPlant) -> None:
    revise_plant_declaration(
        *served.scope(),
        served.parameters(measurement_basis=MeasurementBasis.AC_GENERATION),
        inverter_capacity_mw=95,
    )

    assert "export_limit_below_inverter_capacity" in served.reasons(TOMORROW)
    assert served.health() == (1, 0)


def _with_an_earlier_row(served: ForecastPlant, *, limit: float, panels: float) -> None:
    revise_plant_declaration(*served.scope(), served.parameters(), inverter_capacity_mw=None)
    for operation in (
        Correct(Row(1, FIRST_DAY, limit, panels)),
        Add(Row(0, TODAY - 10 * DAY, 100, 130)),
    ):
        _change_capacity(served, operation)


def _inverter_capacities(served: ForecastPlant) -> list[tuple[float | None, str | None]]:
    return [
        (row.inverter_capacity_mw, row.provenance.get("inverter_capacity_mw"))
        for row in capacity_rows(current_capacity(served.plant.pk))
    ]


def _save_settings(
    served: ForecastPlant, basis: MeasurementBasis, power: float | None, **changes: Any
) -> list[tuple[float | None, str | None]]:
    revise_plant_declaration(
        *served.scope(),
        served.parameters(measurement_basis=basis, **changes),
        inverter_capacity_mw=power,
    )
    return _inverter_capacities(served)


def _change_capacity(served: ForecastPlant, operation: Add | Correct) -> None:
    save_capacity(*served.scope(), current_capacity(served.plant.pk).revision, operation)


def _declare_earlier_row(
    served: ForecastPlant, *, limit: float, stations: tuple[CapacityStation, ...] = ()
) -> None:
    earlier = capacity_rows(current_capacity(served.plant.pk))[0]
    region = served.plant.region
    save_capacity(
        Platform(User.objects.get(is_superuser=True)),
        region.tenant_id,
        region.pk,
        served.plant.pk,
        current_capacity(served.plant.pk).revision,
        DeclareLayout(
            entry=earlier.entry,
            export_limit_mw=limit,
            inverter_capacity_mw=None,
            arrays=earlier.arrays,
            stations=stations,
            storage=earlier.storage,
            other_generation=earlier.other_generation,
        ),
    )


def test_an_earlier_period_without_an_inverter_capacity_follows_the_present_one(
    served: ForecastPlant,
) -> None:
    _with_an_earlier_row(served, limit=95, panels=120)

    def save(basis: MeasurementBasis, power: float | None) -> list[tuple[float | None, str | None]]:
        return _save_settings(served, basis, power)

    assert save(MeasurementBasis.NET_EXPORT, 90) == [(None, None), (90, None)]
    assert save(MeasurementBasis.AC_GENERATION, 90) == [(90, "derived"), (90, None)]
    assert "missing_inverter_capacity" not in served.reasons(TOMORROW)
    assert save(MeasurementBasis.AC_GENERATION, 85) == [(85, "derived"), (85, None)]
    assert save(MeasurementBasis.NET_EXPORT, 85) == [(None, None), (85, None)]


def test_added_inverters_leave_the_periods_before_them_alone(served: ForecastPlant) -> None:
    _with_an_earlier_row(served, limit=95, panels=120)
    _save_settings(served, MeasurementBasis.AC_GENERATION, 90)
    _change_capacity(served, Add(Row(0, TODAY, 125, 150)))

    assert _save_settings(served, MeasurementBasis.AC_GENERATION, 120) == [
        (90, "derived"),
        (90, None),
        (120, None),
    ]


def test_corrected_panels_of_an_earlier_period_do_not_block_the_settings(
    served: ForecastPlant,
) -> None:
    _with_an_earlier_row(served, limit=95, panels=120)
    kept = _save_settings(served, MeasurementBasis.AC_GENERATION, 90)
    _change_capacity(served, Correct(Row(1, FIRST_DAY, 95, 80)))

    assert _save_settings(served, MeasurementBasis.AC_GENERATION, 90, name="Renamed") == kept
    with pytest.raises(DomainError) as refused:
        _save_settings(served, MeasurementBasis.AC_GENERATION, 85)
    assert date_format(FIRST_DAY, "j F Y") in refused.value.messages[0]


def test_a_period_that_cannot_take_the_inverter_capacity_refuses_only_a_new_one(
    served: ForecastPlant,
) -> None:
    _with_an_earlier_row(served, limit=95, panels=120)
    _save_settings(served, MeasurementBasis.AC_GENERATION, 90)
    _declare_earlier_row(served, limit=80)
    lacking = [(None, None), (90, None)]

    assert _save_settings(served, MeasurementBasis.AC_GENERATION, 90, name="Renamed") == lacking
    with pytest.raises(DomainError) as refused:
        _save_settings(served, MeasurementBasis.AC_GENERATION, 85)
    assert refused.value.field == "inverter_capacity_mw"
    assert _inverter_capacities(served) == lacking
    assert _save_settings(served, MeasurementBasis.AC_GENERATION, 80) == [
        (80, "derived"),
        (80, None),
    ]


@pytest.mark.parametrize(("second_station", "taken"), [(30, 60), (None, 90)])
def test_an_earlier_period_takes_the_total_of_its_stations_where_all_are_recorded(
    served: ForecastPlant, second_station: float | None, taken: float
) -> None:
    _with_an_earlier_row(served, limit=95, panels=120)
    stations = (
        CapacityStation(1, ac_capacity_mw=30),
        CapacityStation(2, ac_capacity_mw=second_station),
    )
    _declare_earlier_row(served, limit=95, stations=stations)

    assert _save_settings(served, MeasurementBasis.AC_GENERATION, 90) == [
        (taken, "derived"),
        (90, None),
    ]
    assert capacity_rows(current_capacity(served.plant.pk))[0].stations == stations


@pytest.mark.parametrize(("limit", "panels"), [(80, 120), (95, 80)])
def test_an_earlier_period_with_less_power_than_the_inverters_refuses_inverter_output(
    served: ForecastPlant, limit: float, panels: float
) -> None:
    _with_an_earlier_row(served, limit=limit, panels=panels)

    with pytest.raises(DomainError) as refused:
        revise_plant_declaration(
            *served.scope(),
            served.parameters(measurement_basis=MeasurementBasis.AC_GENERATION),
            inverter_capacity_mw=90,
        )

    assert refused.value.field == "inverter_capacity_mw"
    assert date_format(FIRST_DAY, "j F Y") in refused.value.messages[0]
    assert _inverter_capacities(served) == [(None, None), (None, None)]


def test_inverter_output_is_not_saved_without_the_inverter_capacity(
    served: ForecastPlant,
) -> None:
    with pytest.raises(DomainError) as refused:
        revise_plant_declaration(
            *served.scope(),
            served.parameters(measurement_basis=MeasurementBasis.AC_GENERATION),
            inverter_capacity_mw=None,
        )

    assert refused.value.field == "inverter_capacity_mw"
    assert served.forecast(TOMORROW)["result"] is not None

    revise_plant_declaration(*served.scope(), served.parameters(), inverter_capacity_mw=None)
    assert served.forecast(TOMORROW)["result"] is not None
