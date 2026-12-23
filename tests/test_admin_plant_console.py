import html
import json
import re
from dataclasses import fields, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import DatabaseError, connection
from django.db.models import QuerySet
from django.http import Http404
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import date_format

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.connections.operations import create_account
from pyracast.forecasts.validation import validate_binding
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.capacity import Add, Row, Values
from pyracast.plants.models import (
    Plant,
    PlantCapacityRow,
    PlantConfiguration,
    PlantEvent,
    PlantEventAction,
    PlantSubmission,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin.plants import PlantDetailsForm, SiteForm, save_plant_details
from pyracast.platform_admin.read_models import recent_activity_context
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
)
from pyracast.regions.operations import request_location_change
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.concurrency import behind_open_transaction, committed_elsewhere
from tests.support.domain import NOW, FakeAdapter, System, make_system, plant_today, seed_binding
from tests.support.ob4 import SiteFree, site_free_approval
from tests.support.ob4 import site_free as site_free
from tests.support.plant_api import layout_codes
from tests.support.weather_accounts import seed_calls
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    HOUR,
    ZONE,
    WeatherScenario,
    complete_horizon,
    seed_held,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)

ROOT = Path(__file__).resolve().parents[1]


def test_review_refuses_a_capacity_change_made_after_the_declaration_was_shown(
    site_free: SiteFree,
) -> None:
    shown = site_free_approval(site_free.region)
    prefix = f"/api/tenants/{site_free.tenant.pk}/regions/{site_free.region.pk}/plants/"
    client = Client()
    client.force_login(site_free.member)
    saved = client.post(
        f"{prefix}{site_free.plant.pk}/capacity/",
        {
            "operation": "add",
            "revision": 1,
            "first_day": "2027-01-01",
            "dc_capacity_mw": 110,
            "export_limit_mw": 80,
        },
        content_type="application/json",
    )
    assert saved.status_code == 200, saved.content
    url = f"/admin/plants/{site_free.region.pk}/"
    refused = site_free.client.post(url, shown)
    assert refused.status_code == 400, refused.content
    site_free.region.refresh_from_db()
    assert site_free.region.status == RegionStatus.PENDING
    approved = site_free.client.post(url, site_free_approval(site_free.region))
    assert approved.status_code == 302, approved.content
    result = client.get(prefix).json()["results"][0]
    assert result["capacity"] == saved.json()["capacity"]


def test_console_add_and_preapproval_edit_record_the_platform_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 10, 5, 40, tzinfo=UTC))
    tenant = Tenant.objects.create(name="Console customer")
    client, operator = verified_admin()
    response = client.post(
        f"/admin/workspaces/{tenant.pk}/plants/new/",
        site_values(permitted_power_mw="10", dc_capacity_mw="130,48"),
    )
    assert response.status_code == 302, response.content
    region = Region.objects.get(tenant=tenant)
    revisions = apps.get_model("plants", "PlantCapacity")._default_manager
    original = revisions.get(plant__region=region)
    assert (original.revision, original.origin, original.actor_id) == (1, "platform", operator.pk)
    assert PlantCapacityRow.objects.get(capacity=original).dc_capacity_mw == 130.48
    url = f"/admin/plants/{region.pk}/details/"
    saved = client.post(url, details(client, region, dc_capacity_mw="15"))
    assert saved.status_code == 302, saved.content
    current = revisions.get(plant__region=region, revision=2)
    assert (current.origin, current.actor_id) == ("platform", operator.pk)
    rows = apps.get_model("plants", "PlantCapacityRow")._default_manager
    assert rows.get(capacity=current).dc_capacity_mw == 15


def test_capacity_date_is_optional_on_add_and_required_on_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 9, 22, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    add_url = f"/admin/workspaces/{tenant.pk}/plants/new/"
    add_page = client.get(add_url)
    assert "capacities_from" not in add_page.context["form"].fields
    assert add_page.context["form"].fields["production_start"].widget.attrs["max"] == "2026-12-10"
    assert client.post(add_url, site_values()).status_code == 302
    region = Region.objects.get(tenant=tenant)
    edit_url = f"/admin/plants/{region.pk}/details/"
    page = client.get(edit_url)
    assert page.context["form"]["capacities_from"].label == "These values apply from"
    assert str(page.context["form"]["capacities_from"].value()) == "2025-01-01"
    refused = client.post(edit_url, details(client, region, capacities_from=""))
    assert refused.status_code == 400, refused.content
    assert b'href="#id_capacities_from"' in refused.content
    assert PlantCapacityRow.objects.filter(capacity__plant__region=region).count() == 1


def test_preapproval_edit_lists_later_rows_and_marks_a_duplicate_day_on_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(100, 130),
    )
    planned = NOW.date() + timedelta(days=1)
    save_capacity(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        1,
        Add(Row(0, planned, 110, 140)),
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    page = client.get(url)
    assert b"10 Nov 2026" in page.content
    assert b">Planned<" in page.content
    assert b">140<" in page.content
    refused = client.post(url, details(client, system.region, capacities_from=planned.isoformat()))
    assert refused.status_code == 400, refused.content
    assert b'href="#id_capacities_from"' in refused.content
    assert PlantCapacityRow.objects.filter(capacity__plant=plant).count() == 3


def test_console_technical_details_cannot_edit_capacity_after_approval() -> None:
    system, _ = console_plant()
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    page = client.get(url)
    assert page.status_code == 404, page.content
    before = list(PlantCapacityRow.objects.filter(capacity__plant__region=system.region).values())
    response = client.post(url, site_values(name="Injected", dc_capacity_mw="140"))
    assert response.status_code == 404, response.content
    assert (
        list(PlantCapacityRow.objects.filter(capacity__plant__region=system.region).values())
        == before
    )
    assert Plant.objects.get(region=system.region).name != "Injected"


def test_pending_plant_edit_shows_the_declaration_and_first_capacity_row(
    site_free: SiteFree,
) -> None:
    path = f"/admin/plants/{site_free.region.pk}/"
    assert f'href="{path}details/"'.encode() in site_free.client.get(path).content
    page = site_free.client.get(f"{path}details/")
    assert page.status_code == 200, page.content
    fields = page.context["form"].fields
    assert {
        "production_start",
        "dc_capacity_mw",
        "export_limit_mw",
        "capacities_from",
    } <= fields.keys()
    assert "eic" not in fields
    assert fields["capacities_from"].label == "These values apply from"
    assert {"timezone", "surface_tilt_degrees", "surface_azimuth_degrees"}.isdisjoint(fields)
    assert "unknown" not in dict(fields["mounting_type"].choices)


@pytest.mark.parametrize("suspended", [False, True])
def test_platform_cannot_edit_the_declaration_after_first_approval(suspended: bool) -> None:
    system, plant = console_plant()
    client, _ = verified_admin()
    if suspended:
        decide_review(system.admin, system.region.pk, "suspend", reason="Pause review")
    path = f"/admin/plants/{system.region.pk}/"
    page = client.get(path)
    assert page.status_code == 200, page.content
    assert f'href="{path}details/"'.encode() not in page.content

    refused = client.post(f"{path}details/", site_values(name="Unexpected edit"))
    assert refused.status_code in (400, 404), refused.content
    plant.refresh_from_db()
    assert plant.name != "Unexpected edit"


def test_preapproval_edit_can_move_production_and_first_capacity_earlier_together(
    site_free: SiteFree,
) -> None:
    path = f"/admin/plants/{site_free.region.pk}/details/"
    saved = site_free.client.post(
        path,
        details(
            site_free.client,
            site_free.region,
            latitude=str(site_free.region.latitude),
            longitude=str(site_free.region.longitude),
            mounting_type="tracking",
            production_start="2026-03-01",
            capacities_from="2026-03-08",
        ),
    )

    assert saved.status_code == 302, saved.content
    submission = PlantSubmission.objects.values("production_start").get(plant=site_free.plant)
    assert submission["production_start"] == date(2026, 3, 1)
    row = PlantCapacityRow.objects.filter(capacity__plant=site_free.plant).latest(
        "capacity__revision"
    )
    assert row.first_day == date(2026, 3, 8)


def test_preapproval_edit_keeps_the_station_count_of_the_first_capacity_row(
    site_free: SiteFree,
) -> None:
    row = PlantCapacityRow.objects.get(capacity__plant=site_free.plant)
    member = Client()
    member.force_login(site_free.member)
    counted = member.post(
        f"/api/tenants/{site_free.tenant.pk}/regions/{site_free.region.pk}"
        f"/plants/{site_free.plant.pk}/capacity/",
        {
            "operation": "correct",
            "revision": 1,
            "entry": row.entry,
            "first_day": row.first_day.isoformat(),
            "dc_capacity_mw": row.dc_capacity_mw,
            "export_limit_mw": row.export_limit_mw,
            "inverter_station_count": 28,
        },
        content_type="application/json",
    )
    assert counted.status_code == 200, counted.content
    path = f"/admin/plants/{site_free.region.pk}/details/"
    saved = site_free.client.post(
        path,
        details(
            site_free.client,
            site_free.region,
            latitude=str(site_free.region.latitude),
            longitude=str(site_free.region.longitude),
            mounting_type="tracking",
            production_start="2026-03-01",
            capacities_from="2026-03-08",
        ),
    )

    assert saved.status_code == 302, saved.content
    corrected = PlantCapacityRow.objects.filter(capacity__plant=site_free.plant).latest(
        "capacity__revision"
    )
    assert (corrected.first_day, corrected.inverter_station_count) == (date(2026, 3, 8), 28)


def test_console_add_asks_for_production_start_and_the_mounting_without_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 9, 22, tzinfo=UTC))
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    path = f"/admin/workspaces/{tenant.pk}/plants/new/"
    page = client.get(path)
    form = page.context["form"]
    fields = form.fields
    assert {
        "inverter_capacity_mw",
        "measurement_basis",
        "timezone",
        "surface_tilt_degrees",
        "surface_azimuth_degrees",
    }.isdisjoint(fields)
    assert form["mount_card"].value() in (None, "")
    assert dict(fields["mount_card"].choices)[""]
    assert "capacities_from" not in fields
    assert fields["eic"].label == "EIC code (optional)"
    assert fields["production_start"].widget.attrs["max"] == "2026-12-10"

    saved = client.post(
        path,
        {
            "name": "Istanbul plant",
            "latitude": "41.0082",
            "longitude": "28.9784",
            "mount_card": "ground_fixed",
            "direction": "south",
            "production_start": "2026-06-01",
            "dc_capacity_mw": "100",
            "permitted_power_mw": "80",
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        follow=True,
    )
    region = Region.objects.get(tenant=tenant)
    assert saved.redirect_chain == [(f"/admin/plants/{region.pk}/", 302)]
    assert b"Plant Istanbul plant created." in saved.content
    assert PlantCapacityRow.objects.get(capacity__plant__region=region).first_day == date(
        2026, 6, 1
    )


@pytest.mark.parametrize("with_site", [False, True])
def test_fixed_panels_show_forecast_availability_before_approval(with_site: bool) -> None:
    start = plant_today()
    system = make_system()
    if not with_site:
        system.binding.delete()
    create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=start, name="Fixed plant"),
        Values(80, 100),
    )
    client, _ = verified_admin()
    page = client.get(f"/admin/plants/{system.region.pk}/")

    notice = (
        f"From {date_format(start, 'j F Y')}: Fixed array direction is assumed. "
        "Declare the direction the panels face."
    ).encode()
    button = b'value="approve"'
    assert notice in page.content
    assert page.content.index(notice) < page.content.index(button)
    callout = re.search(rb'<p class="callout[^"]*" id="([^"]+)">' + re.escape(notice), page.content)
    assert callout is not None
    approval = re.search(rb'<button[^>]*value="approve"[^>]*>', page.content)
    assert approval is not None
    description = re.search(rb'aria-describedby="([^"]+)"', approval[0])
    assert description is not None
    assert callout[1] in description[1].split()


