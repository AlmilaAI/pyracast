from datetime import timedelta

import pytest

from pyracast.accounts.authorization import Member, Platform
from pyracast.connections.models import ProviderAccount
from pyracast.errors import DomainError, ErrorCode
from pyracast.plants.activation import ActivationBlocker, activate_calibration, activation_blocker
from pyracast.plants.models import CalibrationActivation, CalibrationRun, PlantConfiguration
from pyracast.plants.operations import request_calibration, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.preparation import prepare_calibration
from tests.support.domain import NOW, declared_start
from tests.support.ob4 import APPROVED_AT, SiteFree, approve_without_site
from tests.support.ob4 import site_free as site_free
from tests.support.plant_operations import make_provider_plant, ready_run, request_run

pytestmark = pytest.mark.django_db(transaction=True)


def test_plant_without_a_provider_site_does_not_start_calibration(site_free: SiteFree) -> None:
    assert approve_without_site(site_free).status_code == 302
    site_free.plant.refresh_from_db()
    configuration_id = site_free.plant.current_configuration_id
    assert configuration_id is not None

    assert prepare_calibration(site_free.plant.pk) is None
    with pytest.raises(DomainError) as refusal:
        request_calibration(
            Platform(site_free.operator),
            site_free.tenant.pk,
            site_free.region.pk,
            site_free.plant.pk,
            configuration_id=configuration_id,
            start_date=APPROVED_AT.date() - timedelta(days=14),
            end_date=APPROVED_AT.date() - timedelta(days=1),
        )

    assert refusal.value.code == ErrorCode.CONFIGURATION_CHANGED
    assert refusal.value.messages == ["No new forecast data is arriving for this plant."]
    assert not CalibrationRun.objects.exists()


def test_an_approved_plant_can_save_details_with_a_disabled_provider_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    ProviderAccount.objects.filter(pk=system.account.pk).update(enabled=False)

    updated = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            measurement_basis="ac_generation",
            name=plant.name,
        ),
    )

    configuration = updated.current_configuration
    assert configuration is not None
    assert configuration.revision == 2
    assert configuration.measurement_basis == "ac_generation"
    assert configuration.production_start == declared_start(plant)
    assert configuration.binding_id == system.binding.pk
    assert (configuration.latitude, configuration.longitude, configuration.timezone) == (
        40,
        29,
        "Europe/Istanbul",
    )
    assert configuration.region_revision == 1


def test_calibration_request_and_activation_still_require_an_authorized_provider_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    run = ready_run(system, plant)
    assert plant.current_configuration_id is not None
    current = PlantConfiguration.objects.get(pk=plant.current_configuration_id)
    assert activation_blocker(plant, current, run, NOW) is None
    ProviderAccount.objects.filter(pk=system.account.pk).update(enabled=False)
    current = PlantConfiguration.objects.get(pk=current.pk)

    with pytest.raises(DomainError) as request_refusal:
        request_run(system, plant)
    with pytest.raises(DomainError) as activation_refusal:
        activate_calibration(
            Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
        )

    for refusal in (request_refusal, activation_refusal):
        assert refusal.value.code == ErrorCode.CONFIGURATION_CHANGED
        assert refusal.value.messages == ["No new forecast data is arriving for this plant."]
    assert activation_blocker(plant, current, run, NOW) == ActivationBlocker.CONFIGURATION_CHANGED
    assert CalibrationRun.objects.filter(plant=plant).count() == 1
    assert not CalibrationActivation.objects.filter(plant=plant).exists()
