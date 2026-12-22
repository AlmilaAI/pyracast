from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import Client

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.accounts.operations import reassign_workspace_admin
from pyracast.errors import DomainError
from pyracast.forecasts.models import CollectionJob
from pyracast.incidents.detection_state import OutageDetectionScan
from pyracast.metering.models import EpiasCollectionJob
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import (
    EQUAL_BEFORE,
    Add,
    Correct,
    Row,
    assumed_array_for_mounting,
    capacity_rows,
    check_rows,
    covering,
    current_capacity,
    first_difference,
    limit_changes,
)
from pyracast.plants.models import PlantCapacityRow, PlantConfiguration, PlantEvent
from pyracast.regions.models import RegionStatus
from pyracast.trash import trash_region
from tests.support.concurrency import behind_open_transaction
from tests.support.method_issues import weather_transport
from tests.support.plant_capacity import (
    EARLIEST,
    FIRST,
    FUTURE,
    MORNING,
    PLANNED,
    SECOND,
    STEP,
    TODAY,
    CapacitySite,
    make_capacity_site,
    period,
)
from tests.support.plant_capacity import (
    capacity_site as capacity_site,
)
from tests.support.plant_operations import request_run

pytestmark = pytest.mark.django_db(transaction=True)


def add_viewer(site: CapacitySite) -> tuple[User, Client]:
    user = User.objects.create_user("capacity-viewer", email="viewer@example.com")
    Membership.objects.create(user=user, tenant=site.system.tenant, role=WorkspaceRole.VIEWER)
    client = Client()
    client.force_login(user)
    return user, client


TRACKER_PROVENANCE = {
    "axis_azimuth": "assumed",
    "backtrack": "assumed",
    "gamma_pdc": "assumed",
    "gcr": "assumed",
    "max_angle": "assumed",
    "placement": "assumed",
    "thermal_class": "assumed",
}
TRACKER_ARRAY_BASE = {
    "position": 1,
    "dc_share": "1.000000",
    "placement": "ground",
    "mount": "single_axis",
    "tilt": None,
    "azimuth": None,
    "axis_azimuth": 180.0,
    "gcr": 0.45,
    "max_angle": 55.0,
    "backtrack": True,
    "other_description": "",
    "bifacial": None,
    "bifaciality": None,
    "gamma_pdc": -0.0035,
    "thermal_class": "freestanding",
}
NO_STORAGE = {
    "present": None,
    "power_mw": None,
    "energy_mwh": None,
    "coupling": None,
    "charges_from_grid": None,
    "in_licence": None,
    "in_market_unit": None,
}
NO_OTHER_GENERATION = {
    "present": None,
    "kind": "",
    "power_mw": None,
    "in_licence": None,
    "in_market_unit": None,
}
TRACKER_ROW_LAYOUT = {
    "inverter_capacity_mw": None,
    "arrays": [TRACKER_ARRAY_BASE | {"field_sources": TRACKER_PROVENANCE}],
    "stations": [],
    "storage": NO_STORAGE,
    "other_generation": NO_OTHER_GENERATION,
    "field_sources": {},
}
TRACKER_EVENT_LAYOUT = {
    "inverter_capacity_mw": None,
    "arrays": [TRACKER_ARRAY_BASE | {"provenance": TRACKER_PROVENANCE}],
    "stations": [],
    "storage": NO_STORAGE,
    "other_generation": NO_OTHER_GENERATION,
    "provenance": {},
}


def shown_row(values: dict[str, Any], *, entry: int, state: str) -> dict[str, Any]:
    return values | TRACKER_ROW_LAYOUT | {"entry": entry, "state": state}


def event_row(values: dict[str, Any]) -> dict[str, Any]:
    return values | TRACKER_EVENT_LAYOUT