def described_by(page: str, action: str) -> set[str]:
    button = re.search(rf'<button\b[^>]*value="{action}"[^>]*>', page)
    assert button is not None
    description = re.search(r'aria-describedby="([^"]+)"', button[0])
    return set(description[1].split()) if description else set()


def assert_approval_describes(page: str, copy: str) -> None:
    for identifier in described_by(page, "approve"):
        element = re.search(
            rf'<(?P<tag>\w+)\b[^>]*id="{re.escape(identifier)}"[^>]*>(?P<text>.*?)</(?P=tag)>',
            page,
            re.DOTALL,
        )
        if element and copy in " ".join(
            html.unescape(re.sub(r"<[^>]+>", "", element["text"])).split()
        ):
            assert 'value="validate"' not in page or identifier not in described_by(
                page, "validate"
            )
            return
    pytest.fail(f"Approve plant must describe {copy!r}")


def plant_for_history_review(weather: WeatherScenario, *, with_site: bool) -> Plant:
    plant = weather.plant()
    weather.connect(plant)
    configuration = plant.current_configuration
    assert configuration is not None
    member = Membership.objects.get(tenant_id=plant.region.tenant_id, role=WorkspaceRole.ADMIN)
    start = datetime.combine(ANNUAL_FLOOR, datetime.min.time(), tzinfo=ZONE)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=start + offset * HOUR,
            ends_at=start + (offset + 1) * HOUR,
            energy_mwh=10.0,
            source="Manual",
            recorded_by=member.user,
        )
        for offset in range(24)
    )
    decide_review(weather.admin, plant.region_id, ReviewDecision.SUSPEND, reason="Review again")
    if with_site:
        account = create_account(
            weather.admin, provider="fixture", external_account_id="review-site", api_key=""
        )
        binding = seed_binding(
            weather.admin,
            plant.region_id,
            provider_account_id=account.pk,
            site_id="review-site",
            capacity_kw=100_000,
        )
        validate_binding(weather.admin, binding.pk, FakeAdapter(), AS_OF)
    plant.region.refresh_from_db()
    return plant


@pytest.mark.parametrize(
    "with_site", [False, True], ids=["without-provider-site", "with-provider-site"]
)
def test_both_approval_forms_describe_the_paid_history_and_return_to_its_panel(
    weather: WeatherScenario, with_site: bool
) -> None:
    plant = plant_for_history_review(weather, with_site=with_site)
    url = f"/admin/plants/{plant.region_id}/"
    page = weather.client.get(url)
    assert page.status_code == 200
    assert_approval_describes(
        page.content.decode(),
        "Weather collection is already active for this location (0 additional initial calls).",
    )
    assert b'id="weather-history"' not in page.content
    seen = form_fields(page.content, "approve")
    assert seen["declaration"]
    assert seen["expected_status"] == RegionStatus.SUSPENDED
    if with_site:
        assert form_fields(page.content, "validate")["declaration"] == seen["declaration"]
    weather.limits(1_000, 10_000)

    response = weather.client.post(url, seen | {"action": "approve"}, follow=True)

    assert response.redirect_chain == [(f"{url}#weather-history", 302)]
    preparation = response.content.split(b'id="weather-history"', 1)[1].split(b"</section>", 1)[0]
    assert b"Plant approved." in preparation
    plant.region.refresh_from_db()
    assert plant.region.status == RegionStatus.APPROVED
    assert weather.requests == []
    assert weather.feeds(plant).count() == 1


def test_the_weather_estimate_keeps_the_existing_approval_blocker_description(
    weather: WeatherScenario,
) -> None:
    plant = plant_for_history_review(weather, with_site=True)
    binding = SiteBinding.objects.get(region=plant.region)
    SiteBinding.objects.filter(pk=binding.pk).update(
        validated_at=None, validated_credential_revision=None
    )
    page = weather.page(plant)
    assert "approve-hint" in described_by(page, "approve")
    assert_approval_describes(
        page, "Weather collection is already active for this location (0 additional initial calls)."
    )
    assert weather.requests == []


@pytest.mark.parametrize(
    ("language", "load", "month", "used", "warning", "other", "date"),
    [
        (
            "en",
            1_000,
            10_000,
            0,
            "Initial limit per point: 1,000 calls.",
            "limit has been reached",
            "",
        ),
        (
            "en",
            2_500,
            10_000,
            9_600,
            "400 calls are left this month;",
            "Initial limit per point:",
            "Jan",
        ),
        (
            "en",
            2_500,
            10_000,
            10_000,
            "This month\u2019s call limit has been reached.",
            "Initial limit per point:",
            "Jan",
        ),
        (
            "tr",
            1_000,
            10_000,
            10_000,
            "Bu ay\u0131n çağr\u0131 s\u0131n\u0131r\u0131na ulaş\u0131ld\u0131.",
            "çağr\u0131da durur",
            "Oca",
        ),
        (
            "tr",
            1_000,
            9_999,
            10_000,
            "Bu ay\u0131n çağr\u0131 s\u0131n\u0131r\u0131na ulaş\u0131ld\u0131.",
            "çağr\u0131 kald\u0131",
            "Oca",
        ),
    ],
    ids=["load-cap", "monthly-remainder", "monthly-exhausted", "both-caps", "cap-reduced"],
)
def test_approval_describes_the_applicable_limit_and_suppresses_it_for_held_weather(
    weather: WeatherScenario,
    language: str,
    load: int,
    month: int,
    used: int,
    warning: str,
    other: str,
    date: str,
) -> None:
    plant = plant_for_history_review(weather, with_site=False)
    weather.feeds(plant).delete()
    quote = {"en": "1,984 initial weather requests", "tr": "1.984 başlang\u0131ç isteği"}[language]
    assert_approval_describes(weather.page(plant, language), quote)
    weather.limits(load, month)
    seed_calls(AS_OF.date().replace(day=1), used)

    page = weather.page(plant, language)
    assert_approval_describes(page, warning)
    assert other not in html.unescape(page)
    if date:
        assert_approval_describes(page, date)
        assert_approval_describes(page, "2027")

    seed_held(plant, complete_horizon(ANNUAL_FLOOR), fetched_at=AS_OF - HOUR)
    held = weather.page(plant, language)
    spending = {"en": "paid calls", "tr": "ücretli çağr\u0131"}[language]
    assert spending not in held
    assert ("0 initial weather requests" if language == "en" else "0 başlang\u0131ç isteği") in held
    assert warning not in html.unescape(held)
    assert weather.requests == []


