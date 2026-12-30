from collections.abc import Mapping
from datetime import datetime, time
from decimal import Decimal
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.incidents.operations import save_incident
from pyracast.metering.models import OfficialScheduleMapping
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    ProductionObservation,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.regime import InitialRegime, declare_initial_regime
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

ZONE = ZoneInfo("Europe/Istanbul")
SUNNY = range(8, 16)
ROUNDED_DOWN = 12.004, Decimal("12.00")
ROUNDED_UP = 12.005, Decimal("12.01")


def _range(first: int, last: int = -1) -> dict[str, str]:
    return {"start_date": local_day(first).isoformat(), "end_date": local_day(last).isoformat()}


def _day(
    read: SeriesReads,
    offset: int,
    forecast: float,
    plan: Decimal,
    *,
    actual: float = 10,
    hours: range = SUNNY,
    clock: time = time(9, 50),
) -> None:
    read.meter(offset, 0, by_hour=dict.fromkeys(hours, actual))
    _forecast(read, offset, forecast, hours=hours, clock=clock)
    mapping = OfficialScheduleMapping.objects.filter(plant=read.plant).first() or official_mapping(
        read, MeasurementBasis.NET_EXPORT
    )
    official_day(read, mapping, offset, energy=dict.fromkeys(hours, plan))


def _forecast(
    read: SeriesReads, offset: int, power_mw: float, *, hours: range, clock: time
) -> None:
    read.issue(
        offset,
        issued_at=datetime.combine(local_day(offset - 1), clock, ZONE),
        power_mw=0,
        by_hour=dict.fromkeys(hours, power_mw),
    )


