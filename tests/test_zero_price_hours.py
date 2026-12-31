from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.incidents.operations import save_incident
from pyracast.metering.models import MarketPrice, PriceSeries
from pyracast.plants.models import LicenceKind, RegimeOrigin, SchemeKind, SellerKind
from pyracast.plants.regime import RegimeRow, record_regime
from tests.support.domain import NOW, make_system
from tests.support.series_reads import HOUR, SeriesReads, local_day, plan_day_start
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
# Night, zero, negative, small and ordinary, by the local hour.
MIXED = {2: "0", 10: "0", 11: "-4.5", 12: "0.01", 13: "500"}


def _row(
    scheme: str | None,
    licence: str = LicenceKind.LICENSED,
    *,
    since: int = -30,
    entry: int = 1,
    ends_on: date | None = None,
) -> RegimeRow:
    licensed = licence == LicenceKind.LICENSED
    return RegimeRow(
        entry=entry,
        first_day=local_day(since),
        licence_kind=licence,
        seller=SellerKind.SELF if licensed else SellerKind.INCUMBENT_SUPPLIER,
        scheme=scheme,
        scheme_ends_on=ends_on,
    )


MARKET = _row(SchemeKind.MARKET)


def _pay(read: SeriesReads, *rows: RegimeRow) -> None:
    record_regime(
        read.plant,
        rows or (MARKET,),
        actor=read.system.member,
        origin=RegimeOrigin.WORKSPACE,
        revision=1,
        recorded_at=NOW,
    )


def _prices(
    read: SeriesReads,
    offset: int,
    by_hour: Mapping[int, str],
    *,
    publication: int = 1,
    correction: bool = False,
) -> None:
    start = plan_day_start(read, offset)
    MarketPrice.objects.bulk_create(
        MarketPrice(
            series=PriceSeries.DAY_AHEAD,
            starts_at=start + hour * HOUR,
            publication=publication,
            price=Decimal(by_hour.get(hour, "1500")),
            first_seen_at=NOW,
        )
        for hour in (by_hour if correction else range(24))
    )


def _local(moment: str) -> int:
    return datetime.fromisoformat(moment).astimezone(ISTANBUL).hour


def _marked(day: Mapping[str, Any]) -> list[int]:
    return [_local(row["start"]) for row in day["hours"] if row.get("zero_price")]


def _on_forecast(read: SeriesReads, offset: int) -> list[int]:
    return [_local(start) for start in read.forecast(offset)["zero_price_hours"]]


def _produced(read: SeriesReads, *offsets: int) -> None:
    for offset in offsets:
        read.meter(offset)
        read.issue(offset)


