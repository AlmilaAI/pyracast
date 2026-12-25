"""The first station out, entered where nobody had said how many stations the plant has."""

from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.test import Client

from pyracast.incidents.models import PlantIncident, StopDecision
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.capacity import Row, capacity_rows, current_capacity
from pyracast.plants.models import PlantCapacity, PlantEvent
from tests.support import morning as mornings
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.method_issues import HISTORY_FROM, enrol_capacity, fake_version
from tests.support.morning import Morning
from tests.support.morning import morning as morning
from tests.support.outage_cards import outage_card
from tests.support.plant_capacity import (
    FIRST,
    HISTORY,
    MORNING,
    SECOND,
    STEP,
    TODAY,
    CapacitySite,
    make_capacity_site,
    period,
)

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
ZONE = "Europe/Istanbul"
STATED = {"inverter_station_count": 28, "inverter_capacity_mw": 112}


def midnight(day: date) -> datetime:
    return local_day_bounds(day, ZONE)[0]


def station_out(first: date, *numbers: int, **values: Any) -> dict[str, Any]:
    return {
        "kind": "inverter",
        "title": "",
        "effect": "stations_out",
        "stations_out": numbers,
        "starts_at": midnight(first).isoformat(),
        "stations": STATED,
        **values,
    }


def report(site: CapacitySite, first: date, *numbers: int, **values: Any) -> Any:
    return site.client.post(
        f"{site.plant_url}outages/",
        station_out(first, *numbers, **values),
        content_type="application/json",
    )


def recorded(site: CapacitySite) -> list[tuple[date, int | None, float | None]]:
    return [
        (row.first_day, row.inverter_station_count, row.inverter_capacity_mw)
        for row in capacity_rows(current_capacity(site.plant.pk))
    ]


def refused(response: Any) -> tuple[int, set[str]]:
    return response.status_code, set(response.json().get("fields", {}))


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> CapacitySite:
    return make_capacity_site(monkeypatch, [SECOND])


def test_tomorrow_falls_by_the_station_after_the_one_form(morning: Morning) -> None:
    enrol_capacity(
        morning.plant,
        morning.system.admin,
        mornings.REFERENCE - 3 * mornings.DAY,
        (Row(1, HISTORY_FROM, 6.0, 8.4),),
    )
    morning.now = mornings.REFERENCE - mornings.HOUR
    client = Client()
    client.force_login(morning.system.member)
    saved = client.post(
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{morning.plant.pk}/outages/",
        station_out(
            mornings.TODAY, 3, stations={"inverter_station_count": 4, "inverter_capacity_mw": 7}
        ),
        content_type="application/json",
    )
    assert saved.status_code == 201, saved.content

    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(mornings.REFERENCE + mornings.TICK, deliver=False)
    deliver_method_issue(morning.job().pk)
    prepared = prepare_recorded_issue(morning.rows().get(target_date=mornings.TOMORROW))
    before, now = prepared.inputs.plant.facts_by_date
    assert (before.first_day, before.dc_mw, before.export_limit_mw) == (HISTORY_FROM, 8.4, 6.0)
    assert now.first_day == mornings.TODAY
    assert now.dc_mw == pytest.approx(8.4 * 3 / 4)
    assert prepared.inverter_ac[-1].ac_mw == pytest.approx(7 * 3 / 4)


