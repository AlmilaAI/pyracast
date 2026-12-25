"""One plant whose October 2026 is measured, planned and forecast by the hour."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal
from math import cos, pi

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    EpiasConnection,
    OfficialScheduleMapping,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedules import production_plant_code
from pyracast.outreach.people import Firm
from pyracast.plants.models import MeasurementBasis, MethodIssue, PlantConfiguration
from tests.support.meter_periods import meter_source
from tests.support.official_schedule import record_link
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import SeriesReads, official_day

OCTOBER = date(2026, 10, 1)
DAYS = [OCTOBER + timedelta(days=offset) for offset in range(31)]
_TODAY = date(2026, 11, 9)


def output(hour: int) -> int:
    """MWh of a clear day around the solar noon of the plant."""
    angle = (hour + 0.5 - 12.6) / 11 * pi
    return round(50 * cos(angle)) if abs(angle) < pi / 2 else 0


def energies(error: int = 0, *, factor: float = 1) -> dict[int, int]:
    """The output with the same error in every hour of the day that has any."""
    return {hour: round(output(hour) * factor) + error for hour in range(24) if output(hour)}


@dataclass(frozen=True)
class ComparedPlant:
    read: SeriesReads
    source: tuple[PlantConfiguration, EpiasConnection]
    mapping: OfficialScheduleMapping

    @property
    def firm(self) -> Firm:
        return Firm(self.read.system.tenant.name, self.read.system.tenant.pk)

    def measure(
        self,
        day: date,
        energy: Mapping[int, int],
        *,
        minute: int = 0,
        kind: str = "realtime_generation",
    ) -> None:
        values: list[str | None] = [str(energy.get(hour, 0)) for hour in range(24)]
        acquisition(self.source, kind, day=day, minute=minute, values=values)

    def recalculate(self, day: date, energy: Mapping[int, int]) -> MethodIssue:
        def edit(hourly: dict[str, object]) -> None:
            intervals = hourly["intervals"]
            assert isinstance(intervals, list)
            for hour, interval in enumerate(intervals):
                interval["energy_mwh"] = energy.get(hour, 0)

        return self.read.retrospective(_offset(day), time(8), edit_hourly_result=edit)

    def issue(
        self,
        day: date,
        energy: Mapping[int, int],
        *,
        clock: time = time(8),
        days_before: int = 1,
    ) -> None:
        start, _ = local_day_bounds(day - timedelta(days=days_before), "Europe/Istanbul")
        at = start + timedelta(hours=clock.hour, minutes=clock.minute)
        self.read.issue(
            _offset(day),
            slot_at=at,
            issued_at=at,
            by_hour={hour: float(energy.get(hour, 0)) for hour in range(24)},
        )


def _offset(day: date) -> int:
    return (day - _TODAY).days


def planned_plant(read: SeriesReads) -> ComparedPlant:
    """The first KGÜP misses every October hour by 4 MWh."""
    configuration = read.plant.current_configuration
    assert configuration is not None
    mapping = OfficialScheduleMapping.objects.create(
        plant=read.plant,
        starts_on=OCTOBER,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        plant_eic=production_plant_code(read.plant.pk),
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping, organization_id=17, uevcb_id=29, uevcb_eic="40W0123456789ABC"
    )
    record_link(mapping)
    plan = {hour: Decimal(value) for hour, value in energies(4).items()}
    for day in DAYS:
        official_day(read, mapping, _offset(day), energy=plan)
    connection = meter_source(read.plant, read.system.member)
    return ComparedPlant(read, (configuration, connection), mapping)


def recalculated_plant(
    read: SeriesReads, *, without_output: Collection[date] = ()
) -> ComparedPlant:
    """Our recalculated forecast misses every hour by 3 MWh."""
    plant = planned_plant(read)
    for day in DAYS:
        plant.recalculate(day, energies(3))
        if day not in without_output:
            plant.measure(day, energies())
    return plant


def team_member(plant: ComparedPlant) -> User:
    user = User.objects.create_user(
        "ayse", "ayse@firma.example", first_name="Ayşe", last_name="Gök"
    )
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    Membership.objects.create(tenant=plant.read.system.tenant, user=user, role=WorkspaceRole.VIEWER)
    return user