def test_capacity_save_updates_the_list_without_recollecting_data(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    assert site.plant.current_configuration_id is not None
    scan, _ = OutageDetectionScan.objects.update_or_create(
        plant=site.plant,
        defaults={
            "configuration_id": site.plant.current_configuration_id,
            "next_scan_at": MORNING,
            "processed_through": TODAY - timedelta(days=1),
            "checkpoint": {"window": "held"},
        },
    )
    run = request_run(site.system, site.plant)
    counts = (
        PlantConfiguration.objects.count(),
        EpiasCollectionJob.objects.count(),
        CollectionJob.objects.count(),
    )
    sent = weather_transport(monkeypatch)
    response = site.save("add", **FUTURE)
    assert response.status_code == 200, response.content
    shown = response.json()["capacity"]
    assert shown == {
        "revision": 2,
        "rows": [
            shown_row(FUTURE, entry=3, state="planned"),
            shown_row(SECOND, entry=2, state="current"),
            shown_row(FIRST, entry=1, state="past"),
        ],
    }
    event = PlantEvent.objects.get(plant=site.plant, action="capacity_changed")
    assert event.actor_id == site.system.member.pk
    assert event.details == {
        "revision": 2,
        "operation": "add",
        "before": [event_row(FIRST), event_row(SECOND)],
        "after": [event_row(FIRST), event_row(SECOND), event_row(FUTURE)],
    }
    assert counts == (
        PlantConfiguration.objects.count(),
        EpiasCollectionJob.objects.count(),
        CollectionJob.objects.count(),
    )
    assert sent == []
    latest = OutageDetectionScan.objects.get(pk=scan.pk)
    assert (latest.configuration_id, latest.checkpoint, latest.processed_through) == (
        scan.configuration_id,
        scan.checkpoint,
        scan.processed_through,
    )
    run.refresh_from_db()
    assert run.status == "superseded"
    completion = PlantEvent.objects.get(plant=site.plant, action="calibration_completed")
    assert completion.details["reason"] == "capacity_changed"
    _, viewer = add_viewer(site)
    assert viewer.get(site.plants_url).json()["results"][0]["capacity"] == shown
    assert viewer.get(f"{site.tenant_url}sites/").json()["results"][0]["plant"]["capacity"] == shown


def test_capacity_writes_require_the_workspace_administrator(capacity_site: CapacitySite) -> None:
    site = capacity_site
    _, viewer = add_viewer(site)
    response = viewer.post(
        f"{site.plant_url}capacity/",
        {"operation": "add", "revision": 1, **FUTURE},
        content_type="application/json",
    )
    assert response.status_code == 403, response.content
    assert response.json()["code"] == "workspace_admin_required"


STATION_COUNT_ERROR = "Enter a whole number from 1 to 100."


def test_the_workspace_administrator_records_the_station_count_of_a_capacity_row(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    response = site.save("correct", entry=2, **(SECOND | {"inverter_station_count": 28}))
    assert response.status_code == 200, response.content
    shown = response.json()["capacity"]
    assert shown["revision"] == 2
    assert [(row["entry"], row["inverter_station_count"]) for row in shown["rows"]] == [
        (2, 28),
        (1, None),
    ]
    assert [
        row.inverter_station_count for row in capacity_rows(current_capacity(site.plant.pk))
    ] == [
        None,
        28,
    ]
    event = PlantEvent.objects.get(plant=site.plant, action="capacity_changed")
    assert [row.get("inverter_station_count") for row in event.details["after"]] == [None, 28]
    _, viewer = add_viewer(site)
    assert viewer.get(site.plants_url).json()["results"][0]["capacity"] == shown


@pytest.mark.parametrize("count", [0, -1, 2.5, 101, "text", True])
def test_a_station_count_is_a_whole_number_from_1_to_100(
    capacity_site: CapacitySite, count: object
) -> None:
    response = capacity_site.save(
        "correct", entry=2, **(SECOND | {"inverter_station_count": count})
    )
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {"inverter_station_count": STATION_COUNT_ERROR}
    assert not PlantEvent.objects.filter(plant=capacity_site.plant, action="capacity_changed")


def test_a_correction_keeps_or_clears_the_station_count_only_when_it_says_so(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    counted = SECOND | {"inverter_station_count": 28}
    assert site.save("correct", entry=2, **counted).status_code == 200
    silent = {key: value for key, value in counted.items() if key != "inverter_station_count"}
    refused = site.save("correct", revision=2, entry=2, **(silent | {"export_limit_mw": 96}))
    assert refused.status_code == 400, refused.content
    assert refused.json()["fields"].keys() == {"inverter_station_count"}
    kept = site.save("correct", revision=2, entry=2, **(counted | {"export_limit_mw": 96}))
    assert kept.status_code == 200, kept.content
    cleared = site.save("correct", revision=3, entry=2, **(SECOND | {"export_limit_mw": 96}))
    assert cleared.status_code == 200, cleared.content
    tracker_arrays = (assumed_array_for_mounting("tracking"),)
    assert [row.values for row in capacity_rows(current_capacity(site.plant.pk))] == [
        Row(1, EARLIEST, 93.01, 121.08, None, arrays=tracker_arrays).values,
        Row(2, STEP, 96, 130.48, None, arrays=tracker_arrays).values,
    ]
    events = PlantEvent.objects.filter(plant=site.plant, action="capacity_changed")
    assert [
        event.details["after"][1]["inverter_station_count"] for event in events.order_by("pk")
    ] == [
        28,
        28,
        None,
    ]


def test_a_row_that_repeats_the_station_count_before_it_is_refused(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    assert (
        site.save("correct", entry=2, **(SECOND | {"inverter_station_count": 28})).status_code
        == 200
    )
    repeated = SECOND | {"first_day": "2026-06-01", "inverter_station_count": 28}
    response = site.save("add", revision=2, **repeated)
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {"export_limit_mw": str(EQUAL_BEFORE)}


@pytest.mark.parametrize("count", [0, 101])
def test_the_database_refuses_a_station_count_outside_1_to_100(
    capacity_site: CapacitySite, count: int
) -> None:
    row = PlantCapacityRow.objects.get(capacity=current_capacity(capacity_site.plant.pk), entry=2)
    with pytest.raises(IntegrityError), transaction.atomic():
        PlantCapacityRow.objects.create(
            capacity=row.capacity,
            entry=3,
            first_day=date(2026, 6, 1),
            export_limit_mw=100,
            dc_capacity_mw=130.48,
            inverter_station_count=count,
        )


@pytest.mark.parametrize("count", [0, 101, True])
def test_a_capacity_save_refuses_a_station_count_outside_1_to_100_before_storing_it(
    capacity_site: CapacitySite, count: int
) -> None:
    site = capacity_site
    with pytest.raises(DomainError) as refused:
        save_capacity(
            Member(site.system.member),
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            1,
            Correct(Row(2, STEP, 100, 130.48, count)),
        )
    assert refused.value.field == "inverter_station_count"
    assert not PlantEvent.objects.filter(plant=site.plant, action="capacity_changed")


def test_only_the_workspace_administrator_of_the_plant_sets_its_station_count(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    body = {"operation": "correct", "revision": 1, "entry": 2, **SECOND}
    body["inverter_station_count"] = 28
    _, viewer = add_viewer(site)
    response = viewer.post(f"{site.plant_url}capacity/", body, content_type="application/json")
    assert response.status_code == 403, response.content
    assert response.json()["code"] == "workspace_admin_required"
    other = Tenant.objects.create(name="Other")
    outsider = User.objects.create_user("capacity-outsider", email="outsider@example.com")
    Membership.objects.create(user=outsider, tenant=other, role=WorkspaceRole.ADMIN)
    client = Client()
    client.force_login(outsider)
    foreign = (
        f"/api/tenants/{other.pk}/regions/{site.system.region.pk}/plants/{site.plant.pk}/capacity/"
    )
    assert client.post(foreign, body, content_type="application/json").status_code == 404
    assert not PlantEvent.objects.filter(plant=site.plant, action="capacity_changed")


def test_suspended_plants_refuse_capacity_edits(capacity_site: CapacitySite) -> None:
    site = capacity_site
    site.system.region.status = RegionStatus.SUSPENDED
    site.system.region.save(update_fields=("status",))
    response = site.save("add", **FUTURE)
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "plant_edit_blocked"
    assert response.json()["message"] == (
        "Pyracast suspended this plant, so its technical details cannot be changed."
    )


def test_trashed_plants_have_no_capacity_write_route(capacity_site: CapacitySite) -> None:
    site = capacity_site
    trash_region(Member(site.system.member), site.system.tenant.pk, site.system.region.pk)
    assert site.save("add", **FUTURE).status_code == 404


@pytest.mark.parametrize(
    ("day", "field", "message", "entry"),
    [
        (date(2026, 3, 8), "first_day", "There is already a change on this day.", 2),
        (
            date(2026, 6, 1),
            "export_limit_mw",
            "The values are the same as the period before. Change a value.",
            None,
        ),
        (
            date(2026, 2, 1),
            "export_limit_mw",
            "The values are the same as the period after. Change a value.",
            None,
        ),
    ],
)
def test_a_new_row_must_change_capacity_on_a_distinct_day(
    capacity_site: CapacitySite, day: date, field: str, message: str, entry: int | None
) -> None:
    response = capacity_site.save("add", **period(day, 100, 130.48))
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {field: message}
    if entry is not None:
        assert response.json()["entry"] == entry


@pytest.mark.parametrize("field", ["dc_capacity_mw", "export_limit_mw"])
@pytest.mark.parametrize("value", [0, -1, None])
def test_capacity_rows_require_two_positive_values(
    capacity_site: CapacitySite, field: str, value: int | None
) -> None:
    values = FUTURE.copy()
    if value is None:
        del values[field]
    else:
        values[field] = value
    response = capacity_site.save("add", **values)
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {field: "Enter a value above 0."}


def test_only_row_cannot_be_moved_past_today(monkeypatch: pytest.MonkeyPatch) -> None:
    site = make_capacity_site(monkeypatch, [FIRST])
    response = site.save("correct", entry=1, **period(TODAY + timedelta(days=1), 93.01, 121.08))
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {"first_day": "Choose today or an earlier day."}


def test_earliest_row_can_move_if_another_row_is_already_in_force(
    capacity_site: CapacitySite,
) -> None:
    future = period(TODAY + timedelta(days=1), 93.01, 121.08)
    response = capacity_site.save("correct", entry=1, **future)
    assert response.status_code == 200, response.content
    assert response.json()["capacity"]["rows"] == [
        shown_row(future, entry=1, state="planned"),
        shown_row(SECOND, entry=2, state="current"),
    ]


@pytest.mark.parametrize("planned", [False, True])
def test_deleting_a_row_requires_current_values_to_remain(
    monkeypatch: pytest.MonkeyPatch, planned: bool
) -> None:
    site = make_capacity_site(monkeypatch, [FIRST, FUTURE] if planned else [FIRST])
    response = site.save("delete", entry=1)
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {
        "entry": "This change cannot be deleted because no current values would remain."
    }


def test_a_change_can_be_planned_years_ahead(capacity_site: CapacitySite) -> None:
    response = capacity_site.save("add", **period(date(2031, 6, 1), 100, 140))
    assert response.status_code == 200, response.content
    assert response.json()["capacity"]["rows"][0]["state"] == "planned"


def test_deleting_between_equal_rows_keeps_only_the_earlier_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    third = period(date(2026, 6, 1), 93.01, 121.08)
    site = make_capacity_site(monkeypatch, [FIRST, SECOND, third])
    response = site.save("delete", entry=2)
    assert response.status_code == 200, response.content
    assert response.json()["capacity"] == {
        "revision": 2,
        "rows": [shown_row(FIRST, entry=1, state="current")],
    }
    event = PlantEvent.objects.get(plant=site.plant, action="capacity_changed")
    assert event.details == {
        "revision": 2,
        "operation": "delete",
        "before": [event_row(FIRST), event_row(SECOND), event_row(third)],
        "after": [event_row(FIRST)],
    }


ONE = period(date(2025, 11, 4), 40, 52)
TWO = period(date(2026, 2, 16), 45, 58)
THREE = period(date(2026, 6, 1), 48, 62)
MERGING = period(date(2026, 6, 1), 40, 52)
LATER = period(date(2027, 2, 1), 50, 66)


def other_writer(site: CapacitySite) -> Client:
    client = Client()
    client.force_login(site.system.member)
    return client


def post_capacity(client: Client, site: CapacitySite, operation: str, **values: Any) -> Any:
    return client.post(
        f"{site.plant_url}capacity/",
        {"operation": operation, "revision": 1, **values},
        content_type="application/json",
    )


def assert_refused_for(stale: Any, changed: Any) -> None:
    assert stale.status_code == 409, stale.content
    assert stale.json().keys() == {"code", "message", "current"}
    assert stale.json()["code"] == "capacity_entry_changed"
    assert stale.json()["current"] == changed.json()
    assert stale.json()["current"]["capacity"]["revision"] == 2


@pytest.mark.parametrize(
    ("operation", "values"),
    [
        pytest.param("correct", {"entry": 1, **(ONE | {"dc_capacity_mw": 53})}, id="before"),
        pytest.param("correct", {"entry": 1, **period(date(2025, 11, 5), 40, 52)}, id="before-day"),
        pytest.param("correct", {"entry": 3, **(THREE | {"dc_capacity_mw": 63})}, id="after"),
        pytest.param("correct", {"entry": 3, **period(date(2026, 6, 2), 48, 62)}, id="after-day"),
        pytest.param("delete", {"entry": 1}, id="before-deleted"),
        pytest.param("delete", {"entry": 3}, id="after-deleted"),
        pytest.param("add", period(date(2026, 1, 1), 42, 54), id="added-before"),
        pytest.param("add", period(date(2026, 4, 1), 46, 60), id="added-after"),
    ],
)
def test_a_delete_is_refused_when_a_neighbour_changed_since_its_confirmation(
    monkeypatch: pytest.MonkeyPatch, operation: str, values: dict[str, Any]
) -> None:
    site = make_capacity_site(monkeypatch, [ONE, TWO, THREE])
    changed = post_capacity(other_writer(site), site, operation, **values)
    assert changed.status_code == 200, changed.content
    assert_refused_for(site.save("delete", entry=2), changed)
    assert PlantEvent.objects.filter(plant=site.plant, action="capacity_changed").count() == 1


@pytest.mark.parametrize(
    "corrected", [ONE | {"entry": 1}, MERGING | {"entry": 3}], ids=["before", "after"]
)
def test_a_delete_that_merges_is_refused_when_a_merged_neighbour_changed(
    monkeypatch: pytest.MonkeyPatch, corrected: dict[str, Any]
) -> None:
    site = make_capacity_site(monkeypatch, [ONE, TWO, MERGING])
    changed = site.save("correct", **(corrected | {"dc_capacity_mw": 53}))
    assert changed.status_code == 200, changed.content
    assert_refused_for(site.save("delete", entry=2), changed)


@pytest.mark.parametrize(
    ("third", "kept"),
    [(MERGING, []), (THREE, [THREE | {"entry": 3, "state": "current"}])],
    ids=["merged", "separate"],
)
def test_a_delete_holds_while_only_rows_beyond_its_neighbours_changed(
    monkeypatch: pytest.MonkeyPatch, third: dict[str, Any], kept: list[dict[str, Any]]
) -> None:
    site = make_capacity_site(monkeypatch, [ONE, TWO, third, LATER])
    planned = LATER | {"dc_capacity_mw": 67}
    assert site.save("correct", entry=4, **planned).status_code == 200
    response = site.save("delete", entry=2)
    assert response.status_code == 200, response.content
    first = shown_row(ONE, entry=1, state="past" if kept else "current")
    assert response.json()["capacity"] == {
        "revision": 3,
        "rows": [
            shown_row(planned, entry=4, state="planned"),
            *(row | TRACKER_ROW_LAYOUT for row in kept),
            first,
        ],
    }


def test_a_repeated_delete_after_a_merge_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    site = make_capacity_site(monkeypatch, [ONE, TWO, MERGING])
    first = site.save("delete", entry=2)
    assert first.status_code == 200, first.content
    repeated = site.save("delete", entry=2)
    assert repeated.status_code == 200, repeated.content
    assert repeated.json() == first.json()
    assert PlantEvent.objects.filter(plant=site.plant, action="capacity_changed").count() == 1


CORRECTED_PANELS = 64


def correct_end_site(monkeypatch: pytest.MonkeyPatch, entry: int) -> tuple[CapacitySite, Any]:
    rows = [ONE, TWO, THREE]
    site = make_capacity_site(monkeypatch, rows)
    changed = site.save(
        "correct", entry=entry, **(rows[entry - 1] | {"dc_capacity_mw": CORRECTED_PANELS})
    )
    assert changed.status_code == 200, changed.content
    return site, changed


@pytest.mark.parametrize(
    ("deleted", "corrected", "kept"),
    [
        (1, 3, [THREE | {"entry": 3, "state": "current"}, TWO | {"entry": 2, "state": "past"}]),
        (3, 1, [TWO | {"entry": 2, "state": "current"}, ONE | {"entry": 1, "state": "past"}]),
    ],
    ids=["first-row", "last-row"],
)
def test_deleting_an_end_row_holds_while_the_far_row_changed(
    monkeypatch: pytest.MonkeyPatch, deleted: int, corrected: int, kept: list[dict[str, Any]]
) -> None:
    site, _ = correct_end_site(monkeypatch, corrected)
    response = site.save("delete", entry=deleted)
    assert response.status_code == 200, response.content
    assert response.json()["capacity"]["rows"] == [
        (row | {"dc_capacity_mw": CORRECTED_PANELS} if row["entry"] == corrected else row)
        | TRACKER_ROW_LAYOUT
        for row in kept
    ]


@pytest.mark.parametrize("deleted", [1, 3], ids=["first-row", "last-row"])
def test_deleting_an_end_row_is_refused_when_its_one_neighbour_changed(
    monkeypatch: pytest.MonkeyPatch, deleted: int
) -> None:
    site, changed = correct_end_site(monkeypatch, 2)
    assert_refused_for(site.save("delete", entry=deleted), changed)


def test_a_delete_of_the_last_row_is_refused_after_a_row_was_added_behind_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [ONE, TWO, THREE])
    changed = site.save("add", **period(PLANNED, 45, 58))
    assert changed.status_code == 200, changed.content
    assert_refused_for(site.save("delete", entry=3), changed)


@pytest.mark.parametrize("delete_first", [False, True])
def test_a_delete_and_a_neighbour_correction_racing_never_store_an_unconfirmed_list(
    monkeypatch: pytest.MonkeyPatch, delete_first: bool
) -> None:
    site = make_capacity_site(monkeypatch, [ONE, TWO, MERGING])
    other = other_writer(site)

    def delete() -> Any:
        return site.save("delete", entry=2)

    def correct() -> Any:
        return post_capacity(other, site, "correct", entry=3, **(MERGING | {"dc_capacity_mw": 53}))

    first, second = behind_open_transaction(
        *((delete, correct) if delete_first else (correct, delete))
    )
    assert first.status_code == 200, first.content
    assert_refused_for(second, first)
    assert (
        site.client.get(site.plants_url).json()["results"][0]["capacity"]
        == first.json()["capacity"]
    )


def test_a_correction_moved_past_a_neighbour_keeps_that_neighbours_own_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [ONE, TWO, THREE])
    neighbour = THREE | {"dc_capacity_mw": 63}
    assert site.save("correct", entry=3, **neighbour).status_code == 200
    moved = period(date(2026, 7, 1), 45, 58)
    response = site.save("correct", entry=2, **moved)
    assert response.status_code == 200, response.content
    assert response.json()["capacity"]["rows"] == [
        shown_row(moved, entry=2, state="current"),
        shown_row(neighbour, entry=3, state="past"),
        shown_row(ONE, entry=1, state="past"),
    ]


JANUARY = period(date(2026, 1, 10), 10, 10)
MARCH = period(date(2026, 3, 20), 20, 20)
JUNE = period(date(2026, 6, 30), 30, 30)
JULY = date(2026, 7, 30).isoformat()


def test_a_correction_moved_away_from_rows_changed_to_equal_values_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [JANUARY, MARCH, JUNE])
    changed = post_capacity(
        other_writer(site), site, "correct", entry=3, **(JANUARY | {"first_day": JUNE["first_day"]})
    )
    assert changed.status_code == 200, changed.content
    assert_refused_for(site.save("correct", entry=2, **(MARCH | {"first_day": JULY})), changed)
    assert PlantEvent.objects.filter(plant=site.plant, action="capacity_changed").count() == 1


def test_a_correction_moved_away_from_rows_shown_with_equal_values_stays_a_field_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [JANUARY, MARCH, JANUARY | {"first_day": "2026-06-30"}])
    response = site.save("correct", entry=2, **(MARCH | {"first_day": JULY}))
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {
        "export_limit_mw": "The values are the same as the period before. Change a value."
    }


@pytest.mark.parametrize(
    ("entry", "first_day"),
    [(1, "2026-01-11"), (3, "2026-07-01")],
    ids=["row-before", "row-after"],
)
def test_a_correction_joining_rows_shown_equal_stays_a_field_error_after_a_neighbours_day_moved(
    monkeypatch: pytest.MonkeyPatch, entry: int, first_day: str
) -> None:
    rows = [JANUARY, MARCH, JANUARY | {"first_day": JUNE["first_day"]}]
    site = make_capacity_site(monkeypatch, rows)
    moved = post_capacity(
        other_writer(site),
        site,
        "correct",
        entry=entry,
        **(rows[entry - 1] | {"first_day": first_day}),
    )
    assert moved.status_code == 200, moved.content
    response = site.save("correct", entry=2, **(MARCH | {"first_day": JULY}))
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {
        "export_limit_mw": "The values are the same as the period before. Change a value."
    }
    assert PlantEvent.objects.filter(plant=site.plant, action="capacity_changed").count() == 1


@pytest.mark.parametrize("stale", [False, True], ids=["shown", "after-other-writer"])
@pytest.mark.parametrize("taken", [1, 3], ids=["day-before", "day-after"])
def test_a_correction_onto_a_taken_neighbour_day_is_a_field_error_naming_that_entry(
    monkeypatch: pytest.MonkeyPatch, taken: int, stale: bool
) -> None:
    rows = [JANUARY, MARCH, JUNE]
    site = make_capacity_site(monkeypatch, rows)
    if stale:
        other = rows[3 - taken]
        changed = post_capacity(
            other_writer(site),
            site,
            "correct",
            entry=4 - taken,
            **(rows[taken - 1] | {"first_day": other["first_day"]}),
        )
        assert changed.status_code == 200, changed.content
    response = site.save(
        "correct", entry=2, **(MARCH | {"first_day": rows[taken - 1]["first_day"]})
    )
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {"first_day": "There is already a change on this day."}
    assert response.json()["entry"] == taken
    events = PlantEvent.objects.filter(plant=site.plant, action="capacity_changed")
    assert events.count() == int(stale)


def test_an_add_beside_a_neighbour_changed_to_its_values_is_refused_not_merged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [ONE, TWO, THREE])
    assert (
        site.save(
            "correct", entry=2, **(TWO | {"export_limit_mw": 46, "dc_capacity_mw": 60})
        ).status_code
        == 200
    )
    response = site.save("add", **period(date(2026, 4, 1), 46, 60))
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {
        "export_limit_mw": "The values are the same as the period before. Change a value."
    }
    assert PlantEvent.objects.filter(plant=site.plant, action="capacity_changed").count() == 1


