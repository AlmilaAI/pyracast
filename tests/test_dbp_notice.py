from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.change_requests.operations import approve_request, submit_incident
from pyracast.change_requests.queries import outages_proposed_at, request_detail
from pyracast.incidents import api as incidents_api
from pyracast.incidents.dbp_notice import (
    DBP_EFFECTIVE_FROM,
    DBP_PLANT_THRESHOLD_MW,
    dbp_notices_for_list,
)
from pyracast.incidents.models import PlantIncident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection, OfficialScheduleMapping, OfficialScheduleUnit
from pyracast.plants.capacity import (
    Row,
    Values,
    assumed_array_for_mounting,
    record_capacity,
    sync_stations,
)
from pyracast.plants.models import (
    CapacityOrigin,
    LicenceKind,
    MountingType,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantConfiguration,
    PlantRegime,
    PlantRegimeRow,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from tests.support.domain import System, make_system
from tests.support.immutable_rows import replace_rows

pytestmark = pytest.mark.django_db(transaction=True)

IST = ZoneInfo("Europe/Istanbul")
DAY_2027 = datetime(2027, 1, 5, 10, 20, tzinfo=IST)
START_2027 = datetime(2027, 1, 5, 10, 15, tzinfo=IST)


@dataclass
class PlantFixture:
    system: System
    plant: Plant
    client: Client

    def url(self, suffix: str = "") -> str:
        return (
            f"/api/tenants/{self.system.tenant.pk}/regions/{self.system.region.pk}"
            f"/plants/{self.plant.pk}/outages/{suffix}"
        )


def _record_cap(
    fixture: PlantFixture,
    rows: list[Row],
    *,
    recorded_at: datetime = datetime(2026, 1, 1, tzinfo=UTC),
) -> None:
    latest = PlantCapacity.objects.filter(plant=fixture.plant).order_by("-revision").first()
    assert latest is not None
    record_capacity(
        fixture.plant,
        rows,
        actor=fixture.system.member,
        origin=CapacityOrigin.WORKSPACE,
        revision=latest.revision + 1,
        recorded_at=recorded_at,
    )


def _cap_row(
    entry: int,
    first_day: date,
    *,
    dc_mw: float,
    export_limit_mw: float | None,
    inverter_capacity_mw: float | None,
    station_count: int | None = None,
) -> Row:
    return Row(
        entry=entry,
        first_day=first_day,
        export_limit_mw=export_limit_mw,
        dc_capacity_mw=dc_mw,
        inverter_station_count=station_count,
        inverter_capacity_mw=inverter_capacity_mw,
        arrays=(assumed_array_for_mounting(MountingType.FIXED),),
        stations=sync_stations((), station_count, inverter_capacity_mw),
    )


def _make_plant(
    label: str,
    *,
    timezone_name: str = "Europe/Istanbul",
    dc_mw: float = 55.0,
    export_limit_mw: float | None = 40.0,
    inverter_capacity_mw: float | None = 40.0,
    station_count: int | None = None,
    licence_kind: str | None = LicenceKind.LICENSED,
    seller: str = SellerKind.SELF,
    licence_power_mwe: float | None = 40.0,
    first_cap_day: date = date(2025, 1, 1),
) -> PlantFixture:
    system = make_system(approved=True, label=label)
    if timezone_name != system.region.timezone:
        Region.objects.filter(pk=system.region.pk).update(timezone=timezone_name)
        system.region.refresh_from_db()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=date(2025, 1, 1), name=f"Plant {label}"),
        Values(
            export_limit_mw or 40.0,
            dc_mw,
            date(2025, 1, 1),
            mounting_type="fixed",
            inverter_capacity_mw=inverter_capacity_mw or 40.0,
        ),
    )
    client = Client()
    client.force_login(system.member)
    fixture = PlantFixture(system=system, plant=plant, client=client)
    _record_cap(
        fixture,
        [
            _cap_row(
                1,
                first_cap_day,
                dc_mw=dc_mw,
                export_limit_mw=export_limit_mw,
                inverter_capacity_mw=inverter_capacity_mw,
                station_count=station_count,
            )
        ],
    )
    if licence_kind is not None:
        regime = PlantRegime.objects.create(
            plant=plant,
            revision=1,
            recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
            actor=system.member,
            origin=RegimeOrigin.WORKSPACE,
        )
        PlantRegimeRow.objects.create(
            regime=regime,
            plant=plant,
            entry=1,
            first_day=date(2025, 1, 1),
            licence_kind=licence_kind,
            seller=seller,
            licence_power_mwe=licence_power_mwe if licence_kind == LicenceKind.LICENSED else None,
            field_sources={"licence_kind": "declared", "seller": "declared"},
        )
    return fixture


