from datetime import date, timedelta

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.epias import (
    CREDENTIALS_MISSING,
    TIMEZONE,
    EpiasClient,
    EpiasCredentialsError,
    EpiasScheduleUnit,
)
from pyracast.forecasts.validation import validate_binding
from pyracast.metering import official_schedules
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleJob,
    OfficialScheduleMapping,
)
from pyracast.metering.official_schedules import OfficialScheduleUnitInput
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin import official_schedule_catalog
from tests.support.browser import run_spec, seed_accounts
from tests.support.domain import FakeAdapter, plant_today
from tests.support.gateway import Gateway
from tests.support.official_schedule import stored_snapshot, verified_schedule

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


class _Catalog(EpiasClient):
    def __init__(self) -> None:
        self.lookups: list[date] = []

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert organization_id == 31
        self.lookups.append(target_date)
        if len(self.lookups) == 1:
            raise EpiasCredentialsError(CREDENTIALS_MISSING)
        return (
            EpiasScheduleUnit(841, "40W000000000841Z", "Verified solar block"),
            EpiasScheduleUnit(842, "40W000000000842Z", "Other market unit"),
        )


def test_operator_recovers_market_catalog_and_queues_bounded_history(
    web_gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts = seed_accounts()
    system = accounts.system
    now = timezone.now()
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), now)
    approve_region(
        system.admin, system.region.pk, system.binding.pk, now, verified_market_code=False
    )
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Browser solar plant"),
        Values(12, 16),
    )
    catalog = _Catalog()
    monkeypatch.setattr(official_schedule_catalog, "get_epias_client", lambda: catalog)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: catalog)
    today = now.astimezone(TIMEZONE).date()
    first, last = today - timedelta(days=2), today - timedelta(days=1)
    verified = verified_schedule(
        system,
        first,
        now,
        name="Verified solar plant",
        site_id="verified-solar-plant",
        latitude=39,
        provider_plant_id=788,
        plant_eic="40W000000000788C",
        unit=OfficialScheduleUnitInput(31, 843, "40W000000000843U"),
    )
    basis = verified_schedule(
        system,
        first,
        now,
        name="Basis solar plant",
        site_id="basis-solar-plant",
        latitude=38,
        provider_plant_id=789,
        plant_eic="40W000000000789A",
        unit=OfficialScheduleUnitInput(31, 844, "40W000000000844S"),
    )
    stored_snapshot(basis, first, now)
    stored_snapshot(basis, last, now)
    failed = OfficialScheduleJob.objects.create(
        mapping=basis,
        target_date=today,
        available_at=now,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
        attempts=1,
    )
    run_spec(
        "official-schedules.spec.ts",
        web_gateway,
        BROWSER_CONSOLE_EMAIL=accounts.console.email,
        BROWSER_ADMIN_PASSWORD=accounts.password,
        BROWSER_CONSOLE_RECOVERY_CODES=accounts.console_codes,
        BROWSER_KGUP_REGION=str(system.region.pk),
        BROWSER_KGUP_VERIFIED_REGION=str(verified.plant.region_id),
        BROWSER_KGUP_BASIS_REGION=str(basis.plant.region_id),
        BROWSER_KGUP_FIRST=first.isoformat(),
        BROWSER_KGUP_LAST=last.isoformat(),
    )
    mapping = OfficialScheduleMapping.objects.get(plant=plant)
    [selected] = list(mapping.units.all())
    assert (mapping.starts_on, selected.uevcb_id) == (first, 841)
    assert set(
        OfficialScheduleJob.objects.filter(mapping=mapping).values_list("target_date", flat=True)
    ) == {first, last}
    assert set(
        OfficialScheduleJob.objects.filter(mapping=verified).values_list("target_date", flat=True)
    ) == {first, last}
    assert not verified.basis_confirmations.exists()
    assert basis.basis_confirmations.get().measurement_basis == "net_export"
    failed.refresh_from_db()
    assert failed.status == EpiasJobStatus.PENDING
    assert catalog.lookups == [first, first]