def test_a_first_approval_quotes_weather_before_meter_collection(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(approved=False, eic="40X000000000001R")
    url = f"/admin/plants/{plant.region_id}/"
    page = weather.client.get(url)
    assert b'id="weather-history"' not in page.content
    assert "40X000000000001R" in page.content.decode()
    assert "1,984 initial weather requests" in page.content.decode()
    response = weather.client.post(
        url, form_fields(page.content, "approve") | {"action": "approve"}
    )
    assert response.status_code == 302
    assert response["Location"] == f"{url}#weather-history"
    assert weather.requests == []


def test_a_database_failure_while_building_the_approval_page_returns_an_error(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    settings.DEBUG = False
    plant = plant_for_history_review(weather, with_site=False)
    weather.feeds(plant).delete()
    url = f"/admin/plants/{plant.region_id}/"
    page = weather.client.get(url)
    assert_approval_describes(page.content.decode(), "1,984 initial weather requests")

    def unreadable(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if "hosted_weather_hostedrun" in sql.lower():
            raise DatabaseError("synthetic weather query failure")
        return execute(sql, params, many, context)

    monkeypatch.setattr(weather.client, "raise_request_exception", False)
    with connection.execute_wrapper(unreadable):
        response = weather.client.get(url)
    assert response.status_code == 500
    assert b"synthetic weather query failure" not in response.content
    assert weather.requests == []


@pytest.mark.parametrize(
    ("mounting", "notice", "absent"),
    [
        (
            "fixed",
            b"Fixed array direction is assumed. Declare the direction the panels face.",
            b"Waiting for weather data.",
        ),
        (
            "tracking",
            b"Waiting for weather data.",
            b"Fixed array direction is assumed. Declare the direction the panels face.",
        ),
    ],
)
def test_approved_plants_explain_why_forecasts_are_unavailable(
    mounting: str, notice: bytes, absent: bytes
) -> None:
    system = make_system(approved=True)
    create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Approved plant"),
        Values(80, 100, mounting_type=mounting),
    )
    client, _ = verified_admin()

    page = client.get(f"/admin/plants/{system.region.pk}/")

    assert page.status_code == 200, page.content
    assert notice in page.content
    assert absent not in page.content


def test_technical_details_omit_an_undeclared_inverter_capacity(site_free: SiteFree) -> None:
    page = site_free.client.get(f"/admin/plants/{site_free.region.pk}/")

    assert b"Technical details" in page.content
    assert b"<dt>Inverter capacity (MW AC)</dt>" not in page.content
    assert b'<td data-label="Inverter capacity (MW AC)">Not known</td>' in page.content


def test_plant_forms_ask_for_production_start_before_the_capacity_date(
    site_free: SiteFree,
) -> None:
    client = site_free.client
    add_page = client.get(f"/admin/workspaces/{site_free.tenant.pk}/plants/new/")
    assert add_page.status_code == 200, add_page.content
    add_fields = list(add_page.context["form"].fields)
    assert "capacities_from" not in add_fields
    assert add_fields.index("dc_capacity_mw") < add_fields.index("permitted_power_mw")

    page = client.get(f"/admin/plants/{site_free.region.pk}/details/")
    assert page.status_code == 200, page.content
    assert page.content.index(b'name="production_start"') < page.content.index(
        b'name="capacities_from"'
    )
    fields = list(page.context["form"].fields)
    assert fields.index("export_limit_mw") < fields.index("dc_capacity_mw")
    assert fields.index("production_start") < fields.index("capacities_from")


@pytest.mark.parametrize(
    ("language", "label", "message"),
    [
        ("en", "When did the plant start producing?", "Choose the production start date."),
        ("tr", "Santral ne zaman üretime başlad\u0131?", "Üretime başlama tarihini seçin."),
    ],
)
def test_add_plant_asks_for_the_missing_production_start(
    language: str, label: str, message: str
) -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()

    response = client.post(
        f"/admin/workspaces/{tenant.pk}/plants/new/",
        site_values(production_start=""),
        HTTP_ACCEPT_LANGUAGE=language,
    )

    assert response.status_code == 400, response.content
    assert response.headers["Content-Language"] == language
    assert f'href="#id_production_start">{label}: {message}</a>'.encode() in response.content


def test_location_requests_follow_the_plant_section_and_show_coordinates_only() -> None:
    system, _ = console_plant()
    client, _ = verified_admin()
    request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=39.9334,
        longitude=32.8597,
    )
    page = client.get(f"/admin/plants/{system.region.pk}/")

    headings = (b'id="details-title"', b'id="location-title"', "Plant schedule (KGÜP)".encode())
    positions = [page.content.index(heading) for heading in headings]
    assert positions == sorted(positions)
    assert b"Requested time zone" not in page.content


def test_epias_form_prefills_the_declared_eic(site_free: SiteFree) -> None:
    client = Client()
    client.force_login(site_free.member)
    code_url = (
        f"/api/tenants/{site_free.tenant.pk}/regions/{site_free.region.pk}/"
        f"plants/{site_free.plant.pk}/code/"
    )
    eic = "40W0000000000014"
    version = client.get(code_url).json()["version"]
    saved = client.post(
        code_url,
        {"operation": "propose", "code": eic, "expected_version": version},
        content_type="application/json",
    )
    assert saved.status_code == 200, saved.content
    approved = site_free.client.post(
        f"/admin/plants/{site_free.region.pk}/", site_free_approval(site_free.region), follow=True
    )
    assert eic.encode() in approved.content


def site_values(**changes: str) -> dict[str, str]:
    return {
        "name": "Console solar",
        "latitude": "41.0082",
        "longitude": "28.9784",
        "mount_card": "ground_fixed",
        "direction": "south",
        "licence_choice": "licensed",
        "seller": "self",
        "dc_capacity_mw": "12.5",
        "permitted_power_mw": "10",
        "production_start": "2025-01-01",
        "site_equipment": "none",
        **changes,
    }


def _site_form_values(**changes: str) -> dict[str, str]:
    return {
        "name": "Console solar",
        "latitude": "41.0082",
        "longitude": "28.9784",
        "dc_capacity_mw": "12.5",
        "export_limit_mw": "10",
        "mounting_type": "fixed",
        "production_start": "2025-01-01",
        **changes,
    }


def test_adding_a_plant_lands_on_its_page_and_confirms_creation() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, operator = verified_admin()
    url = f"/admin/workspaces/{tenant.pk}/plants/new/"
    page = client.get(url).content.decode()
    assert 'name="timezone"' not in page
    assert "data-coordinate-fields" in page
    assert "data-stored-coordinates" not in page
    assert page.count("data-coordinate-error=") == 2
    assert re.search(r"<p [^>]*data-coordinate-hint hidden>[^<]*41\.0082, 28\.9784", page)
    response = client.post(url, site_values())
    region = Region.objects.get(tenant=tenant)
    assert response.status_code == 302
    assert response["Location"] == f"/admin/plants/{region.pk}/"
    assert (region.name, region.latitude, region.longitude, region.timezone, region.status) == (
        "Console solar",
        41.0082,
        28.9784,
        "Europe/Istanbul",
        RegionStatus.PENDING,
    )
    submission = PlantSubmission.objects.get(plant__region=region)
    capacity = PlantCapacityRow.objects.get(capacity__plant__region=region)
    assert (
        capacity.dc_capacity_mw,
        capacity.inverter_capacity_mw,
        capacity.export_limit_mw,
        capacity.arrays.get().mount,
        submission.production_start,
        submission.submitted_by,
    ) == (12.5, None, 10, "fixed", date(2025, 1, 1), operator)
    html = client.get(response["Location"]).content.decode()
    assert ">Plant Console solar created.</p>" in html
    assert f'href="/admin/plants/{region.pk}/details/"' in html
    assert f'href="/admin/workspaces/{tenant.pk}/"' in html


def test_adding_a_plant_waits_for_a_demotion_and_is_refused() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, operator = verified_admin()
    url = f"/admin/workspaces/{tenant.pk}/plants/new/"
    audit_records = AuditEvent.objects.count()

    def demote() -> None:
        User.objects.filter(pk=operator.pk).update(is_superuser=False)

    _, response = behind_open_transaction(demote, lambda: client.post(url, site_values()))

    assert response.status_code == 403, response.content
    assert not Region.objects.filter(tenant=tenant).exists()
    assert not Plant.objects.filter(region__tenant=tenant).exists()
    assert AuditEvent.objects.count() == audit_records


def test_adding_a_plant_to_a_workspace_removed_meanwhile_answers_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.registration import register_plant

    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()

    def removed_first(*args: Any, **kwargs: Any) -> Plant:
        committed_elsewhere(lambda: Tenant.objects.filter(pk=tenant.pk).delete())
        return register_plant(*args, **kwargs)

    monkeypatch.setattr("pyracast.platform_admin.plants.register_plant", removed_first)
    response = client.post(f"/admin/workspaces/{tenant.pk}/plants/new/", site_values())

    assert response.status_code == 404, response.content
    assert not Region.objects.exists()


@pytest.mark.parametrize(
    ("changes", "field", "message"),
    [
        ({"latitude": "91"}, "latitude", "Ensure this value is less than or equal to 90."),
        ({"dc_capacity_mw": "0"}, "dc_capacity_mw", "Enter a value above 0."),
        ({"dc_capacity_mw": ""}, "dc_capacity_mw", "Enter a value above 0."),
        ({"permitted_power_mw": "0"}, "permitted_power_mw", "Enter a value above 0."),
        ({"eic": "12"}, "eic", "Enter 16 characters."),
        ({"mount_card": ""}, "mount_card", "Choose one."),
        (
            {"latitude": "52.52", "longitude": "13.405"},
            "latitude",
            "Forecasts are not yet available for plants at this location.",
        ),
    ],
)
def test_plant_values_are_judged_by_the_site_input_and_the_operation(
    changes: dict[str, str], field: str, message: str
) -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    response = client.post(f"/admin/workspaces/{tenant.pk}/plants/new/", site_values(**changes))
    assert response.status_code == 400
    html = response.content.decode()
    assert message in html
    assert f'href="#id_{field}"' in html
    assert 'value="Console solar"' in html
    assert not Region.objects.exists()


NOT_A_NUMBER = "A valid number is required."

# The single-value table the web's model spec (web/tests/site-forms-model.spec.ts) reads too.
COORDINATE_VALUES: list[dict[str, Any]] = json.loads(
    (ROOT / "web" / "tests" / "support" / "coordinate-values.json").read_text(encoding="utf-8")
)


def console_refusal(axis: str, reason: str) -> str:
    bound = 90 if axis == "latitude" else 180
    return {
        "empty": "This field is required.",
        "not-a-number": NOT_A_NUMBER,
        "above-range": f"Ensure this value is less than or equal to {bound}.",
        "below-range": f"Ensure this value is greater than or equal to -{bound}.",
    }[reason]


ACCEPTED_COORDINATES = [
    (row["axis"], row["text"], row["value"]) for row in COORDINATE_VALUES if "value" in row
]
REFUSED_COORDINATES = [
    (row["axis"], row["text"], console_refusal(row["axis"], row["reason"]))
    for row in COORDINATE_VALUES
    if "reason" in row
]


@pytest.mark.parametrize(("axis", "text", "value"), ACCEPTED_COORDINATES)
def test_a_console_coordinate_with_one_decimal_comma_or_point_is_that_number(
    axis: str, text: str, value: float
) -> None:
    form = SiteForm(data=_site_form_values(**{axis: text}))
    assert form.is_valid(), form.errors
    point = form.site.location()
    assert (point["latitude"] if axis == "latitude" else point["longitude"]) == value


@pytest.mark.parametrize(("axis", "text", "message"), REFUSED_COORDINATES)
def test_a_console_coordinate_that_is_not_one_plain_number_in_range_is_refused(
    axis: str, text: str, message: str
) -> None:
    form = SiteForm(data=_site_form_values(**{axis: text}))
    assert not form.is_valid()
    assert form.errors[axis] == [message]


@pytest.mark.parametrize(
    ("typed", "advice"),
    [
        ("1,200", "Write 1200 or 1,2."),
        ("1.200", "Write 1200 or 1.2."),
        ("12.345", "Write 12345 or 12.3450."),
        ("2.000", "Write 2000 or 2."),
    ],
)
@pytest.mark.parametrize("field", ["dc_capacity_mw", "export_limit_mw"])
def test_a_console_power_that_can_mean_two_numbers_is_refused(
    field: str, typed: str, advice: str
) -> None:
    form = SiteForm(data=_site_form_values(**{field: typed}))
    assert not form.is_valid()
    assert form.errors[field] == [f"{typed} can mean two numbers. {advice}"]


@pytest.mark.parametrize(
    ("typed", "value"),
    [("1200", 1200), ("1,2", 1.2), ("12.3450", 12.345), ("0.250", 0.25), ("1234.567", 1234.567)],
)
def test_a_console_power_with_one_reading_is_accepted(typed: str, value: float) -> None:
    form = SiteForm(data=_site_form_values(dc_capacity_mw=typed))
    assert form.is_valid(), form.errors
    assert form.cleaned_data["dc_capacity_mw"] == value


def test_a_stored_power_with_three_decimals_is_shown_so_that_it_saves_back_unchanged() -> None:
    system = make_system()
    create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(100.125, 130, inverter_capacity_mw=1.234),
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    form = shown_form(client.get(url).content.decode())
    assert (form["export_limit_mw"], form["inverter_capacity_mw"]) == ("100.1250", "1.2340")
    unchanged = client.post(url, form)
    assert unchanged.status_code == 302
    assert "Nothing changed." in client.get(unchanged["Location"]).content.decode()


def test_coordinates_with_decimal_commas_are_saved_as_numbers_on_both_console_forms() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    page = client.get(f"/admin/workspaces/{tenant.pk}/plants/new/").content.decode()
    for name in ("latitude", "longitude"):
        field = re.search(rf'<input [^>]*name="{name}"[^>]*>', page)
        assert field is not None
        assert 'inputmode="decimal"' in field.group(0)
    assert re.search(r'<input [^>]*name="dc_capacity_mw"[^>]*inputmode="decimal"', page)
    created = client.post(
        f"/admin/workspaces/{tenant.pk}/plants/new/",
        site_values(latitude="41,0082", longitude="28,9784"),
    )
    assert created.status_code == 302
    region = Region.objects.get(tenant=tenant)
    assert (region.latitude, region.longitude) == (41.0082, 28.9784)
    corrected = client.post(
        f"/admin/plants/{region.pk}/details/",
        details(
            client,
            region,
            name="Console solar",
            latitude="40,5",
            longitude="29,25",
            dc_capacity_mw="12.5",
        ),
    )
    assert corrected.status_code == 302
    region.refresh_from_db()
    assert (region.latitude, region.longitude) == (40.5, 29.25)


def test_a_second_plant_at_the_same_location_is_refused_in_the_form() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    url = f"/admin/workspaces/{tenant.pk}/plants/new/"
    assert client.post(url, site_values()).status_code == 302
    again = client.post(url, site_values(name="Second plant"))
    assert again.status_code == 400
    assert "This workspace already has a plant at this location." in again.content.decode()
    assert Region.objects.count() == 1


def console_plant(*, approved: bool = True) -> tuple[System, Plant]:
    system = make_system(approved=approved)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(100, 130),
    )
    return system, plant


def details(client: Client, region: Region, **changes: str) -> dict[str, str]:
    response = client.get(f"/admin/plants/{region.pk}/details/")
    page = response.content.decode()
    version = re.search(r'name="expected_version" value="([0-9a-f]+)"', page)
    assert version is not None
    form = response.context["form"]
    return {
        name: str(value) if (value := form[name].value()) is not None else ""
        for name in form.fields
    } | changes


def test_details_shown_at_full_precision_are_saved_back_without_a_new_revision() -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(100, 130, inverter_capacity_mw=1.2345678901234567),
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    shown = re.search(
        r'name="inverter_capacity_mw" value="([^"]+)"', client.get(url).content.decode()
    )
    assert shown is not None
    assert float(shown.group(1)) == 1.2345678901234567
    unchanged = client.post(
        url, details(client, system.region, inverter_capacity_mw=shown.group(1))
    )
    assert unchanged.status_code == 302
    assert "Nothing changed." in client.get(unchanged["Location"]).content.decode()
    plant.refresh_from_db()
    assert plant.parameters_revision == 1
    assert (
        PlantCapacityRow.objects.get(capacity__plant=plant).inverter_capacity_mw
        == 1.2345678901234567
    )