def _create_outage(
    fixture: PlantFixture,
    *,
    kind: str = "inverter",
    effect: str = "plant_stopped",
    starts_at: datetime = START_2027,
    ends_at: datetime | None = None,
    title: str = "Main breaker trip",
    notes: str = "",
    stations_out: list[int] | None = None,
    available_dc_mw: float | None = None,
    grid_limit_mw: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kind": kind,
        "title": title,
        "notes": notes,
        "starts_at": starts_at.isoformat(),
        "ends_at": None if ends_at is None else ends_at.isoformat(),
        "effect": effect,
        "stations_out": stations_out or [],
        "available_dc_mw": available_dc_mw,
        "grid_limit_mw": grid_limit_mw,
    }
    response = fixture.client.post(fixture.url(), payload, content_type="application/json")
    assert response.status_code == 201, response.content
    return cast(dict[str, Any], response.json())


def _list_by_id(fixture: PlantFixture) -> dict[int, dict[str, Any]]:
    response = fixture.client.get(fixture.url())
    assert response.status_code == 200, response.content
    return {row["id"]: row for row in response.json()["results"]}


def _rows(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    def at(value: str | None) -> datetime | None:
        return None if value is None else datetime.fromisoformat(value)

    return [
        (
            at(row["starts_at"]),
            at(row["ends_at"]),
            row["available_mw"],
            row["unavailable_mw"],
        )
        for row in rows
    ]


def _peak(notice: dict[str, Any]) -> float | None:
    known = [row["unavailable_mw"] for row in notice["rows"] if row["unavailable_mw"] is not None]
    return max(known, default=None)


def _notice(fixture: PlantFixture, outage: dict[str, Any]) -> dict[str, Any]:
    return cast(dict[str, Any], _list_by_id(fixture)[outage["id"]]["dbp_notice"])


def _day(day: int, hour: int = 0) -> datetime:
    return datetime(2027, 1, day, hour, tzinfo=IST)


def _six_stations(label: str) -> PlantFixture:
    return _make_plant(
        label,
        dc_mw=72.0,
        export_limit_mw=60.0,
        inverter_capacity_mw=60.0,
        station_count=6,
        licence_power_mwe=60.0,
    )


def test_a_running_fault_with_a_stated_end_is_unplanned_and_a_job_ahead_is_planned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _make_plant("dbp_planned")
    fault = _create_outage(f, starts_at=_day(5, 7), ends_at=_day(5, 20))
    job = _create_outage(f, kind="maintenance", starts_at=_day(6, 10), ends_at=_day(6, 13))

    # The record counts the fault as a plan for the meter; the platform does not.
    assert PlantIncident.objects.get(pk=fault["id"]).planned is True
    assert _notice(f, fault)["planned"] is False
    assert _notice(f, job)["planned"] is True


def test_a_plan_proposed_ahead_stays_planned_when_approved_after_it_began(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = DAY_2027
    monkeypatch.setattr(timezone, "now", lambda: now)
    f = _make_plant("dbp_late_approval")
    proposer = User.objects.create_user(username="dbp_proposer")
    Membership.objects.create(user=proposer, tenant=f.system.tenant)
    tenant, admin = f.system.tenant.pk, Member(f.system.member)
    request = submit_incident(
        Member(proposer),
        tenant,
        f.system.region.pk,
        f.plant.pk,
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "maintenance",
            "title": "Service",
            "notes": "",
            "starts_at": _day(6, 10),
            "ends_at": _day(6, 13),
            "effect": "plant_stopped",
            "stations_out": [],
            "available_dc_mw": None,
        },
    )
    now = _day(6, 11)
    detail = request_detail(admin, tenant, request.pk)
    approve_request(admin, tenant, request.pk, review_fingerprint=detail["review_fingerprint"])

    record = PlantIncident.objects.get(plant=f.plant)
    assert record.created_at > record.starts_at
    assert _list_by_id(f)[record.pk]["dbp_notice"]["planned"] is True


def test_overlapping_losses_are_told_by_time_to_each_of_their_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _six_stations("dbp_by_time")
    stations = _create_outage(
        f, effect="stations_out", starts_at=_day(6), ends_at=_day(9), stations_out=[1, 2, 3]
    )
    stop = _create_outage(f, kind="maintenance", starts_at=_day(7, 10), ends_at=_day(7, 13))

    notice = _notice(f, stations)
    assert notice["overlaps"] is True
    assert _rows(notice["rows"]) == [
        (_day(6), _day(7, 10), 30.0, 30.0),
        (_day(7, 10), _day(7, 13), 0.0, 60.0),
        (_day(7, 13), _day(9), 30.0, 30.0),
    ]
    stopped = _notice(f, stop)
    assert stopped["overlaps"] is True
    assert _rows(stopped["rows"]) == [(_day(7, 10), _day(7, 13), 0.0, 60.0)]

    # A page that lists one of them still counts the other.
    listed = PlantIncident.objects.filter(pk=stations["id"])
    notices = dbp_notices_for_list(
        f.plant, list(listed), now=DAY_2027, proposed_at=outages_proposed_at
    )
    alone = notices[stations["id"]]
    assert [row.unavailable_mw for row in alone.rows] == [30.0, 60.0, 30.0]


def test_the_estimated_end_of_a_running_loss_closes_what_is_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = DAY_2027
    monkeypatch.setattr(timezone, "now", lambda: now)
    f = _six_stations("dbp_estimated_end")
    loss = _create_outage(
        f, effect="stations_out", starts_at=_day(5), ends_at=_day(8), stations_out=[1, 2, 3]
    )
    job = _create_outage(f, kind="maintenance", starts_at=_day(9, 10), ends_at=_day(9, 13))

    notice = _notice(f, loss)
    assert (notice["planned"], notice["overlaps"]) == (False, False)
    assert _rows(notice["rows"]) == [(_day(5), _day(8), 30.0, 30.0)]

    # The day passed and nobody said that it goes on.
    now = _day(8, 9)
    listed = _list_by_id(f)
    assert "dbp_notice" not in listed[loss["id"]]
    assert _peak(listed[job["id"]]["dbp_notice"]) == 60.0


def test_hours_in_which_the_grid_limit_takes_up_a_loss_get_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _make_plant(
        "dbp_headroom",
        dc_mw=100.0,
        export_limit_mw=60.0,
        inverter_capacity_mw=90.0,
        station_count=3,
        licence_power_mwe=60.0,
    )
    loss = _create_outage(
        f, effect="stations_out", starts_at=_day(6), ends_at=_day(8), stations_out=[1]
    )
    _create_outage(f, kind="maintenance", starts_at=_day(7, 10), ends_at=_day(7, 13))

    rows = _notice(f, loss)["rows"]
    assert _rows(rows) == [(_day(7, 10), _day(7, 13), 0.0, 60.0)]


def test_a_loss_just_under_the_threshold_is_not_rounded_up_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _make_plant(
        "dbp_under",
        dc_mw=84.0,
        export_limit_mw=69.99,
        inverter_capacity_mw=69.99,
        station_count=7,
        licence_power_mwe=69.99,
    )
    loss = _create_outage(f, effect="stations_out", starts_at=_day(5), stations_out=[1, 2, 3])
    assert "dbp_notice" not in _list_by_id(f)[loss["id"]]


def test_the_filer_is_the_seller_of_the_time_still_ahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = DAY_2027
    monkeypatch.setattr(timezone, "now", lambda: now)
    f = _make_plant("dbp_seller_change")
    stop = _create_outage(f)
    PlantRegimeRow.objects.create(
        regime=PlantRegime.objects.get(plant=f.plant),
        plant=f.plant,
        entry=2,
        first_day=date(2027, 1, 6),
        licence_kind=LicenceKind.LICENSED,
        seller=SellerKind.AGGREGATOR,
        licence_power_mwe=40.0,
        field_sources={"licence_kind": "declared", "seller": "declared"},
    )
    assert _notice(f, stop)["filer"] == "plant"

    now = _day(7, 9)
    assert _notice(f, stop)["filer"] == "aggregator"


def test_overlapping_partial_losses_with_hours_give_exact_time_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _six_stations("dbp_partial_hours")
    first = _create_outage(
        f,
        kind="maintenance",
        effect="stations_out",
        starts_at=_day(6, 10),
        ends_at=_day(6, 13),
        stations_out=[1, 2, 3],
    )
    second = _create_outage(
        f,
        kind="maintenance",
        effect="stations_out",
        starts_at=_day(6, 11),
        ends_at=_day(6, 15),
        stations_out=[4],
    )

    assert _rows(_notice(f, first)["rows"]) == [
        (_day(6, 10), _day(6, 11), 30.0, 30.0),
        (_day(6, 11), _day(6, 13), 20.0, 40.0),
    ]
    assert _rows(_notice(f, second)["rows"]) == [
        (_day(6, 11), _day(6, 13), 20.0, 40.0),
        (_day(6, 13), _day(6, 15), 50.0, 10.0),
    ]


def test_a_record_cancelled_since_the_page_was_read_gets_no_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _six_stations("dbp_cancelled_since")
    loss = _create_outage(
        f, effect="stations_out", starts_at=_day(6), ends_at=_day(8), stations_out=[1, 2, 3]
    )
    plan = _create_outage(f, kind="maintenance", starts_at=_day(6, 10), ends_at=_day(6, 13))
    page = list(PlantIncident.objects.filter(plant=f.plant))
    cancelled = f.client.post(
        f.url(f"{plan['id']}/cancel/"),
        {"expected_revision": plan["revision"]},
        content_type="application/json",
    )
    assert cancelled.status_code == 200, cancelled.content

    notices = dbp_notices_for_list(f.plant, page, now=DAY_2027, proposed_at=outages_proposed_at)

    assert list(notices) == [loss["id"]]
    assert [row.unavailable_mw for row in notices[loss["id"]].rows] == [30.0]


def test_the_notices_ask_the_database_no_more_for_more_outages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _six_stations("dbp_queries")

    def asked() -> int:
        rows = PlantIncident.objects.filter(plant=f.plant).select_related("declared_configuration")
        listed, plant = list(rows), Plant.objects.select_related("region").get(pk=f.plant.pk)
        with CaptureQueriesContext(connection) as queries:
            notices = dbp_notices_for_list(
                plant, listed, now=DAY_2027, proposed_at=outages_proposed_at
            )
        assert len(notices) == len(listed)
        return len(queries)

    _create_outage(f, starts_at=_day(6, 10), ends_at=_day(6, 11))
    one = asked()
    for hour in range(12, 21):
        _create_outage(
            f,
            kind="maintenance",
            effect="grid_limit",
            grid_limit_mw=25,
            starts_at=_day(6, hour),
            ends_at=_day(6, hour + 1),
        )
    assert asked() == one


def test_writes_omit_dbp_notice_and_list_shows_it_for_open_licensed_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert date(2027, 1, 1) == DBP_EFFECTIVE_FROM
    assert DBP_PLANT_THRESHOLD_MW == 30.0

    now = DAY_2027
    monkeypatch.setattr(timezone, "now", lambda: now)
    f = _make_plant("dbp_main", dc_mw=55.0, export_limit_mw=40.0, inverter_capacity_mw=40.0)
    EpiasConnection.objects.create(
        plant=f.plant,
        provider_plant_id=1,
        eic="40W000005013701Q",
        name="ORNEK GES",
        enabled=True,
    )
    mapping = OfficialScheduleMapping.objects.create(plant=f.plant, starts_on=date(2025, 1, 1))
    OfficialScheduleUnit.objects.create(
        mapping=mapping, organization_id=100, uevcb_id=200, uevcb_eic="40W000005013702O"
    )

    created = _create_outage(f, notes="Inverter block offline")
    assert "dbp_notice" not in created

    row = _list_by_id(f)[created["id"]]
    notice = dict(row["dbp_notice"])
    rows = notice.pop("rows")
    assert _rows(rows) == [(START_2027, None, 0.0, 40.0)]
    assert notice == {
        "certainty": "required",
        "filer": "plant",
        "planned": False,
        "overlaps": False,
        "facility": "ORNEK GES",
        "eic": "40W000005013701Q",
        "uevcb": "40W000005013702O",
    }

    # Update, resolve, cancel answers stay untouched (no dbp_notice on write answers).
    updated = f.client.put(
        f.url(f"{created['id']}/"),
        {
            "expected_revision": created["revision"],
            "kind": "inverter",
            "title": "Main breaker trip updated",
            "notes": "",
            "starts_at": START_2027.isoformat(),
            "ends_at": None,
            "effect": "plant_stopped",
            "stations_out": [],
            "available_dc_mw": None,
        },
        content_type="application/json",
    )
    assert updated.status_code == 200
    assert "dbp_notice" not in updated.json()

    now = now + timedelta(minutes=15)
    resolved = f.client.post(
        f.url(f"{created['id']}/resolve/"),
        {"expected_revision": updated.json()["revision"], "ends_at": now.isoformat()},
        content_type="application/json",
    )
    assert resolved.status_code == 200
    assert "dbp_notice" not in resolved.json()
    assert "dbp_notice" not in _list_by_id(f)[created["id"]]

    planned = _create_outage(
        f,
        kind="maintenance",
        starts_at=datetime(2027, 1, 8, 9, 0, tzinfo=IST),
        ends_at=datetime(2027, 1, 8, 15, 0, tzinfo=IST),
    )
    assert _list_by_id(f)[planned["id"]]["dbp_notice"]["certainty"] == "required"
    cancelled = f.client.post(
        f.url(f"{planned['id']}/cancel/"),
        {"expected_revision": planned["revision"]},
        content_type="application/json",
    )
    assert cancelled.status_code == 200
    assert "dbp_notice" not in cancelled.json()
    assert "dbp_notice" not in _list_by_id(f)[planned["id"]]


def test_capacity_raised_later_mid_outage_triggers_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _make_plant("dbp_raise", dc_mw=30.0, export_limit_mw=25.0, inverter_capacity_mw=25.0)
    _record_cap(
        f,
        [
            _cap_row(
                1, date(2025, 1, 1), dc_mw=30.0, export_limit_mw=25.0, inverter_capacity_mw=25.0
            ),
            _cap_row(
                2, date(2027, 1, 6), dc_mw=50.0, export_limit_mw=40.0, inverter_capacity_mw=40.0
            ),
        ],
        recorded_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    outage = _create_outage(f, starts_at=START_2027)
    notice = _list_by_id(f)[outage["id"]]["dbp_notice"]
    assert notice["certainty"] == "required"
    assert [row[2:] for row in _rows(notice["rows"])] == [(0.0, 25.0), (0.0, 40.0)]


def test_two_open_outages_of_20_and_10_mw_combine_to_30_mw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    day5, day6 = local_day_bounds(date(2027, 1, 5), "Europe/Istanbul")
    day7, day8 = local_day_bounds(date(2027, 1, 7), "Europe/Istanbul")
    f = _make_plant(
        "dbp_combo",
        dc_mw=72.0,
        export_limit_mw=60.0,
        inverter_capacity_mw=60.0,
        station_count=6,
        licence_power_mwe=60.0,
    )
    first = _create_outage(
        f, effect="stations_out", starts_at=day5, ends_at=day7, stations_out=[1, 2]
    )
    assert "dbp_notice" not in _list_by_id(f)[first["id"]]

    # Staggered overlap starting day 6 adds station 3 (20 + 10 = 30 MW on day 6).
    second = _create_outage(
        f, effect="stations_out", starts_at=day6, ends_at=day8, stations_out=[2, 3]
    )
    rows = _list_by_id(f)
    for outage_id in (first["id"], second["id"]):
        assert rows[outage_id]["dbp_notice"]["certainty"] == "required"
        assert rows[outage_id]["dbp_notice"]["overlaps"] is True
    # Stations 1-2 on day 5, 1-3 on day 6, 2-3 from day 7: each card tells the plant's loss.
    assert [row[2:] for row in _rows(rows[first["id"]]["dbp_notice"]["rows"])] == [
        (40.0, 20.0),
        (30.0, 30.0),
    ]
    assert [row[2:] for row in _rows(rows[second["id"]]["dbp_notice"]["rows"])] == [
        (30.0, 30.0),
        (40.0, 20.0),
    ]

    # Reduced panel capacity: 60 MWp DC / 45 MW AC with 20 MWp left -> 30 MW lost.
    f_dc = _make_plant(
        "dbp_dc",
        dc_mw=60.0,
        export_limit_mw=45.0,
        inverter_capacity_mw=45.0,
        licence_power_mwe=45.0,
    )
    reduced = _create_outage(
        f_dc, kind="panels", effect="reduced_capacity", starts_at=day5, available_dc_mw=20.0
    )
    assert _peak(_list_by_id(f_dc)[reduced["id"]]["dbp_notice"]) == 30.0


def test_december_31_start_crossing_into_2027_and_pre_2027_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 31, 21, 0, tzinfo=IST)
    monkeypatch.setattr(timezone, "now", lambda: now)
    f1 = _make_plant("dbp_dec31_end", dc_mw=50.0, export_limit_mw=40.0, inverter_capacity_mw=40.0)
    ends_2026 = _create_outage(
        f1,
        starts_at=datetime(2026, 12, 31, 20, 0, tzinfo=IST),
        ends_at=datetime(2026, 12, 31, 23, 0, tzinfo=IST),
    )
    f2 = _make_plant("dbp_dec31_cross", dc_mw=50.0, export_limit_mw=40.0, inverter_capacity_mw=40.0)
    crosses = _create_outage(
        f2,
        starts_at=datetime(2026, 12, 31, 20, 0, tzinfo=IST),
        ends_at=datetime(2027, 1, 1, 10, 0, tzinfo=IST),
    )
    f3 = _make_plant("dbp_dec31_open", dc_mw=50.0, export_limit_mw=40.0, inverter_capacity_mw=40.0)
    open_dec31 = _create_outage(f3, starts_at=datetime(2026, 12, 31, 20, 30, tzinfo=IST))

    assert "dbp_notice" not in _list_by_id(f1)[ends_2026["id"]]
    assert _list_by_id(f2)[crosses["id"]]["dbp_notice"]["certainty"] == "required"
    assert "dbp_notice" not in _list_by_id(f3)[open_dec31["id"]]

    # Once 1 January 2027 arrives, the open 31 December outage shows the notice too.
    now = datetime(2027, 1, 1, 8, 0, tzinfo=IST)
    assert _list_by_id(f3)[open_dec31["id"]]["dbp_notice"]["certainty"] == "required"


def test_licence_missing_shows_possible_while_unlicensed_and_foreign_stay_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)

    # Licence not on record on a 40 MW plant -> shown as possible, never silent.
    f_nolic = _make_plant("dbp_nolic", licence_kind=None)
    o_nolic = _create_outage(f_nolic)
    notice = _list_by_id(f_nolic)[o_nolic["id"]]["dbp_notice"]
    assert notice["certainty"] == "possible"
    assert _peak(notice) == 40.0

    # Unlicensed plant -> silent; foreign plant -> silent.
    f_unlic = _make_plant(
        "dbp_unlic", licence_kind=LicenceKind.UNLICENSED, seller=SellerKind.INCUMBENT_SUPPLIER
    )
    o_unlic = _create_outage(f_unlic)
    assert "dbp_notice" not in _list_by_id(f_unlic)[o_unlic["id"]]

    f_foreign = _make_plant("dbp_berlin", timezone_name="Europe/Berlin")
    o_foreign = _create_outage(f_foreign)
    assert "dbp_notice" not in _list_by_id(f_foreign)[o_foreign["id"]]

    # Aggregator portfolio -> filer="aggregator"; regime unlicensed -> licensed mid-outage.
    f_agg = _make_plant("dbp_agg", seller=SellerKind.AGGREGATOR)
    o_agg = _create_outage(f_agg)
    assert _list_by_id(f_agg)[o_agg["id"]]["dbp_notice"]["filer"] == "aggregator"

    regime = PlantRegime.objects.filter(plant=f_unlic.plant).first()
    assert regime is not None
    PlantRegimeRow.objects.create(
        regime=regime,
        plant=f_unlic.plant,
        entry=2,
        first_day=date(2027, 1, 6),
        licence_kind=LicenceKind.LICENSED,
        seller=SellerKind.SELF,
        licence_power_mwe=40.0,
        field_sources={"licence_kind": "declared", "seller": "declared"},
    )
    # Same already-open outage becomes licensed on 2027-01-06 -> notice appears.
    assert _list_by_id(f_unlic)[o_unlic["id"]]["dbp_notice"]["certainty"] == "required"