def test_concurrent_saves_keep_edits_to_different_capacity_rows(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    other = Client()
    other.force_login(site.system.member)
    corrected = SECOND | {"dc_capacity_mw": 131}
    first, second = behind_open_transaction(
        lambda: site.save("correct", entry=2, **corrected),
        lambda: other.post(
            f"{site.plant_url}capacity/",
            {"operation": "add", "revision": 1, **FUTURE},
            content_type="application/json",
        ),
    )
    assert first.status_code == second.status_code == 200, (first.content, second.content)
    assert second.json()["capacity"] == {
        "revision": 3,
        "rows": [
            shown_row(FUTURE, entry=3, state="planned"),
            shown_row(corrected, entry=2, state="current"),
            shown_row(FIRST, entry=1, state="past"),
        ],
    }


@pytest.mark.parametrize(
    ("corrected", "typed"),
    [
        ({"dc_capacity_mw": 131}, {"export_limit_mw": 90}),
        ({"export_limit_mw": 95}, {"dc_capacity_mw": 140}),
        ({"inverter_station_count": 28}, {"export_limit_mw": 90}),
    ],
    ids=["panel-power", "export-limit", "station-count"],
)
def test_an_add_from_a_form_opened_earlier_does_not_undo_a_correction(
    capacity_site: CapacitySite, corrected: dict[str, Any], typed: dict[str, Any]
) -> None:
    site = capacity_site
    opened = SECOND | {"first_day": FUTURE["first_day"]}
    first = site.save("correct", entry=2, **(SECOND | corrected))
    assert first.status_code == 200, first.content

    added = site.save("add", **(opened | typed))

    if added.status_code == 409:
        assert added.json()["code"] == "capacity_entry_changed"
        return
    assert added.status_code == 200, added.content
    planned = next(row for row in added.json()["capacity"]["rows"] if row["entry"] == 3)
    assert {name: planned[name] for name in corrected} == corrected


def test_an_add_that_waits_for_a_correction_takes_the_corrected_value(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    other = replace(site, client=Client())
    other.client.force_login(site.system.member)
    opened = SECOND | {"first_day": FUTURE["first_day"], "export_limit_mw": 90}

    corrected, added = behind_open_transaction(
        lambda: site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131})),
        lambda: other.save("add", **opened),
        expect_waiter="blocks",
    )

    assert corrected.status_code == added.status_code == 200, added.content
    planned = next(row for row in added.json()["capacity"]["rows"] if row["entry"] == 3)
    assert (planned["dc_capacity_mw"], planned["export_limit_mw"]) == (131, 90)


