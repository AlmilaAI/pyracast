from collections.abc import Collection
from datetime import datetime, time
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.models import MeasurementBasis, ProductionObservation
from tests.support.domain import NOW
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
LIMITED = (11, 12, 13)


def _mark_curtailed(read: SeriesReads, hours: Collection[int] = LIMITED) -> None:
    """What Production's edit form sends when the administrator marks the limited hours."""
    start = plan_day_start(read, -1)
    held = dict(
        ProductionObservation.objects.filter(plant=read.plant).values_list("starts_at", "pk")
    )
    response = read.client.post(
        read.path("production/changes"),
        {
            "configuration_id": read.plant.current_configuration_id,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": (start + hour * HOUR).isoformat(),
                    "ends_at": (start + (hour + 1) * HOUR).isoformat(),
                    "expected_revision_id": held[start + hour * HOUR],
                    "action": "set",
                    "energy": 20,
                    "quality": "curtailed",
                }
                for hour in hours
            ],
        },
        content_type="application/json",
    )
    assert response.status_code in (200, 201), response.content


def _issued(
    read: SeriesReads, clock: time, power_mw: float, cloudy_noon: float | None = None
) -> int:
    at = datetime.combine(local_day(-2), clock, ISTANBUL)
    by_hour = None if cloudy_noon is None else dict.fromkeys(LIMITED, cloudy_noon)
    return read.issue(-1, issued_at=at, power_mw=power_mw, by_hour=by_hour).pk


def _interval_statuses(read: SeriesReads) -> dict[int, object]:
    day = local_day(-1).isoformat()
    response = read.client.get(
        read.path("performance/export"),
        {"start_date": day, "end_date": day},
        headers={"Accept-Language": "tr"},
    )
    assert response.status_code == 200, response.content
    book = load_workbook(BytesIO(response.content))
    try:
        header, *rows = book["Saatler"].iter_rows(values_only=True)
        status = header.index("Durum")
        return {row[0].hour: row[status] for row in rows if isinstance(row[0], datetime)}
    finally:
        book.close()


@pytest.mark.parametrize("planned", [None, 65])
def test_hours_marked_curtailed_leave_every_error_figure(
    series_reads: SeriesReads, planned: int | None
) -> None:
    read = series_reads
    read.meter(-1, 70, by_hour=dict.fromkeys(LIMITED, 20))
    _issued(read, time(9, 50), 70)
    if planned is not None:
        mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
        official_day(read, mapping, -1, energy=dict.fromkeys(range(24), Decimal(planned)))
    _mark_curtailed(read)

    [day] = read.compare(-1, -1)
    limited = [
        hour
        for hour in day["hours"]
        if datetime.fromisoformat(hour["start"]).astimezone(ISTANBUL).hour in LIMITED
    ]
    assert [hour["actual_energy_mwh"] for hour in limited] == [20, 20, 20]
    assert [(hour["curtailed"], hour["scored"]) for hour in limited] == [(True, False)] * 3
    assert {hour["forecast_error_mwh"] for hour in limited} == {None}
    assert {hour["plan_error_mwh"] for hour in limited} == {None}
    assert sum(hour["curtailed"] for hour in day["hours"]) == 3
    assert day["compared_intervals"] == len(day["hours"]) - 3
    assert day["forecast_error_total_mwh"] == 0
    assert day["plan_error_average_mwh"] == (None if planned is None else 5)
    statuses = _interval_statuses(read)
    assert {hour for hour, status in statuses.items() if status == "K\u0131s\u0131ld\u0131"} == set(
        LIMITED
    )


def test_a_days_forecast_is_not_chosen_by_its_curtailed_hours(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-1, 70, by_hour=dict.fromkeys(LIMITED, 20))
    right = _issued(read, time(9, 50), 70)
    wrong = _issued(read, time(12, 50), 60, cloudy_noon=30)
    _mark_curtailed(read)

    chosen = chosen_days(
        read.plant, local_day(-1), local_day(-1), now=NOW, official_plan_read=OFFICIAL_PLAN_READ
    )[local_day(-1)]
    assert chosen.issue is not None
    assert chosen.issue.pk == right, f"chose {chosen.issue.pk}, the wrong one is {wrong}"


@pytest.mark.parametrize("linked", [False, True])
def test_a_day_curtailed_throughout_names_that_as_its_reason(
    series_reads: SeriesReads, linked: bool
) -> None:
    read = series_reads
    read.meter(-1, 20)
    _issued(read, time(9, 50), 70)
    if linked:
        mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
        official_day(read, mapping, -1, energy=dict.fromkeys(range(24), Decimal(65)))
    _mark_curtailed(read, range(24))

    [day] = read.compare(-1, -1)
    assert day["reason"] == "curtailed"
    assert day["compared_intervals"] == 0
    assert day["plan_state"] == ("missing" if linked else "none")
    assert day["forecast_error_total_mwh"] is None


def test_an_outage_of_unknown_effect_beside_curtailed_hours_stays_the_days_reason(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    start = plan_day_start(read, -1)
    read.meter(-1, 20)
    _issued(read, time(9, 50), 70)
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Outage",
        notes="",
        starts_at=start,
        ends_at=start + 12 * HOUR,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    _mark_curtailed(read, range(12, 24))

    [day] = read.compare(-1, -1)
    assert day["compared_intervals"] == 0
    assert day["reason"] == "outage_impact_unknown"
# Run once beside this change.