def test_an_aggregator_hears_of_a_loss_of_any_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)

    def notice(
        label: str, seller: str, effect: str, licence_kind: str = LicenceKind.LICENSED
    ) -> dict[str, Any] | None:
        plant = _make_plant(
            label,
            dc_mw=24.0,
            export_limit_mw=20.0,
            inverter_capacity_mw=20.0,
            station_count=4,
            licence_kind=licence_kind,
            licence_power_mwe=20.0,
            seller=seller,
        )
        stations = [2] if effect == "stations_out" else None
        outage = _create_outage(
            plant,
            effect=effect,
            starts_at=datetime(2027, 1, 5, tzinfo=IST),
            stations_out=stations,
        )
        return cast(dict[str, Any] | None, _list_by_id(plant)[outage["id"]].get("dbp_notice"))

    part = notice("dbp_agg_part", SellerKind.AGGREGATOR, "stations_out")
    unknown = notice("dbp_agg_unknown", SellerKind.AGGREGATOR, "unknown")

    assert part is not None
    assert (part["certainty"], part["filer"]) == ("possible", "aggregator")
    assert [row[2:] for row in _rows(part["rows"])] == [(15.0, 5.0)]
    assert unknown is not None
    assert (unknown["filer"], _peak(unknown)) == ("aggregator", None)
    unlicensed = notice(
        "dbp_agg_unlic", SellerKind.AGGREGATOR, "stations_out", LicenceKind.UNLICENSED
    )
    assert unlicensed is not None
    assert (unlicensed["filer"], _peak(unlicensed)) == ("aggregator", 5.0)
    assert notice("dbp_self_part", SellerKind.SELF, "stations_out") is None


