import pytest

from pyracast.accounts.authorization import Member
from pyracast.metering.models import EpiasConnection
from pyracast.notifications.models import NotificationSettings
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.browser import (
    run_spec,
    seed_accounts,
    seed_forecast_days,
    seed_other_workspace,
    seed_review,
)
from tests.support.domain import plant_today, with_provider_site
from tests.support.gateway import Gateway

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def test_an_mfa_administrator_reviews_a_plant_and_changes_settings_under_csp(
    web_gateway: Gateway,
) -> None:
    accounts = seed_accounts()
    system = with_provider_site(accounts.system)
    seed_forecast_days(system)
    review = seed_review(system, seed_other_workspace())
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Solar array", production_start=plant_today()),
        Values(12, 16),
    )
    directory_name = "Northern Ridge Solar Production and Grid Connection Station " * 4
    EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=716,
        name=directory_name.strip(),
        eic="40X0000000000001",
        connected_by=accounts.console,
        enabled=False,
        reconnect_required=True,
    )

    run_spec(
        "admin-csp.spec.ts",
        web_gateway,
        BROWSER_ADMIN_EMAIL=accounts.system.admin.email,
        BROWSER_ADMIN_PASSWORD=accounts.password,
        BROWSER_ADMIN_RECOVERY_CODES=accounts.admin_codes,
        BROWSER_REVIEW_REGION=str(review.region.pk),
        BROWSER_PRODUCTION_REGION=str(system.region.pk),
        BROWSER_PRODUCTION_DIRECTORY_NAME=directory_name.strip(),
    )

    review.region.refresh_from_db()
    review.location_change.refresh_from_db()
    assert review.region.status == "approved"
    assert review.location_change.status == "rejected"
    assert NotificationSettings.objects.get().max_recipients == 6
