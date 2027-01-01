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
from pyracast.accounts.models import ServiceCursor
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
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime
from tests.support.api import verified_admin
from tests.support.delivery_health import alarm_count
from tests.support.domain import make_system, plant_today

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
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


def unread() -> bool:
    return ServiceCursor.objects.filter(scope=DOLLAR_RATE_UNREAD).exists()


def mark(now: datetime = NOON) -> None:
    ServiceCursor.objects.create(scope=DOLLAR_RATE_UNREAD, updated_at=now)


def supported_plant() -> None:
    system = make_system()
    create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", production_start=plant_today()),
        Values(10.0, 12.0),
        regime=InitialRegime("licensed", "self", scheme="yekdem"),
    )


def test_each_day_that_is_over_is_read_once(bank: Bank, monkeypatch: pytest.MonkeyPatch) -> None:
    mark()
    deliver_dollar_rates(0)

    days = [FIRST_DAY + back * DAY for back in range(13)]
    assert bank.asked == days
    assert {
        row.day: (row.bulletin, str(row.buying.quantize(Decimal("0.0001"))))
        for row in DollarRate.objects.filter(buying__isnull=False)
        if row.buying is not None
    } == ISSUED
    empty = DollarRate.objects.filter(buying=None, bulletin=None)
    assert sorted(empty.values_list("day", flat=True)) == sorted(set(days) - ISSUED.keys())
    assert not unread()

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
    mark()
    deliver_dollar_rates(0)

    assert not DollarRate.objects.filter(day=day).exists()
    assert rates_between(day, day + DAY) == {day + DAY: Decimal("42.96")}
    assert unread()
    assert "dollar_rate_not_read day=2026-01-06" in caplog.text

    del bank.broken[day]
    bank.asked.clear()
    deliver_dollar_rates(0)
    assert bank.asked == [day]
    assert rates_between(day, day) == {day: Decimal("42.95")}
    assert not unread()


def test_a_bank_that_answers_nothing_is_left_alone_after_three_days(bank: Bank) -> None:
    for day in (FIRST_DAY + back * DAY for back in range(13)):
        bank.broken[day] = lambda _: httpx.Response(500)
    mark()
    deliver_dollar_rates(0)
    assert len(bank.asked) == 3
    assert unread()


def test_a_reading_ends_while_its_worker_still_has_time(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _: 0.0 if len(bank.asked) < 4 else 101.0)
    mark()
    deliver_dollar_rates(0)
    assert DollarRate.objects.count() == len(bank.asked) == 4
    # It could read the bank; the other days follow in the next hour.
    assert not unread()


def test_an_address_that_moved_is_no_endless_holiday(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    bank.issued = {FIRST_DAY: ISSUED[FIRST_DAY]}
    mark()
    deliver_dollar_rates(0)
    assert DollarRate.objects.latest("day").day == FIRST_DAY + 10 * DAY
    assert unread()

    DollarRate.objects.all().delete()
    bank.issued = {}
    deliver_dollar_rates(0)
    assert not DollarRate.objects.exists()


def test_a_missing_number_has_the_empty_days_before_it_asked_again(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost = date(2026, 1, 8)
    bank.broken[lost] = lambda _: httpx.Response(404)
    deliver_dollar_rates(0)
    # The bank counted from 4 to 6, so the day between them had a bulletin.
    assert not DollarRate.objects.filter(day=lost).exists()
    assert DollarRate.objects.filter(day=date(2026, 1, 4)).exists()
    assert lost not in rates_between(lost, lost)

    bank.asked.clear()
    deliver_dollar_rates(0)
    assert bank.asked == [lost]
    # An answer that stays the same is believed: the bank may pass over a number.
    assert rates_between(lost, lost) == {lost: Decimal("42.96")}

    DollarRate.objects.all().delete()
    bank.broken = {date(2026, 1, 2): lambda _: httpx.Response(404)}
    deliver_dollar_rates(0)
    held = set(DollarRate.objects.values_list("day", flat=True))
    assert not held & {date(2026, 1, day) for day in (1, 2, 3, 4)}


def test_a_reading_is_sent_once_an_hour_and_marked_before_it_runs(
    bank: Bank, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = MagicMock()
    # No plant is paid by a fixed price.
    assert dispatch_dollar_rates(actor, now=NOON) == 0
    assert not unread()

    supported_plant()
    assert dispatch_dollar_rates(actor, now=NOON + timedelta(minutes=59)) == 0
    sent_at = NOON + timedelta(hours=1)
    assert dispatch_dollar_rates(actor, now=sent_at) == 1
    assert dispatch_dollar_rates(actor, now=sent_at + timedelta(minutes=30)) == 0
    actor.send.assert_called_once_with(0)
    assert unread()

    # A worker that never took the job leaves the mark, and another sending does not renew it.
    assert dispatch_dollar_rates(actor, now=sent_at + timedelta(hours=23)) == 1
    assert alarm_count(DOLLAR_RATE_UNREAD, sent_at + DAY - timedelta(minutes=1)) == 0
    assert alarm_count(DOLLAR_RATE_UNREAD, sent_at + DAY) == 1
    at(monkeypatch, sent_at + DAY)
    deliver_dollar_rates(0)
    assert alarm_count(DOLLAR_RATE_UNREAD, sent_at + DAY) == 0
    assert dispatch_dollar_rates(actor, now=sent_at + timedelta(hours=25)) == 0
    assert not unread()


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
