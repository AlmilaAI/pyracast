import json
from pathlib import Path
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, SupportChange, Tenant, WorkspaceRole
from pyracast.epias import EpiasPlant
from pyracast.errors import ConflictError, ForbiddenError
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.known_plants import load_known_plants
from pyracast.plants.models import Plant, PlantEvent, PlantEventAction, SnowClearing
from pyracast.plants.snow_clearing import clearing_details, set_snow_clearing
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import System
from tests.support.market_directory import UNRELATED
from tests.support.meter_periods import Meter
from tests.support.metering import FixtureClient, connect, disconnect
from tests.support.plant_operations import make_plant
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)


def _settings(system: System, plant: Plant) -> tuple[Client, str]:
    client = Client()
    client.force_login(system.member)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
        f"plants/{plant.pk}/snow-clearing/"
    )
    return client, url


def _save(client: Client, url: str, version: str, declaration: str | None, **kwargs: Any) -> Any:
    return client.put(
        url,
        {"version": version, "declaration": declaration},
        content_type="application/json",
        **kwargs,
    )


def test_snow_clearing_is_optional_and_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client, url = _settings(system, plant)
    response = client.get(url)
    assert response.status_code == 200
    state = response.json()
    assert state["declaration"] is state["evidence"] is None
    original = dict(Plant.objects.values().get(pk=plant.pk))
    version = state["version"]
    assert _save(client, url, version, "washing").status_code == 400
    assert _save(client, url, version, None).json() == state
    saved = _save(client, url, version, "natural_only")
    assert saved.status_code == 200
    assert saved.json()["declaration"] == "natural_only"
    assert _save(client, url, version, "natural_only").json() == saved.json()
    assert _save(client, url, version, "both").status_code == 409
    current = dict(Plant.objects.values().get(pk=plant.pk))
    assert {k for k in original if original[k] != current[k]} == {
        "snow_clearing",
        "snow_clearing_run",
        "snow_clearing_revision",
    }
    event = PlantEvent.objects.get(plant=plant, action=PlantEventAction.SNOW_CLEARING_CHANGED)
    assert event.actor == system.member
    assert event.details == {
        "revision": 1,
        "run": 0,
        "previous": None,
        "declaration": "natural_only",
    }
    invalid: list[dict[str, Any]] = [
        {"snow_clearing": "wash"},
        {"snow_clearing_run": None},
        {"snow_clearing_revision": 0},
    ]
    for fields in invalid:
        with pytest.raises(IntegrityError), transaction.atomic():
            Plant.objects.filter(pk=plant.pk).update(**fields)
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    assert client.get(url).status_code == 404
    assert _save(client, url, saved.json()["version"], None).status_code == 404


