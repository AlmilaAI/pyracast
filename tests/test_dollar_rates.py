from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from django.db import IntegrityError, transaction
from django.db.models import DecimalField, Value
from django.db.models.functions import Cast
from django.urls import reverse
from psycopg.errors import CheckViolation

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.background.failures import Deferrals
from pyracast.market_rules import dollar_rates
from pyracast.market_rules.central_bank import Bulletin, BulletinError, parse_bulletin
from pyracast.market_rules.dollar_rates import (
    DOLLAR_RATE_UNREAD,
    FIRST_DAY,
    deliver_dollar_rates,
    dispatch_dollar_rates,
    rates_between,
)
from pyracast.market_rules.models import DollarRate
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantRegime, PlantRegimeRow
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime
from tests.support.api import verified_admin
from tests.support.delivery_health import alarm_count
from tests.support.domain import make_system, plant_today

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
NOON = datetime(2026, 1, 13, 9, tzinfo=UTC)
# The bank's own answers for the turn of the year; the other days had no bulletin.
ISSUED = {
    date(2025, 12, 31): ("2025/249", "42.8457"),
    date(2026, 1, 2): ("2026/1", "42.8810"),
    date(2026, 1, 5): ("2026/2", "42.9326"),
    date(2026, 1, 6): ("2026/3", "42.9500"),
    date(2026, 1, 7): ("2026/4", "42.9600"),
    date(2026, 1, 8): ("2026/5", "42.9700"),
    date(2026, 1, 9): ("2026/6", "42.9800"),
    date(2026, 1, 12): ("2026/7", "43.0100"),
}