def test_daylight_hours_at_zero_or_less_are_marked_on_both_screens(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _pay(read)
    _produced(read, -2, -1)
    [_, before] = read.compare(-2, -1)
    assert _marked(before) == []
    _prices(read, -1, MIXED)
    MarketPrice.objects.create(
        series=PriceSeries.SYSTEM_MARGINAL,
        starts_at=plan_day_start(read, -1) + 14 * HOUR,
        publication=1,
        price=0,
        first_seen_at=NOW,
    )

    [unpriced, marked] = read.compare(-2, -1)

    assert _marked(unpriced) == []
    assert _marked(marked) == [10, 11]
    assert _on_forecast(read, -1) == [10, 11]
    # The mark changes no figure and no score.
    hours = [
        {key: value for key, value in row.items() if key != "zero_price"} for row in marked["hours"]
    ]
    assert {**marked, "hours": hours} == before

    # A correction by the market stands in for the price it replaces.
    _prices(read, -1, {10: "35", 13: "0"}, publication=2, correction=True)
    [corrected] = read.compare(-1, -1)
    assert _marked(corrected) == _on_forecast(read, -1) == [11, 13]


def test_today_and_tomorrow_are_marked_once_their_prices_are_final(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _pay(read)
    read.issue(0)
    read.issue(1)
    _prices(read, 0, {11: "0"})

    assert _on_forecast(read, 0) == [11]
    assert _on_forecast(read, 1) == []

    _prices(read, 1, MIXED)
    assert _on_forecast(read, 1) == [10, 11]


@pytest.mark.parametrize(
    "pay",
    [
        (_row(SchemeKind.YEKDEM),),
        (_row(SchemeKind.OTHER),),
        (_row(None),),
        (_row(SchemeKind.UNLICENSED_PURCHASE, LicenceKind.UNLICENSED),),
        (),
    ],
    ids=["fixed", "other", "unknown", "unlicensed", "undeclared"],
)
def test_a_plant_with_fixed_or_unknown_pay_has_no_mark_and_reads_no_price(
    series_reads: SeriesReads, pay: tuple[RegimeRow, ...]
) -> None:
    read = series_reads
    if pay:
        _pay(read, *pay)
    _produced(read, -1)
    _prices(read, -1, MIXED)

    with CaptureQueriesContext(connection) as queries:
        [day] = read.compare(-1, -1)
        assert _marked(day) == _on_forecast(read, -1) == []
    assert not [row for row in queries if "marketprice" in row["sql"]]
    assert "PTF (TL/MWh)" not in _hour_sheet(read, -1, -1)[0]


def test_the_pay_of_each_day_decides_where_it_changes_within_the_range(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    fixed = _row(SchemeKind.YEKDEM, since=-2, entry=2, ends_on=local_day(-2))
    _pay(read, MARKET, fixed)
    _produced(read, -3, -2, -1)
    for offset in (-3, -2, -1):
        _prices(read, offset, MIXED)

    assert [_marked(day) for day in read.compare(-3, -1)] == [[10, 11], [], [10, 11]]
    assert [_on_forecast(read, offset) for offset in (-3, -2, -1)] == [[10, 11], [], [10, 11]]

    header, *rows = _hour_sheet(read, -3, -1)
    price = header.index("PTF (TL/MWh)")
    by_day = {
        day: {row[1].hour: row[price] for row in rows if row[0].date() == day}
        for day in {row[0].date() for row in rows}
    }
    assert set(by_day[local_day(-2)].values()) == {None}
    for offset in (-3, -1):
        shown = by_day[local_day(offset)]
        assert {hour: shown[hour] for hour in (9, 10, 11, 12, 13)} == {
            9: 1500,
            10: 0,
            11: -4.5,
            12: 0.01,
            13: 500,
        }


def test_the_pay_of_another_firm_marks_nothing_and_its_plant_stays_closed(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _pay(read, _row(SchemeKind.YEKDEM))
    _produced(read, -1)
    _prices(read, -1, MIXED)
    other = make_system(label="other")
    client = Client()
    client.force_login(other.member)

    for endpoint, query in (
        ("forecast", {"date": local_day(-1).isoformat()}),
        (
            "performance",
            {"start_date": local_day(-1).isoformat(), "end_date": local_day(-1).isoformat()},
        ),
    ):
        response = client.get(read.path(endpoint), query)
        assert response.status_code == 403
        assert "zero_price" not in response.content.decode()
    assert _on_forecast(read, -1) == []


def _stop(read: SeriesReads, kind: str, hour: int) -> None:
    start = plan_day_start(read, -1) + hour * HOUR
    save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=kind,
        title="",
        notes="",
        starts_at=start,
        ends_at=start + 2 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )


def test_an_hour_says_whether_low_prices_alone_stopped_the_plant(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _pay(read)
    read.meter(-1, by_hour=dict.fromkeys((9, 10, 11, 12), 0))
    read.issue(-1)
    _prices(read, -1, MIXED)
    _stop(read, "price", 9)
    _stop(read, "fault", 11)

    [day] = read.compare(-1, -1)

    told = {
        _local(row["start"]): (row["outage"], row.get("price_stop"), row.get("zero_price"))
        for row in day["hours"]
        if _local(row["start"]) in (8, 9, 10, 11, 12)
    }
    assert told == {
        8: (False, None, None),
        9: (True, True, None),
        10: (True, True, True),
        11: (True, None, True),
        12: (True, None, None),
    }


def test_the_days_of_a_range_take_one_read_of_the_prices(series_reads: SeriesReads) -> None:
    read = series_reads
    _pay(read)
    _produced(read, -3, -2, -1)
    for offset in (-3, -2, -1):
        _prices(read, offset, MIXED)

    for asked in (lambda: read.compare(-3, -1), lambda: _on_forecast(read, -1)):
        with CaptureQueriesContext(connection) as queries:
            asked()
        assert len([row for row in queries if "marketprice" in row["sql"]]) == 1


def _hour_sheet(read: SeriesReads, first: int, last: int) -> list[tuple[Any, ...]]:
    response = read.client.get(
        read.path("performance/export"),
        {"start_date": local_day(first).isoformat(), "end_date": local_day(last).isoformat()},
    )
    assert response.status_code == 200, response.content
    return list(load_workbook(BytesIO(response.content))["Hours"].values)
