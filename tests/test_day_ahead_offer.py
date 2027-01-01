import json
from base64 import b64decode
from datetime import datetime, time
from decimal import Decimal
from io import BytesIO

import pytest
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE
from pyracast.incidents.operations import set_price_stops, settle_price_calls
from pyracast.incidents.price_calls import PriceCall
from pyracast.metering.models import MarketPrice, PriceSeries
from pyracast.method_forecasts import price_stops
from pyracast.method_forecasts.price_stop_rule import Basis, Decision
from pyracast.method_forecasts.price_stops import day_ahead_sales, sale_curve
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import Plant, PlantMethodFacts, RegimeOrigin, SchemeKind
from pyracast.plants.regime import RegimeRow, record_regime
from tests.support.domain import NOW, System
from tests.support.method_email import TOMORROW, issue, prepared_message
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT
from tests.support.price_stops import DAY, HOUR, grid_fee
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture


@pytest.mark.parametrize(
    ("basis", "limit", "minimum", "levels", "lots"),
    [
        (Basis.FEE, "273.62", "273.62", [0, 27361, 27362, 750000], [0, 0, -13, -13]),
        (Basis.FIRM, "450", "450.01", [0, 45000, 45001, 750000], [0, 0, -13, -13]),
        (Basis.LEARNED, "0", "0.01", [0, 1, 750000], [0, -13, -13]),
        (Basis.FEE, "0", "0", [0, 750000], [-13, -13]),
        (Basis.LEARNED, "410.435", "410.44", [0, 41043, 41044, 750000], [0, 0, -13, -13]),
        (Basis.FEE, "7500", "7500", [0, 749999, 750000], [0, 0, -13]),
        (Basis.FIRM, "7500", "7500.01", [0, 750000], [0, 0]),
    ],
)
def test_sale_starts_at_the_first_tick_the_plant_runs(
    basis: Basis, limit: str, minimum: str, levels: list[int], lots: list[int]
) -> None:
    curve = sale_curve(Decision(Decimal(limit), basis), (Decimal(0), Decimal(7500)))
    assert curve is not None
    assert curve.minimum == Decimal(minimum)
    assert [price * 100 for price in curve.levels] == levels
    assert curve.row(Decimal("1.25")) == lots
    assert curve.matched(Decimal("1.24999"), Decimal(minimum)) == Decimal("1.24999")
    assert curve.matched(Decimal("1.25"), Decimal(minimum) - Decimal("0.01")) == 0