def bulletin(day: date, number: str = "2026/1", buying: str = "42.8810") -> bytes:
    """The bank's file, with the first two of its currencies."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<?xml-stylesheet type="text/xsl" href="isokur.xsl"?>\n'
        f'<Tarih_Date Tarih="{day:%d.%m.%Y}" Date="{day:%m/%d/%Y}"  Bulten_No="{number}" >\n'
        '<Currency CrossOrder="0" Kod="USD" CurrencyCode="USD">'
        f"<Unit>1</Unit><Isim>ABD DOLARI</Isim><ForexBuying>{buying}</ForexBuying>"
        "<ForexSelling>99.9999</ForexSelling><BanknoteBuying>88.8888</BanknoteBuying></Currency>\n"
        '<Currency CrossOrder="1" Kod="AUD" CurrencyCode="AUD">'
        "<Unit>1</Unit><ForexBuying>28.5000</ForexBuying></Currency>\n"
        "</Tarih_Date>"
    ).encode()


class Bank:
    """Answers as the bank does: a file for a day with a bulletin and 404 for any other."""

    def __init__(self, issued: Mapping[date, tuple[str, str]]) -> None:
        self.issued = dict(issued)
        self.asked: list[date] = []
        self.broken: dict[date, Callable[[httpx.Request], httpx.Response]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.tcmb.gov.tr"
        _, folder, month, name = request.url.path.split("/")
        day = datetime.strptime(name, "%d%m%Y.xml").date()
        assert (folder, month) == ("kurlar", f"{day:%Y%m}")
        self.asked.append(day)
        if day in self.broken:
            return self.broken[day](request)
        if day not in self.issued:
            return httpx.Response(404, text="<html>Sayfa yok</html>")
        return httpx.Response(200, content=bulletin(day, *self.issued[day]))


@pytest.fixture
def bank(monkeypatch: pytest.MonkeyPatch) -> Bank:
    answering = Bank(ISSUED)
    real = httpx.Client

    def client(**options: Any) -> httpx.Client:
        assert options["follow_redirects"] is False
        assert options["trust_env"] is False
        return real(**options, transport=httpx.MockTransport(answering))

    monkeypatch.setattr("pyracast.market_rules.central_bank.httpx.Client", client)
    at(monkeypatch, NOON)
    return answering


@pytest.fixture(autouse=True)
def nothing_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dollar_rates, "ASKED", Deferrals(timedelta(hours=1)))


def at(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    monkeypatch.setattr("pyracast.market_rules.dollar_rates.timezone.now", lambda: now)


def asked_every_hour(monkeypatch: pytest.MonkeyPatch, first: datetime, hours: int) -> datetime:
    """The dispatcher and a worker that takes each job at once; returns the next hour."""
    worker = MagicMock()
    worker.send.side_effect = deliver_dollar_rates
    for after in range(hours):
        at(monkeypatch, first + after * HOUR)
        dispatch_dollar_rates(worker, now=first + after * HOUR)
    return first + hours * HOUR


def alarms(now: datetime) -> bool:
    return alarm_count(DOLLAR_RATE_UNREAD, now) == 1


def no_bulletin(_: httpx.Request) -> httpx.Response:
    return httpx.Response(404)


def supported_plant() -> Plant:
    system = make_system()
    return create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", production_start=plant_today()),
        Values(10.0, 12.0),
        regime=InitialRegime("licensed", "self", scheme="yekdem"),
    )


def test_each_day_that_is_over_is_read_once(bank: Bank, monkeypatch: pytest.MonkeyPatch) -> None:
    deliver_dollar_rates(0)

    days = [FIRST_DAY + back * DAY for back in range(13)]
    assert bank.asked[0] == days[-1]
    assert sorted(bank.asked) == days
    assert {
        row.day: (row.bulletin, str(row.buying.quantize(Decimal("0.0001"))))
        for row in DollarRate.objects.filter(buying__isnull=False)
        if row.buying is not None
    } == ISSUED
    empty = DollarRate.objects.filter(buying=None, bulletin=None)
    assert sorted(empty.values_list("day", flat=True)) == sorted(set(days) - ISSUED.keys())

    # Until the day has ended in Istanbul its bulletin may still come, so 404 would say nothing.
    bank.asked.clear()
    at(monkeypatch, datetime(2026, 1, 13, 20, 59, tzinfo=UTC))
    deliver_dollar_rates(0)
    assert bank.asked == []
    at(monkeypatch, datetime(2026, 1, 13, 21, tzinfo=UTC))
    deliver_dollar_rates(0)
    assert bank.asked == [date(2026, 1, 13)]


def test_a_day_without_a_bulletin_has_the_rate_of_the_last_one(bank: Bank) -> None:
    deliver_dollar_rates(0)

    rates = rates_between(date(2026, 1, 1), date(2026, 1, 12))
    assert rates[date(2026, 1, 1)] == Decimal("42.8457")
    assert rates[date(2026, 1, 2)] == Decimal("42.881")
    # A weekend.
    assert rates[date(2026, 1, 3)] == rates[date(2026, 1, 4)] == Decimal("42.881")
    assert rates[date(2026, 1, 5)] == Decimal("42.9326")
    assert len(rates) == 12


def test_the_console_shows_the_last_rate_that_was_read(bank: Bank) -> None:
    client, _ = verified_admin()
    page = reverse("admin:workspace_market_rules")
    assert "Not read yet" in client.get(page).text

    deliver_dollar_rates(0)
    shown = client.get(page).text
    assert "<b>43.0100 TL</b> · 12 Jan 2026 · 2026/7" in shown
    assert "Not read yet" not in shown


def test_a_rate_is_carried_for_ten_days_and_never_over_an_unread_one() -> None:
    first = date(2026, 3, 2)
    DollarRate.objects.create(day=first, buying=Decimal(50), bulletin="2026/40", read_at=NOON)
    DollarRate.objects.bulk_create(
        DollarRate(day=first + after * DAY, read_at=NOON) for after in range(1, 13)
    )
    rates = rates_between(first - DAY, first + 12 * DAY)
    assert list(rates) == [first + after * DAY for after in range(11)]
    assert rates_between(first + 10 * DAY, first + 10 * DAY) == {first + 10 * DAY: 50}
    assert rates_between(first + 11 * DAY, first + 12 * DAY) == {}

    # Nobody knows whether the unread day had a bulletin.
    DollarRate.objects.get(day=first + 2 * DAY).delete()
    assert list(rates_between(first, first + 4 * DAY)) == [first, first + DAY]


def broken_answers() -> dict[str, Callable[[httpx.Request], httpx.Response]]:
    day = date(2026, 1, 6)

    def silent(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no answer")

    def said(content: bytes, status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
        return lambda _: httpx.Response(status, content=content)

    good = bulletin(day, "2026/3", "42.9500")
    entity = b'<!DOCTYPE Tarih_Date [<!ENTITY rate "42.95">]>\n<Tarih_Date'
    return {
        "no answer": silent,
        "server error": said(b"", 503),
        "moved": lambda _: httpx.Response(302, headers={"Location": "https://example.com/"}),
        "too large": said(good + b" " * 65_536),
        "not XML": said(b"<html><p>Bak\xc4\xb1m</html>"),
        "entities": said(good.replace(b"<Tarih_Date", entity, 1)),
        "another day": said(bulletin(day - DAY, "2026/2", "42.9326")),
        "no number": said(bulletin(day, "", "42.9500")),
        "no dollar": said(good.replace(b'Kod="USD"', b'Kod="CAD"', 1)),
        "two dollars": said(good.replace(b'Kod="AUD"', b'Kod="USD"', 1)),
        "two rates": said(good.replace(b"<Isim>", b"<ForexBuying>52</ForexBuying><Isim>", 1)),
        "two units": said(good.replace(b"<Isim>", b"<Unit>1</Unit><Isim>", 1)),
        "unknown encoding": said(good.replace(b"UTF-8", b"bank-9", 1)),
        "unreadable encoding": said(good.replace(b"UTF-8", b"utf-7", 1)),
        "no rate": said(bulletin(day, "2026/3", "")),
        "nought": said(bulletin(day, "2026/3", "0.0000")),
        "a comma": said(bulletin(day, "2026/3", "42,9500")),
        "per hundred": said(good.replace(b"<Unit>1<", b"<Unit>100<", 1)),
    }


@pytest.mark.parametrize("name", broken_answers())
def test_an_answer_that_cannot_be_read_is_no_holiday_and_holds_up_no_other_day(
    bank: Bank, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    day = date(2026, 1, 6)
    bank.broken[day] = broken_answers()[name]
    deliver_dollar_rates(0)

    assert not DollarRate.objects.filter(day=day).exists()
    assert rates_between(day, day + DAY) == {day + DAY: Decimal("42.96")}
    assert "dollar_rate_not_read day=2026-01-06" in caplog.text

    del bank.broken[day]
    bank.asked.clear()
    deliver_dollar_rates(0)
    assert bank.asked == [day]
    assert rates_between(day, day) == {day: Decimal("42.95")}


def test_a_bank_that_answers_nothing_is_left_alone_after_three_days(bank: Bank) -> None:
    for day in (FIRST_DAY + back * DAY for back in range(13)):
        bank.broken[day] = lambda _: httpx.Response(500)
    deliver_dollar_rates(0)
    assert len(bank.asked) == 3


@pytest.mark.parametrize("first", [date(2025, 12, 31), date(2026, 1, 5), date(2026, 1, 10)])
def test_three_days_that_cannot_be_read_hold_up_no_other_day(
    bank: Bank, monkeypatch: pytest.MonkeyPatch, first: date
) -> None:
    supported_plant()
    lost = [first + after * DAY for after in range(3)]
    bank.broken = {day: lambda _: httpx.Response(500) for day in lost}
    asked_every_hour(monkeypatch, NOON, 12)
    held = set(DollarRate.objects.values_list("day", flat=True))
    assert held == {FIRST_DAY + back * DAY for back in range(13)} - set(lost)


def test_a_reading_ends_while_its_worker_still_has_time(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _: 0.0 if len(bank.asked) < 4 else 101.0)
    deliver_dollar_rates(0)
    assert DollarRate.objects.count() == len(bank.asked) == 4


def test_an_address_that_moved_is_no_endless_holiday(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    supported_plant()
    bank.issued = {FIRST_DAY: ISSUED[FIRST_DAY]}
    later = asked_every_hour(monkeypatch, NOON, 1)
    assert list(rates_between(FIRST_DAY, date(2026, 1, 12))) == [
        FIRST_DAY + after * DAY for after in range(11)
    ]
    later = asked_every_hour(monkeypatch, later, 24)
    assert alarms(later)
    bank.issued = ISSUED
    later = asked_every_hour(monkeypatch, later, 1)
    assert DollarRate.objects.get(day=date(2026, 1, 12)).bulletin == "2026/7"


def test_a_day_that_the_numbers_skip_stays_unread_until_it_is_read(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    supported_plant()
    lost = date(2026, 1, 8)
    bank.broken[lost] = no_bulletin
    later = asked_every_hour(monkeypatch, NOON, 1)
    # The bank counted from 4 to 6; its weekends and holidays stay as they are.
    assert rates_between(lost - DAY, lost + 2 * DAY).keys() == {
        lost - DAY,
        lost + DAY,
        lost + 2 * DAY,
    }
    assert date(2026, 1, 4) in rates_between(date(2026, 1, 1), date(2026, 1, 6))
    assert not alarms(later)

    # The same answer settles nothing: once a day it is asked for again.
    bank.asked.clear()
    later = asked_every_hour(monkeypatch, later, 50)
    assert bank.asked.count(lost) == 2
    assert lost not in rates_between(lost, lost)
    assert alarms(later)

    bank.broken.clear()
    later = asked_every_hour(monkeypatch, later, 26)
    assert rates_between(lost, lost) == {lost: Decimal("42.97")}
    assert not alarms(later)


def test_a_number_that_never_comes_counts_as_passed_over_after_a_week(
    bank: Bank, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    supported_plant()
    lost = date(2026, 1, 8)
    bank.broken[lost] = no_bulletin
    later = asked_every_hour(monkeypatch, NOON, 7 * 24)
    assert lost not in rates_between(lost, lost)
    assert "dollar_rate_number_passed_over" not in caplog.text

    later = asked_every_hour(monkeypatch, later, 24)
    assert rates_between(lost, lost) == {lost: Decimal("42.96")}
    assert caplog.text.count("dollar_rate_number_passed_over day=2026-01-08") == 1
    bank.asked.clear()
    asked_every_hour(monkeypatch, later, 48)
    assert lost not in bank.asked
    assert caplog.text.count("dollar_rate_number_passed_over") == 1


def test_a_gap_is_read_from_the_days_held_also_after_a_restore(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    supported_plant()
    day = date(2026, 1, 7)
    DollarRate.objects.bulk_create(
        DollarRate(day=held, read_at=NOON - 30 * DAY, buying=buying, bulletin=number)
        for held, buying, number in (
            (day, Decimal("42.96"), "2026/4"),
            (day + DAY, None, None),
            (day + 2 * DAY, Decimal("42.98"), "2026/6"),
        )
    )
    assert list(rates_between(day, day + 2 * DAY)) == [day, day + 2 * DAY]
    asked_every_hour(monkeypatch, NOON, 1)
    assert day + DAY in bank.asked
    assert rates_between(day + DAY, day + DAY) == {day + DAY: Decimal("42.97")}


def test_rates_are_asked_for_once_an_hour_and_only_for_pay_that_still_stands(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = MagicMock()
    # No plant is paid by a fixed price.
    assert dispatch_dollar_rates(worker, now=NOON) == 0
    plant = supported_plant()
    assert dispatch_dollar_rates(worker, now=NOON + 59 * MINUTE) == 0
    assert dispatch_dollar_rates(worker, now=NOON + HOUR) == 1
    assert dispatch_dollar_rates(worker, now=NOON + 90 * MINUTE) == 0
    worker.send.assert_called_once_with(0)

    # Its newest record says that it is paid by the market.
    (row,) = PlantRegimeRow.objects.filter(plant=plant)
    newest = PlantRegime.objects.create(
        plant=plant, revision=2, recorded_at=NOON, actor=row.regime.actor, origin="workspace"
    )
    PlantRegimeRow.objects.create(
        regime=newest,
        plant=plant,
        entry=1,
        first_day=row.first_day,
        licence_kind="licensed",
        seller="self",
        scheme="market",
        field_sources=row.field_sources,
    )
    assert dispatch_dollar_rates(worker, now=NOON + 2 * HOUR) == 0
    assert not alarms(NOON + 2 * DAY)


def killed(_: int) -> None:
    """A job that was sent and never ran."""


def no_time(_: int) -> None:
    """A job whose time was over before its first question."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Clock, "elapsed", lambda _: 101.0)
        deliver_dollar_rates(0)