def test_editing_an_outage_to_add_missing_inverter_power_renews_the_forecast(
    morning: Morning,
) -> None:
    enrol_capacity(
        morning.plant,
        morning.system.admin,
        mornings.REFERENCE - 3 * mornings.DAY,
        (Row(1, HISTORY_FROM, 6.0, 8.4, inverter_station_count=4),),
    )
    morning.now = mornings.REFERENCE - mornings.HOUR
    client = Client()
    client.force_login(morning.system.member)
    outages_url = (
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{morning.plant.pk}/outages/"
    )
    saved = client.post(
        outages_url,
        {
            "kind": "inverter",
            "title": "",
            "effect": "stations_out",
            "stations_out": [3],
            "starts_at": midnight(mornings.TODAY).isoformat(),
        },
        content_type="application/json",
    )
    assert saved.status_code == 201, saved.content
    outage = saved.json()

    morning.hold_previous()
    morning.monkeypatch.setattr(
        "pyracast.method_forecasts.forecast_update_scope.WHOLE_CAP_SERIES", ()
    )
    fake_version(morning.monkeypatch)
    morning.cycle(mornings.REFERENCE + mornings.TICK, deliver=False)
    deliver_method_issue(morning.job().pk)
    assert morning.rows().exists()
    morning.plant.refresh_from_db()
    type(morning.plant).objects.filter(pk=morning.plant.pk).update(
        forecast_updates_dirty_since=None
    )

    edited = client.put(
        f"{outages_url}{outage['id']}/",
        {
            "kind": "inverter",
            "title": "",
            "effect": "stations_out",
            "stations_out": [3],
            "starts_at": outage["starts_at"],
            "expected_revision": outage["revision"],
            "stations": {"inverter_station_count": 4, "inverter_capacity_mw": 7},
        },
        content_type="application/json",
    )
    assert edited.status_code == 200, edited.content
    body = edited.json()
    assert body["forecast_update"] is not None
    assert body["forecast_update"]["changed_days"] >= 1
    morning.plant.refresh_from_db()
    assert morning.plant.forecast_updates_dirty_since is not None


def test_the_number_joins_the_record_in_force_and_the_history_keeps_what_stood_before(
    site: CapacitySite,
) -> None:
    saved = report(site, TODAY - DAY, 4)
    assert saved.status_code == 201, saved.content
    assert recorded(site) == [(STEP, 28, 112)]
    [station] = {
        station.ac_capacity_mw
        for station in capacity_rows(current_capacity(site.plant.pk))[0].stations
    }
    assert station is None
    earlier = PlantCapacity.objects.get(plant=site.plant, revision=1)
    assert [row.inverter_station_count for row in capacity_rows(earlier)] == [None]
    event = PlantEvent.objects.filter(plant_id=site.plant.pk, action="capacity_changed").get()
    assert event.actor == site.system.member


@pytest.mark.parametrize(
    "values",
    [
        {"stations_out": [29]},
        {"starts_at": (midnight(TODAY) + timedelta(hours=9)).isoformat()},
        {"starts_at": midnight(HISTORY - DAY).isoformat()},
    ],
)
def test_an_outage_that_is_refused_leaves_no_number_behind(
    site: CapacitySite, values: dict[str, Any]
) -> None:
    assert report(site, TODAY, 4, **values).status_code == 400
    assert recorded(site) == [(STEP, None, None)]
    assert not PlantIncident.objects.exists()


@pytest.mark.parametrize("power", [99.9, 130.5])
def test_the_power_of_one_station_or_of_the_panels_is_not_taken_for_all_inverters(
    site: CapacitySite, power: float
) -> None:
    refusal = report(
        site, TODAY, 4, stations={"inverter_station_count": 28, "inverter_capacity_mw": power}
    )
    assert refused(refusal) == (400, {"inverter_capacity_mw"})
    assert recorded(site) == [(STEP, None, None)]


def test_a_repeated_send_records_the_number_and_the_outage_once(site: CapacitySite) -> None:
    key = str(uuid4())
    first = report(site, TODAY, 4, idempotency_key=key)
    second = report(site, TODAY, 4, idempotency_key=key)
    assert (first.status_code, second.status_code) == (201, 201)
    assert second.json()["id"] == first.json()["id"]
    assert PlantCapacity.objects.filter(plant=site.plant).count() == 2


@pytest.mark.parametrize(
    "stations",
    [{"inverter_station_count": 27}, {"inverter_station_count": 28, "inverter_capacity_mw": 111}],
)
def test_another_number_entered_meanwhile_stands(
    site: CapacitySite, stations: dict[str, Any]
) -> None:
    assert report(site, TODAY, 4).status_code == 201
    late = report(site, TODAY, 5, stations=stations)
    assert (late.status_code, late.json()["code"]) == (409, "capacity_entry_changed")
    assert recorded(site) == [(STEP, 28, 112)]
    assert PlantIncident.objects.count() == 1