def _file(
    read: SeriesReads, query: Mapping[str, str], language: str = "en"
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    response = read.client.get(
        read.path("performance/export"), query, headers={"Accept-Language": language}
    )
    assert response.status_code == 200, response.content
    book = load_workbook(BytesIO(response.content))
    try:
        day_rows = list(book.worksheets[0].values)
        about_rows = list(book.worksheets[2].values)
    finally:
        book.close()
    header, *days = day_rows
    return (
        {str(row[0]): row[1] for row in about_rows[1:]},
        [dict(zip(map(str, header), row, strict=True)) for row in days],
    )


@pytest.mark.parametrize("unit", ["MWh", "kWh"])
@pytest.mark.parametrize(
    "copied", [ROUNDED_DOWN, ROUNDED_UP], ids=["rounding favours the plan", "rounding favours us"]
)
def test_a_range_of_copied_plans_names_no_closer_side(
    series_reads: SeriesReads, copied: tuple[float, Decimal], unit: str
) -> None:
    read = series_reads
    if unit == "kWh":
        declare_initial_regime(
            read.system.member,
            read.plant,
            read.system.region,
            InitialRegime(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=False,
            ),
            local_day(-10),
            origin=RegimeOrigin.WORKSPACE,
        )
    for offset in (-2, -1):
        _day(read, offset, *copied)

    answer = read.read("performance", **_range(-2))
    assert answer["display_units"]["energy"] == unit
    assert [day["plan_matches_forecast"]["kind"] for day in answer["days"]] == ["compared"] * 2
    assert answer["forecast_error_total_mwh"] != answer["plan_error_total_mwh"]
    assert answer["lower_error"] is None

    said, days = _file(read, _range(-2))
    scale = 1000 if unit == "kWh" else 1
    forecast, plan = copied
    assert said[f"Pyracast hourly error, total ({unit})"] == pytest.approx(
        16 * (forecast - 10) * scale
    )
    assert said[f"First KGÜP hourly error, total ({unit})"] == float(16 * (plan - 10) * scale)
    assert f"Pyracast and first KGÜP hourly error, total ({unit})" not in said
    assert said["KGÜP"] == (
        "The first version filed for the day. "
        "Rounded to the precision of the filed plan, "
        "the Pyracast forecast matches KGÜP on 2 of 2 days."
    )
    assert said[f"Production in compared hours ({unit})"] == 160 * scale
    assert [day["Status"] for day in days] == [
        "Match after rounding to KGÜP precision",
        "Match after rounding to KGÜP precision",
    ]
    assert [day[f"Production in compared hours ({unit})"] for day in days] == [80 * scale] * 2
    for day in days:
        assert day[f"Pyracast hourly error, total ({unit})"] == pytest.approx(
            8 * (forecast - 10) * scale
        )
        assert day[f"KGÜP hourly error, total ({unit})"] == float(8 * (plan - 10) * scale)


@pytest.mark.parametrize(
    ("own_day", "shown_closer", "closer"),
    [
        ((11, Decimal("13")), "forecast", "forecast"),
        ((13, Decimal("11")), "plan", "plan"),
        ((11.98, Decimal("11.99")), "forecast", "forecast"),
        ((11.982, Decimal("11.987")), "plan", None),
        ((8, Decimal("12.00")), "plan", None),
    ],
    ids=["ours", "the plan", "ours by little", "against the shown figures", "equal"],
)
def test_the_closer_side_rests_on_the_days_with_a_plan_of_their_own(
    series_reads: SeriesReads,
    own_day: tuple[float, Decimal],
    shown_closer: str,
    closer: str | None,
) -> None:
    read = series_reads
    _day(read, -3, *ROUNDED_DOWN)
    _day(read, -2, *ROUNDED_DOWN)
    _day(read, -1, *own_day)

    answer = read.read("performance", **_range(-3))
    totals = {
        "forecast": answer["forecast_error_total_mwh"],
        "plan": answer["plan_error_total_mwh"],
    }
    assert min(totals, key=lambda side: totals[side]) == shown_closer
    assert totals["forecast"] != totals["plan"]
    assert answer["lower_error"] == closer

    said, days = _file(read, _range(-3))
    assert said["KGÜP"] == (
        "The first version filed for the day. "
        "Rounded to the precision of the filed plan, "
        "the Pyracast forecast matches KGÜP on 2 of 3 days."
    )
    assert said["First KGÜP hourly error, total (MWh)"] == pytest.approx(totals["plan"], abs=0.005)
    assert [day["Status"] for day in days] == [
        "Match after rounding to KGÜP precision",
        "Match after rounding to KGÜP precision",
        None,
    ]
    assert _file(read, _range(-3), "tr")[0]["KGÜP"] == (
        "Gün için girilen ilk sürüm. "
        "KGÜP hassasiyetine yuvarlanan Pyracast tahmini "
        "3 günün 2 gününde planla eşleşiyor."
    )


def test_a_day_too_short_to_be_recognised_decides_nothing_beside_copied_days(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _day(read, -2, *ROUNDED_DOWN)
    _day(read, -1, *ROUNDED_DOWN, hours=range(10, 13))

    answer = read.read("performance", **_range(-2))
    copied, short = answer["days"]
    assert copied["plan_matches_forecast"]["kind"] == "compared"
    assert short["plan_matches_forecast"] is None
    assert short["lower_error"] == "plan"
    assert answer["lower_error"] is None


def test_one_copied_day_keeps_both_errors_alone_and_in_a_range(series_reads: SeriesReads) -> None:
    read = series_reads
    _day(read, -2, *ROUNDED_DOWN, actual=8)

    answer = read.read("performance", **_range(-3, -2))
    assert (answer["requested_days"], answer["compared_days"]) == (2, 1)
    assert answer["lower_error"] is None
    for query in (_range(-3, -2), _range(-2, -2)):
        said, days = _file(read, query, "tr")
        assert said["Pyracast saatlik hata, toplam (MWh)"] == 32.032
        assert said["İlk KGÜP saatlik hata, toplam (MWh)"] == 32
        assert said["Pyracast Hata / üretim (%)"] == days[-1]["Pyracast Hata / üretim (%)"] == 50.1
        assert said["İlk KGÜP Hata / üretim (%)"] == days[-1]["KGÜP Hata / üretim (%)"] == 50
        assert days[-1]["Durum"] == "KGÜP hassasiyetine yuvarlan\u0131nca eşleşiyor"
        assert said["KGÜP"] == (
            "Gün için girilen ilk sürüm. "
            "KGÜP hassasiyetine yuvarlanan Pyracast tahmini "
            "karş\u0131laşt\u0131r\u0131lan tek günde planla eşleşiyor."
        )
        said, days = _file(read, query)
        assert (
            said["Pyracast Error / production (%)"]
            == days[-1]["Pyracast Error / production (%)"]
            == 50.1
        )
        assert (
            said["First KGÜP Error / production (%)"]
            == days[-1]["KGÜP Error / production (%)"]
            == 50
        )
        assert days[-1]["Status"] == "Match after rounding to KGÜP precision"
        assert said["KGÜP"] == (
            "The first version filed for the day. "
            "Rounded to the precision of the filed plan, "
            "the Pyracast forecast matches KGÜP on the only day compared."
        )


def test_a_plan_equal_to_another_forecast_of_ours_keeps_the_closer_side(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    for offset in (-2, -1):
        _day(read, offset, 13, Decimal("13.00"), clock=time(8, 50))
        _forecast(read, offset, 11, hours=SUNNY, clock=time(9, 50))

    answer = read.read("performance", **_range(-2))
    assert [day["plan_matches_forecast"]["kind"] for day in answer["days"]] == ["other"] * 2
    assert answer["lower_error"] == "forecast"
    said, days = _file(read, _range(-2))
    assert "First KGÜP hourly error, total (MWh)" in said
    assert [day["Status"] for day in days] == [None, None]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_file_counts_each_hour_left_out_under_one_cause(
    series_reads: SeriesReads, language: str
) -> None:
    read = series_reads
    for offset in (-4, -3, -2):
        _day(read, offset, 11, Decimal("12"))
    # A forecast and production without a KGÜP, and yesterday without any value.
    read.meter(-5, 10)
    _forecast(read, -5, 11, hours=SUNNY, clock=time(9, 50))
    stop = plan_day_start(read, -4) + 9 * HOUR
    save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Outage",
        notes="",
        starts_at=stop,
        ends_at=stop + 3 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    observed = ProductionObservation.objects.filter(plant=read.plant)
    # Curtailment excludes all three readings, including one inside the stop.
    limited = list(observed.filter(starts_at__gte=stop + 2 * HOUR, starts_at__lt=stop + 5 * HOUR))
    observed.filter(pk__in=[row.pk for row in limited]).delete()
    for row in limited:
        row.pk, row.quality = None, "curtailed"
    ProductionObservation.objects.bulk_create(limited)
    observed.filter(starts_at=plan_day_start(read, -3) + 12 * HOUR).delete()

    query = _range(-5)
    answer = read.read("performance", **query)
    unplanned, stopped, gap, _, empty = answer["days"]
    assert unplanned["plan_state"] == "missing"
    assert empty["hours"] == []
    without_values = answer["daylight_intervals"] - sum(len(day["hours"]) for day in answer["days"])
    missing = len(unplanned["hours"]) + 1 + without_values
    left_out = answer["daylight_intervals"] - answer["compared_intervals"]
    assert without_values > 0
    assert left_out == 3 + missing
    assert stopped["compared_intervals"] == len(stopped["hours"]) - 3
    assert gap["compared_intervals"] == len(gap["hours"]) - 1

    said, days = _file(read, query, language)
    if language == "tr":
        assert said["Say\u0131lmayan"] == (
            f"{left_out} saat (k\u0131s\u0131tlama 3, veri eksik {missing})"
        )
        assert said["Haz\u0131rland\u0131ğ\u0131 gün"] == datetime(2026, 11, 9)
        production = "Karş\u0131laşt\u0131r\u0131lan saatlerde üretim (MWh)"
    else:
        assert said["Not counted"] == (f"{left_out} hours (curtailment 3, missing data {missing})")
        assert said["Prepared on"] == datetime(2026, 11, 9)
        production = "Production in compared hours (MWh)"
    assert said[production] == 10 * (5 + 7 + 8)
    assert [day[production] for day in days[1:]] == [50, 70, 80, None]


def test_the_file_of_a_plant_without_a_plan_names_only_the_causes_that_occur(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.meter(-1, 0, by_hour=dict.fromkeys(SUNNY, 10))
    _forecast(read, -1, 11, hours=SUNNY, clock=time(9, 50))
    said, [day] = _file(read, _range(-1))
    assert said["Production in compared hours (MWh)"] == 80
    assert day["Production in compared hours (MWh)"] == 80
    assert not {"KGÜP", "Not counted"} & said.keys()

    ProductionObservation.objects.filter(
        plant=read.plant, starts_at=plan_day_start(read, -1) + 12 * HOUR
    ).delete()
    assert _file(read, _range(-1))[0]["Not counted"] == "1 hour (missing data 1)"