@pytest.mark.parametrize("job", [killed, no_time])
def test_days_that_are_not_read_are_told_after_a_day_whatever_held_them_up(
    bank: Bank, monkeypatch: pytest.MonkeyPatch, job: Callable[[int], None]
) -> None:
    supported_plant()
    worker = MagicMock()
    worker.send.side_effect = job
    for after in range(24):
        at(monkeypatch, NOON + after * HOUR)
        dispatch_dollar_rates(worker, now=NOON + after * HOUR)
    assert worker.send.call_count >= 20
    assert not alarms(NOON + DAY - MINUTE)
    assert alarms(NOON + DAY)

    # Only the days themselves end it.
    asked_every_hour(monkeypatch, NOON + DAY, 2)
    assert not alarms(NOON + 2 * DAY)


def test_days_are_told_too_while_the_queue_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    supported_plant()
    worker = MagicMock()
    monkeypatch.setattr(dollar_rates, "queue_full", lambda *_: True)
    for after in range(48):
        assert dispatch_dollar_rates(worker, now=NOON + after * HOUR) == 0
    assert alarms(NOON + DAY)


def test_a_reading_waits_for_the_forecasts_and_for_a_full_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    supported_plant()
    actor = MagicMock()
    monkeypatch.setattr(dollar_rates, "past_days_rest", lambda _: True)
    assert dispatch_dollar_rates(actor, now=NOON) == 0
    monkeypatch.setattr(dollar_rates, "past_days_rest", lambda _: False)
    monkeypatch.setattr(dollar_rates, "queue_full", lambda *_: True)
    assert dispatch_dollar_rates(actor, now=NOON) == 0
    monkeypatch.setattr(dollar_rates, "queue_full", lambda *_: False)
    assert dispatch_dollar_rates(actor, now=NOON) == 1


def test_postgresql_refuses_half_a_bulletin() -> None:
    nan = Cast(Value("NaN"), DecimalField(max_digits=10, decimal_places=6))
    for buying, number in (
        (Decimal(50), None),
        (None, "2026/1"),
        (Decimal(0), "2026/1"),
        (Decimal(-1), "2026/1"),
        (nan, "2026/1"),
        (Decimal(50), "1"),
    ):
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            DollarRate.objects.create(day=FIRST_DAY, buying=buying, bulletin=number, read_at=NOON)
        assert isinstance(raised.value.__cause__, CheckViolation)


def test_a_bulletin_gives_the_buying_rate_of_the_dollar() -> None:
    day = date(2026, 12, 31)
    assert parse_bulletin(bulletin(day, "2026/248", "51.5993"), day) == Bulletin(
        "2026/248", Decimal("51.5993")
    )
    with pytest.raises(BulletinError, match="another_bulletin"):
        parse_bulletin(bulletin(day, "2026/248", "51.5993"), day - DAY)