def test_a_capacity_change_the_details_form_does_not_show_leaves_it_current(
    capacity_site: CapacitySite,
) -> None:
    before = capacity_site.plant.parameters_revision
    assert capacity_site.save("add", **FUTURE).status_code == 200
    capacity_site.plant.refresh_from_db()
    assert capacity_site.plant.parameters_revision == before


def test_a_stale_same_row_edit_conflicts_after_administrator_transfer(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    user, other = add_viewer(site)
    correction = SECOND | {"dc_capacity_mw": 131}
    first = site.save("correct", entry=2, **correction)
    assert first.status_code == 200, first.content
    reassign_workspace_admin(
        site.system.admin, site.system.tenant.pk, user.pk, expected_admin_id=site.system.member.pk
    )
    retry = other.post(
        f"{site.plant_url}capacity/",
        {"operation": "correct", "revision": 1, "entry": 2, **correction},
        content_type="application/json",
    )
    assert retry.status_code == 200, retry.content
    assert retry.json() == first.json()
    stale = other.post(
        f"{site.plant_url}capacity/",
        {
            "operation": "correct",
            "revision": 1,
            "entry": 2,
            **(correction | {"dc_capacity_mw": 132}),
        },
        content_type="application/json",
    )
    assert stale.status_code == 409, stale.content
    assert stale.json().keys() == {"code", "message", "current"}
    assert stale.json()["code"] == "capacity_entry_changed"
    assert stale.json()["current"] == first.json()
    assert PlantEvent.objects.filter(plant=site.plant, action="capacity_changed").count() == 1


def test_concurrent_adds_cannot_save_two_rows_for_the_same_day(capacity_site: CapacitySite) -> None:
    site = capacity_site
    other = Client()
    other.force_login(site.system.member)
    alternate = FUTURE | {"dc_capacity_mw": 145}
    first, second = behind_open_transaction(
        lambda: site.save("add", **FUTURE),
        lambda: other.post(
            f"{site.plant_url}capacity/",
            {"operation": "add", "revision": 1, **alternate},
            content_type="application/json",
        ),
    )
    assert first.status_code == 200, first.content
    assert second.status_code == 400, second.content
    assert second.json()["entry"] == 3
    assert PlantEvent.objects.filter(plant=site.plant, action="capacity_changed").count() == 1
    assert (
        site.client.get(site.plants_url).json()["results"][0]["capacity"]
        == first.json()["capacity"]
    )


def test_an_add_for_a_day_just_taken_is_not_confirmed_with_other_values(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    taken = FUTURE | {"export_limit_mw": 90}
    assert site.save("add", **taken).status_code == 200
    refused = site.save("add", **(taken | {"dc_capacity_mw": SECOND["dc_capacity_mw"]}))
    assert refused.status_code == 400, refused.content
    assert refused.json()["entry"] == 3


@pytest.mark.parametrize(
    ("model_name", "scope", "updates"),
    [
        ("PlantCapacity", "plant_id", {"revision": 99}),
        ("PlantCapacityRow", "capacity__plant_id", {"dc_capacity_mw": 1}),
    ],
)
def test_recorded_capacity_revisions_and_rows_are_immutable(
    capacity_site: CapacitySite, model_name: str, scope: str, updates: dict[str, Any]
) -> None:
    model = apps.get_model("plants", model_name)
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        model._default_manager.filter(**{scope: capacity_site.plant.pk}).update(**updates)


def test_a_repeated_add_after_its_success_changes_nothing(capacity_site: CapacitySite) -> None:
    first = capacity_site.save("add", **FUTURE)
    assert first.status_code == 200, first.content
    repeated = capacity_site.save("add", **FUTURE)
    assert repeated.status_code == 200, repeated.content
    assert repeated.json() == first.json()
    assert (
        PlantEvent.objects.filter(plant=capacity_site.plant, action="capacity_changed").count() == 1
    )


def test_deleting_the_last_planned_row_keeps_the_rows_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [FIRST, SECOND, FUTURE])
    response = site.save("delete", entry=3)
    assert response.status_code == 200, response.content
    assert response.json()["capacity"] == {
        "revision": 2,
        "rows": [
            shown_row(SECOND, entry=2, state="current"),
            shown_row(FIRST, entry=1, state="past"),
        ],
    }


@pytest.mark.parametrize(
    ("operation", "values", "field"),
    [
        ("correct", {"revision": 1, "entry": 9, **FUTURE}, "entry"),
        ("add", {"revision": 2, **FUTURE}, "revision"),
    ],
)
def test_an_unknown_entry_or_revision_is_refused_on_its_field(
    capacity_site: CapacitySite, operation: str, values: dict[str, Any], field: str
) -> None:
    response = capacity_site.client.post(
        f"{capacity_site.plant_url}capacity/",
        {"operation": operation, **values},
        content_type="application/json",
    )
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "invalid_request"
    assert response.json()["fields"].keys() == {field}
    assert not PlantEvent.objects.filter(plant=capacity_site.plant, action="capacity_changed")


@pytest.mark.parametrize(
    "values", [FUTURE, {"inverter_station_count": 28}], ids=["row", "station-count"]
)
def test_a_delete_carrying_values_is_refused(
    capacity_site: CapacitySite, values: dict[str, Any]
) -> None:
    response = capacity_site.save("delete", entry=2, **values)
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "invalid_request"
    assert not PlantEvent.objects.filter(plant=capacity_site.plant, action="capacity_changed")


def test_the_platform_administrator_cannot_correct_a_capacity_row(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    platform = User.objects.create_superuser(username="platform", email="platform@example.com")
    with pytest.raises(DomainError) as refused:
        save_capacity(
            Platform(platform),
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            1,
            Correct(Row(1, EARLIEST, 93.01, 121.08 + 1)),
        )
    assert refused.value.code == "invalid_request"
    assert not PlantEvent.objects.filter(plant=site.plant, action="capacity_changed")


def test_the_first_difference_of_equal_lists_is_none() -> None:
    rows = (Row(1, EARLIEST, 93.01, 121.08), Row(2, STEP, 100, 130.48))
    assert first_difference(rows, rows) is None
    assert first_difference(rows, rows[:1]) == STEP


def test_the_dated_limits_keep_the_first_row_of_each_run_of_equal_limits() -> None:
    rows = (
        Row(1, EARLIEST, 93.01, 121.08),
        Row(2, STEP, 93.01, 121.08),
        Row(3, TODAY, 100, 130.48),
        Row(4, PLANNED, 93.01, 121.08),
    )
    assert limit_changes(rows) == (rows[0], rows[2], rows[3])
    assert limit_changes(()) == ()


def test_a_day_before_the_earliest_row_is_not_covered() -> None:
    rows = (Row(1, STEP, 100, 130.48),)
    assert covering(rows, STEP) == rows[0]
    with pytest.raises(ValueError, match="starts after 2026-03-07"):
        covering(rows, STEP - timedelta(days=1))


def test_workspace_admin_cannot_clear_or_zero_positive_export_limit(
    capacity_site: CapacitySite,
) -> None:
    from django.urls import reverse

    from tests.support.api import verified_admin

    site = capacity_site
    before_revisions = site.plant.capacity_revisions.count()
    # Clearing (None) or zeroing (0) a positive export limit via correct or add is refused.
    for bad_limit in (None, 0, 0.0):
        corr = site.save(
            "correct",
            entry=2,
            first_day=SECOND["first_day"],
            dc_capacity_mw=SECOND["dc_capacity_mw"],
            export_limit_mw=bad_limit,
            inverter_station_count=None,
        )
        assert corr.status_code == 400, corr.content
        assert corr.json()["fields"] == {"export_limit_mw": "Enter a value above 0."}

        added = site.save(
            "add",
            first_day=FUTURE["first_day"],
            dc_capacity_mw=FUTURE["dc_capacity_mw"],
            export_limit_mw=bad_limit,
        )
        assert added.status_code == 400, added.content
        assert added.json()["fields"] == {"export_limit_mw": "Enter a value above 0."}
    assert site.plant.capacity_revisions.count() == before_revisions

    admin_client, _ = verified_admin()
    layout_url = reverse("admin:workspace_plant_layout", args=(site.system.region.pk, 2))
    tracker_array = {
        "arrays-TOTAL_FORMS": "1",
        "arrays-INITIAL_FORMS": "1",
        "arrays-MIN_NUM_FORMS": "1",
        "arrays-MAX_NUM_FORMS": "100",
        "arrays-0-dc_share": "1",
        "arrays-0-placement": "ground",
        "arrays-0-mount": "fixed",
        "arrays-0-tilt": "30",
        "arrays-0-azimuth": "180",
        "stations-TOTAL_FORMS": "0",
        "stations-INITIAL_FORMS": "0",
        "stations-MIN_NUM_FORMS": "0",
        "stations-MAX_NUM_FORMS": "100",
        "storage_present": "no",
        "other_generation_present": "no",
        "inverter_capacity_mw": "",
        "form_action": "save",
    }

    for mode, kept, switched in (("zero", 0.0, None), ("unknown", None, 0.0)):
        rev = current_capacity(site.plant.pk).revision
        saved = admin_client.post(
            layout_url,
            {
                **tracker_array,
                "expected_revision": str(rev),
                "export_limit_mode": mode,
                "export_limit_mw": "",
            },
        )
        assert saved.status_code == 302, saved.content
        rev = current_capacity(site.plant.pk).revision

        # Correcting DC preserves the exact unchanged console-set 0 or None limit.
        ok = site.client.post(
            f"{site.plant_url}capacity/",
            {
                "operation": "correct",
                "revision": rev,
                "entry": 2,
                "first_day": SECOND["first_day"],
                "dc_capacity_mw": 132.0 if kept == 0.0 else 133.0,
                "export_limit_mw": kept,
                "inverter_station_count": None,
            },
            content_type="application/json",
        )
        assert ok.status_code == 200, ok.content
        assert ok.json()["capacity"]["rows"][0]["export_limit_mw"] == kept

        # Switching 0 -> None or None -> 0 from the workspace path is refused with 400.
        rev = current_capacity(site.plant.pk).revision
        bad_switch = site.client.post(
            f"{site.plant_url}capacity/",
            {
                "operation": "correct",
                "revision": rev,
                "entry": 2,
                "first_day": SECOND["first_day"],
                "dc_capacity_mw": 134.0,
                "export_limit_mw": switched,
                "inverter_station_count": None,
            },
            content_type="application/json",
        )
        assert bad_switch.status_code == 400, bad_switch.content
        assert bad_switch.json()["fields"] == {"export_limit_mw": "Enter a value above 0."}


def test_customer_capacity_lower_station_count_clears_disagreeing_station_ac_to_not_known(
    capacity_site: CapacitySite,
) -> None:
    from django.urls import reverse

    from tests.support.api import verified_admin

    site = capacity_site
    admin_client, _ = verified_admin()
    layout_url = reverse("admin:workspace_plant_layout", args=(site.system.region.pk, 2))
    saved = admin_client.post(
        layout_url,
        {
            "expected_revision": "1",
            "export_limit_mode": "value",
            "export_limit_mw": str(SECOND["export_limit_mw"]),
            "inverter_capacity_mw": "100",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "1",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "1",
            "arrays-0-placement": "ground",
            "arrays-0-mount": "fixed",
            "arrays-0-tilt": "30",
            "arrays-0-azimuth": "180",
            "stations-TOTAL_FORMS": "3",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "stations-0-number": "1",
            "stations-0-name": "Alpha",
            "stations-0-ac_capacity_mw": "40",
            "stations-0-inverter_make": "SMA",
            "stations-1-number": "2",
            "stations-1-name": "Beta",
            "stations-1-ac_capacity_mw": "35",
            "stations-1-inverter_make": "Huawei",
            "stations-2-number": "3",
            "stations-2-name": "Gamma",
            "stations-2-ac_capacity_mw": "25",
            "stations-2-inverter_make": "Sungrow",
            "form_action": "save",
        },
    )
    assert saved.status_code == 302, saved.content

    rev = current_capacity(site.plant.pk).revision
    lowered = site.client.post(
        f"{site.plant_url}capacity/",
        {
            "operation": "correct",
            "revision": rev,
            "entry": 2,
            "first_day": SECOND["first_day"],
            "dc_capacity_mw": SECOND["dc_capacity_mw"],
            "export_limit_mw": SECOND["export_limit_mw"],
            "inverter_station_count": 2,
        },
        content_type="application/json",
    )
    assert lowered.status_code == 200, lowered.content
    row = next(r for r in lowered.json()["capacity"]["rows"] if r["entry"] == 2)
    assert row["inverter_capacity_mw"] == 100.0
    assert row["inverter_station_count"] == 2
    assert [
        (s["number"], s["name"], s["ac_capacity_mw"], s["inverter_make"]) for s in row["stations"]
    ] == [
        (1, "Alpha", None, "SMA"),
        (2, "Beta", None, "Huawei"),
    ]


def test_a_row_on_the_last_day_a_date_can_hold_is_refused(capacity_site: CapacitySite) -> None:
    [first, *_] = capacity_rows(current_capacity(capacity_site.plant.pk))
    last = replace(first, entry=9, first_day=date.max, dc_capacity_mw=first.dc_capacity_mw + 1)
    with pytest.raises(DomainError) as refused:
        check_rows((first, last), TODAY, EARLIEST)
    assert refused.value.field == "first_day"


def test_save_capacity_resyncs_stations_when_arrays_are_supplied_and_check_rows_uses_stations_field(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    current = current_capacity(site.plant.pk)
    rows = capacity_rows(current)

    save_capacity(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        current.revision,
        Correct(replace(rows[1], inverter_station_count=4)),
    )
    after_correct = capacity_rows(current_capacity(site.plant.pk))
    assert [station.number for station in after_correct[1].stations] == [1, 2, 3, 4]

    rev = current_capacity(site.plant.pk).revision
    save_capacity(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        rev,
        Add(replace(after_correct[1], entry=0, first_day=PLANNED, inverter_station_count=2)),
    )
    after_add = capacity_rows(current_capacity(site.plant.pk))
    assert [station.number for station in after_add[2].stations] == [1, 2]

    mismatched = replace(after_add[0], inverter_station_count=2, stations=())
    with pytest.raises(DomainError) as refused:
        check_rows((mismatched,), TODAY, EARLIEST)
    assert refused.value.field == "stations"
    assert refused.value.message == "Station numbers must match the inverter station count."
