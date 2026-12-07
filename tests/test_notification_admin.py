from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from pyracast.notifications.models import NotificationDelivery, NotificationSettings
from pyracast.plants.models import Plant
from tests.support.api import verified_admin
from tests.support.domain import make_system
from tests.support.notifications import freeze, ready

pytestmark = pytest.mark.django_db(transaction=True)


def test_delivery_search_finds_plant_and_location_names_but_no_addresses() -> None:
    delivery = ready()
    plant = Plant.objects.create(region=delivery.schedule.region, name="Boundary Ridge Solar")
    client, _ = verified_admin()
    records = reverse("admin:notifications_notificationdelivery_changelist")

    by_plant = client.get(records, {"q": plant.name})
    by_location = client.get(records, {"q": delivery.schedule.region.name})
    by_address = [
        client.get(records, {"q": address})
        for address in (
            "default@example.com",
            "DEFAULT@example.com",
            "nobody@example.com",
        )
    ]
    detail = client.get(
        reverse("admin:notifications_notificationdelivery_change", args=(delivery.pk,))
    )

    assert list(by_plant.context["cl"].result_list) == [delivery]
    assert list(by_location.context["cl"].result_list) == [delivery]
    assert [response.context["cl"].result_count for response in by_address] == [0, 0, 0]
    assert detail.status_code == 200
    assert b"default@example.com" not in detail.content
    assert b'<div class="readonly">1</div>' in detail.content


@pytest.mark.parametrize(("language", "label"), [("en", "Plant"), ("tr", "Santral")])
def test_delivery_pages_name_the_plant_or_its_location(language: str, label: str) -> None:
    delivery = ready()
    region = delivery.schedule.region
    client, _ = verified_admin()
    client.defaults["HTTP_ACCEPT_LANGUAGE"] = language
    records = reverse("admin:notifications_notificationdelivery_changelist")
    record = reverse("admin:notifications_notificationdelivery_change", args=(delivery.pk,))
    for name in (region.name, "Boundary Ridge Solar"):
        listed = client.get(records)
        detail = client.get(record)
        assert listed.status_code == detail.status_code == 200
        assert f">{label}</".encode() in listed.content
        assert f'<td class="field-plant_name">{name}</td>'.encode() in listed.content
        assert f"<label>{label}:</label>".encode() in detail.content
        assert f'<div class="readonly">{name}</div>'.encode() in detail.content
        if name == region.name:
            Plant.objects.create(region=region, name="Boundary Ridge Solar")


def test_the_delivery_list_reads_a_fixed_number_of_queries() -> None:
    first = ready()
    client, _ = verified_admin()
    url = reverse("admin:notifications_notificationdelivery_changelist")
    client.get(url)
    with CaptureQueriesContext(connection) as few:
        one = client.get(url)
    for hours in range(1, 5):
        offset = timedelta(hours=hours)
        delivery = NotificationDelivery.objects.create(
            schedule=first.schedule,
            region_revision=first.region_revision,
            scheduled_for=first.scheduled_for + offset,
            available_at=first.available_at + offset,
            preparation_deadline=first.preparation_deadline + offset,
        )
        freeze(delivery, ["second@example.com"])
    with CaptureQueriesContext(connection) as many:
        five = client.get(url)
    assert one.context["cl"].result_count == 1
    assert five.context["cl"].result_count == 5
    assert len(few.captured_queries) == len(many.captured_queries)


def test_stock_settings_page_is_read_only_and_members_see_the_global_limit() -> None:
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 8})
    client, _ = verified_admin()
    url = reverse("admin:notifications_notificationsettings_change", args=(1,))
    response = client.get(url)
    assert response.status_code == 200
    assert b'name="max_recipients"' not in response.content
    assert client.post(url, {"max_recipients": 9, "_save": "Save"}).status_code == 403
    records = "/admin/notifications/notificationsettings/"
    assert client.post(f"{records}add/", {"max_recipients": 12}).status_code == 404
    assert client.post(f"{records}1/delete/", {"post": "yes"}).status_code == 404
    assert NotificationSettings.objects.get().max_recipients == 8
    system = make_system()
    member = Client()
    member.force_login(system.member)
    response = member.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/")
    assert response.status_code == 200
    assert response.json()["recipient_limit"] == 8


@pytest.mark.parametrize("identity", ["anonymous", "member", "staff", "unverified_admin"])
def test_reminder_limit_settings_require_verified_platform_admin(identity: str) -> None:
    settings, _ = NotificationSettings.objects.get_or_create(pk=1)
    client = Client()
    if identity != "anonymous":
        user = User.objects.create_user(
            username=identity,
            is_staff=identity in {"staff", "unverified_admin"},
            is_superuser=identity == "unverified_admin",
        )
        client.force_login(user)
    url = reverse("admin:notifications_notificationsettings_change", args=(1,))
    assert client.get(url).status_code == 302
    assert client.post(url, {"max_recipients": 50}).status_code == 302
    settings.refresh_from_db()
    assert settings.max_recipients == 5
