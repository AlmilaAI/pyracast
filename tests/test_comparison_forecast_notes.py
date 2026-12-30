from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row
from pyracast.plants.models import MeasurementBasis, MethodIssue, MethodIssueVersion
from tests.support.budgets import count_queries
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.meter_periods import meter_source
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.pinned_losses import pinned
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import SeriesReads, local_day, official_day, official_mapping
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(databases=["default", "auth_cache"], transaction=True)

ZONE = ZoneInfo("Europe/Istanbul")
DAYLIGHT = range(6, 19)


def _clock(offset: int, hour: int, minute: int) -> datetime:
    return datetime.combine(local_day(offset), time(hour, minute), ZONE)


def _update(
    issue: MethodIssue,
    number: int,
    committed_at: datetime,
    by_hour: Mapping[int, float] | None = None,
    inputs: dict[str, Any] | None = None,
) -> MethodIssueVersion:
    payloads = deepcopy(issue.payloads)
    assert payloads is not None
    if by_hour is not None:
        for hour, row in enumerate(payloads["60"]["intervals"]):
            energy = by_hour.get(hour, 0.0)
            row.update(energy_mwh=energy, partial_energy_mwh=energy, mean_power_mw=energy)
    return MethodIssueVersion.objects.create(
        issue=issue,
        plant=issue.plant,
        capacity=issue.capacity,
        version_number=number,
        call_fingerprint=f"{number:064x}",
        day_fingerprint=f"{number + 16:064x}",
        incident_revision_ids=inputs["incident_revision_ids"] if inputs else [],
        reason="outage_record",
        calculated_at=committed_at,
        committed_at=committed_at,
        inputs=issue.inputs if inputs is None else inputs,
        diagnostics=issue.diagnostics,
        payloads=payloads,
        steps=issue.steps,
        stages=issue.stages,
    )


@pytest.mark.parametrize(
    ("filed", "match"),
    [
        (30, {"kind": "other", "forecast_time": "08:40"}),
        (28, {"kind": "other", "forecast_time": "11:05"}),
        (25, {"kind": "other", "forecast_time": "14:12"}),
        (24, {"kind": "compared", "forecast_time": None}),
        (23, None),
    ],
    ids=["morning", "first update", "last before filing", "after filing", "own plan"],
)
def test_a_plan_copied_before_an_update_is_still_recognised_and_both_clocks_are_named(
    series_reads: SeriesReads, filed: int, match: dict[str, str | None] | None
) -> None:
    read = series_reads
    morning = _clock(-2, 8, 40)
    read.meter(-1, 0, by_hour=dict.fromkeys(DAYLIGHT, 24.0))
    issue = read.issue(-1, issued_at=morning, power_mw=0, by_hour=dict.fromkeys(DAYLIGHT, 30.0))
    _update(issue, 1, _clock(-2, 11, 5), dict.fromkeys(DAYLIGHT, 28.0))
    _update(issue, 2, _clock(-2, 14, 12), dict.fromkeys(DAYLIGHT, 25.0))
    _update(issue, 3, _clock(-2, 15, 31), dict.fromkeys(DAYLIGHT, 24.0))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(DAYLIGHT, Decimal(filed)))

    [day] = read.compare(-1, -1)
    assert datetime.fromisoformat(day["forecast_slot_at"]) == morning
    assert datetime.fromisoformat(day["forecast_updated_at"]) == _clock(-2, 15, 31)
    assert day["forecast_error_average_mwh"] == pytest.approx(0)
    assert day["plan_matches_forecast"] == match