def test_60mw_limit_with_two_50mw_stations_loses_10mw_not_30mw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    day5, _ = local_day_bounds(date(2027, 1, 5), "Europe/Istanbul")

    # 60 MW export limit, two 50 MW stations (100 MW inverter AC): 1 station out leaves 50 MW,
    # so grid delivery drops 60 - min(60, 50) = 10 MW (< 30 MW -> silent).
    f = _make_plant(
        "dbp_60mw",
        dc_mw=100.0,
        export_limit_mw=60.0,
        inverter_capacity_mw=100.0,
        station_count=2,
        licence_power_mwe=60.0,
    )
    one_out = _create_outage(f, effect="stations_out", starts_at=day5, stations_out=[1])
    assert "dbp_notice" not in _list_by_id(f)[one_out["id"]]

    # Full stop on the same 60 MW plant loses all 60 MW -> notice appears.
    full_out = _create_outage(f, effect="plant_stopped", starts_at=START_2027)
    assert _peak(_list_by_id(f)[full_out["id"]]["dbp_notice"]) == 60.0

    # Export-only AC (no inverter_capacity_mw) uses share_out and current_configuration.eic.
    f_exp = _make_plant(
        "dbp_exponly",
        dc_mw=60.0,
        export_limit_mw=60.0,
        inverter_capacity_mw=None,
        station_count=2,
        licence_power_mwe=60.0,
    )
    assert f_exp.plant.current_configuration is not None
    replace_rows(
        PlantConfiguration.objects.filter(pk=f_exp.plant.current_configuration.pk),
        eic="40W000009999999X",
    )
    f_exp.plant.current_configuration.refresh_from_db()
    EpiasConnection.objects.create(
        plant=f_exp.plant,
        provider_plant_id=9,
        eic="40W000000000000Z",
        name="DISABLED GES",
        enabled=False,
    )
    exp_out = _create_outage(f_exp, effect="stations_out", starts_at=day5, stations_out=[1])
    exp_notice = _list_by_id(f_exp)[exp_out["id"]]["dbp_notice"]
    assert _peak(exp_notice) == 30.0
    assert exp_notice["eic"] == "40W000009999999X"
    assert exp_notice["facility"] == "Plant dbp_exponly"