def test_an_outage_across_a_growth_of_the_plant_gives_both_periods_the_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grown = period(TODAY - 10 * DAY, 120, 160)
    site = make_capacity_site(monkeypatch, [FIRST, SECOND, grown])
    assert report(site, TODAY - 20 * DAY, 4).status_code == 201
    # 112 MW cannot carry the later limit of 120 MW, so that power stays unknown there.
    assert recorded(site) == [
        (date(2025, 10, 23), None, None),
        (STEP, 28, 112),
        (TODAY - 10 * DAY, 28, None),
    ]


def test_an_ended_outage_leaves_the_later_period_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    site = make_capacity_site(monkeypatch, [FIRST, SECOND])
    saved = report(
        site,
        STEP - 5 * DAY,
        4,
        ends_at=midnight(STEP).isoformat(),
        stations={"inverter_station_count": 26},
    )
    assert saved.status_code == 201, saved.content
    assert [count for _, count, _ in recorded(site)] == [26, None]


def test_a_period_that_differed_only_in_the_number_joins_the_one_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [SECOND, period(TODAY, 100, 130.48, 28)])
    saved = report(site, TODAY - DAY, 4, stations={"inverter_station_count": 28})
    assert saved.status_code == 201, saved.content
    assert recorded(site) == [(STEP, 28, None)]


def test_a_corrected_outage_takes_the_answer(site: CapacitySite) -> None:
    unknown = station_out(TODAY - DAY, effect="unknown")
    del unknown["stations"]
    row = site.client.post(
        f"{site.plant_url}outages/", unknown, content_type="application/json"
    ).json()
    assert recorded(site) == [(STEP, None, None)]
    edited = site.client.put(
        f"{site.plant_url}outages/{row['id']}/",
        station_out(TODAY - DAY, 4, expected_revision=1),
        content_type="application/json",
    )
    assert edited.status_code == 200, edited.content
    assert recorded(site) == [(STEP, 28, 112)]


def test_total_inverter_power_is_saved_when_station_count_is_already_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(
        monkeypatch, [period(STEP, 100, 130.48, 28), period(TODAY, 110, 140, 30)]
    )
    assert recorded(site) == [(STEP, 28, None), (TODAY, 30, None)]
    blank = report(
        site,
        TODAY - 2 * DAY,
        3,
        ends_at=midnight(TODAY - DAY).isoformat(),
        stations={"inverter_station_count": 28, "inverter_capacity_mw": None},
    )
    assert blank.status_code == 201, blank.content
    assert recorded(site) == [(STEP, 28, None), (TODAY, 30, None)]
    crossed = report(
        site,
        TODAY - DAY,
        4,
        stations={"inverter_station_count": 28, "inverter_capacity_mw": 112},
    )
    assert crossed.status_code == 400
    assert recorded(site) == [(STEP, 28, None), (TODAY, 30, None)]
    saved = report(
        site,
        TODAY - DAY,
        4,
        ends_at=midnight(TODAY).isoformat(),
        stations={"inverter_station_count": 28, "inverter_capacity_mw": 112},
    )
    assert saved.status_code == 201, saved.content
    assert recorded(site) == [(STEP, 28, 112), (TODAY, 30, None)]
    conflict = report(
        site,
        TODAY - DAY,
        5,
        ends_at=midnight(TODAY).isoformat(),
        stations={"inverter_station_count": 28, "inverter_capacity_mw": 110},
    )
    assert (conflict.status_code, conflict.json()["code"]) == (409, "capacity_entry_changed")
    assert recorded(site) == [(STEP, 28, 112), (TODAY, 30, None)]


