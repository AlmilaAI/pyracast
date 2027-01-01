from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from django.contrib.auth.models import User
from django.db import connections
from django.test import Client, override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.links.accounts import connect
from pyracast.links.makers.fusionsolar import REFUSALS
from pyracast.links.models import SourceAccount, SourceGrant
from pyracast.links.runtime import collect, dispatch
from pyracast.links.simulator import Simulator
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import NOW, System, established_start, make_system

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def plants(system: System, limit: float = 1) -> Plant:
    return create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="NE=1", production_start=established_start()),
        Values(limit, 1.2 if limit == 1 else 130),
    )


def admin(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def url(system: System) -> str:
    return f"/api/tenants/{system.tenant.pk}/links/"


@pytest.fixture
def firm(monkeypatch: pytest.MonkeyPatch) -> System:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    plants(system)
    return system


def send(
    client: Client, system: System, action: str, row: dict[str, Any] | None = None, **extra: Any
) -> Any:
    body = {"action": action, **extra}
    if row:
        body.update(account=row["id"], revision=row["revision"])
    return client.post(url(system), body, content_type="application/json")


def details(client: Client, system: System, pk: int) -> dict[str, Any]:
    response = client.get(url(system), {"account": pk})
    assert response.status_code == 200
    return dict(response.json()["accounts"][0])


def start(client: Client, system: System) -> dict[str, Any]:
    response = send(client, system, "start")
    assert response.status_code == 200
    return details(client, system, response.json()["id"])


def test_invisible(firm: System) -> None:
    client = admin(firm.member)
    for role in (client, Client()):
        assert role.get(url(firm)).status_code == 404
        assert send(role, firm, "start").status_code == 404
    assert "link" not in client.get(url(firm).replace("links/", "sites/")).json()["results"][0]


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_resume_and_scope(firm: System, monkeypatch: pytest.MonkeyPatch) -> None:
    other = make_system(approved=True, label="other")
    foreign = plants(other)
    client = admin(firm.member)
    row = start(client, firm)
    assert row["code"]
    assert row["username"]
    assert row["code"].encode() not in bytes(SourceAccount.objects.get().secret)
    assert send(client, firm, "guide", row, step=3).status_code == 200
    saved = details(admin(firm.member), firm, row["id"])
    assert saved["step"] == 3
    assert saved["code"] == row["code"]
    outsider = admin(other.member)
    assert outsider.get(url(other)).json()["accounts"] == []
    assert outsider.get(url(other), {"account": row["id"]}).status_code == 404
    assert send(outsider, other, "remove", row).status_code == 404
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(tenant=firm.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    assert admin(viewer).get(url(firm)).status_code == 403
    assert send(client, firm, "check", saved).status_code == 200
    assert not SourceAccount.objects.get().session
    sim = Simulator(setup=True, legacy=True)
    collect(row["id"], transport=httpx.MockTransport(sim))
    found = details(client, firm, row["id"])
    assert not found.get("code")
    assert found["phase"] == "choose"
    assert len(found["stations"]) == 3
    station = found["stations"][0]
    assert station["capacity_kwp"] == 1200
    assert station["proposal"] == Plant.objects.get(region=firm.region).pk
    assert (
        send(
            client, firm, "choose", found, choices=[{"code": "NE=1", "plant": foreign.pk}]
        ).status_code
        == 404
    )
    assert (
        send(
            client, firm, "choose", found, choices=[{"code": "other", "plant": station["proposal"]}]
        ).status_code
        == 400
    )
    assert (
        send(
            client, firm, "choose", found, choices=[{"code": "NE=1", "plant": station["proposal"]}]
        ).status_code
        == 200
    )
    grant = SourceGrant.objects.get()
    assert grant.granted_by == Membership.objects.get(user=firm.member)
    assert grant.granted_at == NOW
    assert not SourceAccount.objects.get().discovery
    assert send(client, firm, "remove", found).status_code >= 400
    sites = admin(viewer).get(url(firm).replace("links/", "sites/"))
    assert row["username"].encode() not in sites.content
    assert sites.json()["results"][0]["link"]["state"] == "waiting"
    current = details(client, firm, row["id"])
    assert send(client, firm, "remove", current).status_code == 200
    assert SourceGrant.objects.get().revoked_at
    assert not SourceAccount.objects.get().secret


@override_settings(PYRACAST_PLANT_LINKS=True)
@pytest.mark.parametrize(("code", "reason"), REFUSALS.items())
def test_refusal(firm: System, code: int, reason: str) -> None:
    client = admin(firm.member)
    row = start(client, firm)
    assert send(client, firm, "check", row).status_code == 200
    sim = Simulator(refuse={"login": code})
    collect(row["id"], transport=httpx.MockTransport(sim))
    failed = details(client, firm, row["id"])
    assert failed["failure"] == reason
    assert not failed["stations"]
    assert SourceGrant.objects.count() == 0


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_concurrent_start_and_expiry(firm: System, monkeypatch: pytest.MonkeyPatch) -> None:
    clients = [admin(firm.member), admin(firm.member)]
    barrier = Barrier(2)

    def begin(client: Client) -> int:
        try:
            barrier.wait(10)
            return int(start(client, firm)["id"])
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(begin, clients))
    assert ids[0] == ids[1]
    row = details(clients[0], firm, ids[0])
    send(clients[0], firm, "check", row)
    collect(row["id"], transport=httpx.MockTransport(Simulator(setup=True)))
    account = SourceAccount.objects.get()
    assert account.discovery
    assert b"NE=1" not in bytes(account.discovery)
    later = NOW + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    assert not details(clients[1], firm, ids[0])["stations"]
    dispatch(MagicMock(), later)
    assert not SourceAccount.objects.get().discovery


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_shared_removal(firm: System) -> None:
    other = make_system(approved=True, label="other")
    foreign = plants(other)
    shared = connect(
        "fusionsolar",
        "eu5.fusionsolar.huawei.com",
        "shared",
        "simulation",
        [
            ("NE=1", Plant.objects.get(region=firm.region).pk, firm.member.pk),
            ("NE=2", foreign.pk, other.member.pk),
        ],
    )
    client = admin(firm.member)
    row = details(client, firm, shared.pk)
    assert "NE=2" not in str(row)
    assert send(client, firm, "remove", row).status_code == 200
    assert SourceGrant.objects.get(revoked_at=None).plant == foreign
    assert SourceAccount.objects.get().secret


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_site_queries_and_confirmation_with_fifty_plants(firm: System) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.regions.models import RegionStatus
    from pyracast.regions.operations import submit_region
    from pyracast.regions.review import set_review_status

    client = admin(firm.member)
    pk = start(client, firm)["id"]
    sim = Simulator(setup=True, sites=50)
    path = url(firm).replace("links/", "sites/")

    def confirm(count: int) -> int:
        row = details(client, firm, pk)
        assert send(client, firm, "check", row).status_code == 200
        collect(pk, transport=httpx.MockTransport(sim))
        found = details(client, firm, pk)
        choices = [
            {"code": s["code"], "plant": s["proposal"]} for s in found["stations"] if s["proposal"]
        ]
        assert len(choices) == count
        assert send(client, firm, "choose", found, choices=choices).status_code == 200
        assert send(client, firm, "choose", found, choices=choices).status_code == 400
        with CaptureQueriesContext(connection) as captured:
            rows = client.get(path).json()["results"]
        assert len(rows) == count
        assert {r["link"]["state"] for r in rows} == {"waiting"}
        return len(captured)

    one = confirm(1)
    member = Member(firm.member)
    for n in range(2, 51):
        name = f"NE={n}"
        region = submit_region(
            member, firm.tenant.pk, name=name, latitude=39 + n / 100, longitude=29
        )
        set_review_status(region, RegionStatus.APPROVED, now=NOW)
        create_plant(
            member,
            firm.tenant.pk,
            region.pk,
            PlantParameters(name=name, production_start=established_start()),
            Values(1, 1.2),
        )
    assert confirm(50) == one
    assert SourceGrant.objects.count() == 50
    assert sum(n for (_, op, _), n in sim.calls.items() if op == "login") == 1


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_large_plant_is_not_eligible() -> None:
    system = make_system(approved=True)
    large = plants(system, 100)
    client = admin(system.member)
    row = start(client, system)
    assert client.get(url(system)).json()["plants"][0]["restricted"]
    send(client, system, "check", row)
    collect(row["id"], transport=httpx.MockTransport(Simulator(setup=True)))
    choice = details(client, system, row["id"])
    assert (
        send(
            client, system, "choose", choice, choices=[{"code": "NE=1", "plant": large.pk}]
        ).status_code
        == 400
    )
    assert not SourceGrant.objects.exists()


@override_settings(PYRACAST_PLANT_LINKS=True)
@pytest.mark.parametrize("op", ["login", "stations"])
def test_worker_disappears_during_setup(
    firm: System, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    client = admin(firm.member)
    row = start(client, firm)
    send(client, firm, "check", row)
    sim = Simulator(setup=True)

    def interrupted(request: httpx.Request) -> httpx.Response:
        result = sim(request)
        if request.url.path.endswith("/" + op):
            raise InterruptedError
        return result

    with pytest.raises(InterruptedError):
        collect(row["id"], transport=httpx.MockTransport(interrupted))
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=10))
    collect(row["id"], transport=httpx.MockTransport(sim))
    recovered = details(client, firm, row["id"])
    assert sum(n for (_, endpoint, _), n in sim.calls.items() if endpoint == "login") == 1
    if op == "login":
        assert not recovered.get("code")
        assert recovered["failure"] == "login_uncertain"
        assert send(client, firm, "retry", recovered).status_code == 400
    else:
        assert not recovered.get("code")
        assert len(recovered["stations"]) == 3


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_repair_requires_maker_evidence(firm: System, monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.links.models import Device

    client = admin(firm.member)
    row = start(client, firm)
    pk = row["id"]
    sim = Simulator(refuse={"login": 20400}, setup=True)
    send(client, firm, "check", row)
    collect(pk, transport=httpx.MockTransport(sim))
    refused = details(client, firm, pk)
    assert refused["code"] == row["code"]
    sim.refuse = {}
    assert send(client, firm, "retry", refused).status_code == 200
    collect(pk, transport=httpx.MockTransport(sim))
    found = details(client, firm, pk)
    plant = Plant.objects.get().pk
    send(client, firm, "choose", found, choices=[{"code": "NE=1", "plant": plant}])

    def state() -> str:
        return str(details(client, firm, pk)["plants"][0]["link"]["state"])

    sim.refuse = {"getDevList": 20056}
    collect(pk, transport=httpx.MockTransport(sim))
    assert state() == "denied"
    denied = details(client, firm, pk)
    assert denied["failure"] == "owner_disabled"
    assert send(client, firm, "retry", denied).status_code == 200
    assert state() == "denied"
    assert not details(client, firm, pk)["failure"]
    sim.refuse = {}
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    collect(pk, transport=httpx.MockTransport(sim))
    assert state() == "waiting"
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=15))
    collect(pk, transport=httpx.MockTransport(sim))
    assert state() == "latest"
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=6))
    assert state() == "latest"
    assert send(client, firm, "remove", details(client, firm, pk)).status_code == 200
    assert Device.objects.exists()


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_daylight_silence_and_lost_login_recovery(
    firm: System, monkeypatch: pytest.MonkeyPatch
) -> None:
    morning = NOW - timedelta(hours=6)
    monkeypatch.setattr(timezone, "now", lambda: morning)
    client = admin(firm.member)
    row = start(client, firm)
    pk = row["id"]
    sim = Simulator(setup=True, stuck=True)
    transport = httpx.MockTransport(sim)
    send(client, firm, "check", row)
    collect(pk, transport=transport)
    choice = details(client, firm, pk)
    assert (
        send(
            client,
            firm,
            "choose",
            choice,
            choices=[{"code": "NE=1", "plant": Plant.objects.get().pk}],
        ).status_code
        == 200
    )

    def state() -> str:
        return str(
            client.get(url(firm).replace("links/", "sites/")).json()["results"][0]["link"]["state"]
        )

    at = morning
    monkeypatch.setattr(timezone, "now", lambda: at)
    for n in range(9):
        at = morning + timedelta(minutes=n * 15)
        collect(pk, transport=transport)
        assert state() == ("silent" if n == 8 else "waiting")
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    sim.refuse = {"login": 20400}
    collect(pk, transport=transport)
    assert state() == "lost"
    lost = details(client, firm, pk)
    assert "code" not in lost
    assert send(client, firm, "replace", lost).status_code == 200
    repair = details(client, firm, pk)
    assert repair["code"] != row["code"]
    assert send(client, firm, "retry", repair).status_code == 200
    assert state() == "lost"
    sim.refuse = {"getDevRealKpi": 407}
    collect(pk, transport=transport)
    assert state() == "waiting"
    assert "code" not in details(client, firm, pk)
    assert SourceGrant.objects.count() == 1
