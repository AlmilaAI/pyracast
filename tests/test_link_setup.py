from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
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
    from pyracast.regions.models import RegionStatus
    from pyracast.regions.operations import submit_region
    from pyracast.regions.review import set_review_status
    from tests.support.budgets import query_budget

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
        with query_budget(19 + 3) as captured:
            rows = client.get(path).json()["results"]
        assert captured.count("BEGIN") == captured.count("COMMIT") == 3
        assert sum("set_config('statement_timeout'" in sql for sql in captured) == 2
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
    assert installer(token).status_code == 404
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


@pytest.mark.parametrize("empty", [False, True])
def test_cancel_selection(firm: System, linked: tuple[Client, Simulator, int], empty: bool) -> None:
    client, sim, pk = linked
    if empty:
        sim.sites = ()
    send(client, firm, "check", details(client, firm, pk))
    collect(pk, transport=httpx.MockTransport(sim))
    assert send(client, firm, "cancel", details(client, firm, pk)).status_code == 200
    assert not SourceAccount.objects.get().discovery
    assert not details(client, firm, pk).get("failure")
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
    missing = SourceGrant.objects.get(external_id="NE=1")
    assert datetime.fromisoformat(missing.progress["station_missing_at"]) <= timezone.now()
    assert send(client, firm, "unlink", updated, station="NE=1").status_code == 200
    assert SourceGrant.objects.get(revoked_at=None).external_id == "NE=2"