def test_outage_list_reports_in_service_power_only_on_first_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.incidents.models import IncidentKind, OutageEffect, PlantIncident

    site = make_capacity_site(monkeypatch, [period(STEP, 50, 60, 20)])
    empty = site.client.get(f"{site.plant_url}outages/").json()
    assert empty["in_service_dc_mw"] is None
    assert "paid_market_price" not in empty

    station_row = report(
        site, TODAY - DAY, 4, 5, 6, 7, stations={"inverter_station_count": 20}
    ).json()
    one_open = site.client.get(f"{site.plant_url}outages/").json()
    assert one_open["in_service_dc_mw"] == pytest.approx(48.0)
    assert one_open["other_in_service_dc_mw"] == {str(station_row["id"]): None}

    panel_row = site.client.post(
        f"{site.plant_url}outages/",
        {
            "kind": "panels",
            "title": "",
            "effect": "reduced_capacity",
            "available_dc_mw": 45.0,
            "starts_at": midnight(TODAY - DAY).isoformat(),
        },
        content_type="application/json",
    ).json()
    listed = site.client.get(f"{site.plant_url}outages/").json()
    assert listed["in_service_dc_mw"] == pytest.approx(45.0)
    assert listed["other_in_service_dc_mw"][str(panel_row["id"])] == pytest.approx(48.0)
    assert listed["other_in_service_dc_mw"][str(station_row["id"])] == pytest.approx(45.0)
    assert "paid_market_price" not in listed

    # Further pages omit page-1 summaries and run no extra capacity or regime queries.
    PlantIncident.objects.bulk_create(
        [
            PlantIncident(
                plant=site.plant,
                declared_configuration=site.plant.current_configuration,
                created_by=site.system.admin,
                kind=IncidentKind.OTHER,
                effect=OutageEffect.PLANT_STOPPED,
                starts_at=midnight(STEP) + timedelta(hours=i),
                ends_at=midnight(STEP) + timedelta(hours=i + 1),
                cancelled_at=MORNING,
            )
            for i in range(50)
        ]
    )
    with CaptureQueriesContext(connection) as page2_queries:
        page2 = site.client.get(f"{site.plant_url}outages/?page=2").json()
    assert "in_service_dc_mw" not in page2
    assert "other_in_service_dc_mw" not in page2
    assert "zero_price_hours" not in page2
    sql = " ".join(q["sql"] for q in page2_queries)
    assert "plants_plantcapacity" not in sql
    assert "plants_plantregime" not in sql

    monkeypatch.setattr("django.utils.timezone.now", lambda: midnight(STEP - DAY))
    before_start = site.client.get(f"{site.plant_url}outages/").json()
    assert before_start["in_service_dc_mw"] is None
    assert "other_in_service_dc_mw" not in before_start


def test_a_found_stop_of_one_station_takes_the_answer(site: CapacitySite) -> None:
    found = outage_card(site.plant, (MORNING - DAY, MORNING - DAY + timedelta(hours=3)))
    StopDecision.objects.create(
        plant=site.plant,
        candidate=found,
        starts_at=found.starts_at,
        ends_at=found.observed_through,
        still_standing=True,
        verdict="asked",
        evidence={"proven": []},
        engine_version="stops-1",
        decided_at=MORNING,
    )

    def confirm(revision: int) -> Any:
        return site.client.post(
            f"{site.plant_url}outage-candidates/{found.pk}/confirm/",
            station_out(TODAY - DAY, 4, expected_revision=revision),
            content_type="application/json",
        )

    assert confirm(found.revision + 1).status_code == 409
    assert recorded(site) == [(STEP, None, None)]
    confirmed = confirm(found.revision)
    assert confirmed.status_code == 200, confirmed.content
    assert recorded(site) == [(STEP, 28, 112)]
    site.plant.refresh_from_db()
    assert site.plant.stop_evidence_changed_since == found.starts_at


@pytest.mark.parametrize(
    ("language", "message"),
    [
        (
            "en",
            "The plant is already recorded as stopped (start: 10 December 07:40). "
            "Correct that record.",
        ),
        (
            "tr",
            "Santral zaten duruyor olarak kayıtlı (başlangıç: 10 Aralık 07:40). O kaydı düzeltin.",  # noqa: RUF001 -- Turkish copy.
        ),
    ],
)
def test_a_second_stop_names_the_record_that_stands(
    site: CapacitySite, language: str, message: str
) -> None:
    def stop(at: datetime) -> Any:
        return site.client.post(
            f"{site.plant_url}outages/",
            {
                "kind": "grid",
                "title": "",
                "effect": "plant_stopped",
                "starts_at": at.isoformat(),
            },
            content_type="application/json",
            headers={"accept-language": language},
        )

    assert stop(MORNING - timedelta(hours=1)).status_code == 201
    second = stop(MORNING)
    assert second.json() == {
        "code": "incident_overlap",
        "message": message,
        "fields": {"starts_at": message},
    }