def shown_form(page: str) -> dict[str, str]:
    """What a browser posts from the details page's untouched form."""
    fields = {
        name: html.unescape(value)
        for name, value in re.findall(r'<input [^>]*name="([^"]+)"[^>]*value="([^"]*)"', page)
    }
    for name, options in re.findall(r'<select name="([^"]+)"[^>]*>(.*?)</select>', page, re.S):
        selected = re.search(r'<option value="([^"]*)" selected>', options)
        assert selected is not None
        fields[name] = selected.group(1)
    return {**fields, "reason": ""}


# Python writes the smaller of these floats with an exponent, which the form's number rule refuses.
@pytest.mark.parametrize(
    "values",
    [
        {"latitude": "41.0082", "longitude": "28.9784", "dc_capacity_mw": "130"},
        {"dc_capacity_mw": "0.00005"},
        {"export_limit_mw": "0.00003"},
    ],
)
def test_details_are_shown_as_plain_numbers_and_saved_back_unchanged(
    values: dict[str, str],
) -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    create_values = {
        ("permitted_power_mw" if name == "export_limit_mw" else name): value
        for name, value in values.items()
    }
    created = client.post(
        f"/admin/workspaces/{tenant.pk}/plants/new/", site_values(**create_values)
    )
    assert created.status_code == 302
    region = Region.objects.get(tenant=tenant)
    stored = (region.latitude, region.longitude, region.revision)
    url = f"/admin/plants/{region.pk}/details/"
    form = shown_form(client.get(url).content.decode())
    assert {name: form[name] for name in values} == values
    unchanged = client.post(url, form)
    assert unchanged.status_code == 302
    assert "Nothing changed." in client.get(unchanged["Location"]).content.decode()
    region.refresh_from_db()
    assert (region.latitude, region.longitude, region.revision) == stored


def test_a_location_correction_returns_the_plant_to_review_with_both_audit_events() -> None:
    system, plant = console_plant(approved=False)
    client, operator = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    response = client.post(
        url,
        details(
            client,
            system.region,
            name="Renamed plant",
            latitude="40.5",
            reason="Surveyed coordinates",
        ),
    )
    assert response.status_code == 302
    region = Region.objects.get(pk=system.region.pk)
    assert (region.latitude, region.revision, region.status, region.name) == (
        40.5,
        system.region.revision + 1,
        RegionStatus.PENDING,
        "Renamed plant",
    )
    change = RegionLocationChangeRequest.objects.get()
    assert (change.status, change.requested_by, change.reviewed_by, change.reason) == (
        LocationChangeStatus.APPROVED,
        operator,
        operator,
        "Surveyed coordinates",
    )
    assert set(
        AuditEvent.objects.filter(region=region, actor=operator).values_list("action", flat=True)
    ) >= {AuditAction.LOCATION_CHANGE_REQUESTED, AuditAction.LOCATION_CHANGE_APPROVED}
    assert not PlantConfiguration.objects.filter(plant=plant).exists()
    html = client.get(response["Location"]).content.decode()
    assert "Location saved. Plant in review." in html

    edited = client.post(
        url,
        details(client, region, name="Renamed plant", latitude="40.5", inverter_capacity_mw="150"),
    )
    assert edited.status_code == 302
    submission = PlantSubmission.objects.get(plant=plant)
    latest_row = PlantCapacityRow.objects.filter(capacity__plant=plant).latest("capacity__revision")
    assert (latest_row.inverter_capacity_mw, submission.base_configuration_id) == (
        150,
        plant.current_configuration_id,
    )
    assert not PlantConfiguration.objects.filter(plant=plant).exists()


def test_a_waiting_location_request_blocks_a_correction_and_is_linked() -> None:
    system, _ = console_plant(approved=False)
    request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=29,
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    link = f'href="/admin/plants/{system.region.pk}/#location-title"'
    page = client.get(url).content.decode()
    assert "A location change request is waiting for review." in page
    assert link in page
    refused = client.post(url, details(client, system.region, latitude="40.5"))
    assert refused.status_code == 400
    assert "Approve or reject it before correcting the location." in refused.content.decode()
    assert link in refused.content.decode()
    region = Region.objects.get(pk=system.region.pk)
    assert (region.latitude, region.status) == (40, RegionStatus.PENDING)
    assert RegionLocationChangeRequest.objects.get().status == LocationChangeStatus.PENDING


def test_a_refused_location_correction_saves_none_of_the_changed_details() -> None:
    system, plant = console_plant(approved=False)
    Region.objects.create(
        tenant=system.tenant, name="Neighbour", latitude=40.5, longitude=29, timezone="UTC"
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    opened = details(
        client, system.region, name="Renamed plant", latitude="40.5", inverter_capacity_mw="140"
    )
    refused = client.post(url, opened)
    assert refused.status_code == 400
    assert "This workspace already has a plant at this location." in refused.content.decode()
    version = f'name="expected_version" value="{opened["expected_version"]}"'
    assert version in refused.content.decode()
    region = Region.objects.get(pk=system.region.pk)
    assert (region.name, region.latitude, region.revision, region.status) == (
        system.region.name,
        40,
        system.region.revision,
        RegionStatus.PENDING,
    )
    assert Plant.objects.get(pk=plant.pk).name == "Plant"
    assert PlantCapacityRow.objects.get(capacity__plant=plant).inverter_capacity_mw is None
    assert not RegionLocationChangeRequest.objects.exists()
    assert not AuditEvent.objects.filter(
        region=region, action=AuditAction.LOCATION_CHANGE_REQUESTED
    ).exists()


def test_a_stale_details_page_asks_for_a_reload_and_a_plant_in_review_updates_its_submission() -> (
    None
):
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(5, 5),
    )
    client, _ = verified_admin()
    url = f"/admin/plants/{system.region.pk}/details/"
    stale = client.post(url, {**details(client, system.region), "expected_version": "0" * 64})
    assert stale.status_code == 400
    assert "This plant changed after you opened this page." in stale.content.decode()
    assert f'href="{url}"' in stale.content.decode()
    saved = client.post(
        url,
        details(
            client,
            system.region,
            dc_capacity_mw="7",
            export_limit_mw="5",
            mounting_type="fixed",
            inverter_capacity_mw="30",
        ),
    )
    assert saved.status_code == 302
    saved_row = PlantCapacityRow.objects.get(capacity__plant=plant, capacity__revision=2)
    assert (
        saved_row.dc_capacity_mw,
        saved_row.inverter_capacity_mw,
    ) == (
        7,
        30,
    )
    assert not PlantConfiguration.objects.filter(plant=plant).exists()
    invalid = client.post(url, details(client, system.region, latitude="-91"))
    assert invalid.status_code == 400
    assert "Ensure this value is greater than or equal to -90." in invalid.content.decode()
    empty = Region.objects.create(
        tenant=system.tenant, name="Empty", latitude=1, longitude=1, timezone="UTC"
    )
    assert client.get(f"/admin/plants/{empty.pk}/details/").status_code == 404


def trash_while_the_save_waits(monkeypatch: pytest.MonkeyPatch, region: Region) -> None:
    tenants = Tenant.objects

    class TrashedWhileWaiting:
        @staticmethod
        def select_for_update() -> QuerySet[Tenant]:
            Region.objects.filter(pk=region.pk).update(deleted_at=timezone.now())
            return tenants.select_for_update()

    monkeypatch.setattr(
        "pyracast.platform_admin.plants.Tenant",
        SimpleNamespace(objects=TrashedWhileWaiting, DoesNotExist=Tenant.DoesNotExist),
    )


def test_a_details_save_does_not_find_a_location_moved_to_the_trash_while_it_waited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = console_plant(approved=False)
    client, operator = verified_admin()
    form = PlantDetailsForm(details(client, system.region))
    assert form.is_valid(), form.errors
    trash_while_the_save_waits(monkeypatch, system.region)
    with pytest.raises(Region.DoesNotExist):
        save_plant_details(operator, system.region.pk, form)


def test_a_details_page_saved_after_its_location_moved_to_the_trash_answers_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = console_plant(approved=False)
    client, _ = verified_admin()
    opened = details(client, system.region, inverter_capacity_mw="140")
    trash_while_the_save_waits(monkeypatch, system.region)

    response = client.post(f"/admin/plants/{system.region.pk}/details/", opened)

    assert response.status_code == 404
    assert PlantCapacityRow.objects.get(capacity__plant=plant).inverter_capacity_mw is None


def test_a_details_page_saved_after_its_workspace_was_removed_answers_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = console_plant(approved=False)
    client, _ = verified_admin()
    opened = details(client, system.region, inverter_capacity_mw="140")
    tenants = Tenant.objects

    class RemovedWhileWaiting:
        @staticmethod
        def select_for_update() -> QuerySet[Tenant]:
            return tenants.select_for_update().exclude(pk=system.tenant.pk)

    monkeypatch.setattr(
        "pyracast.platform_admin.plants.Tenant",
        SimpleNamespace(objects=RemovedWhileWaiting, DoesNotExist=Tenant.DoesNotExist),
    )

    response = client.post(f"/admin/plants/{system.region.pk}/details/", opened)

    assert response.status_code == 404
    assert PlantCapacityRow.objects.get(capacity__plant=plant).inverter_capacity_mw is None


def test_a_details_page_opened_before_an_approval_cannot_save_onto_the_console_plant() -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(100, 130),
    )
    client, _ = verified_admin()
    opened = details(client, system.region, inverter_capacity_mw="140")
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )

    refused = client.post(f"/admin/plants/{system.region.pk}/details/", opened)

    assert refused.status_code == 404
    configuration = PlantConfiguration.objects.get(plant=plant)
    assert (
        configuration.revision,
        PlantCapacityRow.objects.get(capacity__plant=plant).inverter_capacity_mw,
    ) == (1, None)


def test_a_details_save_that_finds_the_plant_approved_under_its_lock_answers_not_found() -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(100, 130),
    )
    client, operator = verified_admin()
    form = PlantDetailsForm(details(client, system.region, inverter_capacity_mw="140"))
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )

    with pytest.raises(Http404):
        save_plant_details(operator, system.region.pk, form)

    configuration = PlantConfiguration.objects.get(plant=plant)
    assert (
        configuration.revision,
        PlantCapacityRow.objects.get(capacity__plant=plant).inverter_capacity_mw,
    ) == (1, None)


CONSOLE_MISTYPED = "This code looks mistyped. Check each character."
CONFIRMATION_LABEL = "This code is exactly as registered with EP\u0130A\u015e"
CONFIRMED_DETAIL = {
    "en": "Code confirmed as registered",
    "tr": "Kod kay\u0131tl\u0131 haliyle onayland\u0131",
}
CODE_FIELD_ATTRIBUTES = (
    'autocapitalize="characters"',
    'autocorrect="off"',
    'spellcheck="false"',
    'autocomplete="off"',
)


def named_input(page: str, name: str) -> str | None:
    found = re.search(rf'<input[^>]*name="{name}"[^>]*>', page)
    return found.group(0) if found else None


def code_input(page: str) -> str:
    field = named_input(page, "eic")
    assert field is not None
    return field


def confirmation_box(page: str) -> str | None:
    return named_input(page, "eic_confirmed_as_registered")


def submission_saved(plant: Plant) -> tuple[int | None, dict[str, object]]:
    event = PlantEvent.objects.filter(plant=plant, action="submission_saved").latest("pk")
    return event.actor_id, event.details


