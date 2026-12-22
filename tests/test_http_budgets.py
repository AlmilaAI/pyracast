from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
from django.db import connections
from django.test import Client
from django.urls import URLPattern, URLResolver, get_resolver

from pyracast.accounts.authorization import Member
from pyracast.incidents.candidates import sync_signals
from pyracast.metering.plant_codes import propose_code
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.plants.models import Plant
from pyracast.plants.outage_signals import OutageSignal
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from tests.support.budgets import (
    assert_scale_invariant,
    count_queries,
    query_budget,
)
from tests.support.domain import NOW, System
from tests.support.method_issues import enroll
from tests.support.notifications import freeze
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

DAY = NOW.date().isoformat()
PLANT = "api/tenants/<int:tenant_id>/regions/<int:region_id>/plants/<int:plant_id>/"
REGION = "api/tenants/<int:tenant_id>/regions/<int:region_id>/"

POLLED = {
    "api/tenants/": ("", 18),
    "api/tenants/<int:tenant_id>/sites/": ("", 19),
    "api/tenants/<int:tenant_id>/change-requests/": ("scope=pending&plant_id={plant}", 19),
    f"{REGION}plants/": ("", 19),
    f"{PLANT}code/": ("", 19),
    f"{PLANT}forecast/": (f"date={DAY}&resolution_minutes=60", 19),
    f"{PLANT}outage-candidates/": ("", 22),
    f"{PLANT}production/": (f"start_date={DAY}&end_date={DAY}&native_intervals=true", 31),
    f"{PLANT}production/imports/": ("", 19),
}
NOT_POLLED = frozenset(
    {
        "api/tenants/<int:tenant_id>/change-requests/<int:request_id>/",
        "api/tenants/<int:tenant_id>/members/",
        "api/tenants/<int:tenant_id>/market-participant/",
        "api/tenants/<int:tenant_id>/invitations/",
        "api/tenants/<int:tenant_id>/trash/regions/",
        f"{REGION}location-change-requests/",
        f"{REGION}reminders/",
        f"{PLANT}days/",
        f"{PLANT}outages/",
        f"{PLANT}production-source/",
        f"{PLANT}production/imports/<int:job_id>/",
        f"{PLANT}production/imports/<int:job_id>/refused.xlsx",
        f"{PLANT}performance/",
        f"{PLANT}performance/export/",
    }
)


def _routes(patterns: list[URLPattern | URLResolver], prefix: str = "") -> Iterator[str]:
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from _routes(pattern.url_patterns, route)
        elif hasattr(getattr(pattern.callback, "view_class", None), "get"):
            yield route


@pytest.mark.parametrize("alias", ["default", "auth_cache"])
def test_statements_through_every_connection_count_against_the_budget(alias: str) -> None:
    with (
        pytest.raises(AssertionError, match="1 queries exceed the budget of 0"),
        query_budget(0),
        connections[alias].cursor() as cursor,
    ):
        cursor.execute("SELECT 1")


def test_every_tenant_read_route_is_classified_as_polled_or_not() -> None:
    reads = {route for route in _routes(get_resolver().url_patterns) if "tenants/" in route}

    assert reads == set(POLLED) | NOT_POLLED
    assert not set(POLLED) & NOT_POLLED


@dataclass(frozen=True)
class Workspace:
    client: Client
    system: System
    plant_id: int

    def url(self, route: str, query: str) -> str:
        path = (
            route.replace("<int:tenant_id>", str(self.system.tenant.pk))
            .replace("<int:region_id>", str(self.system.region.pk))
            .replace("<int:plant_id>", str(self.plant_id))
        )
        return f"/{path}?{query.format(plant=self.plant_id)}"


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch) -> Workspace:
    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    return Workspace(client, system, plant.pk)


@pytest.mark.parametrize("route", sorted(POLLED))
def test_polled_reads_stay_within_their_statement_budget(workspace: Workspace, route: str) -> None:
    query, ceiling = POLLED[route]
    if route == f"{PLANT}code/":
        propose_code(
            Member(workspace.system.member),
            workspace.system.tenant.pk,
            workspace.system.region.pk,
            workspace.plant_id,
            code="40W0000000000014",
            from_creation=True,
        )
    if route == f"{PLANT}outage-candidates/":
        begin = NOW - timedelta(hours=3)
        end = NOW - timedelta(hours=1)
        sync_signals(
            workspace.plant_id,
            signals=[
                OutageSignal(
                    "short_stop",
                    begin,
                    end,
                    end,
                    1,
                    0,
                    2,
                    "recovered",
                    {"comparison_intervals": [[begin.isoformat(), end.isoformat()]]},
                    "fixture-stop-v1",
                )
            ],
            evaluated_at=NOW,
            evidence_start=begin,
            evidence_end=end,
        )
    url = workspace.url(route, query)
    workspace.client.get(url)

    with query_budget(ceiling) as captured:
        response = workspace.client.get(url)

    assert response.status_code == 200, response.content
    assert not [statement for statement in captured if "FOR UPDATE" in statement]
    if route == f"{PLANT}forecast/":
        assert not [sql for sql in captured if 'FROM "plants_publishedseries"' in sql]


def test_an_empty_past_automatic_forecast_has_one_additional_statement(
    workspace: Workspace,
) -> None:
    route = f"{PLANT}forecast/"
    past = (NOW.date() - timedelta(days=4)).isoformat()
    today_url = workspace.url(route, f"date={DAY}&resolution_minutes=60")
    past_url = workspace.url(route, f"date={past}&resolution_minutes=60")
    workspace.client.get(today_url)
    today_count = count_queries(lambda: workspace.client.get(today_url))

    with query_budget(today_count + 1) as statements:
        response = workspace.client.get(past_url)

    assert response.status_code == 200, response.content
    assert len(statements) == today_count + 1


