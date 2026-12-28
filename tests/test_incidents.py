from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.evidence import (
    pinned_incidents,
    select_incidents,
)
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.domain import established_start, make_system
from tests.support.trash_operations import sibling

pytestmark = pytest.mark.django_db(transaction=True)


def test_incident_api_revision_and_historical_evidence() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(10, 10),
    )
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"
    start = timezone.now() - timedelta(hours=2)
    payload = {
        "kind": "inverter",
        "title": "Inverter",
        "starts_at": start.isoformat(),
        "effect": "plant_stopped",
    }
    response = client.post(url, payload, content_type="application/json")
    assert response.status_code == 201, response.content
    incident = response.json()
    assert incident["status"] == "active"
    assert (incident["effect"], incident["stations_out"], incident["available_dc_mw"]) == (
        "plant_stopped",
        [],
        None,
    )
    first = IncidentRevision.objects.get(incident_id=incident["id"])
    cutoff = first.created_at
    response = client.post(
        f"{url}{incident['id']}/resolve/",
        {"expected_revision": 1, "ends_at": (start + timedelta(hours=1)).isoformat()},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["status"] == "resolved"
    assert (
        client.post(
            f"{url}{incident['id']}/resolve/",
            {"expected_revision": 2, "ends_at": (start + timedelta(hours=1)).isoformat()},
            content_type="application/json",
        ).status_code
        == 400
    )
    stale = client.post(
        f"{url}{incident['id']}/cancel/", {"expected_revision": 1}, content_type="application/json"
    )
    assert stale.status_code == 409
    historical = select_incidents(plant.pk, start, start + timedelta(hours=2), cutoff)
    assert len(historical) == 1
    assert historical[0].revision_id == first.pk
    assert historical[0].ends_at is None
    assert pinned_incidents(plant.pk, [first.pk]) == historical
    with pytest.raises(ValueError, match="missing"):
        pinned_incidents(plant.pk + 10000, [first.pk])
    assert client.get(url).json()["results"][0]["revision"] == 2
    cancelled = client.post(
        f"{url}{incident['id']}/cancel/",
        {"expected_revision": 2},
        content_type="application/json",
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert pinned_incidents(plant.pk, [first.pk]) == historical
    assert select_incidents(plant.pk, start, start + timedelta(hours=2), timezone.now()) == ()
    outsider = User.objects.create_user(username="outsider")
    client.force_login(outsider)
    assert client.get(url).status_code == 403


def test_validation_and_overlap() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(10, 10),
    )
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    start = timezone.now() - timedelta(hours=3)
    data: dict[str, Any] = dict(
        kind="other",
        title="Loss",
        notes="",
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    save_incident(*scope, **data)
    with pytest.raises(ValidationError, match="covers part of this time"):
        save_incident(
            *scope, **(data | {"starts_at": start + timedelta(minutes=30), "ends_at": None})
        )
    save_incident(*scope, **(data | {"starts_at": start + timedelta(hours=1), "ends_at": None}))
    with pytest.raises(ValidationError):
        save_incident(*scope, **(data | {"available_dc_mw": 11}))
    for invalid in (
        {"kind": "bad"},
        {"title": "x" * 201},
        {"effect": "partly"},
        {"stations_out": [2, 1]},
        {"stations_out": [True]},
        {"effect": "reduced_capacity", "available_dc_mw": float("nan")},
        {"effect": "reduced_capacity", "available_dc_mw": True},
        {"available_dc_mw": float("nan")},
        {"available_dc_mw": True},
        {"starts_at": timezone.now() + timedelta(days=1)},
        {"cancelled_at": timezone.now()},
    ):
        with pytest.raises(ValidationError):
            save_incident(*scope, **(data | invalid))


def test_concurrent_overlaps_are_serialized() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(10, 10),
    )
    barrier = Barrier(2)
    start = timezone.now() - timedelta(hours=1)

    def create() -> str:
        close_old_connections()
        barrier.wait()
        try:
            save_incident(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                kind="other",
                title="Loss",
                notes="",
                starts_at=start,
                ends_at=None,
                effect="unknown",
                stations_out=[],
                available_dc_mw=None,
            )
            return "created"
        except ValidationError:
            return "overlap"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(lambda _: create(), range(2))) == ["created", "overlap"]


