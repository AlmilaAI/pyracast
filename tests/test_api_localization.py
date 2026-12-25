import pytest
from django.test import Client
from django.utils import translation

from pyracast.accounts.authorization import Member
from pyracast.notifications.models import NotificationSettings
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.operations import request_location_change
from tests.support.domain import make_system, plant_today
from tests.support.errors import raises_code
from tests.support.notifications import member_bound

pytestmark = pytest.mark.django_db(transaction=True)


def test_turkish_api_validation_preserves_field_names_and_error_code() -> None:
    system = make_system(approved=True)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/sites/"
    site = {
        "name": "PV",
        "latitude": 41,
        "longitude": 30,
        "mount_card": "ground_fixed",
        "direction": "south",
        "dc_capacity_mw": 1,
        "permitted_power_mw": 1,
        "production_start": plant_today(),
        "licence_choice": "licensed",
        "seller": "self",
        "site_equipment": "none",
    }
    response = client.post(
        path,
        {**site, "extra": True},
        content_type="application/json",
        HTTP_ACCEPT_LANGUAGE="tr",
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "invalid_request",
        "message": "Bir sorun oluştu. Tekrar deneyin.",
    }
    del site["production_start"]
    response = client.post(
        path,
        site,
        content_type="application/json",
        HTTP_ACCEPT_LANGUAGE="tr",
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "invalid_request",
        "message": "İşaretli değerleri kontrol edip tekrar deneyin.",
        "fields": {"production_start": "Üretime başlama tarihini seçin."},
    }


def test_location_reason_is_presented_in_turkish_without_changing_domain_contract() -> None:
    system = make_system(approved=True)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/location-change-requests/"
    values = {"expected_revision": 2, "latitude": 41, "longitude": 30}
    response = client.post(path, values, content_type="application/json", HTTP_ACCEPT_LANGUAGE="tr")
    assert response.status_code == 409
    assert response.json() == {
        "code": "region_revision_changed",
        "message": "Santralin konumu bu arada değişti. Güncel konumu kontrol edip tekrar deneyin.",
    }
    with (
        translation.override("tr"),
        raises_code("region_revision_changed"),
    ):
        request_location_change(
            Member(system.member),
            system.region.pk,
            system.tenant.pk,
            expected_revision=2,
            latitude=41,
            longitude=30,
        )


@pytest.mark.parametrize(
    ("language", "detail"),
    [
        ("en", "This plant allows at most 2 distinct recipient addresses in total."),
        ("tr", "Bu santral toplam en fazla 2 farkl\u0131 al\u0131c\u0131 adresine izin verir."),
    ],
)
def test_reminder_limit_translates_parameters_without_changing_english(
    language: str, detail: str
) -> None:
    system = make_system(approved=True)
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 2})
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    response = client.put(
        path,
        member_bound(
            client,
            path,
            {
                "enabled": False,
                "include_workspace_members": False,
                "recipients": ["one@example.com", "two@example.com", "three@example.com"],
                "language": "en",
                "expected_revision": 0,
            },
        ),
        content_type="application/json",
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "recipient_limit_exceeded",
        "message": detail,
        "fields": {"recipients": detail},
    }


def test_turkish_forecast_date_validation_preserves_its_code() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="PV"),
        Values(1, 1),
    )
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/forecast/"
    response = client.get(
        path,
        {"date": "9999-12-31"},
        HTTP_ACCEPT_LANGUAGE="tr",
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "date_out_of_range",
        "message": "Seçilen veri bu tarih için yok. Başka bir tarih seçin.",
    }
# Run once beside this change.
