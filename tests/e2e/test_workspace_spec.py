from datetime import date, timedelta

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess
from pyracast.local_time import local_day_bounds
from pyracast.notifications.models import ReminderSchedule
from pyracast.plants import operations
from pyracast.plants.capacity import Values, local_day
from pyracast.plants.models import CapacityOrigin, Plant, PlantCapacity, ProductionObservation
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime
from pyracast.regions.models import RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.browser import (
    issue_forecast_days,
    run_spec,
    seed_accounts,
    seed_forecast_days,
    seed_other_workspace,
)
from tests.support.domain import NOW
from tests.support.gateway import Gateway
from tests.support.method_issues import capacity_of
from tests.support.notifications import schedule_addresses

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def test_a_member_configures_plants_production_and_forecast_mail(
    web_gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin to midday in plant time so the browser outage (now - 10 min) never crosses midnight into
    # yesterday's meter history, which would queue a forecast renewal without a worker running.
    midday = local_day_bounds(local_day(timezone.now(), "Europe/Istanbul"), "Europe/Istanbul")[
        0
    ] + timedelta(hours=12)
    monkeypatch.setattr(timezone, "now", lambda: midday)
    accounts = seed_accounts()
    system = accounts.system
    days = seed_forecast_days(system)
    other = seed_other_workspace()
    create_plant = operations.create_plant

    def create_with_issues(
        access: WorkspaceAccess,
        tenant_id: int,
        region_id: int,
        parameters: PlantParameters,
        capacity: Values,
        *,
        regime: InitialRegime | None = None,
    ) -> Plant:
        plant = create_plant(access, tenant_id, region_id, parameters, capacity, regime=regime)
        issue_forecast_days(plant, days, system.admin)
        return plant

    monkeypatch.setattr(operations, "create_plant", create_with_issues)

    run_spec(
        "workspace.spec.ts",
        web_gateway,
        BROWSER_EMAIL=system.member.email,
        BROWSER_PASSWORD=accounts.password,
        BROWSER_NOW=days.now.isoformat(),
        BROWSER_DATE=days.target.isoformat(),
        BROWSER_TODAY=days.today.isoformat(),
        BROWSER_DATE_ROWS="12",
        BROWSER_TODAY_ROWS="24",
        BROWSER_HISTORY_DATE=days.history.isoformat(),
        BROWSER_OTHER_TENANT=str(other.tenant.pk),
        BROWSER_OTHER_REGION=str(other.region.pk),
    )

    plant = Plant.objects.select_related("current_configuration").get(
        region=system.region, name="Browser plant"
    )
    configuration = plant.current_configuration
    assert configuration is not None
    capacity = capacity_of(plant)
    row = capacity.rows.get()
    # Revision 1 is onboarding, revision 2 is issue_forecast_days enrolling capacity,
    # and revision 3 is the single settings save changing mount and inverter AC.
    assert list(
        PlantCapacity.objects.filter(plant=plant)
        .order_by("revision")
        .values_list("revision", "origin")
    ) == [
        (1, CapacityOrigin.WORKSPACE),
        (2, CapacityOrigin.SYSTEM),
        (3, CapacityOrigin.WORKSPACE),
    ]
    assert capacity.revision == 3
    assert row.dc_capacity_mw == 130
    assert row.export_limit_mw == 100
    assert row.inverter_capacity_mw == 100
    assert configuration.revision == 2
    assert configuration.production_start == date(2024, 12, 31)
    assert row.arrays.get().mount == "fixed"
    system.region.refresh_from_db()
    assert system.region.deleted_at is None
    revisions = list(ProductionObservation.objects.filter(plant=plant).order_by("id"))
    assert [row.energy_mwh for row in revisions] == [1.25, 2.5, 2.5, 1.25]
    assert [row.is_reverted for row in revisions] == [False, False, True, False]
    assert [row.is_current for row in revisions] == [False, False, False, True]
    assert [row.supersedes_id for row in revisions] == [None, *(row.pk for row in revisions[:-1])]
    observation = revisions[-1]
    assert observation.energy_mwh == 1.25
    assert observation.configuration_id != plant.current_configuration_id
    assert observation.configuration.revision == 1
    reminder = ReminderSchedule.objects.get(configured_by=system.member, region=system.region)
    assert reminder.enabled
    assert schedule_addresses(reminder) == [
        "forecast-one@example.test",
        "forecast-two@example.test",
    ]


def test_a_customer_opens_workspaces_in_en_and_tr(web_gateway: Gateway) -> None:
    accounts = seed_accounts()
    system = accounts.system
    set_review_status(system.region, RegionStatus.APPROVED, now=NOW)

    run_spec(
        "workspace-opening.spec.ts",
        web_gateway,
        BROWSER_EMAIL=system.member.email,
        BROWSER_PASSWORD=accounts.password,
    )

    names = list(
        system.member.membership_set.order_by("tenant_id").values_list("tenant__name", flat=True)
    )
    assert names == [system.tenant.name, "North Solar", "East Solar", "Güney Enerji"]