def at(offset: int, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(local_day(offset), time(hour, minute), TIMEZONE)


def test_round_only_after_summing_all_four_quarters_and_never_fill_missing_energy() -> None:
    curve = sale_curve(Decision(Decimal(0), Basis.FEE), (Decimal(0), Decimal(7500)))
    assert curve is not None
    start = at(1, 0)
    intervals = [
        {
            "start": (start + q * HOUR / 4).isoformat(),
            "end": (start + (q + 1) * HOUR / 4).isoformat(),
            "energy_mwh": 0.04 if q // 4 == 12 else 0,
        }
        for q in range(96)
    ]
    result = {
        "resolution_minutes": 15,
        "intervals": intervals,
        "daylight": {"energy_mwh": 0.16, "windows": [(at(1, 12), at(1, 13))]},
    }
    offer = curve.offer(local_day(1), result)
    assert offer is not None
    assert offer["lots"][12] == [-2, -2]
    assert curve.offer(local_day(1), result | {"daylight": {}}) is None
    del intervals[49]
    assert curve.offer(local_day(1), result) is None


def market(
    system: System,
    plant: Plant,
    ends: int | None = None,
    *,
    seller: str = "self",
    level: str | None = "transmission",
    final: bool = True,
) -> None:
    from pyracast.market_rules.models import MarketDecision
    from pyracast.market_rules.register import Entry, record, revision

    decision = MarketDecision(
        first_day=local_day(-30),
        is_final=final,
        read_on=local_day(-30),
        recorded_at=NOW - 15 * DAY,
        title="Market bounds",
    )
    assert record(
        Entry(decision, {"market.priceFloor": Decimal(0), "market.priceCeiling": Decimal(4500)}),
        revision(),
    )
    record_regime(
        plant,
        (
            RegimeRow(
                entry=1,
                first_day=local_day(-30),
                licence_kind="licensed",
                grid_level=level,
                seller=seller,
                scheme=SchemeKind.MARKET if ends is None else SchemeKind.YEKDEM,
                scheme_ends_on=local_day(ends) if ends is not None else None,
            ),
        ),
        actor=system.member,
        origin=RegimeOrigin.WORKSPACE,
        revision=1,
        recorded_at=NOW - 10 * DAY,
    )


@pytest.mark.django_db(transaction=True)
def test_same_round_is_scored_as_sold_only_after_final_prices(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(price_stops, "OFFERS_FROM", local_day(-1))

    read = series_reads
    market(read.system, read.plant)
    grid_fee(local_day(-5), NOW - 6 * DAY, transmission="273.62")
    read.meter(-1, 0, by_hour={11: 1, 12: 2})
    read.issue(
        -1, slot_at=at(-2, 10), issued_at=at(-2, 11), power_mw=0, by_hour={11: 1.25, 12: 2.24}
    )
    # An instruction at the deadline cannot change the morning offer.
    monkeypatch.setattr(timezone, "now", lambda: at(-2, 12, 30))
    set_price_stops(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        automatic=True,
        own_limit=Decimal(400),
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    before = read.compare(-1, -1, gate="sale")[0]
    assert before["forecast_error_total_mwh"] is None
    assert before["reason"] == "missing_price"
    for h in range(24):
        MarketPrice.objects.create(
            series=PriceSeries.DAY_AHEAD,
            starts_at=at(-1, h),
            publication=1,
            price=Decimal("273.61" if h == 11 else "273.62"),
            first_seen_at=NOW,
        )
    monkeypatch.setattr(timezone, "now", lambda: at(-2, 14, 5))
    with transaction.atomic():
        start = at(-1, 0)
        settle_price_calls(
            Plant.objects.select_related("region").get(pk=read.plant.pk),
            (start, start + DAY),
            PriceCall(
                "rule", Decimal(400), {"scheme": "market"}, ((at(-1, 12), Decimal("273.62")),)
            ),
        )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    [sale] = read.compare(-1, -1, gate="sale")
    rows = {datetime.fromisoformat(r["start"]).astimezone(TIMEZONE).hour: r for r in sale["hours"]}
    assert rows[11]["forecast_energy_mwh"] == 0
    assert rows[11]["rejected_price"] == 273.61
    assert rows[12]["forecast_energy_mwh"] == 2.24
    assert rows[12]["price_stop"]
    assert "rejected_price" not in rows[12]
    assert sale["forecast_error_total_mwh"] == 1.24
    query = {
        "start_date": local_day(-1).isoformat(),
        "end_date": local_day(-1).isoformat(),
        "gate": "sale",
    }
    file = read.client.get(read.path("performance/export"), query)
    header, *hours = load_workbook(BytesIO(file.content))["Hours"].values
    quantity = header.index("Day-ahead forecast (MWh)")
    price = header.index("PTF (TL/MWh)")
    assert [
        (row[quantity], row[price])
        for row in hours
        if isinstance(row[1], (time, datetime)) and row[1].hour in (11, 12)
    ] == [
        (0, 273.61),
        (2.24, 273.62),
    ]
    MarketPrice.objects.create(
        series=PriceSeries.DAY_AHEAD,
        starts_at=at(-1, 11),
        publication=2,
        price=Decimal("273.62"),
        first_seen_at=NOW,
    )
    [corrected] = read.compare(-1, -1, gate="sale")
    assert corrected["forecast_error_total_mwh"] == 0.49
    [plan] = read.compare(-1, -1)
    assert plan["forecast_error_total_mwh"] == 2.25


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
def test_support_ends_today_and_tomorrow_has_an_upload_until_sale_close(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    market(read.system, read.plant, ends=0)
    grid_fee(local_day(1), NOW - 6 * DAY, transmission="273.62")
    read.issue(1, slot_at=at(0, 10), issued_at=at(0, 11), power_mw=0, by_hour={12: 1.25})
    monkeypatch.setattr(timezone, "now", lambda: at(0, 12))
    shown = read.forecast(1)
    offer = shown["offer"]
    assert offer["upload"] is True
    assert offer["minimum"] == 273.62
    assert offer["levels"] == [0, 273.61, 273.62, 4500]
    assert len(offer["lots"]) == 24
    assert offer["lots"][12] == [0, 0, -13, -13]
    assert offer["lots"][0] == [0] * 4
    query = {
        "date": local_day(1).isoformat(),
        "expected_stamp": shown["figure_stamp"],
        "offer": "273.62",
    }
    path = read.path("forecast/export")
    response = read.client.get(path, query)
    assert response.status_code == 200
    book = load_workbook(BytesIO(response.content))
    assert book.sheetnames == ["Saatlik"]
    sheet = book["Saatlik"]
    assert sheet["C11"].value == "TRY"
    assert [c.value for c in sheet[12][2:]] == offer["levels"]
    assert [[c.value for c in row[2:]] for row in sheet.iter_rows(min_row=13)] == offer["lots"]
    normal = read.client.get(path, {"date": local_day(1).isoformat()})
    assert "Lowest price 273.62 TL/MWh" in workbook_text(normal.content)
    assert read.client.get(path, query | {"offer": "273.61"}).status_code == 409
    monkeypatch.setattr(timezone, "now", lambda: at(0, 12, 30))
    assert not read.forecast(1).get("offer")
    assert read.client.get(path, query).status_code == 409


def workbook_text(data: bytes) -> str:
    return " ".join(
        str(cell) for row in load_workbook(BytesIO(data)).worksheets[0].values for cell in row
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
def test_the_morning_mail_and_attachment_take_the_firms_inclusive_limit(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, plant, delivery, facts = method_email
    market(system, plant)
    grid_fee(TOMORROW, NOW, transmission="273.62")
    set_price_stops(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        automatic=True,
        own_limit=Decimal("355.70"),
    )
    issue(facts, TOMORROW, SLOT - HOUR, 5)
    message = json.loads(prepared_message(delivery.pk))
    expected = "Lowest price 355.71 TL/MWh"
    assert expected in message["body"]
    assert expected in message["html"]
    assert "Offer (lots)" in message["body"]
    assert "-50" in message["body"]
    assert "Offer (lots)" in workbook_text(b64decode(message["attachment_base64"]))
    assert expected in workbook_text(b64decode(message["attachment_base64"]))


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
@pytest.mark.parametrize("pay", ["fixed", "unknown", "off"])
def test_no_offer_for_protected_unknown_or_disabled_pay(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, pay: str
) -> None:
    read = series_reads
    if pay != "unknown":
        market(read.system, read.plant, ends=1 if pay == "fixed" else None)
    monkeypatch.setattr(timezone, "now", lambda: at(0, 10))
    enabled = pay != "off"
    set_price_stops(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        automatic=enabled,
        own_limit=Decimal(300) if enabled else None,
    )
    read.issue(1, slot_at=at(0, 10), issued_at=at(0, 11))
    monkeypatch.setattr(timezone, "now", lambda: at(0, 12))
    assert "offer" not in read.forecast(1)


@pytest.mark.django_db(transaction=True)
def test_a_tariff_recorded_after_close_cannot_reprice_an_offer(series_reads: SeriesReads) -> None:
    read = series_reads
    market(read.system, read.plant)
    closed = datetime(2027, 1, 2, 12, 30, tzinfo=TIMEZONE)
    day = (closed + DAY).date()
    grid_fee(day, closed - HOUR, transmission="273.62")
    grid_fee(day, closed, transmission="360")
    sale = day_ahead_sales(read.plant, (day - DAY, day), closed + 2 * DAY)
    assert set(sale) == {day}
    assert sale[day].curve.minimum == Decimal("273.62")


def prices(offset: int) -> None:
    cheap = {11: "120", 12: "100.5", 13: "150"}
    MarketPrice.objects.bulk_create(
        MarketPrice(
            series=PriceSeries.DAY_AHEAD,
            starts_at=at(offset, h),
            publication=1,
            price=Decimal(cheap.get(h, "2000")),
            first_seen_at=at(offset - 1, 14),
        )
        for h in range(24)
    )


@pytest.mark.django_db(transaction=True)
def test_november_four_to_eight_live_rounds_never_offered_the_later_fee(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    market(read.system, read.plant)
    grid_fee(local_day(-20), NOW - HOUR, transmission="170.39")
    energy = dict(enumerate([1.234, 3.337, 5.281, 6.449, 6.851, 6.149, 4.433, 2.349, 0.648], 8))
    for offset in range(-5, 0):
        read.issue(
            offset,
            slot_at=at(offset - 1, 10),
            issued_at=at(offset - 1, 11),
            power_mw=0,
            by_hour=energy,
        )
        read.meter(offset, 0, by_hour=energy)
        prices(offset)
    result = read.read("performance", start_date="2026-11-04", end_date="2026-11-08", gate="sale")
    assert result["forecast_error_share"] == 0
    assert "sale" not in result["gates"]


@pytest.mark.django_db(transaction=True)
def test_only_recalculated_days_keep_model_labels(series_reads: SeriesReads) -> None:
    read = series_reads
    market(read.system, read.plant)
    grid_fee(local_day(-20), NOW - HOUR, transmission="170.39")
    read.retrospective(-1, time(10), power_mw=5)
    read.meter(-1, 5)
    prices(-1)
    query = {"start_date": "2026-11-08", "end_date": "2026-11-08"}
    result = read.read("performance", **query)
    assert result["gates"] == []
    assert result["gate"] is None
    assert "Model forecast" in workbook_text(
        read.client.get(read.path("performance/export"), query).content
    )
    read.issue(-2, slot_at=at(-3, 10), issued_at=at(-3, 11))
    read.issue(-2, slot_at=at(-3, 14), issued_at=at(-3, 15))
    read.meter(-2)
    rows = read.compare(-2, -1, gate="sale")
    assert any(hour.get("rejected_price") == 120 for row in rows for hour in row["hours"])


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
@pytest.mark.parametrize("shared", ["aggregator", "another", "alone"])
def test_the_upload_is_only_for_the_companys_single_offer(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, shared: str
) -> None:
    from tests.support.meter_periods import second_plant

    read = series_reads
    market(
        read.system,
        read.plant,
        seller="aggregator" if shared == "aggregator" else "self",
        level=None,
    )
    if shared == "another":
        other = second_plant(read.system, monkeypatch)
        record_regime(
            other,
            (
                RegimeRow(
                    entry=1,
                    first_day=local_day(-20),
                    licence_kind="licensed",
                    seller="self",
                    scheme=SchemeKind.YEKDEM,
                    scheme_ends_on=local_day(0),
                ),
            ),
            actor=read.system.member,
            origin=RegimeOrigin.WORKSPACE,
            revision=1,
            recorded_at=NOW - 10 * DAY,
        )
    grid_fee(local_day(1), NOW - 6 * DAY, transmission="273.62", distribution="223.43")
    read.issue(1, slot_at=at(0, 10), issued_at=at(0, 11))
    monkeypatch.setattr(timezone, "now", lambda: at(0, 12))
    offer = read.forecast(1)["offer"]
    assert len(offer["lots"]) == 24
    assert offer["upload"] == (shared == "alone")
    assert offer["grid_unknown"] is True
    assert read.client.get(
        read.path("forecast/export"), {"date": local_day(1).isoformat(), "offer": "223.43"}
    ).status_code == (200 if shared == "alone" else 409)


def broken(*args: object) -> None:
    raise ValueError("offer failed")


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
def test_broken_offer_leaves_the_forecast_and_workbook(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    market(read.system, read.plant)
    read.issue(1, slot_at=at(0, 10), issued_at=at(0, 11))
    monkeypatch.setattr(timezone, "now", lambda: at(0, 12))
    monkeypatch.setattr(price_stops, "inputs", broken)
    assert "offer" not in read.forecast(1)
    file = read.client.get(read.path("forecast/export"), {"date": local_day(1).isoformat()})
    assert "Lowest price" not in workbook_text(file.content)
    assert caplog.text.count("hourly_offer_failed") == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
def test_broken_offer_leaves_the_mail_and_attachment(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant, delivery, facts = method_email
    market(system, plant)
    issue(facts, TOMORROW, SLOT - HOUR, 5)
    monkeypatch.setattr(price_stops, "inputs", broken)
    message = json.loads(prepared_message(delivery.pk))
    assert "Lowest price" not in message["body"]
    assert "Offer (lots)" not in workbook_text(b64decode(message["attachment_base64"]))
    assert caplog.text.count("hourly_offer_failed") == 1


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(price_stops, "OFFERS_FROM", local_day(-1))


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
def test_disabled_stops_leave_same_round_joined(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    market(read.system, read.plant)
    grid_fee(local_day(-5), NOW - 6 * DAY, transmission="273.62")
    monkeypatch.setattr(timezone, "now", lambda: at(-2, 10))
    set_price_stops(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        automatic=False,
        own_limit=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    read.issue(-1, slot_at=at(-2, 10), issued_at=at(-2, 11))
    read.meter(-1)
    result = read.read("performance", start_date="2026-11-08", end_date="2026-11-08", gate="sale")
    assert result["gates"] == ["plan", "intraday"]
    assert result["gate"] == "plan"


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
def test_a_broken_sale_read_leaves_comparison_export(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    market(read.system, read.plant)
    read.issue(-1, slot_at=at(-2, 10), issued_at=at(-2, 11), power_mw=3)
    read.meter(-1, 3)
    monkeypatch.setattr(price_stops, "inputs", broken)
    file = read.client.get(
        read.path("performance/export"), {"start_date": "2026-11-08", "end_date": "2026-11-08"}
    )
    assert "KGÜP forecast" in workbook_text(file.content)
    assert caplog.text.count("hourly_offer_failed") == 1


@pytest.mark.django_db(transaction=True)
def test_model_delivery_uses_the_choice_still_in_force_at_midnight(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    market(read.system, read.plant, ends=-3)
    grid_fee(local_day(-5), NOW - HOUR, transmission="170.39")
    for hour, limit in [(11, 400), (17, 300)]:
        monkeypatch.setattr(timezone, "now", lambda hour=hour: at(-2, hour))
        set_price_stops(
            Member(read.system.member),
            read.system.tenant.pk,
            read.system.region.pk,
            read.plant.pk,
            automatic=True,
            own_limit=Decimal(limit),
        )
    days = [local_day(i) for i in (-3, -2, -1)]
    sales = day_ahead_sales(read.plant, days, NOW, days)
    assert {day: sale.curve.minimum for day, sale in sales.items()} == {
        local_day(-2): Decimal("170.39"),
        local_day(-1): Decimal("300.01"),
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("launched")
def test_unconfirmed_bounds_withhold_the_offer(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    market(read.system, read.plant, final=False)
    grid_fee(local_day(1), NOW - 6 * DAY, transmission="273.62")
    read.issue(1, slot_at=at(0, 10), issued_at=at(0, 11))
    monkeypatch.setattr(timezone, "now", lambda: at(0, 12))
    assert "offer" not in read.forecast(1)