def test_site_list_reads_do_not_grow_with_the_number_of_sites(workspace: Workspace) -> None:
    system = workspace.system
    added = 0

    def seed(count: int) -> None:
        nonlocal added
        for _ in range(count):
            added += 1
            submit_region(
                Member(system.member),
                system.tenant.pk,
                name=f"Site {added}",
                latitude=39.9 + added / 100,
                longitude=32.8,
            )

    url = workspace.url("api/tenants/<int:tenant_id>/sites/", "")
    assert_scale_invariant(seed, lambda: workspace.client.get(url), small=1, large=4)


def test_reminder_settings_reads_do_not_grow_with_delivery_recipients(workspace: Workspace) -> None:
    system = workspace.system
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    url = workspace.url(f"{REGION}reminders/", "")
    slots = iter(NOW - timedelta(days=day) for day in range(4))
    seeded = 0

    def seed(count: int) -> None:
        nonlocal seeded
        for _ in range(count):
            slot = next(slots)
            delivery = NotificationDelivery.objects.create(
                schedule=schedule,
                region_revision=system.binding.region_revision,
                scheduled_for=slot,
                available_at=slot,
                preparation_deadline=slot,
            )
            freeze(delivery, ["recipient@example.com"])
        seeded += count

    def read() -> object:
        response = workspace.client.get(url)
        assert response.status_code == 200, response.content
        assert [row["recipient_count"] for row in response.json()["deliveries"]] == [1] * seeded
        return response

    assert_scale_invariant(seed, read, small=1, large=4)


def test_reminder_settings_add_only_the_enrollment_read(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = workspace.system
    plant = Plant.objects.get(pk=workspace.plant_id)
    enroll(system, plant, monkeypatch, at=NOW - timedelta(days=1))
    url = workspace.url(f"{REGION}reminders/", "")

    def read(expected: str | None) -> int:
        def request() -> None:
            response = workspace.client.get(url)
            assert response.status_code == 200, response.content
            assert response.json()["morning_update"] == expected

        return count_queries(request)

    Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    without_clock = read(None)
    Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Istanbul")
    assert read("08:40") == without_clock + 1


def test_sites_and_plants_with_regimes_sites_and_balance_groups_stay_within_budget(
    workspace: Workspace,
) -> None:
    system = workspace.system
    day = (NOW.date() - timedelta(days=10)).isoformat()
    bg = workspace.client.post(
        f"/api/tenants/{system.tenant.pk}/market-participant/balance-groups/",
        {
            "operation": "add",
            "expected_revision": 0,
            "starts_on": day,
            "group_name": "Budget DSG",
        },
        content_type="application/json",
    )
    assert bg.status_code == 200, bg.content

    added = 0

    def seed(count: int) -> None:
        nonlocal added
        for _ in range(count):
            added += 1
            if added % 2 == 1:
                # Declared unlicensed plant with consumption sites + aggregator warning.
                created = workspace.client.post(
                    f"/api/tenants/{system.tenant.pk}/sites/",
                    {
                        "name": f"Regime Site {added}",
                        "latitude": 39.5 + added / 100,
                        "longitude": 32.5,
                        "mount_card": "ground_fixed",
                        "direction": "south",
                        "dc_capacity_mw": 5.0,
                        "permitted_power_mw": 4.0,
                        "production_start": day,
                        "licence_choice": "unlicensed_own_site",
                        "surplus_to_grid": "yes",
                        "site_equipment": "none",
                    },
                    content_type="application/json",
                )
                assert created.status_code == 201, created.content
                site_id = created.json()["id"]
                plant_id = created.json()["plant"]["id"]
                saved = workspace.client.post(
                    f"/api/tenants/{system.tenant.pk}/regions/{site_id}/plants/{plant_id}/regime/",
                    {
                        "operation": "correct",
                        "revision": 1,
                        "entry": 1,
                        "first_day": day,
                        "licence_kind": "unlicensed",
                        "seller": "aggregator",
                        "feeds_consumer_at_connection_point": True,
                        "consumption_sites": [
                            {"name": f"Consumer {added}A", "same_metering_point": True},
                            {"name": f"Consumer {added}B", "same_metering_point": False},
                        ],
                    },
                    content_type="application/json",
                )
                assert saved.status_code == 200, saved.content
            else:
                # Undeclared plant (ensuring hasattr avoids fallback queries on None).
                region = submit_region(
                    Member(system.member),
                    system.tenant.pk,
                    name=f"Undeclared Site {added}",
                    latitude=39.5 + added / 100,
                    longitude=32.5,
                )
                from pyracast.plants.capacity import Values
                from pyracast.plants.operations import create_plant
                from pyracast.plants.parameters import PlantParameters

                create_plant(
                    Member(system.member),
                    system.tenant.pk,
                    region.pk,
                    PlantParameters(
                        name=region.name,
                        production_start=NOW.date() - timedelta(days=10),
                    ),
                    Values(4.0, 5.0),
                )

    sites_url = workspace.url("api/tenants/<int:tenant_id>/sites/", "")

    def read_sites() -> object:
        with query_budget(POLLED["api/tenants/<int:tenant_id>/sites/"][1]):
            response = workspace.client.get(sites_url)
        assert response.status_code == 200, response.content
        return response

    assert_scale_invariant(seed, read_sites, small=1, large=4)

    plants_url = workspace.url(f"{REGION}plants/", "")
    with query_budget(POLLED[f"{REGION}plants/"][1]):
        plants_response = workspace.client.get(plants_url)
    assert plants_response.status_code == 200, plants_response.content
