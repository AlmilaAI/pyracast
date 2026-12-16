from datetime import date

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.accounts.operations import set_workspace_designation
from pyracast.hosted_weather.models import WeatherFeed, WeatherPointSpend
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.method_forecasts.background_candidates import ranked_background_candidates
from pyracast.method_forecasts.management.commands.inventory_earlier_weather import inventory
from pyracast.method_forecasts.operator import store_facts
from pyracast.method_forecasts.weather_extension_discovery import (
    admitted_spans,
    discover_weather_extensions,
)
from pyracast.method_forecasts.weather_feeds import point_fields
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.production_import_jobs import upload
from pyracast.regions.models import RegionLocationChangeRequest
from pyracast.regions.operations import request_location_change
from pyracast.trash import trash_region
from tests.support.ob4 import site_free_approval
from tests.support.weather_loads import ANNUAL_FLOOR, AS_OF, DAY, WeatherScenario, weather_feed
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
FIRST = ANNUAL_FLOOR - 2 * DAY
INTERNAL_NOTICE = "Internal workspace: approving does not open shared weather collection (0 calls)."


def _designate(weather: WeatherScenario, plant: Plant, *, internal: bool) -> None:
    tenant = plant.region.tenant
    tenant.refresh_from_db()
    set_workspace_designation(
        Platform(weather.admin),
        tenant.pk,
        is_internal=internal,
        expected_revision=tenant.designation_revision,
    )


def _member(plant: Plant) -> Member:
    return Member(Membership.objects.get(tenant_id=plant.region.tenant_id).user)


def _ready_feed(plant: Plant) -> WeatherFeed:
    return weather_feed(
        plant, recent_entry_complete_at=AS_OF, entry_complete_at=AS_OF, next_work_at=AS_OF + DAY
    )


def _record_start(weather: WeatherScenario, plant: Plant, first: date) -> None:
    PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=1000,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=first,
        recorded_at=AS_OF,
        actor=weather.admin,
        reason="Earlier history on record",
    )


def test_earlier_weather_inventory_distinguishes_inactive_plants(weather: WeatherScenario) -> None:
    weather.plant("Pending", approved=False)
    weather.plant("Unsupported", mounting="fixed")
    trashed = weather.plant("Trashed")
    trash_region(_member(trashed), trashed.region.tenant_id, trashed.region_id)

    report = inventory(AS_OF)
    assert [row["inactive_reason"] for row in report["inactive_demand"]] == [
        "pending",
        "uncomputable",
        "trashed",
    ]
    assert report["records"] == report["points"] == []


def test_discovery_only_extends_a_shared_feed_after_the_workspace_becomes_ordinary(
    weather: WeatherScenario,
) -> None:
    point = point_fields(_ready_feed(weather.plant()))
    plant = weather.plant("Second workspace")
    _record_start(weather, plant, FIRST)
    _designate(weather, plant, internal=True)
    discover_weather_extensions(AS_OF)
    assert admitted_spans(point) == ()
    spend = WeatherPointSpend.objects.get(**point)
    assert (spend.extension_revision, spend.extension_next_work_at) == (0, None)

    _designate(weather, plant, internal=False)
    discover_weather_extensions(AS_OF)
    assert admitted_spans(point) == ((FIRST, ANNUAL_FLOOR),)
    spend.refresh_from_db()
    assert (spend.extension_revision, spend.extension_next_work_at) == (1, AS_OF)
    assert weather.requests == []


def test_ready_earlier_weather_keeps_internal_imports_out_of_the_candidate_list(
    weather: WeatherScenario,
) -> None:
    ordinary = weather.plant()
    feed = _ready_feed(ordinary)
    plant = weather.plant("Internal")
    _designate(weather, plant, internal=True)
    job, _ = upload(
        _member(plant),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        SimpleUploadedFile("meter.csv", b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"),
    )
    (candidate,) = ranked_background_candidates(AS_OF)
    assert (candidate.kind, candidate.job_id) == (BackgroundKind.PRODUCTION_IMPORT, job.pk)

    store_facts(
        weather.admin,
        ordinary,
        1000,
        FIRST,
        "Earlier history confirmed",
        expected_revision=0,
        region_revision=ordinary.region.revision,
    )
    (extension,) = ranked_background_candidates(AS_OF)
    assert (extension.kind, extension.job_id, extension.extension) == (
        BackgroundKind.WEATHER,
        feed.pk,
        True,
    )
    assert weather.requests == []


def test_internal_approval_needs_no_weather_token_and_opens_no_feed(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(approved=False)
    _designate(weather, plant, internal=True)
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    page = weather.client.get(url)
    assert INTERNAL_NOTICE in page.content.decode()
    token = page.context["action_form"]["weather_preview_token"].value()
    assert token == ""
    data = site_free_approval(plant.region)
    data["weather_preview_token"] = token
    assert weather.client.post(url, data).status_code == 302
    plant.refresh_from_db()
    assert plant.region.status == "approved"
    assert not WeatherFeed.objects.exists()
    assert weather.requests == []


def test_a_tokenless_move_preview_is_valid_only_while_the_workspace_is_internal(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    feed = weather.feeds(plant).get()
    _designate(weather, plant, internal=True)
    region = plant.region
    request_location_change(
        _member(plant),
        region.pk,
        region.tenant_id,
        expected_revision=region.revision,
        latitude=39,
        longitude=36,
    )
    change = RegionLocationChangeRequest.objects.get(region=region)
    page = weather.client.get(reverse("admin:workspace_plant", args=(region.pk,)))
    preview = page.context["location_changes"][0]["weather"]
    assert preview.notice == INTERNAL_NOTICE
    assert INTERNAL_NOTICE in page.content.decode()
    assert preview.token == ""
    url = reverse("admin:workspace_decision", args=(region.pk,))
    data = {
        "action": "approve_location",
        "location_change_id": change.pk,
        "expected_revision": region.revision,
        "expected_status": region.status,
        "weather_preview_token": preview.token,
    }
    _designate(weather, plant, internal=False)
    assert weather.client.post(url, data).status_code == 302
    change.refresh_from_db()
    assert change.status == "pending"

    _designate(weather, plant, internal=True)
    assert weather.client.post(url, data).status_code == 302
    change.refresh_from_db()
    assert change.status == "approved"
    assert WeatherFeed.objects.get().pk == feed.pk
    assert weather.requests == []