def test_the_platform_administrator_adds_a_plant_whose_registered_code_looks_mistyped() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, operator = verified_admin()
    url = f"/admin/workspaces/{tenant.pk}/plants/new/"

    refused = client.post(url, site_values(eic="40W0000000000015"))

    assert refused.status_code == 400
    page = refused.content.decode()
    assert CONSOLE_MISTYPED in page
    assert 'aria-invalid="true"' in code_input(page)
    box = confirmation_box(page)
    assert box is not None
    assert "checked" not in box
    assert CONFIRMATION_LABEL in page
    assert not Region.objects.exists()

    saved = client.post(url, site_values(eic="40W0000000000015", eic_confirmed_as_registered="on"))

    assert saved.status_code == 302, saved.content
    plant = Plant.objects.get(region__tenant=tenant)
    from pyracast.metering.models import PlantCodeProposal

    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.eic == "40W0000000000015"
    proposed_event = PlantEvent.objects.get(plant=plant, action="plant_code_proposed")
    assert proposed_event.actor_id == operator.pk
    assert proposed_event.details["eic_confirmed_as_registered"] is True
    for language, detail in CONFIRMED_DETAIL.items():
        with translation.override(language):
            activity = recent_activity_context(plant.region_id)
        assert detail in [row.detail for row in activity]
    record = client.get(reverse("admin:plants_plantevent_change", args=(proposed_event.pk,)))
    assert '"eic_confirmed_as_registered": true' in html.unescape(record.content.decode())


def test_a_mistyped_code_keeps_its_ticked_box_when_another_field_is_refused() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    url = f"/admin/workspaces/{tenant.pk}/plants/new/"

    response = client.post(
        url,
        site_values(eic="40W0000000000015", latitude="91", eic_confirmed_as_registered="on"),
    )

    assert response.status_code == 400
    box = confirmation_box(response.content.decode())
    assert box is not None
    assert "checked" in box
    assert not Region.objects.exists()


def test_a_ticked_box_waives_nothing_but_a_mistyped_code_and_records_only_a_waiver() -> None:
    tenant = Tenant.objects.create(name="Console customer")
    client, _ = verified_admin()
    url = f"/admin/workspaces/{tenant.pk}/plants/new/"

    shape = client.post(url, site_values(eic="4OW0000000000014", eic_confirmed_as_registered="on"))

    assert shape.status_code == 400
    assert CONSOLE_MISTYPED in shape.content.decode()
    assert confirmation_box(shape.content.decode()) is None
    assert not Region.objects.exists()
    assert confirmation_box(client.get(url).content.decode()) is None

    correct = client.post(
        url, site_values(eic="40W0000000000014", eic_confirmed_as_registered="on")
    )

    assert correct.status_code == 302, correct.content
    plant = Plant.objects.get(region__tenant=tenant)
    proposed = PlantEvent.objects.get(plant=plant, action="plant_code_proposed")
    assert proposed.details["eic_confirmed_as_registered"] is False


def test_console_propose_offers_the_confirmation_only_for_a_new_mistyped_code() -> None:
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.models import PlantCodeProposal

    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(5, 5),
    )
    client, operator = verified_admin()
    url = f"/admin/plants/{system.region.pk}/"
    for language, button_text in (("en", "Propose code"), ("tr", "Kodu öner")):
        with translation.override(language):
            rendered = client.get(url, headers={"Accept-Language": language}).content.decode()
        assert f">{button_text}</button>" in rendered
        visible = re.sub(r"<[^>]+>", " ", rendered)
        assert "EF1" not in visible
    version = plant_code_state(plant).version

    refused = client.post(
        url,
        {
            "action": "epias_propose",
            "epias_propose-eic": "40W0000000000025",
            "epias_propose-expected_version": version,
        },
    )

    assert refused.status_code == 400
    page = refused.content.decode()
    assert CONSOLE_MISTYPED in page
    assert not PlantCodeProposal.objects.filter(plant=plant).exists()

    saved = client.post(
        url,
        {
            "action": "epias_propose",
            "epias_propose-eic": "40W0000000000025",
            "epias_propose-eic_confirmed_as_registered": "on",
            "epias_propose-expected_version": version,
        },
    )

    assert saved.status_code == 302, saved.content
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.eic == "40W0000000000025"
    proposed = PlantEvent.objects.get(plant=plant, action="plant_code_proposed")
    assert (proposed.actor_id, proposed.details["eic_confirmed_as_registered"]) == (
        operator.pk,
        True,
    )


def test_the_console_code_field_takes_a_code_as_it_is_typed() -> None:
    system = make_system()
    create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(5, 5),
    )
    client, _ = verified_admin()

    field = code_input(
        client.get(f"/admin/workspaces/{system.tenant.pk}/plants/new/").content.decode()
    )
    assert [attribute for attribute in CODE_FIELD_ATTRIBUTES if attribute not in field] == []
    assert "maxlength" not in field


def test_p14_stored_eic_history_renders_in_both_languages() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="History"),
        Values(5, 5),
    )
    PlantEvent.objects.create(
        plant=plant,
        actor=system.member,
        action=PlantEventAction.CONFIGURATION_CREATED,
        details={"changed_fields": ["eic"], "revision": 2},
    )
    PlantEvent.objects.create(
        plant=plant,
        actor=system.admin,
        action=PlantEventAction.SUBMISSION_SAVED,
        details={"eic_confirmed_as_registered": True},
    )
    for language, expected_field, expected_confirmed in (
        ("en", "EIC code", CONFIRMED_DETAIL["en"]),
        ("tr", "EIC kodu", CONFIRMED_DETAIL["tr"]),
    ):
        with translation.override(language):
            rows = recent_activity_context(plant.region_id)
        details_text = [row.detail for row in rows]
        assert any(expected_field in text for text in details_text), details_text
        assert expected_confirmed in details_text


def test_p14_plant_code_events_render_in_both_languages() -> None:
    expected_actions = {
        "plant_code_proposed",
        "plant_code_proposal_withdrawn",
        "plant_code_changed",
        "plant_code_removed",
    }
    assert expected_actions <= set(PlantEventAction.values)
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Events"),
        Values(5, 5),
    )
    PlantEvent.objects.create(
        plant=plant,
        actor=system.admin,
        action="plant_code_proposed",
        details={
            "proposal_id": 1,
            "code": "40W0000000000015",
            "origin": "platform",
            "eic_confirmed_as_registered": True,
        },
    )
    PlantEvent.objects.create(
        plant=plant,
        actor=system.member,
        action="plant_code_proposal_withdrawn",
        details={"proposal_id": 1, "code": "40W0000000000015", "origin": "workspace"},
    )
    PlantEvent.objects.create(
        plant=plant,
        actor=system.member,
        action="plant_code_changed",
        details={
            "proposal_id": 2,
            "previous_code": "",
            "code": "40W0000000000014",
            "configuration_id": None,
            "origin": "workspace",
            "accepted_by": None,
            "accepted_origin": "",
            "restored_from": None,
        },
    )
    PlantEvent.objects.create(
        plant=plant,
        actor=system.member,
        action="plant_code_removed",
        details={"code": "40W0000000000014", "origin": "workspace"},
    )
    expected_labels = {
        "en": {
            "EIC code proposed",
            "EIC code proposal withdrawn",
            "EIC code changed",
            "EIC code removed",
        },
        "tr": {
            "EIC kodu \u00f6nerildi",
            "EIC kodu \u00f6nerisi geri al\u0131nd\u0131",
            "EIC kodu de\u011fi\u015fti",
            "EIC kodu silindi",
        },
    }
    for language, labels in expected_labels.items():
        with translation.override(language):
            rows = recent_activity_context(plant.region_id)
        seen_actions = {row.label for row in rows}
        assert labels <= seen_actions, seen_actions
        assert CONFIRMED_DETAIL[language] in [row.detail for row in rows]


def test_old_configuration_event_labels_survive_field_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import COMPARED_CONFIGURATION_FIELDS, PlantEventAction
    from tests.support.plant_operations import make_plant

    assert "mounting_type" not in COMPARED_CONFIGURATION_FIELDS
    assert "inverter_capacity_mw" not in COMPARED_CONFIGURATION_FIELDS

    system, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    PlantEvent.objects.create(
        plant=plant,
        actor=system.member,
        action=PlantEventAction.CONFIGURATION_CREATED,
        details={
            "configuration_id": cfg.pk,
            "changed_fields": ["mounting_type", "inverter_capacity_mw", "measurement_basis"],
        },
    )
    admin_client, _ = verified_admin()
    with translation.override("en"):
        en_page = admin_client.get(f"/admin/plants/{system.region.pk}/")
        assert en_page.status_code == 200
        en_body = en_page.content.decode()
        assert "Mounting" in en_body
        assert "Inverter capacity (MW AC)" in en_body
    with translation.override("tr"):
        tr_page = admin_client.get(
            f"/admin/plants/{system.region.pk}/", headers={"Accept-Language": "tr"}
        )
        assert tr_page.status_code == 200
        tr_body = tr_page.content.decode()
        assert "Montaj" in tr_body
        assert "İnverter gücü (MW AC)" in tr_body


def test_console_shows_named_refusal_reasons_instead_of_fixed_panel_notice() -> None:
    from decimal import Decimal

    from pyracast.plants.capacity import CapacityArray, Row, StorageSpec, record_capacity
    from pyracast.plants.models import (
        ArrayPlacement,
        CapacityOrigin,
        MeasurementBasis,
        MountKind,
        PlantConfiguration,
        StorageCoupling,
        ThermalClass,
    )

    admin_client, admin = verified_admin()

    # 1. Pre-approval assumed-direction fixed plant shows named direction refusal.
    pending_system = make_system(approved=False)
    create_plant(
        Member(pending_system.member),
        pending_system.tenant.pk,
        pending_system.region.pk,
        PlantParameters(production_start=plant_today(), name="Pending fixed roof"),
        Values(80, 100, mounting_type="fixed"),
    )
    en_pending = admin_client.get(f"/admin/plants/{pending_system.region.pk}/").content.decode()
    assert 'id="layout-forecast-hint"' in en_pending
    assert "Fixed array direction is assumed. Declare the direction the panels face." in en_pending
    assert "Forecasts are not yet available for fixed panels." not in en_pending
    assert "fixed-panel-forecast-hint" not in en_pending

    tr_pending = admin_client.get(
        f"/admin/plants/{pending_system.region.pk}/", headers={"Accept-Language": "tr"}
    ).content.decode()
    assert (
        "Sabit dizi yönü varsay\u0131lan. Panellerin bakt\u0131ğ\u0131 yönü beyan edin."
        in tr_pending
    )

    # 2. Approved declared fixed roof: no refusal warning, assumed absent shown, API reason null.
    system = make_system(approved=True, label="approved")
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Declared fixed roof"),
        Values(80, 100, mounting_type="fixed"),
    )
    declared_fixed = (
        CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=15.0,
            azimuth=180.0,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.SEMI_INTEGRATED,
        ),
    )
    record_capacity(
        plant,
        (Row(1, plant_today(), 80.0, 100.0, arrays=declared_fixed),),
        actor=admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=timezone.now(),
        revision=2,
    )
    en_approved = admin_client.get(f"/admin/plants/{system.region.pk}/").content.decode()
    assert "Waiting for weather data." in en_approved
    assert "Forecast details missing." not in en_approved
    assert "Forecasts are not yet available for fixed panels." not in en_approved
    assert "Fixed array direction is assumed." not in en_approved
    assert "Not known (assumed absent)" in en_approved

    tr_approved = admin_client.get(
        f"/admin/plants/{system.region.pk}/", headers={"Accept-Language": "tr"}
    ).content.decode()
    assert "Bilinmiyor (yok varsay\u0131l\u0131r)" in tr_approved

    member_client = Client()
    member_client.force_login(system.member)
    sites_data = member_client.get(f"/api/tenants/{system.tenant.pk}/sites/").json()
    params = sites_data["results"][0]["plant"]["parameters"]
    assert "forecast_available" not in params
    assert layout_codes(params) == []

    # 3. Missing inverter capacity on ac_generation shows named reason on console and customer API.
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    en_missing_ac = admin_client.get(f"/admin/plants/{system.region.pk}/").content.decode()
    assert "Inverter capacity is not known for this inverter-output meter." in en_missing_ac
    tr_missing_ac = admin_client.get(
        f"/admin/plants/{system.region.pk}/", headers={"Accept-Language": "tr"}
    ).content.decode()
    assert (
        "Bu inverter ç\u0131k\u0131ş\u0131 ölçümü için inverter gücü bilinmiyor." in tr_missing_ac
    )
    params = member_client.get(f"/api/tenants/{system.tenant.pk}/sites/").json()["results"][0][
        "plant"
    ]["parameters"]
    assert layout_codes(params) == ["missing_inverter_capacity"]

    # 4. Storage behind net-export meter shows named reason on console and customer API.
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        measurement_basis=MeasurementBasis.NET_EXPORT
    )
    record_capacity(
        plant,
        (
            Row(
                1,
                plant_today(),
                80.0,
                100.0,
                arrays=declared_fixed,
                storage=StorageSpec(present=True, coupling=StorageCoupling.AC),
            ),
        ),
        actor=admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=timezone.now(),
        revision=3,
    )
    en_storage = admin_client.get(f"/admin/plants/{system.region.pk}/").content.decode()
    assert "Storage is behind the measured meter." in en_storage
    tr_storage = admin_client.get(
        f"/admin/plants/{system.region.pk}/", headers={"Accept-Language": "tr"}
    ).content.decode()
    assert "Ölçülen sayac\u0131n arkas\u0131nda depolama bulunuyor." in tr_storage
    params = member_client.get(f"/api/tenants/{system.tenant.pk}/sites/").json()["results"][0][
        "plant"
    ]["parameters"]
    assert layout_codes(params) == ["unsupported_site_equipment"]


