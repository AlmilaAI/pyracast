from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from pyracast.accounts.models import Membership
from tests.support.weather_loads import TODAY, WeatherScenario
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def test_import_runs_beside_the_weather_feed_without_changing_it(
    weather: WeatherScenario,
) -> None:
    from pyracast.plants.models import ProductionImportJob

    plant = weather.plant()
    opened = weather.feeds(plant).get()
    client = Client()
    tenant = plant.region.tenant_id
    client.force_login(Membership.objects.get(tenant_id=tenant).user)
    url = f"/api/tenants/{tenant}/regions/{plant.region_id}/plants/{plant.pk}/production/imports/"
    day = TODAY - timedelta(days=10)
    payload = f"Start,End,MW\n{day} 12:00,{day} 13:00,20\n".encode()
    response = client.post(url, {"file": SimpleUploadedFile("meter.csv", payload)})
    assert response.status_code == 201
    job = ProductionImportJob.objects.get()
    feed, message = weather.publish()
    assert (feed.actor_name, feed.args) == ("deliver_weather_feed", (opened.pk,))
    assert (message.actor_name, message.args) == ("import_production_history", (job.pk,))
    weather.actors[message.actor_name](job.pk)
    assert (
        client.post(
            f"{url}{job.pk}/confirm/", {"review_version": 1}, content_type="application/json"
        ).status_code
        == 200
    )
    weather.reconcile()
    assert weather.feeds(plant).get() == opened
    weather.actors[message.actor_name](job.pk)
    job.refresh_from_db()
    assert job.status == "succeeded"
    weather.reconcile()
    assert weather.feeds(plant).get() == opened
    assert not weather.requests