def test_snow_clearing_follows_the_verified_code_in_each_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    first, plant = make_plant(monkeypatch)
    other, twin = make_plant(monkeypatch, label="second")
    admin, url = _settings(first, plant)
    tenant, second = _settings(other, twin)
    old = _save(admin, url, admin.get(url).json()["version"], "both").json()
    code = connect(plant, first.admin).eic
    assert code == connect(twin, other.admin).eic
    evidence = {
        "practice": "machine",
        "source": "https://example.org/source",
        "as_of": "2026-01-01",
    }
    (tmp_path / "known_plants.json").write_text(
        json.dumps(
            {
                "as_of": "2026-01-01",
                "plants": [{"eic": code, "sources": [], "snow_clearing": evidence}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("pyracast.plants.known_plants.files", lambda _package: tmp_path)
    load_known_plants.cache_clear()
    request.addfinalizer(load_known_plants.cache_clear)
    state = admin.get(url).json()
    assert state["declaration"] is None
    assert state["evidence"] == evidence
    assert _save(admin, url, old["version"], "crew").status_code == 409
    saved = _save(admin, url, state["version"], "unknown").json()
    assert saved["declaration"] == "unknown"
    assert tenant.get(second).json()["declaration"] is None
    assert tenant.get(second).json()["evidence"] == state["evidence"]
    assert tenant.get(url).status_code == 403
    assert _save(tenant, url, saved["version"], "machine").status_code == 403
    reset = _save(admin, url, saved["version"], None).json()
    assert reset["declaration"] is None
    assert reset["evidence"] == state["evidence"]
    saved = _save(admin, url, reset["version"], "crew").json()

    def save_during_disconnect() -> None:
        with pytest.raises(ConflictError):
            set_snow_clearing(
                Member(first.member),
                first.tenant.pk,
                plant.region_id,
                plant.pk,
                version=saved["version"],
                declaration=SnowClearing.UNKNOWN,
            )

    changed, _ = behind_open_transaction(
        lambda: disconnect(plant, first.admin), save_during_disconnect, expect_waiter="blocks"
    )
    assert changed
    disconnected = admin.get(url).json()
    assert disconnected["declaration"] is disconnected["evidence"] is None
    assert _save(admin, url, saved["version"], None).status_code == 409
    assert connect(plant, first.admin).eic == code
    assert admin.get(url).json()["declaration"] is None
    assert _save(admin, url, saved["version"], "crew").status_code == 409

    class Switched(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (UNRELATED,)

    latest = admin.get(url).json()
    assert latest["evidence"] == state["evidence"]
    saved = _save(admin, url, latest["version"], "crew").json()
    assert connect(plant, first.admin, Switched(), identity=UNRELATED).eic == UNRELATED.eic
    switched = admin.get(url).json()
    assert switched["evidence"] is switched["declaration"] is None
    assert _save(admin, url, saved["version"], "crew").status_code == 409


def test_meter_replacements_keep_the_declaration_only_while_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, url = _settings(system, plant)
    original = Meter(11, 21)
    connect(plant, system.admin, original, identity=original.identity)
    saved = _save(client, url, client.get(url).json()["version"], "unknown").json()
    for revision, meter in enumerate((Meter(11, 22), Meter(12, 23)), start=2):
        linked = connect(plant, system.admin, meter, identity=meter.identity)
        assert linked.revision == revision
        current = client.get(url).json()
        assert current["declaration"] == "unknown"
        assert _save(client, url, saved["version"], "crew").status_code == 409
        saved = current
    assert disconnect(plant, system.admin)
    connect(plant, system.admin, original, identity=original.identity)
    assert client.get(url).json()["declaration"] is None
    assert (
        PlantEvent.objects.filter(
            plant=plant, action=PlantEventAction.SNOW_CLEARING_CHANGED
        ).count()
        == 1
    )


def test_snow_clearing_serializes_writers_and_rechecks_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    args = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    version = clearing_details(plant).version

    def save(value: SnowClearing) -> str:
        return set_snow_clearing(*args, version=version, declaration=value).version

    def conflicting_edit() -> None:
        with pytest.raises(ConflictError):
            save(SnowClearing.CREW)

    with transaction.atomic():
        save(SnowClearing.CREW)
        transaction.set_rollback(True)
    assert clearing_details(Plant.objects.get(pk=plant.pk)).declaration is None
    version, _ = behind_open_transaction(
        lambda: save(SnowClearing.MACHINE), conflicting_edit, expect_waiter="blocks"
    )

    def demote() -> None:
        Tenant.objects.select_for_update().get(pk=system.tenant.pk)
        Membership.objects.filter(user=system.member, tenant=system.tenant).update(
            role=WorkspaceRole.VIEWER
        )

    def refused() -> None:
        with pytest.raises(ForbiddenError):
            save(SnowClearing.BOTH)

    behind_open_transaction(demote, refused, expect_waiter="blocks")
    assert (
        PlantEvent.objects.filter(
            plant=plant, action=PlantEventAction.SNOW_CLEARING_CHANGED
        ).count()
        == 1
    )


def test_snow_clearing_support_and_read_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    admin, url = _settings(system, plant)
    client, visit = operator_in_visit(system.tenant)
    version = admin.get(url).json()["version"]
    assert (
        _save(client, url, version, "both", headers=support_headers(client, visit)).status_code
        == 403
    )
    editing_on(client, visit)
    for _ in range(2):
        assert (
            _save(client, url, version, "both", headers=support_headers(client, visit)).status_code
            == 200
        )
    assert SupportChange.objects.filter(visit=visit).count() == 1
    assert (
        PlantEvent.objects.get(plant=plant, action=PlantEventAction.SNOW_CLEARING_CHANGED).details[
            "declaration"
        ]
        == "both"
    )
    regions = Region.objects.bulk_create(
        [
            Region(
                tenant=system.tenant,
                name=f"Other {i}",
                latitude=38,
                longitude=26 + i / 100,
                timezone=system.region.timezone,
            )
            for i in range(500)
        ]
    )
    Plant.objects.bulk_create([Plant(region=row, name=row.name) for row in regions])
    connect(plant, system.admin)
    with CaptureQueriesContext(connection) as queries:
        assert admin.get(url).status_code == 200
    assert len(queries) <= 20
    assert not any("productionobservation" in q["sql"] for q in queries)


def test_suspension_blocks_snow_clearing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client, url = _settings(system, plant)
    version = client.get(url).json()["version"]
    decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Verify the site")
    refused = _save(client, url, version, "crew")
    assert refused.status_code == 400
    assert refused.json()["code"] == "plant_edit_blocked"
    assert client.get(url).json()["declaration"] is None