def test_a_copied_plan_names_the_clock_at_which_its_figures_were_first_said(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset, filed in ((-2, 30), (-1, 28)):
        read.meter(offset, 0, by_hour=dict.fromkeys(DAYLIGHT, 24.0))
        official_day(read, mapping, offset, energy=dict.fromkeys(DAYLIGHT, Decimal(filed)))
        before = offset - 1
        morning = read.issue(
            offset,
            issued_at=_clock(before, 8, 40),
            power_mw=0,
            by_hour=dict.fromkeys(DAYLIGHT, 30.0),
        )
        _update(morning, 1, _clock(before, 11, 5))
        _update(morning, 2, _clock(before, 14, 12), dict.fromkeys(DAYLIGHT, 28.0))
        for hour, energy in ((9, 28.0), (12, 25.0)):
            read.issue(
                offset,
                issued_at=_clock(before, hour, 50),
                power_mw=0,
                by_hour=dict.fromkeys(DAYLIGHT, energy),
            )

    kept, updated = read.compare(-2, -1)
    assert kept["plan_matches_forecast"] == {"kind": "other", "forecast_time": "08:40"}
    assert updated["plan_matches_forecast"] == {"kind": "other", "forecast_time": "14:12"}


def test_an_update_that_changed_no_figure_is_not_named(series_reads: SeriesReads) -> None:
    read = series_reads
    for offset in (-2, -1):
        read.meter(offset, 20)
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    _update(read.issue(-2, issued_at=_clock(-3, 8, 40)), 1, _clock(-3, 14, 12))
    read.issue(-1, issued_at=_clock(-2, 8, 40))
    assert [day["forecast_updated_at"] for day in read.compare(-2, -1)] == [None, None]


def _five_stations_out(read: SeriesReads, first: date, end: date | None) -> Any:
    enrol_capacity(
        read.plant,
        read.system.admin,
        NOW - timedelta(days=9),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    return _stations_out(read, first, end)


def _stations_out(read: SeriesReads, first: date, end: date | None, **earlier: int) -> Any:
    start, _ = local_day_bounds(first, ZONE.key)
    ends_at = None if end is None else local_day_bounds(end, ZONE.key)[0]
    return _outage(
        read, start, ends_at, effect="stations_out", stations_out=[1, 2, 3, 4, 5], **earlier
    )


def _outage(read: SeriesReads, starts_at: datetime, ends_at: datetime | None, **said: Any) -> Any:
    unsaid: dict[str, Any] = {"kind": "inverter", "stations_out": [], "available_dc_mw": None}
    return save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        title="Fault",
        notes="",
        starts_at=starts_at,
        ends_at=ends_at,
        **{**unsaid, **said},
    )


def test_a_day_names_the_stations_its_forecast_counted_on_only_when_some_were_out(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    record = _five_stations_out(read, local_day(-3), local_day(-1))
    for offset in range(-5, 0):
        read.meter(offset, 20)
        issue = read.issue(offset)
        if offset == -2:
            # The morning's forecast did not know of the outage; the update did.
            known = pinned(issue, record).inputs
            _update(
                stored_again(issue, inputs=issue.inputs), 1, NOW - timedelta(hours=1), None, known
            )
        elif offset != -5:
            pinned(issue, record)

    days = read.compare(-5, -1)
    assert [
        day["assumed_state"] and day["assumed_state"]["stations_in_service"] for day in days
    ] == [
        None,
        None,
        23,
        23,
        None,
    ]
    for offset, day in ((-3, days[2]), (-2, days[3])):
        assert day["assumed_state"] == read.forecast(offset)["assumed_state"]
        assert day["assumed_state"]["station_count"] == 28
        assert day["assumed_state"]["since"] == local_day(-3).isoformat()


def test_a_damaged_earlier_record_leaves_out_the_stations_and_keeps_the_figures(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    record = _five_stations_out(read, local_day(-2), None)
    for offset in (-2, -1):
        read.meter(offset, 20)
        pinned(read.issue(offset), record)
    _stations_out(read, local_day(-3), None, incident_id=record.pk, expected_revision=1)
    before = read.compare(-2, -1)
    assert [day["assumed_state"]["stations_in_service"] for day in before] == [23, 23]

    revision = record.revisions.get(revision=1)
    stored_again(revision, snapshot={**revision.snapshot, "title": None})
    assert read.compare(-2, -1) == [{**day, "assumed_state": None} for day in before]


def test_the_stations_of_many_days_cost_no_read_for_each_day(series_reads: SeriesReads) -> None:
    read = series_reads
    record = _five_stations_out(read, local_day(-8), None)
    for offset in range(-8, 0):
        read.meter(offset, 20)
        pinned(read.issue(offset), record)

    def compared(first: int) -> None:
        days = read.compare(first, -1)
        assert all(day["assumed_state"]["stations_in_service"] == 23 for day in days)

    few = count_queries(lambda: compared(-2))
    assert 0 < few == count_queries(lambda: compared(-8))


def test_stations_added_later_are_not_read_into_an_earlier_forecast(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    enrol_capacity(
        read.plant,
        read.system.admin,
        NOW - timedelta(days=9),
        (Row(1, HISTORY_FROM, 76, 100, 20), Row(2, local_day(-2), 76, 120, 30)),
    )
    start, _ = local_day_bounds(local_day(-5), ZONE.key)
    record = _outage(read, start, None, effect="reduced_capacity", available_dc_mw=80)
    for offset in range(-4, 0):
        read.meter(offset, 20)
        issue = pinned(read.issue(offset), record)
        if offset < -2:
            until = {**issue.inputs, "capacity_until": local_day(offset).isoformat()}
            stored_again(issue, inputs=until)

    states = [day["assumed_state"] for day in read.compare(-4, -1)]
    assert [state["stations_in_service"] for state in states] == [20, 20, 30, 30]
    assert states == [read.forecast(offset)["assumed_state"] for offset in range(-4, 0)]


def _stopped_at_noon(read: SeriesReads) -> None:
    _outage(read, _clock(-1, 12, 0), _clock(-1, 13, 0), kind="grid", effect="plant_stopped")


def test_the_file_names_the_provisional_source_of_a_scored_stop(series_reads: SeriesReads) -> None:
    read = series_reads
    configuration = read.plant.current_configuration
    assert configuration is not None
    source = (configuration, meter_source(read.plant, read.system.member))
    acquisition(source, day=local_day(-1), values=["24"] * 24)
    settled: list[str | None] = [None if hour == 12 else "24" for hour in range(24)]
    acquisition(source, "settlement_injection", day=local_day(-1), values=settled)
    read.issue(-1)
    _stopped_at_noon(read)

    day = local_day(-1).isoformat()
    response = read.client.get(
        read.path("performance/export"), {"start_date": day, "end_date": day}
    )
    book = load_workbook(BytesIO(response.content))
    try:
        said = {row[0]: row[1] for row in book.worksheets[2].values}
    finally:
        book.close()
    assert said["Production"] == "Settlement (UEVM); Provisional meter values"


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_file_says_what_it_counts(series_reads: SeriesReads, language: str) -> None:
    read = series_reads
    read.meter(-1, 0, by_hour={hour: 24.0 for hour in DAYLIGHT if hour != 12})
    issue = read.issue(-1, issued_at=_clock(-2, 8, 40), power_mw=30)
    _update(issue, 1, _clock(-2, 14, 12), dict.fromkeys(DAYLIGHT, 25.0))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(DAYLIGHT, Decimal(27)))
    _stopped_at_noon(read)
    day = {"start_date": local_day(-1).isoformat(), "end_date": local_day(-1).isoformat()}
    answer = read.read("performance", **day)
    counted, daylight = answer["compared_intervals"], answer["daylight_intervals"]
    assert counted == daylight == len(answer["days"][0]["hours"]) == 11

    response = read.client.get(
        read.path("performance/export"), day, headers={"Accept-Language": language}
    )
    book = load_workbook(BytesIO(response.content))
    try:
        day_rows = list(book.worksheets[0].values)
        about_rows = list(book.worksheets[2].values)
    finally:
        book.close()
    said = {str(row[0]): row[1] for row in about_rows[1:]}
    header, only_day = day_rows[0], day_rows[1]
    if language == "tr":
        expected = {
            "Kapsam": f"1 gün \u00b7 {counted} saat",
            "KGÜP saatlik hata, ortalama (MWh)": (10 * 3 + 27) / 11,
            "Hata": "Her saatte üretimden fark\u0131n mutlak değeri",
            "Üretim": "Dosyadan yüklenen veya elle girilen",
            "KGÜP": "Gün için girilen ilk sürüm",
            "Say\u0131lmayan": None,
        }
        updated = "Güncellendi"
    else:
        expected = {
            "Coverage": f"1 day \u00b7 {counted} hours",
            "KGÜP (production plan) hourly error, average (MWh)": (10 * 3 + 27) / 11,
            "Error": "Absolute difference from production in every hour",
            "Production": "Uploaded or typed in",
            "KGÜP": "The first version filed for the day",
            "Not counted": None,
        }
        updated = "Updated"
    assert {key: said.get(key) for key in expected} == expected
    assert only_day[header.index(updated)] == _clock(-2, 14, 12).replace(tzinfo=None)