def test_console_review_renders_regime_warnings_phase_and_turkish_self_label() -> None:
    system = make_system()
    member_client = Client()
    member_client.force_login(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    day2 = (today - timedelta(days=10)).isoformat()

    # Create a workspace balance group so aggregator_with_balance_group triggers.
    bg = member_client.post(
        f"/api/tenants/{system.tenant.pk}/market-participant/balance-groups/",
        {
            "operation": "add",
            "expected_revision": 0,
            "starts_on": (today - timedelta(days=60)).isoformat(),
            "group_name": "Console DSG",
        },
        content_type="application/json",
    )
    assert bg.status_code == 200, bg.content

    # Plant 1: licensed > 100 MWe with aggregator, plus an earlier self row.
    plant1 = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Big Plant", production_start=today - timedelta(days=30)),
        Values(100.0, 130.0),
    )
    url1 = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant1.pk}/regime/"
    r1 = member_client.post(
        url1,
        {
            "operation": "add",
            "revision": None,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert r1.status_code == 200, r1.content
    r2 = member_client.post(
        url1,
        {
            "operation": "add",
            "revision": 1,
            "first_day": day2,
            "licence_kind": "licensed",
            "licence_power_mwe": 120.0,
            "seller": "aggregator",
            "aggregator_name": "Sun Agg",
        },
        content_type="application/json",
    )
    assert r2.status_code == 200, r2.content

    admin_client, _ = verified_admin()
    en1 = html.unescape(
        admin_client.get(
            f"/admin/plants/{system.region.pk}/", headers={"Accept-Language": "en"}
        ).content.decode()
    )
    tr1 = html.unescape(
        admin_client.get(
            f"/admin/plants/{system.region.pk}/", headers={"Accept-Language": "tr"}
        ).content.decode()
    )
    assert (
        "If more than 100 MW of electrical installed power is in operation, "
        "a licensed plant cannot join an aggregator's portfolio."
    ) in en1
    assert (
        "This plant's imbalance is carried by the aggregator, not by your company's balance group."
    ) in en1
    assert "The plant's own company" in en1
    assert (
        "İşletmedeki elektriksel kurulu gücü 100 MW'\u0131n üzerindeyse lisansl\u0131 bir santral "
        "toplay\u0131c\u0131 portföyüne giremez."
    ) in tr1
    assert (
        "Bu santralin dengesizliği şirketinizin dengeden sorumlu grubunda değil, "
        "toplay\u0131c\u0131 taraf\u0131ndan taş\u0131n\u0131r."
    ) in tr1
    assert "Santralin kendi şirketi" in tr1
    assert "Şirketimiz" not in tr1

    # Plant 2: unlicensed with aggregator before 10 years, and later row after 10 years.
    site2 = member_client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {
            "name": "Roof Plant",
            "latitude": 38.9,
            "longitude": 30.9,
            "mount_card": "roof",
            "direction": "south",
            "licence_choice": "unlicensed_all_grid",
            "dc_capacity_mw": 2.0,
            "permitted_power_mw": 1.5,
            "production_start": day1,
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert site2.status_code == 201, site2.content
    region2_id = site2.json()["id"]
    plant2_id = site2.json()["plant"]["id"]
    url2 = f"/api/tenants/{system.tenant.pk}/regions/{region2_id}/plants/{plant2_id}/regime/"
    within_start = date(today.year - 3, 6, 1)
    u1 = member_client.post(
        url2,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "seller": "aggregator",
            "scheme": "unlicensed_purchase",
            "purchase_start": within_start.isoformat(),
        },
        content_type="application/json",
    )
    assert u1.status_code == 200, u1.content
    en2_within = html.unescape(
        admin_client.get(
            f"/admin/plants/{region2_id}/", headers={"Accept-Language": "en"}
        ).content.decode()
    )
    tr2_within = html.unescape(
        admin_client.get(
            f"/admin/plants/{region2_id}/", headers={"Accept-Language": "tr"}
        ).content.decode()
    )
    assert (
        "An unlicensed plant can join an aggregator's portfolio only after "
        "its ten-year purchase period ends."
    ) in en2_within
    assert "Within 10-year purchase period" in en2_within
    assert (
        "Lisanss\u0131z bir santral, yaln\u0131zca 10 y\u0131ll\u0131k al\u0131m süresi "
        "bittikten sonra toplay\u0131c\u0131 portföyüne girebilir."
    ) in tr2_within
    assert "10 y\u0131ll\u0131k al\u0131m dönemi içinde" in tr2_within

    after_start = date(today.year - 12, 6, 1)
    u2 = member_client.post(
        url2,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "scheme": "unlicensed_purchase",
            "purchase_start": after_start.isoformat(),
        },
        content_type="application/json",
    )
    assert u2.status_code == 200, u2.content
    en2_after = admin_client.get(
        f"/admin/plants/{region2_id}/", headers={"Accept-Language": "en"}
    ).content.decode()
    tr2_after = admin_client.get(
        f"/admin/plants/{region2_id}/", headers={"Accept-Language": "tr"}
    ).content.decode()
    assert "After 10-year purchase period" in en2_after
    assert "10 y\u0131ll\u0131k al\u0131m dönemi sonras\u0131" in tr2_after


def test_a_saved_licence_and_sales_row_keeps_every_field_it_was_given() -> None:
    from pyracast.plants.regime import ConsumptionSiteSpec, RegimeRow, _resolve_workspace_row

    site = ConsumptionSiteSpec(
        name="Factory",
        contract_power_kw=500.0,
        same_metering_point=True,
        subscriber_group="other",
        subscriber_group_other="Cold store",
        voltage_level="mv",
        tariff_time_structure="single",
        meter_code="M-1",
    )
    given: dict[str, Any] = {
        "entry": 0,
        "first_day": date(2026, 1, 1),
        "licence_kind": "licensed",
        "seller": "other",
        "licence_power_mwe": 10.0,
        "licence_power_mwm": 12.0,
        "connection_power_mw": 9.0,
        "aggregator_name": "Aggregator",
        "aggregator_code": "AGG",
        "seller_other": "Sister company",
        "imbalance_cost_share_pct": Decimal("12.5000"),
        "seller_fee_per_mwh": Decimal("1.250000"),
        "seller_fee_currency": "TRY",
        "scheme": "other",
        "scheme_other": "Pilot",
        "scheme_version": "2",
        "has_scheme_addition": True,
        "scheme_addition": "Local parts",
        "scheme_ends_on": date(2036, 1, 1),
        "call_letter_reference": "CL-1",
        "call_letter_date": date(2024, 1, 1),
        "connection_agreement_date": date(2024, 6, 1),
        "acceptance_date": date(2025, 6, 1),
        "purchase_start": date(2025, 7, 1),
        "grid_level": "transmission",
        "feeds_consumer_at_connection_point": True,
        "consumption_sites": (site,),
        "field_sources": {"seller": "assumed"},
    }
    names = {item.name for item in fields(RegimeRow)}
    assert given.keys() == names
    row = RegimeRow(**given)

    saved = _resolve_workspace_row(row, (), entry=4)

    assert saved.entry == 4
    for name in names - {"entry", "consumption_sites", "field_sources"}:
        assert getattr(saved, name) == given[name], name
    [saved_site] = saved.consumption_sites
    assert replace(saved_site, field_sources={}) == site
    declared = {item.name for item in fields(ConsumptionSiteSpec)} - {"field_sources"}
    assert saved_site.field_sources == dict.fromkeys(declared, "declared")
    assert saved.field_sources == dict.fromkeys(
        names - {"entry", "first_day", "consumption_sites", "field_sources"}, "declared"
    )
    assert len(saved.values) == len(names) - 2


def test_console_corrects_unlicensed_grid_level_before_and_after_approval() -> None:
    system = make_system()
    member_client = Client()
    member_client.force_login(system.member)
    day = (plant_today() - timedelta(days=5)).isoformat()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            name="Unlicensed Console Plant",
            production_start=plant_today() - timedelta(days=5),
        ),
        Values(2.0, 2.5),
    )
    created = member_client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/",
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
        },
        content_type="application/json",
    )
    assert created.status_code == 200, created.content

    review_url = f"/admin/plants/{system.region.pk}/"
    # Non-platform user cannot invoke console grid-level action.
    non_platform = member_client.post(
        review_url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "1",
            "grid_level-entry": "1",
            "grid_level-grid_level": "transmission",
        },
    )
    assert non_platform.status_code in (302, 403)

    admin_client, _ = verified_admin()
    events_before = PlantEvent.objects.filter(plant=plant).count()
    before_approval = admin_client.post(
        review_url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "1",
            "grid_level-entry": "1",
            "grid_level-grid_level": "transmission",
        },
    )
    assert before_approval.status_code == 302
    assert PlantEvent.objects.filter(plant=plant).count() == events_before + 1

    # Record evidence and approve, then verify grid-level correction still works after approval.
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    rec = admin_client.post(
        review_url,
        {
            "action": "record_regime_evidence",
            "regime_evidence-kind": "call_letter_or_connection",
            "regime_evidence-reference": "CL-1",
            "regime_evidence-note": "",
        },
    )
    assert rec.status_code == 302
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )

    after_approval = admin_client.post(
        review_url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "2",
            "grid_level-entry": "1",
            "grid_level-grid_level": "distribution",
        },
    )
    assert after_approval.status_code == 302
    plants_resp = member_client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
    ).json()["results"][0]
    row = plants_resp["regime"]["rows"][0]
    assert row["grid_level"] == "distribution"
    assert row["field_sources"]["grid_level"] == "declared"