def test_incident_updates_and_validation() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(10, 10),
    )
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"
    start = timezone.now() - timedelta(hours=3)
    payload = {
        "kind": "panels",
        "title": "Panels",
        "starts_at": start.isoformat(),
        "effect": "unknown",
    }
    created = client.post(url, payload, content_type="application/json").json()
    detail = f"{url}{created['id']}/"
    updated = client.put(
        detail,
        payload | {"expected_revision": 1, "notes": "checked"},
        content_type="application/json",
    )
    assert updated.status_code == 200
    assert updated.json()["revision"] == 2
    assert (
        client.put(
            detail, payload | {"expected_revision": 1}, content_type="application/json"
        ).status_code
        == 409
    )
    assert (
        client.post(
            detail + "resolve/",
            {"expected_revision": 2, "ends_at": start.isoformat()},
            content_type="application/json",
        ).status_code
        == 400
    )
    assert (
        client.post(
            detail + "cancel/", {"expected_revision": 2}, content_type="application/json"
        ).status_code
        == 200
    )
    assert (
        client.put(
            detail, payload | {"expected_revision": 3}, content_type="application/json"
        ).status_code
        == 400
    )
    assert (
        client.post(
            detail + "cancel/", {"expected_revision": 3}, content_type="application/json"
        ).status_code
        == 400
    )
    for invalid in (
        {"starts_at": "2026-01-01T00:00:00"},
        {"starts_at": (timezone.now() + timedelta(days=1)).isoformat()},
        {"ends_at": (start - timedelta(hours=1)).isoformat()},
        {"kind": "unknown"},
        {"title": "x" * 201},
        {"available_dc_mw": 11},
        {"available_dc_mw": -1},
        {"effect": "partly"},
        {"effect": None},
        {"effect": "stations_out"},
        {"effect": "reduced_capacity"},
        {"stations_out": [0]},
        {"stations_out": [3]},
    ):
        response = client.post(url, payload | invalid, content_type="application/json")
        assert response.status_code == 400, response.content
    with pytest.raises(ValueError, match="aware"):
        select_incidents(plant.pk, start, start, timezone.now())
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    assert client.post(url, payload, content_type="application/json").status_code == 400


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (datetime(2026, 11, 2, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)),
        (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)),
        (datetime(2026, 11, 1), datetime(2026, 11, 2, tzinfo=UTC)),
    ],
    ids=["reversed", "empty", "naive"],
)
def test_outages_are_read_only_over_an_aware_nonempty_range(start: datetime, end: datetime) -> None:
    with pytest.raises(ValueError, match="aware, nonempty interval"):
        select_incidents(1, start, end, datetime(2026, 11, 3, tzinfo=UTC))


def test_active_incident_reconfirmation_uses_current_configuration() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(10, 10),
    )
    client = Client()
    client.force_login(system.member)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"
    start = timezone.now() - timedelta(hours=3)
    payload = {
        "kind": "inverter",
        "title": "Inverter",
        "starts_at": start.isoformat(),
        "effect": "plant_stopped",
    }
    initial = client.post(url, payload, content_type="application/json").json()
    first_revision = IncidentRevision.objects.get(incident_id=initial["id"])
    revised = revise_plant(
        *scope,
        PlantParameters(production_start=established_start() - timedelta(days=1), name="PV"),
    )
    detail = f"{url}{initial['id']}/"
    accepted = client.put(
        detail,
        payload | {"expected_revision": 1, "notes": "Rechecked"},
        content_type="application/json",
    )
    assert accepted.status_code == 200
    assert accepted.json()["declared_configuration_id"] == revised.current_configuration_id
    assert (
        pinned_incidents(plant.pk, [first_revision.pk])[0].declared_configuration_id
        == initial["declared_configuration_id"]
    )
    resolved = client.post(
        detail + "resolve/",
        {"expected_revision": 2, "ends_at": (start + timedelta(hours=1)).isoformat()},
        content_type="application/json",
    )
    assert resolved.status_code == 200
    revise_plant(
        *scope,
        PlantParameters(production_start=established_start() - timedelta(days=2), name="PV"),
    )
    corrected = client.put(
        detail,
        payload
        | {
            "expected_revision": 3,
            "notes": "Corrected",
            "ends_at": (start + timedelta(hours=1)).isoformat(),
        },
        content_type="application/json",
    )
    assert corrected.status_code == 200
    assert corrected.json()["declared_configuration_id"] == revised.current_configuration_id