def test_live_permission_repair(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.links.inverters import plant_readings
    from pyracast.notifications.outbox import send_outbound_mail

    client, sim, pk = linked
    verified_user(firm.member, "tr")
    at = NOW
    monkeypatch.setattr(timezone, "now", lambda: at)
    for minute in (0, 15, 30, 45):
        at = NOW + timedelta(minutes=minute)
        if minute == 30:
            sim.refuse = {"getDevRealKpi": 20056}
        if minute == 45:
            row = details(client, firm, pk)
            assert row["plants"][0]["link"]["state"] == "denied"
            assert (denied := plant_readings(firm.tenant.pk, Plant.objects.get().pk, at))
            assert denied.expected == 2
            assert denied.observed == 0
            assert denied.power_kw is None
            send(client, firm, "retry", row)
            sim.refuse = {}
        collect(pk, transport=httpx.MockTransport(sim))
        dispatch(MagicMock(), at)
    assert details(client, firm, pk)["plants"][0]["link"]["last"] is None
    mail = OutboundMail.objects.get()
    assert not send_outbound_mail(mail.pk, mail.available_at)
    assert SourceGrant.objects.get().permission_notice_at is None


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


@pytest.mark.parametrize("case", ["omitted", "frozen", "zero", "times"])
def test_individual_live_evidence(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from pyracast.links.inverters import plant_readings
    from pyracast.links.models import Device

    client, sim, pk = linked
    start_at = NOW + timedelta(hours=20)
    at = start_at
    monkeypatch.setattr(timezone, "now", lambda: at)
    opened = start_at - timedelta(hours=1)

    def reply(request: httpx.Request) -> httpx.Response:
        response = sim(request)
        if not request.url.path.endswith("getDevRealKpi"):
            return response
        body = response.json()
        for item in body["data"] or []:
            if item["sn"] not in {"S11", "S12"}:
                continue
            values = item["dataItemMap"]
            if case == "zero":
                values.update(active_power=0, day_cap=0)
            elif item["sn"] == "S11":
                if case == "times":
                    item["collectTime"] = int((at - timedelta(minutes=1)).timestamp() * 1000)
                    values.update(
                        open_time=str(int(opened.timestamp() * 1000)),
                        close_time=int(start_at.timestamp() * 1000),
                    )
                elif at > start_at + timedelta(minutes=15):
                    if case == "omitted":
                        body["data"].remove(item)
                    else:
                        values.update(active_power=57, day_cap=12 * 50 + 15)
        return httpx.Response(200, json=body)

    for n in range(11):
        at = start_at + timedelta(minutes=15 * n)
        collect(pk, transport=httpx.MockTransport(reply))
    link = details(client, firm, pk)["plants"][0]["link"]
    unit = Device.objects.get(serial="S11")
    if case == "times":
        assert unit.last_data_at == at - timedelta(minutes=1)
        assert unit.open_time == opened
        assert unit.close_time == start_at
    elif case == "zero":
        assert link["state"] == "latest"
        assert unit.last_data_at == at
        assert unit.missed_since is None
    else:
        assert link["state"] == "delayed"
        assert unit.last_data_at == start_at + timedelta(minutes=15)
        assert unit.missed_since == start_at + timedelta(minutes=30)
        assert datetime.fromisoformat(link["last"]) == unit.last_data_at
        readings = plant_readings(firm.tenant.pk, unit.grant.plant_id, at)
        assert readings
        assert readings.missing == {unit.pk}
        assert readings.observed == 1
        assert readings.power_kw == 65
        assert readings.expected == 2
        if case == "omitted":
            from pyracast.incidents.models import IncidentKind, OutageEffect
            from pyracast.incidents.operations import create_incident

            create_incident(
                Member(firm.member),
                firm.tenant.pk,
                firm.region.pk,
                unit.grant.plant_id,
                kind=IncidentKind.GRID,
                title="Grid",
                notes="",
                starts_at=start_at,
                ends_at=start_at + timedelta(hours=3),
                effect=OutageEffect.GRID_LIMIT,
                stations_out=[],
                available_dc_mw=None,
                grid_limit_mw=0.5,
            )
            assert (during := plant_readings(firm.tenant.pk, unit.grant.plant_id, at))
            assert not during.missing
            assert details(client, firm, pk)["plants"][0]["link"]["state"] == "latest"
        at += timedelta(days=1)
        collect(pk, transport=httpx.MockTransport(reply))
        unit.refresh_from_db()
        assert unit.missed_since == start_at + timedelta(minutes=30)
        assert details(client, firm, pk)["plants"][0]["link"]["state"] == "delayed"
        for _ in range(2):
            at += timedelta(minutes=15)
            collect(pk, transport=httpx.MockTransport(sim))
        assert Device.objects.get(pk=unit.pk).missed_since is None


def verified_user(user: User, language: str) -> None:
    from allauth.account.models import EmailAddress

    from pyracast.accounts.models import UserLanguagePreference

    user.email = f"{user.username}@example.org"
    user.save()
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    UserLanguagePreference.objects.create(user=user, language=language)


@pytest.mark.parametrize("language", ["tr", "en"])
@pytest.mark.parametrize("cause", ["lost", "denied"])
def test_connection_warning(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
    mailoutbox: list[Any],
    cause: str,
    language: str,
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.mail_queue import scoped_mail
    from pyracast.notifications.outbox import send_outbound_mail

    client, sim, pk = linked
    verified_user(firm.member, language)
    viewer = User.objects.create(username="reader")
    verified_user(viewer, "en")
    Membership.objects.create(tenant=firm.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    at = NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: at)
    sim.refuse = {"login": 20400} if cause == "lost" else {"getDevList": 20056}
    collect(pk, transport=httpx.MockTransport(sim))
    assert details(client, firm, pk)["plants"][0]["link"]["state"] == cause

    barrier = Barrier(2)

    def sweep() -> None:
        try:
            barrier.wait(10)
            dispatch(MagicMock(), at)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        jobs = [workers.submit(sweep) for _ in range(2)]
        for job in jobs:
            job.result(20)
    dispatch(MagicMock(), at)
    mails = list(scoped_mail().order_by("recipient"))
    assert [m.recipient for m in mails] == [firm.member.email]
    for mail in mails:
        assert mail.workspace_key == firm.tenant.pk
        from tests.support.budgets import captured_statements

        if cause == "denied":
            assert not send_outbound_mail(mail.pk, at + timedelta(minutes=29))
            at += timedelta(minutes=30)
        assert mail.available_at == at
        with captured_statements() as statements:
            assert send_outbound_mail(mail.pk, at)
        locks = [
            table
            for sql in statements
            if "FOR " in sql and "UPDATE" in sql
            for table in ("links_sourceaccount", "accounts_tenant")
            if f'FROM "{table}"' in sql
        ]
        assert locks == ["links_sourceaccount", "accounts_tenant"] * 2
        assert not send_outbound_mail(mail.pk, at)
    if language == "tr":
        assert mailoutbox[0].subject == (
            "FusionSolar bağlantısı koptu: 1 santral"  # noqa: RUF001 -- Turkish copy.
            if cause == "lost"
            else "FusionSolar izni kaldırılmış: 1 santral"  # noqa: RUF001 -- Turkish copy.
        )
    else:
        assert mailoutbox[0].subject == (
            "FusionSolar connection lost: 1 plant"
            if cause == "lost"
            else "FusionSolar permission removed: 1 plant"
        )
    for message in mailoutbox:
        for body in (message.body, message.alternatives[0].content):
            if cause == "denied":
                assert (
                    "FusionSolar izni yok. İlk tespit: 17:00."
                    if language == "tr"
                    else "FusionSolar read access was lost at 17:00."
                ) in body
            assert "NE=1" in body
            assert f"/app/w/{firm.tenant.pk}/settings/?account={pk}" in body
    at += timedelta(minutes=5)
    assert send(client, firm, "retry", details(client, firm, pk)).status_code == 200
    collect(pk, transport=httpx.MockTransport(sim))
    dispatch(MagicMock(), at)
    assert OutboundMail.objects.count() == 1


@pytest.mark.parametrize(
    "change", ["restored", "left", "disabled", "removed", "night", "late", "returned"]
)
def test_pending_warning_rechecks(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
    mailoutbox: list[Any],
    change: str,
    settings: Any,
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail

    client, sim, pk = linked
    verified_user(firm.member, "tr")
    at = NOW + timedelta(hours=1 if change == "late" else 3)
    monkeypatch.setattr(timezone, "now", lambda: at)
    sim.refuse = {"login": 20400}
    collect(pk, transport=httpx.MockTransport(sim))
    dispatch(MagicMock(), at)
    mail = OutboundMail.objects.get()
    morning = NOW + timedelta(hours=16, minutes=30)
    if change == "late":
        assert mail.available_at == at
        at += timedelta(hours=1)
    assert not send_outbound_mail(mail.pk, at)
    mail.refresh_from_db()
    assert mail.available_at == morning
    at = morning
    if change == "restored":
        at = NOW + timedelta(hours=4)
        sim.refuse = {}
        assert send(client, firm, "retry", details(client, firm, pk)).status_code == 200
        collect(pk, transport=httpx.MockTransport(sim))
        at = morning
    elif change == "returned":
        from tests.support.mail_returns import paused

        paused(firm, firm.member.email)
    elif change == "left":
        Membership.objects.filter(user=firm.member).delete()
    elif change == "disabled":
        settings.PYRACAST_PLANT_LINKS = False
    elif change == "removed":
        assert send(client, firm, "remove", details(client, firm, pk)).status_code == 200
    expected = change in {"night", "late"}
    assert send_outbound_mail(mail.pk, at) is expected
    assert len(mailoutbox) == int(expected)
    if change == "restored":
        at += timedelta(minutes=90)
        sim.refuse = {"login": 20400}
        collect(pk, transport=httpx.MockTransport(sim))
        dispatch(MagicMock(), at)
        assert SourceAccount.objects.get().lost_at == at
        assert send_outbound_mail(OutboundMail.objects.exclude(pk=mail.pk).get().pk, at)
        assert len(mailoutbox) == 1


def test_inverter_day(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.models import IncidentKind, OutageEffect
    from pyracast.incidents.operations import create_incident
    from pyracast.links.inverters import plant_readings
    from tests.support.budgets import query_budget

    _, sim, pk = linked
    plant = Plant.objects.get()
    tenant = firm.tenant.pk
    dawn = NOW + timedelta(hours=16)
    at = dawn
    monkeypatch.setattr(timezone, "now", lambda: at)
    with override_settings(PYRACAST_PLANT_LINKS=False), query_budget(0):
        assert plant_readings(tenant, plant.pk, at) is None
    assert plant_readings(tenant + 1, plant.pk, at) is None
    assert (empty := plant_readings(tenant, plant.pk, at))
    assert empty.power_kw is None

    def reply(request: httpx.Request) -> httpx.Response:
        response = sim(request)
        if not request.url.path.endswith("getDevRealKpi"):
            return response
        body = response.json()
        for item in body["data"] or []:
            if item["sn"] == "S11":
                item["dataItemMap"].update(
                    active_power=20 if slot == 20 else 0, run_state=int(slot != 19)
                )
            if item["sn"] == "S12" and slot in {3, 15, 21}:
                item["dataItemMap"].update(active_power=9)
        return httpx.Response(200, json=body)

    flagged = []
    for slot in range(41):
        at = dawn + timedelta(minutes=slot * 15)
        if slot == 24:
            create_incident(
                Member(firm.member),
                tenant,
                firm.region.pk,
                plant.pk,
                kind=IncidentKind.PRICE,
                title="Price",
                notes="",
                starts_at=at,
                ends_at=at + timedelta(hours=1),
                effect=OutageEffect.PLANT_STOPPED,
                stations_out=[],
                available_dc_mw=None,
            )
        collect(pk, transport=httpx.MockTransport(reply))
        with query_budget(2):
            readings = plant_readings(tenant, plant.pk, at)
        assert readings
        if readings.idle:
            assert readings.idle == {readings.devices[0].pk}
            assert readings.idle_kw == 100
            flagged.append(slot)
        if slot == 24:
            line = linked[0].get(url(firm).replace("links/", "sites/")).json()["results"][0]["link"]
            assert not line.get("idle")
            assert not line.get("missing")
        if slot == 16:
            assert readings.power_kw == 50
            assert readings.observed == 2
            report = linked[0].get(inverter_path(firm, plant)).json()
            assert datetime.fromisoformat(report["devices"][0]["since"]) == dawn + timedelta(
                minutes=45
            )
        if slot == 19:
            assert readings.power_kw == 72
            assert readings.observed == 1
    assert flagged == [i for i in range(5, 36) if i not in {19, 20, 21, 22, 24, 25, 26, 27, 28}]
    assert (night := plant_readings(tenant, plant.pk, at + timedelta(hours=2)))
    assert not night.idle
    assert night.power_kw is None


def test_large_field_batches(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.links.inverters import inverter_report, plant_readings
    from tests.support.budgets import query_budget

    _, sim, pk = linked
    plant = Plant.objects.get()
    sim.fleet = [
        dict(sim.inventory[0], id=i, esnCode=f"unit-{i}", invType=None if i == 1 else "INV-100KTL")
        for i in range(1, 401)
    ]
    sim.refuse = {"getDevHistoryKpi": 401}
    at = NOW + timedelta(hours=20)
    monkeypatch.setattr(timezone, "now", lambda: at)
    batches: list[int] = []
    limit = sim._limit

    def allowance(user: str, op: str, now: datetime) -> int:
        return 0 if op == "getDevRealKpi" else limit(user, op, now)

    monkeypatch.setattr(sim, "_limit", allowance)

    def reply(request: httpx.Request) -> httpx.Response:
        response = sim(request)
        if not request.url.path.endswith("getDevRealKpi"):
            return response
        body = response.json()
        if body.get("failCode"):
            return response
        if len(batches) == 11:
            partial = plant_readings(firm.tenant.pk, plant.pk, at)
            assert partial
            assert {d.external_id for d in partial.devices if d.pk in partial.idle} == {"1", "400"}
            assert partial.observed == 300
            assert partial.power_kw == 299 * 65
            report = inverter_report(partial, at)
            assert report["quarter"] == at
            assert report["observed"] == 300
            assert report["power_kw"] == 299 * 65
            prior = [row for row in report["devices"] if not row["current"]]
            assert len(prior) == 100
            assert {row["last"] for row in prior} == {at - timedelta(minutes=15)}
        batches.append(len(body["data"]))
        for item in body["data"]:
            i = item["devId"]
            if i in {2, 3}:
                item["collectTime"] = int(at.timestamp() * 1000)
            if i == 1 or (i == 400 and minute == 0) or (minute == 15 and i > 200):
                item["dataItemMap"].update(active_power=0)
        return httpx.Response(200, json=body)

    for minute in (0, 15, 30):
        at = NOW + timedelta(hours=20, minutes=minute)
        collect(pk, transport=httpx.MockTransport(reply))
        with query_budget(2):
            readings = plant_readings(firm.tenant.pk, plant.pk, at)
        assert readings
        assert len(readings.devices) == 400
        if minute == 30:
            assert readings.idle == {readings.devices[0].pk}
            assert readings.idle_kw is None
            assert readings.observed == 400
            assert readings.power_kw == 399 * 65
        elif minute == 0:
            assert not readings.idle
    assert batches == [100] * 12
    at += timedelta(minutes=15)
    sim.refuse["getDevRealKpi"] = 407
    collect(pk, transport=httpx.MockTransport(reply))
    at += timedelta(minutes=30)
    assert (late := plant_readings(firm.tenant.pk, plant.pk, at))
    assert late.idle == {late.devices[0].pk}
    assert (expired := plant_readings(firm.tenant.pk, plant.pk, at + timedelta(seconds=1)))
    assert not expired.idle
    assert expired.observed == 0
    assert expired.power_kw is None
    del sim.refuse["getDevRealKpi"]
    for _ in range(5):
        collect(pk, transport=httpx.MockTransport(reply))
        assert (resumed := plant_readings(firm.tenant.pk, plant.pk, at))
        assert resumed.idle_since == {resumed.devices[0].pk: NOW + timedelta(hours=20)}
        at += timedelta(minutes=10)
    assert batches == [100] * 17


def test_warning_needs_a_day_of_new_data_to_rearm(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
    mailoutbox: list[Any],
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.mail.errors import NotSentError
    from pyracast.notifications.outbox import send_outbound_mail
    from tests.support.mail_returns import another_plant
    from tests.support.notification_transmission import replying

    client, sim, pk = linked
    verified_user(firm.member, "en")
    start_at = NOW + timedelta(hours=20)
    at = NOW
    monkeypatch.setattr(timezone, "now", lambda: at)

    def poll(minutes: int, *, refused: bool = False, retry: bool = False) -> None:
        nonlocal at
        at = start_at + timedelta(minutes=minutes)
        if retry:
            assert send(client, firm, "retry", details(client, firm, pk)).status_code == 200
        sim.refuse = {"login": 20400} if refused else {}
        collect(pk, transport=httpx.MockTransport(sim))
        dispatch(MagicMock(), at)

    second = plants(another_plant(firm))
    assert send(client, firm, "check", details(client, firm, pk)).status_code == 200
    collect(pk, transport=httpx.MockTransport(sim))
    assert (
        send(
            client,
            firm,
            "choose",
            details(client, firm, pk),
            choices=[
                {"code": "NE=1", "plant": Plant.objects.exclude(pk=second.pk).get().pk},
                {"code": "NE=2", "plant": second.pk},
            ],
        ).status_code
        == 200
    )
    quiet = SourceGrant.objects.get(plant=second)
    sim.fleet = [item for item in sim.inventory if item["stationCode"] == "NE=1"]
    poll(0, refused=True)
    first = OutboundMail.objects.get()

    def unsent(message: object) -> None:
        raise NotSentError()

    with replying(unsent):
        assert not send_outbound_mail(first.pk, at)
    first.refresh_from_db()
    assert send_outbound_mail(first.pk, first.available_at)
    poll(5, retry=True)
    poll(15)
    poll(45, refused=True)
    assert SourceAccount.objects.get().lost_at == at
    assert OutboundMail.objects.count() == 1
    poll(60, retry=True)
    for minute in (*range(75, 346, 45), *range(1260, 1501, 30), 1515):
        poll(minute)
    assert SourceGrant.objects.exclude(pk=quiet.pk).get().data_since == start_at + timedelta(
        minutes=75
    )
    quiet.refresh_from_db()
    assert quiet.login_notice_at is None
    poll(1560, refused=True)
    reminder = OutboundMail.objects.exclude(pk=first.pk).get()
    assert send_outbound_mail(reminder.pk, at)
    assert len(mailoutbox) == 2


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_warning_groups_only_the_workspaces_own_plants(
    firm: System, monkeypatch: pytest.MonkeyPatch, mailoutbox: list[Any]
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail
    from tests.support.mail_returns import another_plant

    foreign = make_system(approved=True, label="other")
    verified_user(firm.member, "en")
    verified_user(foreign.member, "tr")
    first = Plant.objects.get()
    second = plants(another_plant(firm))
    third = plants(foreign)
    second.name = "Second"
    second.save(update_fields=["name"])
    third.name = "Third"
    third.save(update_fields=["name"])
    account = connect(
        "fusionsolar",
        "eu5.fusionsolar.huawei.com",
        "shared",
        "simulation",
        [
            ("NE=1", first.pk, firm.member.pk),
            ("NE=2", second.pk, firm.member.pk),
            ("NE=3", third.pk, foreign.member.pk),
            ("NE=4", first.pk, firm.member.pk),
        ],
    )
    sim = Simulator(sites=4)
    collect(account.pk, transport=httpx.MockTransport(sim))
    at = NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: at)
    sim.refuse = {"login": 20400}
    collect(account.pk, transport=httpx.MockTransport(sim))
    dispatch(MagicMock(), at)
    for mail in OutboundMail.objects.all():
        assert send_outbound_mail(mail.pk, at)
    assert len(mailoutbox) == 2
    messages = {m.to[0]: m for m in mailoutbox}
    own = messages[firm.member.email]
    assert own.subject == "FusionSolar connection lost: 2 plants"
    assert own.body.count("NE=1") == 1
    assert "Second" in own.body
    assert "Third" not in own.body
    assert "Third" in messages[foreign.member.email].body
    assert "Second" not in messages[foreign.member.email].body


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_permissions_lost_in_successive_batches_share_one_warning(
    firm: System, monkeypatch: pytest.MonkeyPatch, mailoutbox: list[Any]
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail
    from tests.support.mail_returns import another_plant

    verified_user(firm.member, "en")
    foreign = make_system(approved=True, label="other")
    verified_user(foreign.member, "tr")
    first = Plant.objects.get()
    own = [first]
    for n in range(2, 9):
        plant = plants(another_plant(firm, f"Region {n}"))
        plant.name = f"Unit {n}"
        plant.save(update_fields=["name"])
        own.append(plant)
    other = plants(foreign)
    account = connect(
        "fusionsolar",
        "eu5.fusionsolar.huawei.com",
        "shared",
        "simulation",
        [(f"NE={n}", plant.pk, firm.member.pk) for n, plant in enumerate(own, 1)]
        + [("NE=9", other.pk, foreign.member.pk)],
    )
    sim = Simulator(sites=10)
    original = sim._data

    def denied(op: str, body: dict[str, Any], now: datetime) -> httpx.Response:
        if op == "getDevList" and body["stationCodes"] != "NE=9":
            return httpx.Response(200, json={"failCode": 20056})
        return original(op, body, now)

    monkeypatch.setattr(sim, "_data", denied)
    at = NOW
    monkeypatch.setattr(timezone, "now", lambda: at)
    for minute in range(20):
        at = NOW + timedelta(minutes=minute)
        collect(account.pk, transport=httpx.MockTransport(sim))
        dispatch(MagicMock(), at)
    mail = OutboundMail.objects.get()
    assert at < mail.available_at
    at = mail.available_at
    assert send_outbound_mail(mail.pk, at)
    assert mailoutbox[0].to == [firm.member.email]
    assert mailoutbox[0].subject == "FusionSolar permission removed: 8 plants"
    assert all(p.name in mailoutbox[0].body for p in own)
    at += timedelta(days=14)
    later = plants(another_plant(firm, "Later"))
    later.name = "Later"
    later.save(update_fields=["name"])
    connect(
        "fusionsolar", account.host, "shared", "simulation", [("NE=10", later.pk, firm.member.pk)]
    )
    for _ in range(6):
        collect(account.pk, transport=httpx.MockTransport(sim))
        dispatch(MagicMock(), at)
        at += timedelta(minutes=1)
    assert SourceGrant.objects.get(plant=later).denied_at
    new = OutboundMail.objects.exclude(pk=mail.pk).get()
    assert send_outbound_mail(new.pk, new.available_at)
    assert mailoutbox[1].subject == "FusionSolar permission removed: 1 plant"
    assert "Later" in mailoutbox[1].body


@pytest.mark.parametrize(
    ("code", "phrase"),
    [
        (20400, "okuma kullanıcısını kabul etmiyor"),  # noqa: RUF001
        (20002, "kilitli"),
        (20003, "süresi dolmuş"),
    ],
)
def test_refusal_explains_when_and_how_to_reconnect(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
    mailoutbox: list[Any],
    code: int,
    phrase: str,
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail

    _, sim, pk = linked
    verified_user(firm.member, "tr")
    at = NOW + timedelta(hours=20, minutes=45)
    monkeypatch.setattr(timezone, "now", lambda: at)
    sim.refuse = {"login": code}
    collect(pk, transport=httpx.MockTransport(sim))
    dispatch(MagicMock(), at)
    assert send_outbound_mail(OutboundMail.objects.get().pk, at)
    assert phrase in mailoutbox[0].body
    assert "12:45" in mailoutbox[0].body
    assert "yeniden bağlayın" in mailoutbox[0].body  # noqa: RUF001


@pytest.mark.parametrize(
    ("count", "zeros", "expected"),
    [(24, 8, 8), (24, 9, 9), (24, 12, 12), (24, 20, 20), (3, 2, 2), (24, 24, 0), (24, 23, 0)],
)
def test_large_zero_group(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    zeros: int,
    expected: int,
) -> None:
    from pyracast.incidents.models import IncidentKind, OutageEffect
    from pyracast.incidents.operations import create_incident
    from pyracast.links.inverters import plant_readings

    _, sim, pk = linked
    plant = Plant.objects.get()
    sim.fleet = [dict(sim.inventory[0], id=i, esnCode=f"unit-{i}") for i in range(1, count + 1)]
    start_at = NOW + timedelta(hours=20)
    at = start_at
    monkeypatch.setattr(timezone, "now", lambda: at)

    def reply(request: httpx.Request) -> httpx.Response:
        response = sim(request)
        if not request.url.path.endswith("getDevRealKpi"):
            return response
        body = response.json()
        for item in body["data"]:
            item["collectTime"] = int(at.timestamp() * 1000)
            if item["devId"] <= zeros:
                item["dataItemMap"].update(active_power=0)
        return httpx.Response(200, json=body)

    for minute in (0, 15):
        at = start_at + timedelta(minutes=minute)
        collect(pk, transport=httpx.MockTransport(reply))
    assert (readings := plant_readings(firm.tenant.pk, plant.pk, at))
    assert len(readings.idle) == expected
    assert readings.power_kw == (count - zeros) * 57
    if count == 24:
        create_incident(
            Member(firm.member),
            firm.tenant.pk,
            firm.region.pk,
            plant.pk,
            kind=IncidentKind.FAULT,
            title="Panels",
            notes="",
            starts_at=start_at,
            ends_at=start_at + timedelta(hours=1),
            effect=OutageEffect.REDUCED_CAPACITY,
            stations_out=[],
            available_dc_mw=0.6,
        )
        assert (during := plant_readings(firm.tenant.pk, plant.pk, at))
        assert len(during.idle) == (expected if expected > 12 else 0)
        assert during.unassigned == max(0, expected - 12)
        assert during.power_kw == readings.power_kw
        client = linked[0]
        line = client.get(url(firm).replace("links/", "sites/")).json()["results"][0]["link"]
        assert line.get("idle", 0) == max(0, expected - 12)
        assert bool(line.get("excess")) == bool(during.idle)
        rows = client.get(inverter_path(firm, plant)).json()["devices"]
        assert sum(row["idle"] for row in rows) == len(during.idle)
        if zeros == 8:
            at = start_at + timedelta(hours=1, minutes=15)
            collect(pk, transport=httpx.MockTransport(reply))
            assert (restarting := plant_readings(firm.tenant.pk, plant.pk, at))
            assert not restarting.idle


def inverter_path(system: System, plant: Plant) -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/inverters/"
    )


def test_inverter_access_across_a_shared_login(
    firm: System, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = make_system(approved=True, label="other")
    foreign = plants(other)
    own = Plant.objects.get(region=firm.region)
    viewer = User.objects.create_user(username="reader")
    Membership.objects.create(user=viewer, tenant=firm.tenant, role=WorkspaceRole.VIEWER)
    client = admin(viewer)
    path = inverter_path(firm, own)
    with override_settings(PYRACAST_PLANT_LINKS=True):
        assert client.get(path).status_code == 404
        shared = connect(
            "fusionsolar",
            "eu5.fusionsolar.huawei.com",
            "shared",
            "simulation",
            [("NE=1", own.pk, firm.member.pk), ("NE=2", foreign.pk, other.member.pk)],
        )
        assert client.get(path).json()["devices"] == []
        monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=20))
        collect(shared.pk, transport=httpx.MockTransport(Simulator()))
        assert client.get(inverter_path(other, foreign)).status_code == 403
        assert client.get(inverter_path(firm, foreign)).status_code == 404
        assert [d["serial"] for d in client.get(path).json()["devices"]] == ["S11", "S12"]
        second = admin(other.member).get(inverter_path(other, foreign)).json()
        assert [d["serial"] for d in second["devices"]] == ["S21", "S22"]
        assert second["observed"] == 0
        assert second["power_kw"] is None
    assert Client().get(path).status_code == 404
    assert client.get(path).status_code == 404


def test_inverter_evidence_on_both_screens(
    firm: System, linked: tuple[Client, Simulator, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.budgets import query_budget

    client, sim, pk = linked
    path = inverter_path(firm, Plant.objects.get())
    start_at = NOW + timedelta(hours=20)
    at = start_at
    monkeypatch.setattr(timezone, "now", lambda: at)

    def reply(request: httpx.Request) -> httpx.Response:
        response = sim(request)
        if not request.url.path.endswith("getDevRealKpi"):
            return response
        body = response.json()
        for item in body["data"] or []:
            item["collectTime"] = int(at.timestamp() * 1000)
            if item["sn"] == "S11" and slot <= 2:
                item["dataItemMap"]["active_power"] = 0
            elif item["sn"] == "S12" and slot == 2:
                item["dataItemMap"]["active_power"] = 4
            elif item["sn"] == "S11" and slot > 3:
                body["data"].remove(item)
        return httpx.Response(200, json=body)

    for slot in range(13):
        at = start_at + timedelta(minutes=15 * slot)
        collect(pk, transport=httpx.MockTransport(reply))
        with query_budget(19 + 3):
            link = client.get(url(firm).replace("links/", "sites/")).json()["results"][0]["link"]
        with query_budget(18):
            reading = client.get(path).json()
        first, _second = reading["devices"]
        assert first["serial"] == "S11"
        assert "serial" not in str(link)
        if slot in {1, 2}:
            assert link["idle"] == 1
            assert datetime.fromisoformat(link["idle_last"]) == at
            assert first["idle"]
            assert first["power_kw"] == 0
            assert datetime.fromisoformat(first["since"]) == start_at
            assert reading["idle_kw"] == 100
            assert reading["power_kw"] == (57 if slot == 1 else 4)
        elif slot == 12:
            assert link["missing"] == 1
            assert datetime.fromisoformat(link["missing_last"]) == start_at + timedelta(minutes=45)
            assert first["missing"]
            assert first["power_kw"] is None
            assert reading["observed"] == 1
            assert reading["power_kw"] == 50
        else:
            assert not link.get("idle")
            assert not link.get("missing")
    at += timedelta(hours=6)
    night = client.get(path).json()
    assert not night["daylight"]
    assert night["power_kw"] is None
    assert night["devices"][0]["day_kwh"] == 645
    assert night["devices"][1]["day_kwh"] == 750
    assert night["devices"][0]["missing"]


def record_panel_outage(firm: System, plant: Plant, at: datetime, available: float) -> None:
    from pyracast.incidents.models import IncidentKind, OutageEffect
    from pyracast.incidents.operations import create_incident

    create_incident(
        Member(firm.member),
        firm.tenant.pk,
        firm.region.pk,
        plant.pk,
        kind=IncidentKind.FAULT,
        title="Panels",
        notes="",
        starts_at=at,
        ends_at=None,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=available,
    )


@pytest.mark.parametrize(
    ("case", "end", "available"),
    [
        ("later", 5, 1.15),
        ("silent", 12, 1.1),
        ("rounded", 5, 0.96),
        ("tie", 5, 1.15),
        ("mixed", 9, 1.15),
        ("restart", 5, None),
        ("gap", 16, None),
        ("spare", 9, None),
        ("partial", 9, None),
        ("morning", 10, 1.15),
        ("boundary", 9, 1.1),
    ],
)
def test_field_exceptions(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    end: int,
    available: float | None,
) -> None:
    from pyracast.links.inverters import plant_readings

    client, sim, pk = linked
    plant = Plant.objects.get()
    sim.fleet = [dict(sim.inventory[0], id=i, esnCode=f"U{i:03}") for i in range(1, 25)]
    start_at = NOW + timedelta(hours=20)
    at = start_at
    monkeypatch.setattr(timezone, "now", lambda: at)

    def reply(request: httpx.Request) -> httpx.Response:
        response = sim(request)
        if not request.url.path.endswith("getDevRealKpi"):
            return response
        body = response.json()
        for item in list(body["data"]):
            i = item["devId"]
            item["collectTime"] = int(at.timestamp() * 1000)
            if (
                (case == "silent" and i == 9 and slot >= 4)
                or (case == "partial" and i != 20 and (slot == 4 or slot >= 6))
                or (case == "morning" and i == 9 and slot >= 2)
                or (case in {"boundary", "mixed"} and i == 9 and slot >= 1)
                or (case == "spare" and i == 24)
                or (case == "gap" and i == 20 and slot in {4, 7, 8, 10, 11, 12, 16})
            ):
                body["data"].remove(item)
            elif case == "gap" and i == 20 and slot == 15:
                item["dataItemMap"]["run_state"] = 0
            elif (
                (i == 20 and case in {"later", "silent", "tie", "gap", "partial", "morning"})
                or (case == "boundary" and i in {3, 20} and slot >= 3)
                or (case == "mixed" and i == 20 and slot >= 1)
                or (i == 3 and (case == "tie" or (case == "later" and slot >= 4)))
                or (case == "silent" and i == 21)
                or (case == "rounded" and i <= 5)
                or (case == "restart" and (slot < 4 or i <= 7))
            ):
                item["dataItemMap"]["active_power"] = 0
        return httpx.Response(200, json=body)

    def read() -> tuple[dict[str, Any], dict[str, Any]]:
        line = client.get(url(firm).replace("links/", "sites/")).json()["results"][0]["link"]
        report = client.get(inverter_path(firm, plant)).json()
        return line, report

    for slot in range(end + 1):
        at = start_at + timedelta(minutes=15 * slot)
        if slot == 2 and available is not None:
            record_panel_outage(firm, plant, at, available)
        collect(pk, transport=httpx.MockTransport(reply))
        if case == "partial" and slot in {4, 6, 8}:
            line, report = read()
            assert (report["observed"], report["power_kw"]) == (1, 0)
            assert line["idle"] == 1
            assert datetime.fromisoformat(report["devices"][19]["since"]) == start_at
        if case == "restart" and slot == 4:
            line, report = read()
            assert not line.get("idle")
            assert not any(d["idle"] for d in report["devices"])
        if case == "gap" and slot in {4, 5, 6, 9, 13, 14, 15, 16}:
            line, report = read()
            unit = report["devices"][19]
            if slot in {13, 15, 16}:
                assert not unit["idle"]
                assert not line.get("idle")
            else:
                assert line["idle"] == 1
                assert datetime.fromisoformat(unit["since"]) == (
                    start_at if slot < 13 else at - timedelta(minutes=15)
                )
    line, report = read()
    idle = [d["serial"] for d in report["devices"] if d["idle"]]
    missing = [d["serial"] for d in report["devices"] if d["missing"]]
    if case == "later":
        assert idle == ["U003"]
        assert line["idle"] == 1
    elif case == "silent":
        assert missing == ["U009"]
        assert not idle
        assert line["missing"] == 1
        assert not line.get("idle")
    elif case == "partial":
        assert not idle
        assert not line.get("idle")
    elif case == "morning":
        assert (idle, missing) == ([], ["U009"])
        assert line["missing"] == 1
        for minute in (0, 15, 30, 45, 60):
            at = start_at + timedelta(hours=20, minutes=minute)
            collect(pk, transport=httpx.MockTransport(reply))
        line, report = read()
        assert [d["serial"] for d in report["devices"] if d["idle"] or d["missing"]] == [
            "U009",
            "U020",
        ]
        assert report["unassigned"] == line["unassigned"] == 1
    elif case == "boundary":
        assert (idle, missing) == (["U003", "U020"], [])
        assert report["unassigned"] == line["idle"] == 1
        assert not line.get("missing")
    elif case == "rounded":
        assert not idle
        assert not line.get("idle")
    elif case in {"tie", "mixed"}:
        assert sorted(idle + missing) == (["U003", "U020"] if case == "tie" else ["U009", "U020"])
        assert report["unassigned"] == 1
        assert report["idle_kw"] is None
        assert line["idle" if case == "tie" else "unassigned"] == 1
    elif case == "restart":
        assert line["idle"] == len(idle) == 7
        assert datetime.fromisoformat(report["devices"][0]["since"]) == at - timedelta(minutes=15)
    elif case == "spare":
        assert not missing
        assert not line.get("missing")
        assert line["state"] == details(client, firm, pk)["plants"][0]["link"]["state"] == "latest"
        assert report["devices"][-1]["last"] is None
        readings = plant_readings(firm.tenant.pk, plant.pk, at)
        assert readings
        assert readings.observed == readings.expected == 23


def test_no_allowance_keeps_a_single_exception_identified() -> None:
    from pyracast.links.inverters import _discount

    idle = {1: NOW}
    assert _discount(idle, {}, 0) == 0
    assert idle == {1: NOW}


@pytest.mark.parametrize("first", ["S11", "S21"])
@override_settings(PYRACAST_PLANT_LINKS=True)
def test_silence_order_across_grants(
    firm: System, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    plant = Plant.objects.get()
    client = admin(firm.member)
    sim = Simulator()
    account = connect(
        "fusionsolar",
        "eu5.fusionsolar.huawei.com",
        "shared",
        "simulation",
        [(code, plant.pk, firm.member.pk) for code in ("NE=1", "NE=2")],
    )
    start = NOW + timedelta(hours=20)
    at = start
    monkeypatch.setattr(timezone, "now", lambda: at)
    record_panel_outage(firm, plant, at, 0.9)

    def reply(request: httpx.Request) -> httpx.Response:
        response = sim(request)
        if not request.url.path.endswith("getDevRealKpi"):
            return response
        body = response.json()
        for item in list(body["data"] or []):
            item["collectTime"] = int(at.timestamp() * 1000)
            if item["sn"] in {"S11", "S21"} and slot >= (1 if item["sn"] == first else 2):
                body["data"].remove(item)
        return httpx.Response(200, json=body)

    for slot in range(11):
        at = start + timedelta(minutes=15 * slot)
        collect(account.pk, transport=httpx.MockTransport(reply))
    report = client.get(inverter_path(firm, plant)).json()
    [later] = [d for d in report["devices"] if d["missing"]]
    assert later["serial"] != first
    assert datetime.fromisoformat(later["last"]) == start + timedelta(minutes=15)
    line = client.get(url(firm).replace("links/", "sites/")).json()["results"][0]["link"]
    assert line["missing"] == 1
    assert line["missing_last"] == later["last"]


def test_overnight_permission_notice(
    firm: System,
    linked: tuple[Client, Simulator, int],
    monkeypatch: pytest.MonkeyPatch,
    mailoutbox: list[Any],
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail

    _, sim, pk = linked
    verified_user(firm.member, "tr")
    at = NOW + timedelta(hours=3, minutes=15)
    monkeypatch.setattr(timezone, "now", lambda: at)
    sim.refuse = {"getDevList": 20056}
    collect(pk, transport=httpx.MockTransport(sim))
    dispatch(MagicMock(), at)
    mail = OutboundMail.objects.get()
    at = mail.available_at
    assert send_outbound_mail(mail.pk, at)
    phrase = "FusionSolar izni yok. İlk tespit: 9 Kasım 2026 19:15."  # noqa: RUF001
    assert phrase in mailoutbox[0].body