def test_console_add_plant_requires_regime_answers_and_edit_keeps_undeclared_editable() -> None:
    tenant = Tenant.objects.create(name="Console Regime Co")
    admin_client, _ = verified_admin()
    add_url = f"/admin/workspaces/{tenant.pk}/plants/new/"
    base_form = {
        "name": "Console Solar",
        "latitude": "39.1",
        "longitude": "32.1",
        "mount_card": "ground_fixed",
        "direction": "south",
        "dc_capacity_mw": "12",
        "permitted_power_mw": "10",
        "production_start": plant_today().isoformat(),
        "site_equipment": "none",
    }

    # Seller choices offer only licensed sellers with the customer question label.
    add_page = admin_client.get(add_url)
    assert add_page.status_code == 200
    seller_field = add_page.context["form"].fields["seller"]
    assert seller_field.label == "Who sells the energy it gives to the grid?"
    seller_values = [value for value, _label in seller_field.choices]
    assert seller_values == ["", "self", "aggregator", "other"]

    # Missing licence_choice and seller refused with 400.
    missing = admin_client.post(add_url, base_form)
    assert missing.status_code == 400
    assert not Region.objects.filter(tenant=tenant).exists()

    # Mismatched licence_choice / seller refused with 400.
    mismatched = admin_client.post(
        add_url, {**base_form, "licence_choice": "licensed", "seller": "incumbent_supplier"}
    )
    assert mismatched.status_code == 400
    assert not Region.objects.filter(tenant=tenant).exists()

    # Valid licensed + self succeeds and creates regime revision 1 on production_start.
    created = admin_client.post(
        add_url, {**base_form, "licence_choice": "licensed", "seller": "self"}
    )
    assert created.status_code == 302, created.content
    region = Region.objects.get(tenant=tenant)
    plant = Plant.objects.get(region=region)
    from pyracast.plants.regime import plant_regime

    loaded = plant_regime(plant)
    assert loaded is not None
    assert loaded[0] == 1
    assert loaded[1][0].first_day == plant_today()
    assert loaded[1][0].licence_kind == "licensed"
    assert loaded[1][0].seller == "self"


def test_console_edit_plant_keeps_undeclared_pending_plant_editable_guard(
    site_free: SiteFree,
) -> None:
    url = f"/admin/plants/{site_free.region.pk}/details/"
    get_res = site_free.client.get(url)
    assert get_res.status_code == 200
    saved = site_free.client.post(url, details(site_free.client, site_free.region, name="Renamed"))
    assert saved.status_code == 302, saved.content
    assert Plant.objects.get(pk=site_free.plant.pk).name == "Renamed"


def test_console_add_plant_records_layout_regime_and_equipment(
    site_free: SiteFree,
) -> None:
    from pyracast.plants.capacity import capacity_rows, current_capacity
    from pyracast.plants.regime import plant_regime

    tenant = Tenant.objects.create(name="Console Registration Co")
    admin_client, _ = verified_admin()
    add_url = f"/admin/workspaces/{tenant.pk}/plants/new/"

    missing = admin_client.post(
        add_url,
        {
            "name": "Incomplete Console Plant",
            "latitude": "39.1",
            "longitude": "32.1",
        },
    )
    assert missing.status_code == 400
    assert not Region.objects.filter(tenant=tenant).exists()

    created = admin_client.post(
        add_url,
        {
            "name": "Factory Roof Console",
            "latitude": "39.2",
            "longitude": "32.2",
            "mount_card": "roof",
            "direction": "east_west",
            "licence_choice": "unlicensed_own_site",
            "dc_capacity_mw": "1.5",
            "permitted_power_mw": "1.2",
            "surplus_to_grid": "no",
            "production_start": plant_today().isoformat(),
            "site_equipment": "storage",
        },
    )
    assert created.status_code == 302, created.content
    region = Region.objects.get(tenant=tenant)
    plant = Plant.objects.get(region=region)
    assert plant.submission.measurement_basis == "ac_generation"
    rows = capacity_rows(current_capacity(plant.pk))
    assert len(rows) == 1
    row = rows[0]
    assert row.dc_capacity_mw == 1.5
    assert row.inverter_capacity_mw == 1.2
    assert row.provenance.get("inverter_capacity_mw") == "assumed"
    assert row.export_limit_mw == 0.0
    assert len(row.arrays) == 2
    assert all(array.placement == "roof" for array in row.arrays)
    assert row.storage.present is True
    assert row.other_generation.present is False

    loaded_regime = plant_regime(plant)
    assert loaded_regime is not None
    reg_row = loaded_regime[1][0]
    assert reg_row.licence_kind == "unlicensed"
    assert reg_row.feeds_consumer_at_connection_point is True
    assert reg_row.seller == "none"
    assert reg_row.field_sources["seller"] == "assumed"

    # Existing pre-approval edit page still works cleanly.
    edit_url = f"/admin/plants/{site_free.region.pk}/details/"
    saved = site_free.client.post(
        edit_url, details(site_free.client, site_free.region, name="Still Editable")
    )
    assert saved.status_code == 302, saved.content
    assert Plant.objects.get(pk=site_free.plant.pk).name == "Still Editable"


def test_console_edit_drops_the_assumed_mark_only_from_a_corrected_power() -> None:
    from pyracast.plants.capacity import capacity_rows, current_capacity

    tenant = Tenant.objects.create(name="Factory roof")
    client, _ = verified_admin()
    created = client.post(
        f"/admin/workspaces/{tenant.pk}/plants/new/",
        {
            "name": "Factory roof",
            "latitude": "39.2",
            "longitude": "32.2",
            "mount_card": "ground_fixed",
            "direction": "south",
            "licence_choice": "unlicensed_own_site",
            "dc_capacity_mw": "1.5",
            "permitted_power_mw": "1.2",
            "surplus_to_grid": "yes",
            "production_start": plant_today().isoformat(),
            "site_equipment": "none",
        },
    )
    assert created.status_code == 302, created.content
    region = Region.objects.get(tenant=tenant)
    plant = Plant.objects.get(region=region)
    both_assumed = {"inverter_capacity_mw": "assumed", "export_limit_mw": "assumed"}

    def save(**changes: str) -> tuple[int, dict[str, str]]:
        saved = client.post(
            f"/admin/plants/{region.pk}/details/", details(client, region, **changes)
        )
        assert saved.status_code == 302, saved.content
        capacity = current_capacity(plant.pk)
        [row] = capacity_rows(capacity)
        return capacity.revision, dict(row.provenance)

    assert save(name="Renamed") == (1, both_assumed)
    assert save(inverter_capacity_mw="1.1") == (2, {"export_limit_mw": "assumed"})
    assert save(export_limit_mw="0.9") == (3, {})


def test_console_review_renders_every_fingerprint_fact_en_and_tr() -> None:
    system = make_system()
    member_client = Client()
    member_client.force_login(system.member)
    day = (plant_today() - timedelta(days=5)).isoformat()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            name="Fingerprint Plant", production_start=plant_today() - timedelta(days=5)
        ),
        Values(2.0, 2.5),
    )
    regime_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"
    )
    review_url = f"/admin/plants/{system.region.pk}/"
    admin_client, _ = verified_admin()

    def get_pages() -> tuple[str, str]:
        en = html.unescape(
            admin_client.get(review_url, headers={"Accept-Language": "en"}).content.decode()
        )
        tr = html.unescape(
            admin_client.get(review_url, headers={"Accept-Language": "tr"}).content.decode()
        )
        return en, tr

    # 1. Code-only aggregator, scheme=other with version, has_scheme_addition=None vs False vs True.
    res = member_client.post(
        regime_url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "aggregator",
            "aggregator_name": None,
            "aggregator_code": "AGG-404",
            "scheme": "other",
            "scheme_other": "Private tariff",
            "scheme_version": "2026-v1",
            "has_scheme_addition": None,
        },
        content_type="application/json",
    )
    assert res.status_code == 200, res.content
    en_none, tr_none = get_pages()
    assert "AGG-404" in en_none
    assert "AGG-404" in tr_none
    assert "Aggregator code" in en_none
    assert "Toplay\u0131c\u0131 kodu" in tr_none
    assert "Private tariff" in en_none
    assert "2026-v1" in en_none
    assert "<dt>Domestic parts or other addition</dt>" not in en_none
    assert "<dt>Yerli katk\u0131 veya ek destek</dt>" not in tr_none

    res = member_client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "aggregator",
            "aggregator_name": None,
            "aggregator_code": "AGG-404",
            "scheme": "other",
            "scheme_other": "Private tariff",
            "scheme_version": "2026-v1",
            "has_scheme_addition": False,
        },
        content_type="application/json",
    )
    assert res.status_code == 200, res.content
    en_false, tr_false = get_pages()
    assert en_false != en_none
    assert tr_false != tr_none
    assert "<dt>Domestic parts or other addition</dt><dd>No</dd>" in en_false
    assert "<dt>Yerli katk\u0131 veya ek destek</dt><dd>Hay\u0131r</dd>" in tr_false

    res = member_client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "aggregator",
            "aggregator_name": None,
            "aggregator_code": "AGG-404",
            "scheme": "other",
            "scheme_other": "Private tariff",
            "scheme_version": "2026-v1",
            "has_scheme_addition": True,
            "scheme_addition": "Domestic inverter",
        },
        content_type="application/json",
    )
    assert res.status_code == 200, res.content
    en_true, tr_true = get_pages()
    assert "<dt>Domestic parts or other addition</dt><dd>Yes · Domestic inverter</dd>" in en_true
    assert "<dt>Yerli katk\u0131 veya ek destek</dt><dd>Evet · Domestic inverter</dd>" in tr_true

    # 2. Unlicensed consumption sites: distinct meter_code and subscriber_group_other show up.
    res = member_client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 3,
            "entry": 1,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "feeds_consumer_at_connection_point": True,
            "consumption_sites": [
                {
                    "name": "Factory",
                    "subscriber_group": "other",
                    "subscriber_group_other": "Cold storage",
                    "meter_code": "MTR-100",
                }
            ],
        },
        content_type="application/json",
    )
    assert res.status_code == 200, res.content
    en_m1, tr_m1 = get_pages()
    assert "Cold storage" in en_m1
    assert "MTR-100" in en_m1
    assert "Cold storage" in tr_m1
    assert "MTR-100" in tr_m1

    res = member_client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 4,
            "entry": 1,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "feeds_consumer_at_connection_point": True,
            "consumption_sites": [
                {
                    "name": "Factory",
                    "subscriber_group": "other",
                    "subscriber_group_other": "Irrigation pump",
                    "meter_code": "MTR-200",
                }
            ],
        },
        content_type="application/json",
    )
    assert res.status_code == 200, res.content
    en_m2, tr_m2 = get_pages()
    assert en_m2 != en_m1
    assert tr_m2 != tr_m1
    assert "Irrigation pump" in en_m2
    assert "MTR-200" in en_m2
    assert "Cold storage" not in en_m2
    assert "MTR-100" not in en_m2
    assert "Irrigation pump" in tr_m2
    assert "MTR-200" in tr_m2
    assert "Cold storage" not in tr_m2
    assert "MTR-100" not in tr_m2


