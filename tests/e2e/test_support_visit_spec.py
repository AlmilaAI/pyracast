from decimal import ROUND_HALF_UP, Decimal

import pytest
from django.apps import apps

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import SupportRead
from pyracast.plants.capacity import Values
from pyracast.plants.models import MethodIssue
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.browser import (
    issue_forecast_days,
    live_settings,
    run_spec,
    seed_accounts,
    seed_forecast_days,
    seed_other_workspace,
)
from tests.support.gateway import Gateway

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def test_a_support_visit_opens_forecast_edits_with_a_passkey_and_leaves(
    web_gateway: Gateway,
) -> None:
    accounts = seed_accounts()
    system = accounts.system
    days = seed_forecast_days(system)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            name="Visit forecast plant",
            production_start=days.history,
            mounting_type="fixed",
            inverter_capacity_mw=100,
        ),
        Values(100, 130),
    )
    issue_forecast_days(plant, days, system.admin)
    issued = MethodIssue.objects.get(plant=plant, target_date=days.target)
    assert issued.payloads is not None
    # The screen rounds the float's shortest decimal, as JSON carries it and Intl formats it.
    energy = Decimal(str(issued.payloads["60"]["daylight"]["energy_mwh"]))
    assert energy > 0
    total = energy.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    other = seed_other_workspace()
    origin = f"http://localhost:{web_gateway.server_port}"
    with live_settings(origin):
        run_spec(
            "support-visit.spec.ts",
            web_gateway,
            origin=origin,
            BROWSER_CONSOLE_EMAIL=accounts.console.email,
            BROWSER_ADMIN_PASSWORD=accounts.password,
            BROWSER_CONSOLE_RECOVERY_CODES=accounts.console_codes,
            BROWSER_SUPPORT_TENANT=str(accounts.system.tenant.pk),
            BROWSER_SUPPORT_OTHER=str(other.tenant.pk),
            BROWSER_DATE=days.target.isoformat(),
            BROWSER_FORECAST_TOTAL=f"{total:,.2f} MWh",
        )
    assert SupportRead.objects.filter(
        visit__user=accounts.console,
        visit__tenant_id=system.tenant.pk,
        resource="regions/plants/forecast",
        site_id=system.region.pk,
    ).exists()
    changes = apps.get_model("accounts", "SupportChange").objects.filter(
        visit__user=accounts.console, visit__tenant_id=system.tenant.pk
    )
    assert list(changes.values_list("method", "resource", "site_id")) == [
        ("PUT", "regions/plants", system.region.pk)
    ]
    editing = apps.get_model("accounts", "SupportEditing").objects.filter(
        visit__user=accounts.console
    )
    assert list(editing.order_by("at", "pk").values_list("editing", flat=True)) == [True, False]
