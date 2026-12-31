import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.db import transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.api.permissions import PLANT, ROUTE_POLICIES, Access
from pyracast.epias import TIMEZONE
from pyracast.incidents.acknowledgements import workspace_outage_acknowledgements
from pyracast.incidents.models import PlantIncident, PriceStopSetting
from pyracast.incidents.operations import settle_price_calls
from pyracast.incidents.price_calls import PriceCall
from pyracast.plants.models import Plant
from tests.support.domain import System, make_system
from tests.support.price_stops import DAY, HOUR, MONDAY, grid_fee, meter, prices, site
from tests.support.price_stops import market_fixture as market_fixture
from tests.support.production_history import upload
from tests.support.workspace_screens import client_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("market")]

NOW = MONDAY + timedelta(hours=14)
TOMORROW = MONDAY + DAY
IDLE = {"automatic": True, "runs": {"grid_fee": None, "loss": None, "always_ran": False}}


@pytest.fixture(autouse=True)
def afternoon(monkeypatch: pytest.MonkeyPatch, market: None) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def outages_url(system: System, plant: Plant) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"


def call(plant: Plant, *prices: tuple[int, str]) -> None:
    stop = PriceCall(
        "rule",
        Decimal(50),
        {"scheme": "market"},
        tuple((TOMORROW + hour * HOUR, Decimal(price)) for hour, price in prices),
    )
    with transaction.atomic():
        settle_price_calls(plant, (TOMORROW, TOMORROW + DAY), stop if prices else None)


def switch(client: Client, system: System, plant: Plant, **body: Any) -> Any:
    return client.put(
        f"{outages_url(system, plant)}price-stops/", json.dumps(body), "application/json"
    )


def test_the_list_tells_the_systems_stops_with_their_prices_and_hides_what_it_took_back() -> None:
    system, plant = site("plant")
    client = client_for(system.member)
    url = outages_url(system, plant)
    call(plant, (11, "0"), (12, "49.99"), (14, "20"))
    rows = client.get(url).json()["results"]
    assert [(row["kind"], row["planned"], row["price_call"]) for row in rows] == [
        ("price", True, {"lowest_price": 20.0, "highest_price": 20.0, "learned_limit": 50.0}),
        ("price", True, {"lowest_price": 0.0, "highest_price": 49.99, "learned_limit": 50.0}),
    ]
    assert not workspace_outage_acknowledgements(system.tenant.pk, scope="all", now=NOW).exists()

    # Corrected by the firm, it is the firm's own outage.
    body = {
        name: rows[1][name]
        for name in ("title", "notes", "effect", "stations_out", "starts_at", "available_dc_mw")
    }
    saved = client.put(
        f"{url}{rows[1]['id']}/",
        json.dumps(
            {
                **body,
                "kind": "fault",
                "ends_at": rows[1]["ends_at"],
                "expected_revision": rows[1]["revision"],
            }
        ),
        "application/json",
    )
    assert saved.status_code == 200, saved.content
    call(plant)
    page = client.get(url).json()
    assert [(row["kind"], row["price_call"]) for row in page["results"]] == [("fault", None)]
    assert PlantIncident.objects.filter(automatic=True, cancelled_at__isnull=False).count() == 1


def test_the_stop_below_the_grid_fee_names_no_limit_of_its_own() -> None:
    system, plant = site("plant")
    stop = PriceCall(
        "rule",
        Decimal("223.43"),
        {"scheme": "market"},
        ((TOMORROW + 11 * HOUR, Decimal(0)),),
        "grid fee",
    )
    with transaction.atomic():
        settle_price_calls(plant, (TOMORROW, TOMORROW + DAY), stop)
    (row,) = client_for(system.member).get(outages_url(system, plant)).json()["results"]
    assert row["price_call"]["learned_limit"] is None


@pytest.mark.parametrize(("scheme", "shown"), [("market", IDLE), ("yekdem", None), ("other", None)])
def test_only_a_plant_paid_by_the_market_has_the_switch(
    scheme: str, shown: dict[str, Any] | None
) -> None:
    system, plant = site("plant", scheme)
    page = client_for(system.member).get(outages_url(system, plant)).json()
    assert page.get("price_stops") == shown


def test_every_reader_of_error_costs_and_nobody_else_sees_what_running_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = datetime(2027, 1, 1, tzinfo=TIMEZONE)
    grid_fee(today.date(), MONDAY, transmission="273.62")
    system, plant = site("plant")
    stop = PriceCall(
        "rule", Decimal(100), {"scheme": "market"}, ((today + 11 * HOUR, Decimal("73.62")),)
    )
    monkeypatch.setattr(timezone, "now", lambda: today - 5 * HOUR)
    with transaction.atomic():
        settle_price_calls(plant, (today, today + DAY), stop)
    monkeypatch.setattr(timezone, "now", lambda: today + 18 * HOUR)
    prices((today - MONDAY).days, MONDAY, 1, **{str(hour): "73.62" for hour in range(24)})
    upload(system, plant, [meter((today - MONDAY).days, "6.5", 11)])
    membership = Membership.objects.get(user=system.member, tenant=system.tenant)
    membership.role = WorkspaceRole.VIEWER
    membership.save(update_fields=("role",))
    url = outages_url(system, plant)
    viewer = client_for(system.member)
    assert viewer.get(url).json()["price_stops"] == {
        "automatic": True,
        "runs": {
            "grid_fee": 273.62,
            "loss": {"hours": 1, "mwh": 6.5, "tl": 1300},
            "always_ran": False,
        },
    }
    stranger = make_system(approved=True, label="stranger")
    assert client_for(stranger.member).get(url).status_code == 403
    readers = {
        ROUTE_POLICIES[f"{PLANT}{route}/"]["GET"].access for route in ("outages", "error-cost")
    }
    assert readers == {Access.MEMBER}
    membership.role = WorkspaceRole.ADMIN
    membership.save(update_fields=("role",))
    switch(client_for(system.member), system, plant, automatic=False)
    assert viewer.get(url).json()["price_stops"] == {"automatic": False, "runs": None}


def test_an_administrator_of_the_workspace_alone_switches_the_stops() -> None:
    system, plant = site("plant")
    call(plant, (12, "0"))
    stranger = make_system(approved=True, label="stranger")
    outsider = client_for(stranger.member)
    assert switch(outsider, system, plant, automatic=False).status_code == 403
    assert switch(outsider, stranger, plant, automatic=False).status_code == 404
    membership = Membership.objects.get(user=system.member, tenant=system.tenant)
    membership.role = WorkspaceRole.VIEWER
    membership.save(update_fields=("role",))
    client = client_for(system.member)
    assert switch(client, system, plant, automatic=False).status_code == 403
    assert not PriceStopSetting.objects.exists()
    membership.role = WorkspaceRole.ADMIN
    membership.save(update_fields=("role",))

    assert switch(client, system, plant).status_code == 400
    answer = switch(client, system, plant, automatic=False)
    assert (answer.status_code, answer.json()) == (200, {"automatic": False})
    page = client.get(outages_url(system, plant)).json()
    assert (page["results"], page["price_stops"]) == ([], {"automatic": False, "runs": None})