def test_console_purchase_phase_and_balance_group_periods_en_and_tr() -> None:
    system = make_system()
    member_client = Client()
    member_client.force_login(system.member)
    today = plant_today()
    day = (today - timedelta(days=5)).isoformat()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Phase Plant", production_start=today - timedelta(days=5)),
        Values(2.0, 2.5),
    )
    regime_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"
    )
    bg_url = f"/api/tenants/{system.tenant.pk}/market-participant/balance-groups/"
    review_url = f"/admin/plants/{system.region.pk}/"
    admin_client, _ = verified_admin()

    # Balance groups: closed [Jan 1, Feb 1), single-day [Mar 1, Mar 2), and future open-ended.
    r_bg1 = member_client.post(
        bg_url,
        {
            "operation": "add",
            "expected_revision": 0,
            "starts_on": "2026-01-01",
            "ends_before": "2026-02-01",
            "group_name": "Jan DSG",
        },
        content_type="application/json",
    )
    assert r_bg1.status_code == 200, r_bg1.content
    r_bg2 = member_client.post(
        bg_url,
        {
            "operation": "add",
            "expected_revision": 1,
            "starts_on": "2026-03-01",
            "ends_before": "2026-03-02",
            "group_name": "OneDay DSG",
        },
        content_type="application/json",
    )
    assert r_bg2.status_code == 200, r_bg2.content
    future_start = today + timedelta(days=30)
    r_bg3 = member_client.post(
        bg_url,
        {
            "operation": "add",
            "expected_revision": 2,
            "starts_on": future_start.isoformat(),
            "ends_before": None,
            "group_name": "Future DSG",
        },
        content_type="application/json",
    )
    assert r_bg3.status_code == 200, r_bg3.content

    # Purchase start tomorrow (today is the day before start): upcoming, NOT within.
    tomorrow = today + timedelta(days=1)
    res = member_client.post(
        regime_url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "scheme": "unlicensed_purchase",
            "purchase_start": tomorrow.isoformat(),
        },
        content_type="application/json",
    )
    assert res.status_code == 200, res.content
    en_before = html.unescape(
        admin_client.get(review_url, headers={"Accept-Language": "en"}).content.decode()
    )
    tr_before = html.unescape(
        admin_client.get(review_url, headers={"Accept-Language": "tr"}).content.decode()
    )
    assert "Before 10-year purchase period" in en_before
    assert "Within 10-year purchase period" not in en_before
    assert "10 y\u0131ll\u0131k al\u0131m dönemi öncesi" in tr_before
    assert "10 y\u0131ll\u0131k al\u0131m dönemi içinde" not in tr_before
    # Inclusive end dates and future open-ended balance group label.
    assert "1 January 2026 \u2013 31 January 2026" in en_before
    assert "1 January 2026 \u2013 1 February 2026" not in en_before
    assert "OneDay DSG · 1 March 2026" in en_before
    assert "Future DSG · Starts " in en_before
    assert "Ongoing" not in en_before
    assert "1 Ocak 2026 \u2013 31 Ocak 2026" in tr_before
    assert "1 Ocak 2026 \u2013 1 Şubat 2026" not in tr_before
    assert "OneDay DSG · 1 Mart 2026" in tr_before
    assert "tarihinde başlar" in tr_before
    assert "Devam ediyor" not in tr_before

    # Purchase start today (start date itself -> within) and 10 years ago (anniversary -> after).
    res2 = member_client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "scheme": "unlicensed_purchase",
            "purchase_start": today.isoformat(),
        },
        content_type="application/json",
    )
    assert res2.status_code == 200, res2.content
    en_start = html.unescape(
        admin_client.get(review_url, headers={"Accept-Language": "en"}).content.decode()
    )
    assert "Within 10-year purchase period" in en_start

    ten_years_ago = (
        date(today.year - 10, 2, 28)
        if today.month == 2 and today.day == 29
        else date(today.year - 10, today.month, today.day)
    )
    res3 = member_client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "scheme": "unlicensed_purchase",
            "purchase_start": ten_years_ago.isoformat(),
        },
        content_type="application/json",
    )
    assert res3.status_code == 200, res3.content
    # Replace future open-ended group with an active ongoing group to verify ongoing label too.
    future_bg_id = r_bg3.json()["balance_groups"][-1]["id"]
    r_bg4 = member_client.post(
        bg_url,
        {
            "operation": "correct",
            "expected_revision": 3,
            "membership_id": future_bg_id,
            "starts_on": day,
            "ends_before": None,
            "group_name": "Active DSG",
        },
        content_type="application/json",
    )
    assert r_bg4.status_code == 200, r_bg4.content
    en_anniv = html.unescape(
        admin_client.get(review_url, headers={"Accept-Language": "en"}).content.decode()
    )
    tr_anniv = html.unescape(
        admin_client.get(review_url, headers={"Accept-Language": "tr"}).content.decode()
    )
    assert "After 10-year purchase period" in en_anniv
    assert "Active DSG · From " in en_anniv
    assert "(Ongoing)" in en_anniv
    assert "(Devam ediyor)" in tr_anniv


def test_console_regime_renders_localized_badges_numbers_and_scheme_labels() -> None:
    system = make_system()
    member_client = Client()
    member_client.force_login(system.member)
    today = plant_today()
    past_day = (today - timedelta(days=30)).isoformat()
    current_day = (today - timedelta(days=5)).isoformat()
    planned_day = (today + timedelta(days=15)).isoformat()

    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Console Text Plant", production_start=today - timedelta(days=30)),
        Values(20.0, 25.0),
    )
    regime_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"
    )
    bg_url = f"/api/tenants/{system.tenant.pk}/market-participant/balance-groups/"
    assert (
        member_client.post(
            bg_url,
            {
                "operation": "add",
                "expected_revision": 0,
                "starts_on": past_day,
                "group_name": "Localized DSG",
                "damping_pct": "3.5",
            },
            content_type="application/json",
        ).status_code
        == 200
    )
    assert (
        member_client.post(
            regime_url,
            {
                "operation": "add",
                "revision": None,
                "first_day": past_day,
                "licence_kind": "licensed",
                "seller": "self",
            },
            content_type="application/json",
        ).status_code
        == 200
    )
    assert (
        member_client.post(
            regime_url,
            {
                "operation": "add",
                "revision": 1,
                "first_day": current_day,
                "licence_kind": "licensed",
                "seller": "aggregator",
                "aggregator_name": "Anatolia Agg",
                "imbalance_cost_share_pct": "12.5",
                "seller_fee_per_mwh": "150",
                "seller_fee_currency": "TRY",
                "scheme": "yekdem",
                "scheme_version": "2026-v1",
                "has_scheme_addition": True,
                "scheme_addition": "Domestic panel",
            },
            content_type="application/json",
        ).status_code
        == 200
    )
    assert (
        member_client.post(
            regime_url,
            {
                "operation": "add",
                "revision": 2,
                "first_day": planned_day,
                "licence_kind": "licensed",
                "seller": "self",
            },
            content_type="application/json",
        ).status_code
        == 200
    )

    admin_client, _ = verified_admin()
    review_url = f"/admin/plants/{system.region.pk}/"
    en = html.unescape(
        admin_client.get(review_url, headers={"Accept-Language": "en"}).content.decode()
    )
    tr = html.unescape(
        admin_client.get(review_url, headers={"Accept-Language": "tr"}).content.decode()
    )

    # Row state badges in the Licence and sales panel match capacity_table.html.
    en_panel = en.split('aria-labelledby="regime-title"', 1)[1].split("</section>", 1)[0]
    tr_panel = tr.split('aria-labelledby="regime-title"', 1)[1].split("</section>", 1)[0]
    assert '<span class="badge badge--approved">Current</span>' in en_panel
    assert '<span class="badge">Planned</span>' in en_panel
    with translation.override("tr"):
        tr_current = translation.gettext("Current")
        tr_planned = translation.gettext("Planned")
    assert f'<span class="badge badge--approved">{tr_current}</span>' in tr_panel
    assert f'<span class="badge">{tr_planned}</span>' in tr_panel
    assert (
        f'<span class="badge badge--approved">{tr_current}</span>'
        in tr.split('id="capacity-title"', 1)[1].split("</table>", 1)[0]
    )
    for raw_state in ("current", "planned", "past"):
        assert f'<span class="badge">{raw_state}</span>' not in en_panel
        assert f'<span class="badge">{raw_state}</span>' not in tr_panel

    # Commercial numbers localize without padded zeros.
    assert "<dd>12.5%</dd>" in en
    assert "<dd>150 TRY</dd>" in en
    assert "3.5%" in en
    assert "<dd>12,5%</dd>" in tr
    assert "<dd>150 TRY</dd>" in tr
    assert "3,5%" in tr
    for padded in ("12.5000", "150.000000", "3.5000", "12,5000", "150,000000", "3,5000"):
        assert padded not in en
        assert padded not in tr

    # Scheme labels match the approved table in EN and TR.
    assert "<dt>Scheme version</dt><dd>2026-v1</dd>" in en
    assert "<dt>Domestic parts or other addition</dt><dd>Yes · Domestic panel</dd>" in en
    assert "<dt>Destek dönemi</dt><dd>2026-v1</dd>" in tr
    assert "<dt>Yerli katk\u0131 veya ek destek</dt><dd>Evet · Domestic panel</dd>" in tr


def test_console_add_plant_surplus_refusal_direction_prompt_and_seller_other_limit() -> None:
    admin_client, _ = verified_admin()
    system = make_system(approved=True)
    url = f"/admin/workspaces/{system.tenant.pk}/plants/new/"

    en_page = html.unescape(
        admin_client.get(url, headers={"Accept-Language": "en"}).content.decode()
    )
    tr_page = html.unescape(
        admin_client.get(url, headers={"Accept-Language": "tr"}).content.decode()
    )

    def _select_html(body: str, field_name: str) -> str:
        return body.split(f'name="{field_name}"', 1)[1].split("</select>", 1)[0]

    assert ">Choose</option>" in _select_html(en_page, "direction")
    assert ">Not applicable</option>" not in _select_html(en_page, "direction")
    assert ">Not applicable</option>" in _select_html(en_page, "seller")
    assert ">Not applicable</option>" in _select_html(en_page, "surplus_to_grid")

    assert ">Seçin</option>" in _select_html(tr_page, "direction")
    assert ">Geçerli değil</option>" not in _select_html(tr_page, "direction")
    assert ">Geçerli değil</option>" in _select_html(tr_page, "seller")
    assert ">Geçerli değil</option>" in _select_html(tr_page, "surplus_to_grid")

    assert 'name="seller_other"' in en_page
    assert 'maxlength="200"' in en_page.split('name="seller_other"', 1)[1].split(">", 1)[0]

    today = plant_today().isoformat()
    base = {
        "name": "All Grid Console",
        "latitude": "38.6",
        "longitude": "32.6",
        "mount_card": "tracker",
        "licence_choice": "unlicensed_all_grid",
        "dc_capacity_mw": "10",
        "permitted_power_mw": "8",
        "surplus_to_grid": "yes",
        "production_start": today,
        "site_equipment": "none",
    }
    en_refused = html.unescape(
        admin_client.post(url, base, headers={"Accept-Language": "en"}).content.decode()
    )
    assert (
        "This question applies only when the plant's own site uses the energy first." in en_refused
    )

    tr_refused = html.unescape(
        admin_client.post(url, base, headers={"Accept-Language": "tr"}).content.decode()
    )
    assert (
        "Bu soru yaln\u0131zca enerjiyi önce kendi tesisi kullanan santraller için geçerlidir."
        in tr_refused
    )

    licensed_refused = html.unescape(
        admin_client.post(
            url,
            {**base, "licence_choice": "licensed", "seller": "self"},
            headers={"Accept-Language": "en"},
        ).content.decode()
    )
    assert (
        "This question applies only when the plant's own site uses the energy first."
        in licensed_refused
    )