def test_price_stop_is_excluded_and_does_not_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    day5, _ = local_day_bounds(date(2027, 1, 5), "Europe/Istanbul")
    f = _make_plant(
        "dbp_price",
        dc_mw=72.0,
        export_limit_mw=60.0,
        inverter_capacity_mw=60.0,
        station_count=6,
        licence_power_mwe=60.0,
    )
    price = _create_outage(f, kind="price", starts_at=START_2027)
    small = _create_outage(f, effect="stations_out", starts_at=day5, stations_out=[1, 2])
    rows = _list_by_id(f)
    assert "dbp_notice" not in rows[price["id"]]
    assert "dbp_notice" not in rows[small["id"]]


def test_unknown_effect_and_uncertain_power_never_look_below_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    day5, day6 = local_day_bounds(date(2027, 1, 5), "Europe/Istanbul")
    _, day8 = local_day_bounds(date(2027, 1, 7), "Europe/Istanbul")

    # Missing AC fields, zero (damaged) AC, or capacity row starting later -> possible.
    cases: list[tuple[str, dict[str, Any]]] = [
        (
            "missing",
            {
                "dc_mw": 20.0,
                "export_limit_mw": None,
                "inverter_capacity_mw": None,
                "licence_power_mwe": None,
            },
        ),
        (
            "zero",
            {
                "dc_mw": 45.0,
                "export_limit_mw": 0.0,
                "inverter_capacity_mw": None,
                "licence_power_mwe": None,
            },
        ),
        ("nocapday", {"first_cap_day": date(2027, 6, 1)}),
    ]
    for label, kwargs in cases:
        f = _make_plant(f"dbp_{label}", **kwargs)
        outage = _create_outage(
            f, starts_at=START_2027, ends_at=datetime(2027, 1, 5, 16, 0, tzinfo=IST)
        )
        assert _list_by_id(f)[outage["id"]]["dbp_notice"]["certainty"] == "possible", label

    # Unknown effect: >= 30 MW plant shows possible; 20 MW plant stays silent.
    f_big = _make_plant("dbp_unk_big", dc_mw=50.0, export_limit_mw=40.0, inverter_capacity_mw=40.0)
    o_big = _create_outage(f_big, effect="unknown")
    notice = dict(_list_by_id(f_big)[o_big["id"]]["dbp_notice"])
    rows = notice.pop("rows")
    assert _rows(rows) == [(START_2027, None, None, None)]
    assert notice == {
        "certainty": "possible",
        "filer": "plant",
        "planned": False,
        "overlaps": False,
        "facility": "Plant dbp_unk_big",
        "eic": None,
        "uevcb": None,
    }
    f_small = _make_plant(
        "dbp_unk_small",
        dc_mw=24.0,
        export_limit_mw=20.0,
        inverter_capacity_mw=20.0,
        licence_power_mwe=20.0,
    )
    o_small = _create_outage(f_small, effect="unknown")
    assert "dbp_notice" not in _list_by_id(f_small)[o_small["id"]]

    # Station-count mismatch after capacity shrink -> ValueError handled as possible.
    f_mis = _make_plant(
        "dbp_mis", dc_mw=72.0, export_limit_mw=60.0, inverter_capacity_mw=60.0, station_count=6
    )
    o_mis = _create_outage(
        f_mis, effect="stations_out", starts_at=day6, ends_at=day8, stations_out=[5]
    )
    _record_cap(
        f_mis,
        [
            _cap_row(
                1,
                date(2025, 1, 1),
                dc_mw=72.0,
                export_limit_mw=60.0,
                inverter_capacity_mw=60.0,
                station_count=4,
            )
        ],
        recorded_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    assert _list_by_id(f_mis)[o_mis["id"]]["dbp_notice"]["certainty"] == "possible"
    assert day5 < day6

    # No PlantCapacity record at all -> possible via open_loss list scope.
    f_nocap = _make_plant("dbp_nocap")
    o_nocap = _create_outage(f_nocap, starts_at=START_2027)
    PlantCapacityArray.objects.filter(row__capacity__plant=f_nocap.plant).delete()
    PlantCapacityRow.objects.filter(capacity__plant=f_nocap.plant).delete()
    PlantCapacity.objects.filter(plant=f_nocap.plant).delete()
    res = f_nocap.client.get(f"{f_nocap.url()}?scope=open_loss")
    assert res.status_code == 200
    assert res.json()["results"][0]["id"] == o_nocap["id"]
    assert res.json()["results"][0]["dbp_notice"]["certainty"] == "possible"


def test_failing_dbp_computation_logs_and_leaves_list_whole(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _make_plant("dbp_fail")
    outage = _create_outage(f)

    def _boom(*_args: Any, **_kwargs: Any) -> dict[int, Any]:
        raise RuntimeError("dbp failed")

    monkeypatch.setattr(incidents_api, "dbp_notices_for_list", _boom)
    with caplog.at_level("ERROR", logger=incidents_api.__name__):
        rows = _list_by_id(f)
    assert outage["id"] in rows
    assert "dbp_notice" not in rows[outage["id"]]
    assert any("dbp_notice_failed" in record.message for record in caplog.records)


def test_dispatch_never_adds_to_technical_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    site = _six_stations("dispatch")
    instruction = _create_outage(site, kind="grid", effect="grid_limit", grid_limit_mw=0)
    fault = _create_outage(site, kind="fault", effect="grid_limit", grid_limit_mw=30)
    records = _list_by_id(site)
    assert records[instruction["id"]].get("dbp_notice") is None
    notice = records[fault["id"]]["dbp_notice"]
    assert notice["certainty"] == "required"
    assert notice["overlaps"] is False
    assert _rows(notice["rows"]) == [(START_2027, None, 30, 30)]
    _create_outage(site, kind="maintenance", effect="stations_out", stations_out=[1, 2, 3, 4])
    assert _rows(_notice(site, fault)["rows"]) == [(START_2027, None, 20, 40)]


def test_grid_proposal_keeps_zero_through_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAY_2027)
    f = _make_plant("grid_proposal")
    proposer = User.objects.create_user(username="grid_proposer")
    Membership.objects.create(user=proposer, tenant=f.system.tenant)
    tenant, admin = f.system.tenant.pk, Member(f.system.member)
    request = submit_incident(
        Member(proposer),
        tenant,
        f.system.region.pk,
        f.plant.pk,
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "grid",
            "title": "",
            "notes": "",
            "starts_at": _day(6, 10),
            "ends_at": _day(6, 13),
            "effect": "grid_limit",
            "stations_out": [],
            "available_dc_mw": None,
            "grid_limit_mw": 0,
        },
    )
    detail = request_detail(admin, tenant, request.pk)
    assert not PlantIncident.objects.filter(plant=f.plant).exists()
    approve_request(admin, tenant, request.pk, review_fingerprint=detail["review_fingerprint"])
    record = PlantIncident.objects.get(plant=f.plant)
    assert record.grid_limit_mw == 0
    assert record.planned is False
    assert _list_by_id(f)[record.pk]["grid_limit_mw"] == 0