def test_incident_history_survives_restore_and_is_purged_with_plant() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(10, 10),
    )
    other_region = sibling(system)
    other = create_plant(
        Member(system.member),
        system.tenant.pk,
        other_region.pk,
        PlantParameters(production_start=established_start(), name="Other"),
        Values(10, 10),
    )
    parent = (Member(system.member), system.tenant.pk, system.region.pk)
    start = timezone.now() - timedelta(hours=2)
    values: dict[str, Any] = dict(
        kind="other",
        title="Loss",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    incident = save_incident(*parent, plant.pk, **values)
    save_incident(*parent, plant.pk, incident_id=incident.pk, expected_revision=1, **values)
    other_incident = save_incident(
        Member(system.member), system.tenant.pk, other_region.pk, other.pk, **values
    )
    revision_ids = list(
        IncidentRevision.objects.filter(incident=incident).values_list("pk", flat=True)
    )
    trash_region(*parent)
    restore_region(*parent)
    assert len(pinned_incidents(plant.pk, revision_ids)) == 2
    trash_region(*parent)
    assert purge_expired(timezone.now() + RETENTION + timedelta(seconds=1)) == {
        "regions": 1,
        "plants": 1,
    }
    assert not Plant.objects.filter(pk=plant.pk).exists()
    assert not PlantIncident.objects.filter(pk=incident.pk).exists()
    assert not IncidentRevision.objects.filter(pk__in=revision_ids).exists()
    assert PlantIncident.objects.filter(pk=other_incident.pk).exists()
    assert IncidentRevision.objects.filter(incident=other_incident).exists()


def test_active_incident_update_requires_current_configuration() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(10, 10),
    )
    parent = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    values: dict[str, Any] = dict(
        kind="other",
        title="Loss",
        notes="",
        starts_at=timezone.now() - timedelta(hours=1),
        ends_at=None,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    incident = save_incident(*parent, **values)
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    with pytest.raises(ValidationError, match="no current technical details"):
        save_incident(*parent, incident_id=incident.pk, expected_revision=1, **values)
    assert IncidentRevision.objects.filter(incident=incident).count() == 1


def test_open_loss_scope_filters_before_pagination_and_exposes_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.local_time import local_day_bounds
    from tests.support.domain import NOW
    from tests.support.method_issues import count_stations
    from tests.support.plant_operations import make_plant

    system, plant = make_plant(monkeypatch)
    count_stations(plant, system.admin, NOW)
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"
    start = local_day_bounds(NOW.date(), system.region.timezone)[0]

    def save(effect: str, days: int, **changes: Any) -> PlantIncident:
        values = {"stations_out": [], "available_dc_mw": None, "ends_at": None, **changes}
        return save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            kind="inverter",
            title="Fault",
            notes="",
            starts_at=start - timedelta(days=days),
            effect=effect,
            **values,
        )

    panels = save("reduced_capacity", 4, available_dc_mw=80)
    station = save("stations_out", 3, stations_out=[3])
    stop = save("plant_stopped", 1)
    cancelled = save("stations_out", 2, stations_out=[2])
    assert (
        client.post(
            f"{url}{cancelled.pk}/cancel/",
            {"expected_revision": 1},
            content_type="application/json",
        ).status_code
        == 200
    )
    for _ in range(53):
        save("reduced_capacity", 2, available_dc_mw=70, ends_at=start)
    filtered = client.get(url, {"scope": "open_loss"}).json()
    assert [row["id"] for row in filtered["results"]] == [stop.pk, station.pk, panels.pk]
    assert filtered["count"] == 3
    assert filtered["next"] is None
    assert "morning_update" not in filtered
    assert client.get(url, {"scope": "invalid"}).status_code == 400
    assert (
        client.get(url).json()["count"] == client.get(url, {"scope": "all"}).json()["count"] == 57
    )


def test_grid_limit_retries_revisions_and_database_shape() -> None:
    from uuid import uuid4

    from django.db import IntegrityError, transaction

    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(10, 10),
    )
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"
    start = timezone.now() - timedelta(hours=2)
    payload: dict[str, Any] = {
        "kind": "grid",
        "title": "",
        "effect": "grid_limit",
        "starts_at": start.isoformat(),
        "grid_limit_mw": 0,
    }
    for bad in (
        {"grid_limit_mw": None},
        {"grid_limit_mw": -1},
        {"grid_limit_mw": False},
        {"grid_limit_mw": "5 MWp"},
        {"kind": "price"},
        {"effect": "unknown"},
        {"stations_out": [1]},
        {"available_dc_mw": 2},
        {"stations": {"inverter_station_count": 2}},
    ):
        assert client.post(url, payload | bad, content_type="application/json").status_code == 400
    key = str(uuid4())
    for _ in range(2):
        response = client.post(
            url, payload | {"idempotency_key": key}, content_type="application/json"
        )
        assert response.status_code == 201, response.content
        assert response.json()["grid_limit_mw"] == 0
    row = PlantIncident.objects.get(plant=plant)
    assert row.planned is False
    assert (
        client.post(
            url,
            payload | {"grid_limit_mw": 1, "idempotency_key": key},
            content_type="application/json",
        ).status_code
        == 409
    )
    other = make_system(approved=True, label="other-grid")
    client.force_login(other.member)
    assert client.post(url, payload, content_type="application/json").status_code == 403
    client.force_login(system.member)
    for limit in (None, -1, float("inf"), float("nan")):
        with pytest.raises(IntegrityError), transaction.atomic():
            PlantIncident.objects.filter(pk=row.pk).update(grid_limit_mw=limit)
    first = row.revisions.get()
    detail = f"{url}{row.pk}/"
    edit = payload | {"expected_revision": 1, "grid_limit_mw": 2.5}
    assert client.put(detail, edit, content_type="application/json").status_code == 200
    assert client.put(detail, edit, content_type="application/json").status_code == 409
    assert pinned_incidents(plant.pk, [first.pk])[0].grid_limit_mw == 0
    assert select_incidents(plant.pk, start, timezone.now(), timezone.now())[0].grid_limit_mw == 2.5
    assert (
        client.post(
            f"{detail}cancel/", {"expected_revision": 2}, content_type="application/json"
        ).status_code
        == 200
    )
    assert not select_incidents(plant.pk, start, timezone.now(), timezone.now())
