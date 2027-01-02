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
from pyracast.links.runtime import dispatch
from pyracast.links.simulator import Simulator
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.database_roles import collect
from tests.support.database_roles import links_role as links_role
from tests.support.database_roles import offline as offline
from tests.support.domain import NOW, System, established_start, make_system

pytestmark = [
    pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"]),
    pytest.mark.usefixtures("links_role"),
]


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
    from tests.support.budgets import query_budget

    with query_budget(0):
        assert dispatch(MagicMock(), NOW) == 0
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
    from pyracast.accounts.authorization import Platform
    from pyracast.regions.models import RETENTION
    from pyracast.workspace_deletion import delete_workspace, purge_bin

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
    assert delete_workspace(Platform(firm.admin), firm.tenant.pk)
    for _ in range(2):
        purge_bin(NOW + RETENTION)
    assert SourceGrant.objects.get().plant == foreign
    collect(shared.pk, transport=httpx.MockTransport(Simulator()))
    assert SourceAccount.objects.get().session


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
        monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=40))
        collect(row["id"], transport=httpx.MockTransport(sim))
        assert details(client, firm, row["id"])["phase"] == "choose"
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
    sent = handoff(client, firm, details(client, firm, pk), site=firm.region.pk)
    token = sent.json()["url"].split("#token=")[1]
    inspect = installer(token).json()
    assert inspect["site"] == "NE=1"
    assert not {"code", "username", "host", "plants"} & inspect.keys()
    assert installer(token, revision=inspect["revision"]).json()["phase"] == "inspected"
    checked = details(client, firm, pk)
    assert "installer_until" not in checked
    assert checked["installer_site"] == firm.region.pk
    assert state() == "silent"
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    sim.refuse = {"login": 20400}
    collect(pk, transport=transport)
    assert state() == "lost"
    lost = details(client, firm, pk)
    assert "code" not in lost
    assert send(client, firm, "replace", lost).status_code == 200
    repair = details(client, firm, pk)
    assert repair["code"] != row["code"]
    assert send(client, firm, "replace", repair).status_code == 200
    again = details(client, firm, pk)
    assert again["code"] == repair["code"]
    repair = again
    assert send(client, firm, "retry", repair).status_code == 200
    assert state() == "lost"
    sim.refuse = {"getDevRealKpi": 407}
    collect(pk, transport=transport)
    assert state() == "waiting"
    assert "code" not in details(client, firm, pk)
    assert SourceGrant.objects.count() == 1


@pytest.fixture
def linked(firm: System, settings: Any) -> tuple[Client, Simulator, int]:
    settings.PYRACAST_PLANT_LINKS = True
    client = admin(firm.member)
    row = start(client, firm)
    pk = row["id"]
    sim = Simulator(setup=True)
    send(client, firm, "check", row)
    collect(pk, transport=httpx.MockTransport(sim))
    choose = details(client, firm, pk)
    assert (
        send(
            client,
            firm,
            "choose",
            choose,
            choices=[{"code": "NE=1", "plant": Plant.objects.get().pk}],
        ).status_code
        == 200
    )
    return client, sim, pk


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_operator_login_is_private(firm: System) -> None:
    account = connect(
        "fusionsolar",
        "eu5.fusionsolar.huawei.com",
        "operator",
        "simulation",
        [("NE=1", Plant.objects.get().pk, firm.member.pk)],
    )
    client = admin(firm.member)
    collect(account.pk, transport=httpx.MockTransport(Simulator(refuse={"login": 20400})))
    row = details(client, firm, account.pk)
    assert not {"host", "username", "code"}.intersection(row)
    assert send(client, firm, "retry", row).status_code == 400


@pytest.mark.parametrize("code", [401, 407, 20618, 99999])
def test_listing_does_not_block_live(
    firm: System, linked: tuple[Client, Simulator, int], code: int
) -> None:
    client, sim, pk = linked
    sim.refuse = {"stations": code, "getStationList": code}
    send(client, firm, "check", details(client, firm, pk))
    collect(pk, transport=httpx.MockTransport(sim))
    row = details(client, firm, pk)
    assert row["phase"] == "active"
    assert row["next_attempt"]
    assert send(client, firm, "check", row).status_code == 200
    collect(pk, transport=httpx.MockTransport(sim))
    waiting = details(client, firm, pk)
    assert waiting["failure"] == "listing_failed"
    assert waiting["next_attempt"] == row["next_attempt"]
    assert send(client, firm, "cancel", waiting).status_code == 200
    assert not details(client, firm, pk)["next_attempt"]
    assert any(op == "getDevRealKpi" for _, op, _ in sim.calls)


def test_cancel_selection(firm: System, linked: tuple[Client, Simulator, int]) -> None:
    client, sim, pk = linked
    send(client, firm, "check", details(client, firm, pk))
    collect(pk, transport=httpx.MockTransport(sim))
    assert send(client, firm, "cancel", details(client, firm, pk)).status_code == 200
    assert not SourceAccount.objects.get().discovery
    assert details(client, firm, pk)["phase"] == "active"


