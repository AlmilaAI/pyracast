"""One plant whose October 2026 is measured, planned and forecast by the hour."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import cos, pi
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    EpiasConnection,
    EpiasSourceKind,
    MeterEdition,
    MeterEnergyUnit,
    MeterProvider,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterRequest,
    OfficialScheduleMapping,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedules import production_plant_code
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob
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
        issue = self.read.issue(
            _offset(day),
            slot_at=at,
            issued_at=at,
            by_hour={hour: float(energy.get(hour, 0)) for hour in range(24)},
        )
        published(issue)


def published(issue: MethodIssue, finished: datetime | None = None) -> MethodSlotJob:
    job, _ = MethodSlotJob.objects.get_or_create(
        plant=issue.plant, slot_at=issue.reference_at, defaults={"available_at": issue.reference_at}
    )
    MethodCheck.objects.create(
        job=job,
        check_at=issue.issued_at,
        started_at=issue.issued_at,
        finished_at=finished or issue.issued_at,
        runs=[],
        issued=[
            {
                "label": issue.slot_at.astimezone(UTC).isoformat(),
                "day": issue.target_date.isoformat(),
            }
        ],
        late_days=[],
        meter_day_complete=True,
    )
    return job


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


def record_settlement_receipt(
    plant_fixture: ComparedPlant,
    first_day: date,
    last_day: date,
    *,
    acquired_at: datetime,
) -> MeterReceipt:
    _, connection = plant_fixture.source
    connection.settlement_plant_id = 77
    connection.save(update_fields=("settlement_plant_id",))
    start, _ = local_day_bounds(first_day, MARKET_ZONE.key)
    _, end = local_day_bounds(last_day, MARKET_ZONE.key)
    sha = "a" * 64
    edition = MeterEdition.objects.create(
        provider=MeterProvider.EPIAS,
        product=EpiasSourceKind.SETTLEMENT_INJECTION,
        market_zone=MARKET_ZONE.key,
        provider_identifier=77,
        wire_start_day=first_day,
        wire_end_day=last_day,
        period_start=start,
        period_end=end,
        normalization_contract="epias-v1",
        edition_key=f"content:{sha}",
        content_sha256=sha,
        energy_unit=MeterEnergyUnit.MWH,
        readings={},
        raw_items=[],
        expected_hours=24,
        reported_hours=24,
        period_complete=True,
        day_completeness={},
        first_acquired_at=acquired_at,
    )
    req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        endpoint="https://seffaflik.epias.com.tr/v1/generation/data/injection-quantity",
        provider=MeterProvider.EPIAS,
        product=EpiasSourceKind.SETTLEMENT_INJECTION,
        market_zone=MARKET_ZONE.key,
        provider_identifier=77,
        wire_start_day=first_day,
        wire_end_day=last_day,
        period_start=start,
        period_end=end,
        normalization_contract="epias-v1",
        requested_at=acquired_at,
    )
    return MeterReceipt.objects.create(
        request=req,
        outcome=MeterReceiptOutcome.ADMITTED,
        edition=edition,
        acquired_at=acquired_at,
        recorded_at=acquired_at,
    )
