from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.db import transaction
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, SupportChange, Tenant, WorkspaceRole
from pyracast.errors import ConflictError, ForbiddenError
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.capacity import assumed_array_for_mounting, capacity_rows, current_capacity
from pyracast.plants.models import PanelWashing, Plant, PlantEvent, PlantEventAction
from pyracast.plants.panel_care import save
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.budgets import query_budget
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import System
from tests.support.market_directory import UNRELATED
from tests.support.meter_periods import Meter
from tests.support.metering import connect, disconnect
from tests.support.plant_operations import make_plant, replace_capacity_rows, set_plant_mounting
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def _settings(system: System, plant: Plant) -> tuple[Client, str]:
    client = Client()
    client.force_login(system.member)
    return (
        client,
        f"/api/tenants/{system.tenant.pk}/regions/{plant.region_id}/plants/{plant.pk}/panel-care/",
    )


def _put(
    client: Client, url: str, revision: int, wash: str | None, snow: str | None, **kwargs: Any
) -> Any:
    return client.put(
        url,
        {
            "parameters_revision": revision,
            "panel_washing": wash,
            "snow_clearing": snow,
        },
        content_type="application/json",
        **kwargs,
    )


def test_panel_care_survives_meter_changes_and_stays_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    other, twin = make_plant(monkeypatch, label="second")
    client, url = _settings(system, plant)
    neighbour, twin_url = _settings(other, twin)
    empty = client.get(url).json()
    revision = empty["parameters_revision"]
    assert empty == {"parameters_revision": revision, "panel_washing": None, "snow_clearing": None}
    assert _put(client, url, revision, "dry", "crew").status_code == 400
    assert _put(client, url, revision, "robot", "unknown").status_code == 400
    saved = _put(client, url, revision, "tractor", "crew").json()
    assert saved == {
        "parameters_revision": revision + 1,
        "panel_washing": "tractor",
        "snow_clearing": "crew",
    }
    assert _put(client, url, revision, "tractor", "crew").json() == saved
    event = PlantEvent.objects.get(plant=plant, action=PlantEventAction.PANEL_CARE_CHANGED)
    assert event.actor == system.member
    assert event.details == {
        "panel_washing": "tractor",
        "snow_clearing": "crew",
        "revision": revision + 1,
    }
    assert connect(plant, system.admin).eic == connect(twin, other.admin).eic
    assert neighbour.get(twin_url).json() == empty
    assert neighbour.get(url).status_code == 403
    replacement = Meter(realtime=12)
    connect(plant, system.admin, replacement, identity=replacement.identity)
    assert disconnect(plant, system.admin)
    assert UNRELATED.eic is not None
    switched = Meter(realtime=13, code=UNRELATED.eic)
    connect(plant, system.admin, switched, identity=switched.identity)
    current = client.get(url).json()
    assert current["panel_washing"] == "tractor"
    assert current["snow_clearing"] == "crew"
    cleared = _put(client, url, current["parameters_revision"], None, None).json()
    assert cleared["panel_washing"] is cleared["snow_clearing"] is None
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    assert client.get(url).status_code == 404
    assert _put(client, url, revision, None, None).status_code == 404


def test_tracker_care_requires_tracking_in_the_effective_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, url = _settings(system, plant)
    revision = plant.parameters_revision
    (fixed,) = capacity_rows(current_capacity(plant.pk))
    track = assumed_array_for_mounting("tracking")
    replace_capacity_rows(
        plant,
        (
            fixed,
            replace(
                fixed,
                entry=fixed.entry + 1,
                first_day=fixed.first_day + timedelta(days=3650),
                arrays=(track,),
            ),
        ),
    )
    refused = _put(client, url, revision, "robot", "tracker")
    assert refused.status_code == 400
    assert "snow_clearing" in refused.json()["fields"]

    mixed = (
        replace(fixed.arrays[0], dc_share=Decimal("0.5")),
        replace(track, dc_share=Decimal("0.5")),
    )
    replace_capacity_rows(plant, (replace(fixed, arrays=mixed),))
    assert _put(client, url, revision, "robot", "tracker").status_code == 200
    set_plant_mounting(plant, "fixed")
    assert _put(client, url, revision + 1, "rain", "tracker").status_code == 200
    assert _put(client, url, revision + 2, "rain", "melt").status_code == 200
    assert _put(client, url, revision + 3, "rain", "tracker").status_code == 400


def test_panel_care_shares_the_technical_details_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client, url = _settings(system, plant)
    revision = client.get(url).json()["parameters_revision"]
    assert plant.current_configuration is not None
    technical = {
        "name": "New name",
        "production_start": plant.current_configuration.production_start.isoformat(),
        "expected_revision": revision,
    }
    assert _put(client, url, revision, "robot", None).status_code == 200
    assert (
        client.put(
            url.removesuffix("panel-care/"), technical, content_type="application/json"
        ).status_code
        == 409
    )
    technical["expected_revision"] = revision + 1
    assert (
        client.put(
            url.removesuffix("panel-care/"), technical, content_type="application/json"
        ).status_code
        == 200
    )
    assert _put(client, url, revision + 1, "tractor", "crew").status_code == 409


def test_panel_care_serializes_writers_and_rechecks_role(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    args = Member(system.member), system.tenant.pk, plant.region_id, plant.pk

    def write(value: PanelWashing) -> Plant:
        return save(
            *args,
            parameters_revision=plant.parameters_revision,
            panel_washing=value,
            snow_clearing=None,
        )

    def conflict() -> None:
        with pytest.raises(ConflictError):
            write(PanelWashing.CREW)

    with transaction.atomic():
        write(PanelWashing.CREW)
        transaction.set_rollback(True)
    assert Plant.objects.get(pk=plant.pk).panel_washing is None
    behind_open_transaction(lambda: write(PanelWashing.ROBOT), conflict, expect_waiter="blocks")

    def demote() -> None:
        Tenant.objects.select_for_update().get(pk=system.tenant.pk)
        Membership.objects.filter(user=system.member, tenant=system.tenant).update(
            role=WorkspaceRole.VIEWER
        )

    def refused() -> None:
        with pytest.raises(ForbiddenError):
            write(PanelWashing.TRACTOR)

    behind_open_transaction(demote, refused, expect_waiter="blocks")
    assert (
        PlantEvent.objects.filter(plant=plant, action=PlantEventAction.PANEL_CARE_CHANGED).count()
        == 1
    )


def test_panel_care_support_suspension_and_read_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    admin, url = _settings(system, plant)
    support, visit = operator_in_visit(system.tenant)
    revision = admin.get(url).json()["parameters_revision"]
    headers = support_headers(support, visit)
    assert _put(support, url, revision, "rain", "melt", headers=headers).status_code == 403
    editing_on(support, visit)
    for _ in range(2):
        assert _put(support, url, revision, "rain", "melt", headers=headers).status_code == 200
    assert SupportChange.objects.filter(visit=visit).count() == 1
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
    with query_budget(20):
        assert admin.get(url).json()["panel_washing"] == "rain"
    decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Verify the site")
    assert _put(admin, url, revision + 1, "crew", None).json()["code"] == "plant_edit_blocked"