def test_slow_reads(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sim, pk = linked
    collect(pk, transport=httpx.MockTransport(sim))
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=26))
    collect(pk, transport=httpx.MockTransport(sim))
    assert details(client, firm, pk)["plants"][0]["link"]["state"] == "latest"


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_first_setup_alarm(firm: System) -> None:
    from pyracast.orchestration.delivery_health import link_issues

    client = admin(firm.member)
    row = start(client, firm)
    send(client, firm, "check", row)
    collect(row["id"], transport=httpx.MockTransport(Simulator(refuse={"login": 99999})))
    assert link_issues(NOW) == (row["id"],)
    send(client, firm, "remove", details(client, firm, row["id"]))
    assert not link_issues(NOW)


def test_confirm_during_collection(firm: System, linked: tuple[Client, Simulator, int]) -> None:
    client, sim, pk = linked
    send(client, firm, "check", details(client, firm, pk))

    def confirm(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getDevList"):
            lease = SourceAccount.objects.get().lease_token
            assert lease
            assert send(client, firm, "retry", details(client, firm, pk)).status_code == 400
            row = details(client, firm, pk)
            assert (
                send(
                    client,
                    firm,
                    "choose",
                    row,
                    choices=[{"code": "NE=1", "plant": Plant.objects.get().pk}],
                ).status_code
                == 200
            )
            assert SourceAccount.objects.get().lease_token == lease
        return sim(request)

    collect(pk, transport=httpx.MockTransport(confirm))
    assert details(client, firm, pk)["phase"] == "active"


def test_trashed_connection(firm: System, linked: tuple[Client, Simulator, int]) -> None:
    from pyracast.trash import trash_region

    client, _, pk = linked
    trash_region(Member(firm.member), firm.tenant.pk, firm.region.pk)
    row = details(client, firm, pk)
    assert not row["plants"]
    send(client, firm, "remove", row)
    assert SourceGrant.objects.get().revoked_at


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_fix_address(firm: System) -> None:
    client = admin(firm.member)
    row = start(client, firm)
    send(client, firm, "check", row)
    pk = row["id"]
    collect(pk, transport=httpx.MockTransport(Simulator(refuse={"login": 503})))
    failed = details(client, firm, pk)
    assert failed["next_attempt"]
    assert send(client, firm, "retry", failed, host="sg5.fusionsolar.huawei.com").status_code == 200
    collect(pk, transport=httpx.MockTransport(Simulator(setup=True)))
    assert details(client, firm, pk)["phase"] == "choose"


def test_missing_station_survives_choice(
    firm: System, linked: tuple[Client, Simulator, int]
) -> None:
    client, sim, pk = linked
    sim.sites = ("NE=2",)
    send(client, firm, "check", details(client, firm, pk))
    collect(pk, transport=httpx.MockTransport(sim))
    row = details(client, firm, pk)
    assert (
        send(
            client, firm, "choose", row, choices=[{"code": "NE=2", "plant": Plant.objects.get().pk}]
        ).status_code
        == 200
    )
    assert SourceGrant.objects.filter(revoked_at=None).count() == 2
    updated = details(client, firm, pk)
    assert [p["code"] for p in updated["plants"] if p["missing"]] == ["NE=1"]
    assert send(client, firm, "unlink", updated, station="NE=1").status_code == 200
    assert SourceGrant.objects.get(revoked_at=None).external_id == "NE=2"


def test_live_permission_repair(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sim, pk = linked
    at = NOW
    monkeypatch.setattr(timezone, "now", lambda: at)
    for minute in (0, 15, 30, 45):
        at = NOW + timedelta(minutes=minute)
        if minute == 30:
            sim.refuse = {"getDevRealKpi": 20056}
        if minute == 45:
            row = details(client, firm, pk)
            assert row["plants"][0]["link"]["state"] == "denied"
            send(client, firm, "retry", row)
            sim.refuse = {}
        collect(pk, transport=httpx.MockTransport(sim))
    assert details(client, firm, pk)["plants"][0]["link"]["last"] is None


def test_permission_audit(firm: System, linked: tuple[Client, Simulator, int]) -> None:
    client, _, pk = linked
    send(client, firm, "remove", details(client, firm, pk))
    Membership.objects.filter(user=firm.member).delete()
    grant = SourceGrant.objects.get()
    assert grant.granted_by_id is None
    assert grant.granted_user_id == grant.revoked_user_id == firm.member.pk


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_draft_constraints(firm: System) -> None:
    from django.db import IntegrityError

    row = start(admin(firm.member), firm)
    with pytest.raises(IntegrityError):
        SourceAccount.objects.filter(pk=row["id"]).update(phase="invalid")
    with pytest.raises(IntegrityError):
        SourceAccount.objects.create(
            workspace=firm.tenant,
            maker="fusionsolar",
            host="h",
            username="u",
            secret=b"x",
            phase="guide",
        )


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_match_capacity() -> None:
    firm = make_system(approved=True)
    create_plant(
        Member(firm.member),
        firm.tenant.pk,
        firm.region.pk,
        PlantParameters(name="NE=1", production_start=established_start()),
        Values(1.6, 2.01),
    )
    assert admin(firm.member).get(url(firm)).json()["plants"][0]["capacity_kwp"] == 2010


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_two_lost_logins_stop_at_the_operator(
    firm: System, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.orchestration.delivery_health import link_issues

    client = admin(firm.member)
    row = start(client, firm)
    pk = row["id"]
    send(client, firm, "check", row)
    calls = 0

    def interrupted(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise InterruptedError

    transport = httpx.MockTransport(interrupted)
    at = NOW
    monkeypatch.setattr(timezone, "now", lambda: at)
    for minutes in (0, 40):
        at = NOW + timedelta(minutes=minutes)
        with pytest.raises(InterruptedError):
            collect(pk, transport=transport)
        at += timedelta(minutes=10)
        collect(pk, transport=transport)
    assert calls == 2
    assert details(client, firm, pk)["failure"] == "login_abandoned"
    assert link_issues(at) == (pk,)


@override_settings(PYRACAST_PLANT_LINKS=True)
@pytest.mark.parametrize("code", [407, 99999])
def test_first_listing_refused(firm: System, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    from pyracast.orchestration.delivery_health import link_issues

    client = admin(firm.member)
    row = start(client, firm)
    pk = row["id"]
    send(client, firm, "check", row)
    sim = Simulator(setup=True, refuse={"stations": code, "getStationList": code})
    collect(pk, transport=httpx.MockTransport(sim))
    failed = details(client, firm, pk)
    assert failed["failure"]
    sim.refuse = {}
    if code == 407:
        assert failed["next_attempt"]
        monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=31))
        collect(pk, transport=httpx.MockTransport(sim))
        assert not details(client, firm, pk)["stations"]
        monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=15))
    else:
        assert link_issues(NOW) == (pk,)
        assert send(client, firm, "retry", failed).status_code == 200
        assert not details(client, firm, pk)["failure"]
    collect(pk, transport=httpx.MockTransport(sim))
    assert details(client, firm, pk)["phase"] == "choose"


def test_cancel_while_listing(firm: System, linked: tuple[Client, Simulator, int]) -> None:
    client, sim, pk = linked
    send(client, firm, "check", details(client, firm, pk))

    def cancel(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stations"):
            assert send(client, firm, "cancel", details(client, firm, pk)).status_code == 200
        return sim(request)

    collect(pk, transport=httpx.MockTransport(cancel))
    assert details(client, firm, pk)["phase"] == "active"
    assert not SourceAccount.objects.get().discovery


def test_change_requires_matching_action_and_fields(
    firm: System, linked: tuple[Client, Simulator, int]
) -> None:
    client, _, pk = linked
    row = details(client, firm, pk)
    assert send(client, firm, "check").status_code == 400
    assert send(client, firm, "check", row, host=row["host"]).status_code == 400
    assert send(client, firm, "retry", row, host="invalid").status_code == 400
    assert send(client, firm, "extend", row, deadline=NOW.date()).status_code == 400
    assert send(client, firm, "unlink", row, station="NE=1").status_code == 400
    assert send(client, firm, "cancel", row).status_code == 400
    assert (
        send(client, firm, "choose", row, choices=[{"code": "NE=1", "plant": 1}] * 2).status_code
        == 400
    )
    day = (NOW + timedelta(days=2)).date().isoformat()
    assert send(client, firm, "extend", row, deadline=day).status_code == 200
    assert details(client, firm, pk)["deadline"] == day
    other = make_system(approved=True, label="other")
    shared = connect(
        "fusionsolar",
        row["host"],
        row["username"],
        "simulation",
        [("NE=2", plants(other).pk, other.member.pk)],
    )
    assert not shared.workspace_id
    shared_row = details(client, firm, pk)
    assert not shared_row.get("username")
    assert send(client, firm, "extend", shared_row, deadline=day).status_code == 400


def test_delay_uses_daylight_and_recorded_stops(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.incidents.models import IncidentKind, OutageEffect
    from pyracast.incidents.operations import create_incident

    client, _, pk = linked
    plant = Plant.objects.get()
    connect(
        "fusionsolar",
        "eu5.fusionsolar.huawei.com",
        "second",
        "simulation",
        [("NE=2", plant.pk, firm.member.pk)],
    )
    SourceGrant.objects.update(granted_at=NOW - timedelta(hours=3))
    sites = url(firm).replace("links/", "sites/")
    assert client.get(sites).json()["results"][0]["link"]["state"] == "delayed"
    create_incident(
        Member(firm.member),
        firm.tenant.pk,
        firm.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Maintenance",
        notes="",
        starts_at=NOW - timedelta(hours=1),
        ends_at=NOW + timedelta(hours=1),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert details(client, firm, pk)["plants"][0]["link"]["state"] == "waiting"
    monkeypatch.setattr(timezone, "now", lambda: NOW - timedelta(days=10))
    assert not client.get(url(firm)).json()["plants"]


@pytest.mark.parametrize("stuck", [True, False])
@override_settings(PYRACAST_PLANT_LINKS=True)
def test_one_throttle_still_distinguishes_silence(
    firm: System, monkeypatch: pytest.MonkeyPatch, stuck: bool
) -> None:
    at = NOW - timedelta(hours=6)
    monkeypatch.setattr(timezone, "now", lambda: at)
    client = admin(firm.member)
    row = start(client, firm)
    pk = row["id"]
    sim = Simulator(setup=True, stuck=stuck)
    transport = httpx.MockTransport(sim)
    send(client, firm, "check", row)
    collect(pk, transport=transport)
    send(
        client,
        firm,
        "choose",
        details(client, firm, pk),
        choices=[{"code": "NE=1", "plant": Plant.objects.get().pk}],
    )
    sim.refuse = {"getDevRealKpi": 407}
    collect(pk, transport=transport)
    sim.refuse = {}
    for _ in range(18):
        at += timedelta(minutes=11)
        collect(pk, transport=transport)
    assert details(client, firm, pk)["plants"][0]["link"]["state"] == (
        "silent" if stuck else "latest"
    )


def test_relisting_renews_an_expired_session(
    firm: System, linked: tuple[Client, Simulator, int]
) -> None:
    client, sim, pk = linked
    sim.sessions.clear()
    send(client, firm, "check", details(client, firm, pk))
    collect(pk, transport=httpx.MockTransport(sim))
    row = details(client, firm, pk)
    assert row["phase"] == "choose"
    assert not row["failure"]
    assert sum(n for (_, op, _), n in sim.calls.items() if op == "login") == 2


@pytest.mark.parametrize("operator", [False, True])
def test_restart_after_two_interrupted_renewals(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
    operator: bool,
) -> None:
    from django.core.management import call_command
    from django.core.management.base import CommandError

    client, sim, pk = linked
    original = SourceGrant.objects.get().pk
    at = NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: at)

    def cut(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/login")
        raise InterruptedError

    for _ in range(2):
        with pytest.raises(InterruptedError):
            collect(pk, transport=httpx.MockTransport(cut))
        at += timedelta(minutes=10)
        collect(pk, transport=httpx.MockTransport(sim))
        at += timedelta(minutes=30)
    failed = details(client, firm, pk)
    assert failed["failure"] == "login_abandoned"
    if operator:
        call_command("link_source", "--retry", str(pk))
        with pytest.raises(CommandError):
            call_command("link_source", "--retry", str(pk))
    else:
        assert send(client, firm, "retry", failed).status_code == 200
        assert send(client, firm, "retry", failed).status_code == 400
    collect(pk, transport=httpx.MockTransport(sim))
    repaired = details(client, firm, pk)
    assert not repaired["failure"]
    assert repaired["phase"] == "active"
    assert SourceGrant.objects.get(revoked_at=None).pk == original


def test_workspace_purge_erases_setup_login_candidate_and_history(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.accounts.models import Tenant
    from pyracast.links.models import DeviceDay, LinkedHour, SourceReply
    from pyracast.regions.models import RETENTION
    from pyracast.workspace_deletion import delete_workspace, purge_bin

    client, sim, pk = linked
    collect(pk, transport=httpx.MockTransport(sim))
    assert LinkedHour.objects.exists()
    assert DeviceDay.objects.exists()
    assert SourceReply.objects.exists()
    assert SourceAccount.objects.get(pk=pk).session
    draft = start(client, firm)
    send(client, firm, "check", draft)
    collect(draft["id"], transport=httpx.MockTransport(sim))
    assert SourceAccount.objects.get(pk=draft["id"]).discovery
    sim.refuse = {"login": 20400}
    later = NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    collect(pk, transport=httpx.MockTransport(sim))
    assert send(client, firm, "replace", details(client, firm, pk)).status_code == 200
    assert SourceAccount.objects.get(pk=pk).candidate
    assert delete_workspace(Platform(firm.admin), firm.tenant.pk)
    calls = sim.calls.copy()
    collect(pk, transport=httpx.MockTransport(sim))
    assert sim.calls == calls
    later += RETENTION
    for _ in range(2):
        purge_bin(later)
    assert not Tenant.objects.filter(pk=firm.tenant.pk).exists()
    assert not SourceGrant.objects.exists()
    assert not LinkedHour.objects.exists()
    assert not DeviceDay.objects.exists()
    assert not SourceReply.objects.exists()
    assert not SourceAccount.objects.exists()


@pytest.mark.parametrize("problem", ["duplicate", "page_count", "expired"])
@override_settings(PYRACAST_PLANT_LINKS=True)
def test_partial_station_lists_cannot_be_chosen(firm: System, problem: str) -> None:
    import json

    client = admin(firm.member)
    row = start(client, firm)
    send(client, firm, "check", row)
    sim = Simulator(setup=True)

    def reply(request: httpx.Request) -> httpx.Response:
        response = sim(request)
        if request.url.path.endswith("/stations") and json.loads(request.content)["pageNo"] == 2:
            if problem == "expired":
                from pyracast.links.discovery import expire_stations

                expire_stations(NOW + timedelta(days=1))
                sim.sites = ("NE=4",)
                return response
            body = response.json()
            if problem == "duplicate":
                body["data"]["list"][0]["plantCode"] = "NE=1"
            else:
                body["data"]["pageCount"] = 1
            return httpx.Response(200, json=body)
        return response

    collect(row["id"], transport=httpx.MockTransport(reply))
    current = details(client, firm, row["id"])
    if problem == "expired":
        assert [s["code"] for s in current["stations"]] == ["NE=4"]
    else:
        assert current["failure"] == "schema"
        assert current["stations"] == []


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_cancelling_a_draft_during_sign_in_leaves_no_login(firm: System) -> None:
    client = admin(firm.member)
    row = start(client, firm)
    send(client, firm, "check", row)
    sim = Simulator(setup=True)

    def cancel(request: httpx.Request) -> httpx.Response:
        answer = sim(request)
        assert send(client, firm, "remove", details(client, firm, row["id"])).status_code == 200
        return answer

    collect(row["id"], transport=httpx.MockTransport(cancel))
    assert not SourceAccount.objects.exists()


def test_a_cut_after_the_last_grant_leaves_only_its_login_for_the_next_purge(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast import trash

    client, _, pk = linked
    other = make_system(approved=True, label="other")
    draft = start(admin(other.member), other)
    assert send(client, firm, "remove", details(client, firm, pk)).status_code == 200
    trash.trash_region(Member(firm.member), firm.tenant.pk, firm.region.pk)
    due = NOW + trash.RETENTION
    with monkeypatch.context() as cut:
        cut.setattr(trash, "PURGE_STATEMENT_BUDGET", 1)
        assert trash.purge_expired(due)["plants"] == 0
    assert not SourceGrant.objects.exists()
    assert SourceAccount.objects.filter(pk=pk).exists()
    assert trash.purge_expired(due)["plants"] == 1
    assert SourceAccount.objects.get().pk == draft["id"]


def test_turning_links_off_does_not_extend_a_choice(firm: System) -> None:
    from pyracast.retention import RETENTION
    from tests.support.budgets import query_budget

    sweep = next(entry for entry in RETENTION if entry.rows == "plant_setup")
    with override_settings(PYRACAST_PLANT_LINKS=True):
        client = admin(firm.member)
        row = start(client, firm)
        send(client, firm, "check", row)
        collect(row["id"], transport=httpx.MockTransport(Simulator(setup=True)))
        with query_budget(0):
            assert sweep.run(NOW) == 0
    expires = NOW + timedelta(days=1)
    assert sweep.run(NOW) == 0
    with query_budget(0):
        assert sweep.run(expires - timedelta(seconds=1)) == 0
    assert SourceAccount.objects.get().discovery
    assert sweep.run(expires) == 1
    assert not SourceAccount.objects.get().discovery
    with query_budget(0):
        assert sweep.run(expires + timedelta(minutes=1)) == 0


def handoff(client: Client, firm: System, row: dict[str, Any], **kwargs: Any) -> Any:
    return client.post(
        url(firm) + "installer/",
        {"account": row["id"], "revision": row["revision"], **kwargs},
        content_type="application/json",
    )


def installer(token: str, **kwargs: Any) -> Any:
    return Client().post(
        "/api/installer/", {"token": token, **kwargs}, content_type="application/json"
    )


def test_installer_disabled(firm: System) -> None:
    for response in (
        installer("wrong"),
        handoff(admin(firm.member), firm, {"id": 1, "revision": 1}),
    ):
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_installer_scope_and_withdrawal(firm: System, monkeypatch: pytest.MonkeyPatch) -> None:
    other = make_system(label="other")
    client = admin(firm.member)
    row = start(client, firm)
    viewer = User.objects.create(username="reader")
    Membership.objects.create(tenant=firm.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    assert handoff(admin(viewer), firm, row).status_code == 403
    assert handoff(admin(other.member), other, row).status_code == 404
    issued = handoff(client, firm, row)
    assert issued.status_code == 200
    token = issued.json()["url"].split("#token=")[1]
    waiting = details(client, firm, row["id"])
    assert waiting["installer_until"]
    preview = installer(token)
    assert "no-store" in preview["Cache-Control"]
    assert preview.json()["firm"] == firm.tenant.name
    assert preview.json()["code"] == row["code"]
    assert not {"plants", "stations", "people", "id"} & preview.json().keys()
    assert details(client, firm, row["id"]) == waiting
    assert handoff(client, firm, waiting, withdraw=True).status_code == 200
    wrong = installer("bogus")
    assert wrong.status_code == 404
    assert installer("\x00" * 64).status_code == 404
    assert installer("x" * 257).json() == installer("0" * 64).json() == wrong.json()
    assert installer(token, revision=waiting["revision"]).json() == wrong.json()
    assert SourceAccount.objects.get().due_at is None
    second = (
        handoff(client, firm, details(client, firm, row["id"])).json()["url"].split("#token=")[1]
    )
    assert installer(second).json()["code"] != preview.json()["code"]
    assert second != token
    assert installer(token).json() == wrong.json()
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=14))
    assert installer(second).json() == wrong.json()
    assert not details(client, firm, row["id"]).get("installer_until")


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_installer_double_press_and_refusal(firm: System) -> None:
    client = admin(firm.member)
    row = start(client, firm)
    token = handoff(client, firm, row).json()["url"].split("#token=")[1]
    revision = installer(token).json()["revision"]
    barrier = Barrier(2)

    def done() -> int:
        try:
            barrier.wait(5)
            return int(installer(token, revision=revision).status_code)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(done) for _ in range(2)]
        assert [f.result(timeout=10) for f in futures] == [200, 200]
    account = SourceAccount.objects.get()
    assert account.revision == revision + 1
    assert not account.session
    sim = Simulator(setup=True, refuse={"login": 20400})
    collect(row["id"], transport=httpx.MockTransport(sim))
    failed = installer(token).json()
    assert failed["failure"] == "login_refused"
    assert failed["code"] == row["code"]
    assert installer(token, revision=failed["revision"]).status_code == 200
    sim.refuse.clear()
    collect(row["id"], transport=httpx.MockTransport(sim))
    assert len(sim.sessions) == 1
    assert installer(token).json()["phase"] == "done"
    dispatch(MagicMock(), NOW)
    assert "code" not in installer(token).json()
    assert not SourceGrant.objects.exists()
    found = details(client, firm, row["id"])
    assert found["phase"] == "choose"
    assert not found.get("installer_until")
    station = found["stations"][0]
    assert "location" in station
    assert send(client, firm, "locate", found, station="NE=3").status_code == 400
    selected = found["stations"][2]["location"]
    assert (selected["latitude"], selected["longitude"]) == (40, 29)
    assert (
        send(
            client, firm, "choose", found, choices=[{"code": "NE=1", "plant": station["proposal"]}]
        ).status_code
        == 200
    )
    assert installer(token).json()["phase"] == "done"
    connected = details(client, firm, row["id"])
    dispatch(MagicMock(), NOW + timedelta(days=14))
    assert installer(token).status_code == 404
    assert details(client, firm, row["id"]) == connected


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_installer_mail(firm: System, mailoutbox: list[Any]) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.mail_queue import scoped_mail
    from pyracast.notifications.outbox import send_outbound_mail

    client = admin(firm.member)
    row = start(client, firm)
    issued = handoff(client, firm, row).json()["url"]
    current = details(client, firm, row["id"])
    assert handoff(client, firm, current, email="a@example.com,b@example.com").status_code == 400
    for i in range(2):
        address = f"tech{i}@example.org"
        assert handoff(client, firm, current, email=address).json()["url"] == issued
        assert handoff(client, firm, current, email=address).status_code == 429
        mail = OutboundMail.objects.get(recipient=address)
        assert scoped_mail().get(pk=mail.pk).workspace_key == firm.tenant.pk
        assert issued.split("#token=")[1] not in str(mail.context)
        if i:
            assert handoff(client, firm, current, withdraw=True).status_code == 200
            assert not send_outbound_mail(mail.pk, NOW)
        else:
            assert mail.expires_at == NOW + timedelta(days=14)
            assert send_outbound_mail(mail.pk, NOW)
            assert details(client, firm, row["id"])["installer_delivery"] == "sent"
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == ["tech0@example.org"]
    assert issued in mailoutbox[0].body
    assert issued in mailoutbox[0].alternatives[0].content
    assert firm.tenant.name in mailoutbox[0].body
    assert row["code"] not in mailoutbox[0].body


def test_installer_repairs_only_the_failed_permission(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sim, pk = linked
    sim.refuse = {"getDevList": 20056}
    collect(pk, transport=httpx.MockTransport(sim))
    token = handoff(client, firm, details(client, firm, pk)).json()["url"].split("#token=")[1]
    page = installer(token).json()
    assert page["site"] == "NE=1"
    assert page["failure"] == "owner_disabled"
    assert not {"code", "username", "host", "plants"} & page.keys()
    revision = page["revision"]
    assert installer(token, revision=revision, deadline="2035-01-01").status_code == 400
    assert installer(token, revision=revision).json()["phase"] == "checking"
    sim.refuse.clear()
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    collect(pk, transport=httpx.MockTransport(sim))
    assert installer(token).json()["phase"] == "done"
    assert not details(client, firm, pk).get("installer_until")


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_installer_expired_access_and_withdraw_during_login(firm: System) -> None:
    client = admin(firm.member)
    row = start(client, firm)
    token = handoff(client, firm, row).json()["url"].split("#token=")[1]
    with override_settings(PYRACAST_PLANT_LINKS=False):
        assert installer(token).status_code == 404
    sim = Simulator(setup=True, refuse={"login": 20003})
    assert installer(token, revision=installer(token).json()["revision"]).status_code == 200
    collect(row["id"], transport=httpx.MockTransport(sim))
    failed = installer(token).json()
    assert failed["failure"] == "expired_account"
    assert "code" not in failed
    sim.refuse.clear()
    assert installer(token, revision=failed["revision"], deadline="2035-01-01").status_code == 200

    def withdraw(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/login"):
            current = details(client, firm, row["id"])
            assert handoff(client, firm, current, withdraw=True).status_code == 200
        return sim(request)

    collect(row["id"], transport=httpx.MockTransport(withdraw))
    assert not SourceAccount.objects.get().accepted_at
    assert details(client, firm, row["id"])["code"] != row["code"]
    assert installer(token).status_code == 404
    assert not SourceGrant.objects.exists()
    assert len(sim.sessions) == 1


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_installer_code_expires_before_the_sweep(
    firm: System, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = admin(firm.member)
    row = start(client, firm)
    handoff(client, firm, row)
    pending = details(client, firm, row["id"])
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=14))
    assert send(client, firm, "check", pending).status_code == 400
    current = details(client, firm, row["id"])
    assert current["code"] != row["code"]
    assert current["username"] == row["username"]
    assert (
        installer(handoff(client, firm, current).json()["url"].split("#token=")[1]).json()["code"]
        == current["code"]
    )


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_installer_budgets_include_other_invitations() -> None:
    from pyracast.accounts.invitations import invite_workspace_member

    a = make_system(label="one")
    b = make_system(label="two")
    for system in (a, b):
        client = admin(system.member)
        assert (
            handoff(client, system, start(client, system), email="tech@example.org").status_code
            == 200
        )
    for i in range(18):
        invite_workspace_member(Member(a.member), a.tenant.pk, f"guest{i}@example.org")
    client = admin(b.member)
    assert handoff(client, b, start(client, b), email="another@example.org").status_code == 429


@override_settings(PYRACAST_PLANT_LINKS=True)
@pytest.mark.parametrize("delay", [False, True])
def test_installer_empty_then_ready_once(
    firm: System, monkeypatch: pytest.MonkeyPatch, mailoutbox: list[Any], delay: bool
) -> None:
    from allauth.account.models import EmailAddress

    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail

    firm.member.email = "admin@example.org"
    firm.member.save()
    EmailAddress.objects.create(
        user=firm.member, email=firm.member.email, verified=True, primary=True
    )
    client = admin(firm.member)
    row = start(client, firm)
    token = handoff(client, firm, row).json()["url"].split("#token=")[1]
    sim = Simulator(setup=True, sites=0)
    transport = httpx.MockTransport(sim)
    installer(token, revision=installer(token).json()["revision"])
    collect(row["id"], transport=transport)
    dispatch(MagicMock(), NOW)
    assert not OutboundMail.objects.filter(recipient=firm.member.email).exists()
    failed = installer(token).json()
    assert failed["failure"] == "no_plants"
    dispatch(MagicMock(), NOW + timedelta(days=1))
    assert installer(token).json()["failure"] == "no_plants"
    assert handoff(client, firm, details(client, firm, row["id"])).status_code == 200
    sim.sites = ("NE=1",)
    installer(token, revision=failed["revision"])
    collect(row["id"], transport=transport)
    assert installer(token).json()["phase"] == "done"
    for _ in range(2):
        dispatch(MagicMock(), NOW)
    mail = OutboundMail.objects.get(recipient=firm.member.email)
    if delay:
        assert not send_outbound_mail(mail.pk, NOW + timedelta(days=1))
        assert not mailoutbox
        return
    assert send_outbound_mail(mail.pk, NOW)
    assert f"/settings/?account={row['id']}" in mailoutbox[0].body
    assert token not in mailoutbox[0].body
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=1))
    expired = details(client, firm, row["id"])
    assert expired["list_expired"]
    assert handoff(client, firm, expired, withdraw=True).status_code == 200
    after = details(client, firm, row["id"])
    assert "code" not in after
    assert send(client, firm, "check", after).status_code == 200
    collect(row["id"], transport=transport)
    assert details(client, firm, row["id"])["stations"]


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_another_inspection_replaces_the_first_and_fresh_data_ends_it(
    firm: System, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.regions.models import RegionStatus
    from pyracast.regions.operations import submit_region
    from pyracast.regions.review import set_review_status

    morning = NOW - timedelta(hours=6)
    at = morning
    monkeypatch.setattr(timezone, "now", lambda: at)
    client = admin(firm.member)
    member = Member(firm.member)
    other = submit_region(member, firm.tenant.pk, name="NE=2", latitude=39.3, longitude=29)
    set_review_status(other, RegionStatus.APPROVED, now=at)
    create_plant(
        member,
        firm.tenant.pk,
        other.pk,
        PlantParameters(name="NE=2", production_start=established_start()),
        Values(1, 1.2),
    )
    row = start(client, firm)
    pk = row["id"]
    sim = Simulator(stuck=True, setup=True)
    transport = httpx.MockTransport(sim)
    send(client, firm, "check", row)
    collect(pk, transport=transport)
    found = details(client, firm, pk)
    choices = [{"code": s["code"], "plant": s["proposal"]} for s in found["stations"][:2]]
    assert send(client, firm, "choose", found, choices=choices).status_code == 200
    for n in range(9):
        at = morning + timedelta(minutes=n * 15)
        collect(pk, transport=transport)

    def request(site: int) -> str:
        response = handoff(client, firm, details(client, firm, pk), site=site)
        assert response.status_code == 200
        return str(response.json()["url"].split("#token=")[1])

    first = request(firm.region.pk)
    assert installer(first).json()["site"] == "NE=1"
    second = request(other.pk)
    assert installer(first).status_code == 404
    page = installer(second).json()
    assert page["site"] == "NE=2"
    assert installer(second, revision=page["revision"]).json()["phase"] == "inspected"
    assert details(client, firm, pk)["installer_site"] == other.pk
    sim.stuck = False
    at += timedelta(minutes=15)
    collect(pk, transport=transport)
    assert not details(client, firm, pk).get("installer_site")
    assert installer(second).json()["phase"] == "done"
    sim.stuck = True
    for _ in range(10):
        at += timedelta(minutes=15)
        collect(pk, transport=transport)
    current = details(client, firm, pk)
    assert current["plants"][0]["link"]["state"] == "silent"
    assert not current.get("installer_site")


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_installer_reissues_after_application_key_change(firm: System) -> None:
    import secrets

    with override_settings(SECRET_KEY=secrets.token_hex(32)):
        client = admin(firm.member)
        row = start(client, firm)
        old = handoff(client, firm, row).json()["url"]
        current = details(client, firm, row["id"])
    client = admin(firm.member)
    new = handoff(client, firm, current).json()["url"]
    assert new != old
    assert installer(old.split("#token=")[1]).status_code == 404
    assert installer(new.split("#token=")[1]).json()["code"] != row["code"]


def test_installer_idle_dispatch_cost(firm: System) -> None:
    from pyracast.retention import RETENTION
    from tests.support.budgets import query_budget

    setup = next(s for s in RETENTION if s.rows == "plant_setup")

    def sweep() -> None:
        assert setup.run(NOW) == 0
        assert dispatch(MagicMock(), NOW) == 0

    with override_settings(PYRACAST_PLANT_LINKS=True):
        client = admin(firm.member)
        handoff(client, firm, start(client, firm))
        # Existing station expiry and account reservation take four statements.
        with query_budget(5) as statements:
            sweep()
        installer_reads = [sql for sql in statements if "links_installerlink" in sql]
        assert len(installer_reads) == 1
        assert "LIMIT " in installer_reads[0]
    with query_budget(1):
        sweep()
    with query_budget(0):
        sweep()


@pytest.mark.parametrize("enabled", [False, True])
def test_installer_expiry_clears_abandoned_links_and_rotates_only_pending_codes(
    firm: System, enabled: bool
) -> None:
    from pyracast.links.models import InstallerLink
    from pyracast.retention import RETENTION

    sweep = next(s for s in RETENTION if s.rows == "plant_setup")
    with override_settings(PYRACAST_PLANT_LINKS=True):
        client = admin(firm.member)
        row = start(client, firm)
        assert handoff(client, firm, row).status_code == 200
        other = make_system(label="abandoned")
        owner = admin(other.member)
        draft = start(owner, other)
        handoff(owner, other, draft)
        assert send(owner, other, "remove", details(owner, other, draft["id"])).status_code == 200
        assert sweep.run(NOW) == 0
        before = details(client, firm, row["id"])
    with override_settings(PYRACAST_PLANT_LINKS=enabled):
        expires = NOW + timedelta(days=14)
        assert sweep.run(NOW) == 0
        assert InstallerLink.objects.count() == 2
        assert sweep.run(expires) == (0 if enabled else 2)
        dispatch(MagicMock(), expires)
        assert not InstallerLink.objects.exists()
    with override_settings(PYRACAST_PLANT_LINKS=True):
        after = details(client, firm, row["id"])
        assert after["code"] != before["code"]
        assert after["username"] == before["username"]


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_an_installer_cannot_continue_a_step_changed_by_the_administrator(firm: System) -> None:
    client = admin(firm.member)
    row = start(client, firm)
    assert handoff(client, firm, row, withdraw=True).status_code == 400
    token = handoff(client, firm, row).json()["url"].split("#token=")[1]
    assert handoff(client, firm, row).status_code == 400
    waiting = client.get(url(firm)).json()["accounts"][0]
    assert waiting["installer_until"]
    assert "installer_delivery" not in waiting
    assert send(client, firm, "guide", waiting, step=3).status_code == 200
    assert installer(token).status_code == 404


def test_an_installer_only_receives_an_actionable_plant(
    firm: System, linked: tuple[Client, Simulator, int]
) -> None:
    client, _, pk = linked
    active = details(client, firm, pk)
    assert handoff(client, firm, active).status_code == 400
    assert handoff(client, firm, active, site=firm.region.pk).status_code == 404
    assert send(client, firm, "extend", active, host=active["host"]).status_code == 400


def test_withdrawal_rotates_a_replacement_without_disconnecting_the_plant(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sim, pk = linked
    sim.refuse = {"login": 20400}
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=6))
    collect(pk, transport=httpx.MockTransport(sim))
    lost = details(client, firm, pk)
    assert lost["failure"] == "login_refused"
    token = handoff(client, firm, lost).json()["url"].split("#token=")[1]
    page = installer(token).json()
    assert "code" not in page
    assert installer(token, revision=page["revision"], host=lost["host"]).status_code == 400
    replacement = installer(token, revision=page["revision"]).json()
    assert replacement["code"]
    assert handoff(client, firm, details(client, firm, pk), withdraw=True).status_code == 200
    current = details(client, firm, pk)
    assert current["code"] != replacement["code"]
    assert current["plants"] == lost["plants"]
    renewed = handoff(client, firm, current).json()["url"].split("#token=")[1]
    assert installer(renewed).json()["code"] == current["code"]
    assert send(client, firm, "remove", details(client, firm, pk)).status_code == 200
    assert installer(renewed).status_code == 404


@pytest.mark.parametrize("reason", ["disabled", "internal", "key", "submitted"])
def test_installer_mail_rechecks_the_request_before_delivery(
    firm: System, reason: str, mailoutbox: list[Any], settings: Any
) -> None:
    import secrets

    from pyracast.accounts.authorization import Platform
    from pyracast.accounts.models import OutboundMail
    from pyracast.accounts.operations import set_workspace_designation
    from pyracast.notifications.outbox import send_outbound_mail

    settings.PYRACAST_PLANT_LINKS = True
    client = admin(firm.member)
    row = start(client, firm)
    address = "technician@example.org"
    token = handoff(client, firm, row, email=address).json()["url"].split("#token=")[1]
    mail = OutboundMail.objects.get(recipient=address)
    if reason == "disabled":
        settings.PYRACAST_PLANT_LINKS = False
    elif reason == "internal":
        set_workspace_designation(
            Platform(firm.admin), firm.tenant.pk, is_internal=True, expected_revision=1
        )
        current = details(client, firm, row["id"])
        assert handoff(client, firm, current, email=address).status_code == 400
    elif reason == "key":
        settings.SECRET_KEY = secrets.token_hex(32)
    else:
        assert (
            installer(token, revision=installer(token).json()["revision"]).json()["phase"]
            == "checking"
        )
    assert not send_outbound_mail(mail.pk, NOW)
    assert not mailoutbox
