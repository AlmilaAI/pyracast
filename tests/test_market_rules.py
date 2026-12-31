import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection, connections, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.epias import TIMEZONE
from pyracast.error_cost import Direction, HourPrices
from pyracast.market_rules import preview
from pyracast.market_rules.models import MarketDecision, MarketRuleValue
from pyracast.market_rules.publication import publish
from pyracast.market_rules.register import Entry, history, on_day, record, revision, timeline
from pyracast.metering.market_price_models import MarketPrice, SystemDirection
from pyracast.platform_admin import market_rules as console
from tests.support.api import expired_admin, verified_admin
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db
SEED = Path("src/pyracast/market_rules/migrations/TR.json")
KEY = "imbalance.lowPriceThreshold"
DAY = date(2026, 11, 1)
URL = "https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf"


@pytest.fixture(autouse=True)
def rates() -> None:
    if not revision():
        import_module("pyracast.market_rules.migrations.0002_rates").seed(
            apps, connection.schema_editor()
        )


def proposal(value: int) -> Entry:
    return Entry(
        MarketDecision(
            first_day=DAY,
            article="17",
            gazette_url=URL,
            title="Test",
            is_final=True,
            read_on=DAY,
        ),
        {KEY: Decimal(value)},
    )


def test_seed_and_daily_costs(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = timeline(history())
    old = on_day(lines, date(2026, 10, 31))
    new = on_day(lines, DAY)
    assert old[KEY].values[KEY] == 150
    assert new[KEY].values[KEY] == 100
    assert new[KEY].decision.gazette_url == URL
    future = on_day(lines, date(2027, 1, 1))
    formula = future["imbalance.formula"]
    assert not formula.decision.is_final
    assert formula.values["imbalance.formula"] == "stepped"
    assert future["imbalance.groupLimit"].values["imbalance.groupLimit"] == Decimal("0.049")
    prices = HourPrices(Decimal(100), Decimal(100), Direction.SURPLUS)
    monkeypatch.setattr(preview, "month_prices", lambda start, stop: [prices] * 720)
    effect = preview.preview(old, new, "imbalance", date(2026, 12, 27))
    assert isinstance(effect, preview.Effect)
    assert effect.changed == 720
    assert effect.month == DAY
    assert effect.before[1] == 412 * 720
    assert effect.after[1] == 12 * 720
    assert preview.example(new, prices, "kupst") == (Decimal(45), Decimal(45))
    assert preview.example(on_day(lines, date(2025, 6, 1)), prices, "imbalance") == (
        Decimal(6),
        Decimal(6),
    )
    assert preview.preview(new, on_day(lines, date(2028, 1, 1)), "imbalance", DAY) is None


def test_preview_refuses_out_of_range_prices_and_missing_direction_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rates = on_day(timeline(history()), DAY)
    high = HourPrices(Decimal("4500.01"), Decimal(4500), Direction.SURPLUS)
    monkeypatch.setattr(preview, "month_prices", lambda start, stop: [high])
    for group in ("kupst", "imbalance"):
        assert preview.preview(rates, rates, group, DAY) == "price_out_of_range"

    valid = HourPrices(Decimal(4500), Decimal(4000), Direction.SURPLUS)
    monkeypatch.setattr(preview, "month_prices", lambda start, stop: [valid])
    missing = rates.copy()
    del missing["imbalance.l.surplus"]
    assert preview.preview(rates, missing, "imbalance", DAY) is None


def test_publication_is_private_atomic_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", str(tmp_path))
    file = tmp_path / "TR.json"
    publish()
    snapshot = json.loads(file.read_text())
    assert snapshot["decisions"] == [
        *json.loads(SEED.read_text())["decisions"],
        *json.loads(SEED.with_name("price_limits.json").read_text()),
        *json.loads(SEED.with_name("grid_fees.json").read_text()),
    ]
    file.write_text("{")
    publish()
    assert json.loads(file.read_text()) == snapshot
    for value in range(180):
        assert record(proposal(value), revision())
    with CaptureQueriesContext(connection) as queries:
        publish()
    assert len(queries) == 3
    assert "recorded" not in file.read_text()
    assert json.loads(file.read_text())["decisions"][-1]["values"][KEY] == ["179", "TL/MWh"]
    stamp = file.stat().st_ino
    with CaptureQueriesContext(connection) as queries:
        publish()
    assert len(queries) == 1
    assert file.stat().st_ino == stamp


def test_review_move_and_undo_preserve_source_and_reject_stale_forms() -> None:
    path = reverse("admin:workspace_market_rules")
    assert Client().get(path).status_code == 302
    refused, _ = expired_admin()
    assert refused.post(path, {}).status_code == 403
    client, user = verified_admin()
    assert client.get(path + "?add=imbalance").status_code == 200
    assert client.get(path + "?history").status_code == 200
    assert client.get(path).status_code == 200
    first = revision()
    code = "imbalance.groupLimit"
    data = {
        "group": "imbalance",
        "revision": first,
        "title": "Change",
        "article": "17",
        "first_day": str(DAY),
        "gazette_url": URL,
        "final": "yes",
        code: "4,9",
    }
    for field, invalid in [
        (code, "101"),
        (code, "0,12345"),
        (code, "NaN"),
        ("gazette_url", "https://example.com"),
    ]:
        assert field in client.post(path, {**data, field: invalid}).context["form"].errors
    ticket = client.post(path, data).context["ticket"]
    assert revision() == first
    other, _ = verified_admin()
    assert other.post(path, {"ticket": ticket, "confirm": "yes"}).status_code == 400
    assert client.post(path, {"ticket": ticket}).status_code == 400
    save = {"ticket": ticket, "confirm": "yes"}
    assert client.post(path, save).status_code == 403
    key = PasskeyDevice().seed(user, "Console")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=key.type, id=key.pk)
    assert client.post(path, save).status_code == 302
    latest = revision()
    assert latest != first
    assert client.post(path, save).status_code == 302
    assert revision() == latest
    moved = client.post(path, {"revision": latest, "move": latest, "first_day": "2026-12-01"})
    assert client.post(path, {**save, "ticket": moved.context["ticket"]}).status_code == 302
    lines = timeline(history())
    assert on_day(lines, DAY)[code].values[code] == Decimal("0.05")
    assert on_day(lines, date(2026, 12, 1))[code].values[code] == Decimal("0.049")
    for target in [revision(), latest]:
        review = client.post(path, {"revision": revision(), "undo": target})
        assert client.post(path, {**save, "ticket": review.context["ticket"]}).status_code == 302
    assert on_day(timeline(history()), DAY)[code].decision.source_id == "groupLimit2026Decision"
    assert MarketDecision.objects.filter(pk=latest).exists()


def moved(entry: Entry, day: date | None) -> Entry:
    """The entry on another first day; without a day, taken back."""
    row = entry.decision
    return Entry(
        MarketDecision(
            first_day=day or row.first_day,
            title=row.title,
            gazette_url=row.gazette_url,
            article=row.article,
            is_final=row.is_final,
            read_on=row.read_on,
            undoes=row,
        ),
        entry.values if day else {},
    )


def test_a_first_day_moved_twice_keeps_only_the_last_and_each_undo_goes_back_one_step() -> None:
    february, march, april = date(2027, 2, 1), date(2027, 3, 1), date(2027, 4, 1)
    first = proposal(120)
    first.decision.first_day = february
    second = moved(first, march)
    third = moved(second, april)

    def days() -> list[date]:
        return [
            entry.decision.first_day
            for entry in timeline(history())[KEY]
            if entry.values[KEY] == 120
        ]

    for entry, expected in (
        (first, [february]),
        (second, [march]),
        (third, [april]),
        (moved(third, None), [march]),
        (moved(second, None), [february]),
        (moved(first, None), []),
    ):
        assert record(entry, revision())
        assert days() == expected
    assert on_day(timeline(history()), april)[KEY].values[KEY] == 100


def test_moving_shows_both_days_and_keeps_the_source() -> None:
    path = reverse("admin:workspace_market_rules")
    client, user = verified_admin()
    key = PasskeyDevice().seed(user, "Console")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=key.type, id=key.pk)
    seeded = next(e.decision for e in history() if e.decision.source_id == "groupLimit2027Decision")
    move = {"move": seeded.pk, "revision": revision(), "first_day": "2027-03-01"}
    review = client.post(path, move).context
    code = "imbalance.groupLimit"
    assert [
        (day, [(change["before"], change["after"]) for change in changes])
        for day, changes in review["days"]
    ] == [(date(2027, 1, 1), [("%4.9", "%5")]), (date(2027, 3, 1), [("%4.9", "%4.9")])]
    assert client.post(path, {"ticket": review["ticket"], "confirm": "yes"}).status_code == 302
    row = on_day(timeline(history()), date(2027, 3, 1))[code].decision
    assert (row.source_id, row.read_on, row.recorded_by) == (
        seeded.source_id,
        seeded.read_on,
        user,
    )
    assert client.get(path + "?history").status_code == 200
    review = client.post(path, {"undo": row.pk, "revision": revision()}).context
    assert [day for day, _ in review["days"]] == [date(2027, 1, 1), date(2027, 3, 1)]


def test_a_review_names_the_later_value_and_reopens_with_everything_typed() -> None:
    path = reverse("admin:workspace_market_rules")
    client, _ = verified_admin()
    floor = "kupst.priceFloor"
    data = {
        "group": "kupst",
        "revision": revision(),
        "title": "Change",
        "article": "17",
        "first_day": "2026-12-29",
        "gazette_url": URL,
        "final": "no",
        floor: "900",
    }
    review = client.post(path, data)
    ((_, (change,)),) = review.context["days"]
    assert change["later"].decision.first_day == date(2027, 1, 1)
    assert "1 January 2027: 750 TL/MWh" in review.text
    reopened = client.post(path, {"ticket": review.context["ticket"], "edit": "yes"})
    form = reopened.context["form"]
    assert not form.is_bound
    assert {name: form[name].value() for name in (floor, "title", "final", "first_day")} == {
        floor: "900",
        "title": "Change",
        "final": "no",
        "first_day": "2026-12-29",
    }
    wrong = client.post(path, {**data, floor: "4.500"})
    assert "data-error-summary" in wrong.text
    assert "Write decimals with a comma" in wrong.text


def test_an_entry_that_leaves_days_without_a_cost_is_saved_only_when_meant() -> None:
    path = reverse("admin:workspace_market_rules")
    client, user = verified_admin()
    key = PasskeyDevice().seed(user, "Console")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=key.type, id=key.pk)
    entry = {
        "group": "imbalance",
        "title": "Change",
        "article": "17",
        "gazette_url": URL,
        "final": "yes",
    }
    plain = {"imbalance.formula": "plain"}
    ended = {
        f"end_imbalance.{step}": "on"
        for step in ("lowPriceThreshold", "lowPriceBase", "ceilingStep")
    }

    def review(first_day: str, values: dict[str, str]) -> Any:
        data = {**entry, "first_day": first_day, "revision": revision(), **values}
        return client.post(path, data)

    def save(page: Any, **ticks: str) -> int:
        data = {"ticket": page.context["ticket"], "confirm": "yes", **ticks}
        return client.post(path, data).status_code

    # The warning does not wait for a passkey, only the tick does.
    stranger, _ = verified_admin()
    seen = stranger.post(
        path, {**entry, "first_day": "2027-02-01", "revision": revision(), **ended}
    ).text
    assert "First day without an error cost: 1 February 2027" in seen
    assert 'name="unpriced"' not in seen

    # The plain formula needs no steps: ending them with it or after it leaves every day priced.
    assert review("2027-02-01", {**plain, **ended}).context["unpriced"] is None
    assert save(review("2027-02-01", plain)) == 302
    formula = revision()
    assert save(review("2027-03-01", ended)) == 302

    # Without the plain formula the stepped one is back, and from March its steps are missing.
    # Moving it to April leaves that gap for a month, undoing it for good.
    latest = revision()
    move = client.post(path, {"move": formula, "first_day": "2027-04-01", "revision": latest})
    undo = client.post(path, {"undo": formula, "revision": latest})
    for page in (move, undo):
        assert page.context["unpriced"] == date(2027, 3, 1)
        assert "First day without an error cost: 1 March 2027" in page.text
        assert 'name="unpriced"' in page.text
        assert save(page) == 400
    assert revision() == latest
    assert save(undo, unpriced="yes") == 302
    assert revision() > latest

    # The rate of one system direction is enough. A day that had no cost before asks nothing.
    for values in ({"end_imbalance.l.surplus": "on"}, {"balancing.quarterHour": "15"}):
        assert review("2027-02-15", values).context["unpriced"] == date(2027, 2, 15)
        assert review("2027-03-01", values).context["unpriced"] is None


def test_an_end_never_falls_back_and_rows_cannot_change() -> None:
    entry = proposal(1)
    entry.values[KEY] = None
    assert record(entry, revision())
    assert KEY not in on_day(timeline(history()), DAY)
    with pytest.raises(DatabaseError), transaction.atomic():
        MarketRuleValue.objects.filter(decision=entry.decision).delete()
    with pytest.raises(DatabaseError), transaction.atomic():
        MarketDecision.objects.filter(pk=entry.decision.pk).update(title="Other")


@pytest.mark.django_db(transaction=True)
def test_simultaneous_confirmation_only_appends_once() -> None:
    latest = revision()
    ready = Barrier(2, timeout=10)

    def submit(value: int) -> bool:
        try:
            ready.wait()
            return record(proposal(value), latest)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, [103, 104])) == [False, True]


@pytest.mark.django_db(transaction=True)
def test_launch_rebuilds_a_damaged_export_and_refuses_an_empty_register(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", "")
    with pytest.raises(CommandError, match="PYRACAST_MARKET_RULES_DIR"):
        call_command("publish_market_rules")
    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", str(tmp_path))
    old = tmp_path / "month-2024-12.json"
    old.write_text("old")
    call_command("publish_market_rules")
    assert not old.exists()
    assert len(json.loads((tmp_path / "month-2025-02.json").read_text())["rows"]) == 672
    path = reverse("admin:workspace_market_rules")
    client, _ = verified_admin()
    assert client.get(path).context["published"]
    with patch.object(Path, "stat", side_effect=FileNotFoundError):
        assert console._published(revision()) is None
    file = tmp_path / "TR.json"
    expected = file.read_bytes()
    file.write_bytes(expected.replace(b'"0.06"', b'"0.09"'))
    assert client.get(path).context["published"] is None
    publish()
    assert file.read_bytes() == expected
    with (
        patch("pyracast.market_rules.publication.history", return_value=[]),
        pytest.raises(ValueError, match="Empty market register"),
    ):
        call_command("publish_market_rules")
    assert file.read_bytes() == expected


def test_confirmation_dates_ending_rules_and_limits() -> None:
    path = reverse("admin:workspace_market_rules")
    client, _ = verified_admin()
    today = timezone.localdate()
    first = revision()
    data = {
        "group": "imbalance",
        "revision": first,
        "title": "Test",
        "article": "17",
        "first_day": str(DAY),
        "gazette_url": URL,
        "final": "no",
    }
    for code, day, value in [
        ("imbalance.formula", "2027-01-01", "stepped"),
        ("imbalance.groupLimit", "2027-01-01", "4,9"),
    ]:
        form = client.get(path, {"add": "imbalance", "day": day, "code": code}).context["form"]
        assert form.initial[code] == value
        assert form.initial["article"]
    for invalid in (
        {"move": first, "undo": first},
        {"move": "invalid"},
        {"undo": first},
        {"move": first, "first_day": "bad"},
        {"move": first, "first_day": str(history()[0].decision.first_day)},
        {"group": "invalid"},
    ):
        assert client.post(path, {**data, **invalid}).status_code == 400
    assert client.post(path, data).context["form"].non_field_errors()
    assert (
        client.post(path, {**data, "market.priceFloor": "5000"}).context["form"].non_field_errors()
    )
    end = {**data, "end_" + KEY: "on"}
    assert KEY in client.post(path, {**end, KEY: "300"}).context["form"].errors
    assert client.post(path, end).context["ticket"]
    item = proposal(0)
    item.decision.first_day = today + timedelta(days=15)
    item.values[KEY] = None
    assert record(item, first)
    assert any(a[3:] == (KEY, "end") for a in client.get(path).context["alerts"])
    assert revision() == item.decision.pk


def test_rejected_changes_do_not_overwrite_a_new_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    path = reverse("admin:workspace_market_rules")
    client, user = verified_admin()
    key = PasskeyDevice().seed(user, "Console")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=key.type, id=key.pk)
    row = proposal(0)
    row.decision.recorded_by = user
    row.values.clear()
    row.values["market.priceFloor"] = Decimal(4000)
    assert record(row, revision())
    latest = revision()
    move = {"move": latest, "revision": latest, "first_day": "2026-01-01"}
    assert client.post(path, move).status_code == 302
    assert client.post(path, {"ticket": "broken"}).status_code == 302
    undo = {"undo": latest, "revision": latest}
    ticket = client.post(path, undo).context["ticket"]
    monkeypatch.setattr(console, "record", lambda entry, expected: False)
    assert client.post(path, {"ticket": ticket, "confirm": "yes"}).status_code == 302
    monkeypatch.setattr(console, "has_live_support_visit", lambda user: True)
    assert client.post(path, undo).status_code == 403
    assert revision() == latest


def test_effect_reads_the_latest_price_and_direction_of_every_hour() -> None:
    start = datetime.combine(DAY, time(), TIMEZONE)
    stop = DAY + timedelta(days=1)
    hours = [start + timedelta(hours=i) for i in range(24)]

    def price(series: str, hour: datetime, publication: int, value: int) -> MarketPrice:
        return MarketPrice(
            series=series,
            starts_at=hour,
            publication=publication,
            price=Decimal(value),
            first_seen_at=start,
        )

    def direction(hour: datetime, publication: int, value: str) -> SystemDirection:
        return SystemDirection(
            starts_at=hour, publication=publication, direction=value, first_seen_at=start
        )

    MarketPrice.objects.bulk_create(
        price(series, hour, 1, 4500)
        for hour in hours
        for series in ("day_ahead", "system_marginal")
    )
    SystemDirection.objects.bulk_create(direction(hour, 1, "short") for hour in hours[:-1])
    assert preview.month_prices(DAY, stop) == []
    direction(hours[-1], 1, "short").save()
    price("system_marginal", hours[1], 2, 4400).save()
    direction(hours[2], 2, "surplus").save()
    month = preview.month_prices(DAY, stop)
    assert len(month) == 24
    assert month[0] == HourPrices(Decimal(4500), Decimal(4500), Direction.SHORT)
    assert month[1] == HourPrices(Decimal(4500), Decimal(4400), Direction.SHORT)
    assert month[2] == HourPrices(Decimal(4500), Decimal(4500), Direction.SURPLUS)
    rates = on_day(timeline(history()), DAY)
    assert preview.example(rates, month[0], "imbalance")[0] == 1017
    rates[KEY].values[KEY] = None
    with pytest.raises(ValueError, match=KEY):
        preview.example(rates, month[0], "imbalance")
    rates["imbalance.formula"].values["imbalance.formula"] = "unknown"
    with pytest.raises(ValueError, match="Unknown formula"):
        preview.example(rates, month[0], "imbalance")


def test_day_rates_returns_none_imbalance_when_all_directions_end() -> None:
    from pyracast.market_rules.rates import day_rates

    entry = proposal(1)
    entry.values.clear()
    entry.values["imbalance.l.deficit"] = None
    entry.values["imbalance.l.surplus"] = None
    entry.values["imbalance.l.balanced"] = None
    assert record(entry, revision())
    resolved = day_rates(timeline(history()), DAY)
    assert resolved.imbalance_terms is None
    assert resolved.formula is None


def test_delivery_limits_and_settlement_at_istanbul_midnight() -> None:
    from datetime import UTC

    from pyracast.error_cost import deviation_cost, imbalance_cost, shortage_price
    from pyracast.market_rules.rates import day_rates

    boundary = datetime(2026, 12, 31, 21, tzinfo=UTC)
    lines = timeline(history())
    for instant, ptf, smf in [(boundary - timedelta(hours=1), 4500, 4500), (boundary, 7500, 6000)]:
        day = instant.astimezone(TIMEZONE).date()
        rates = day_rates(lines, day)
        assert rates.imbalance_terms
        assert rates.deviation_terms
        terms = rates.imbalance_terms[Direction.SHORT if day.year == 2026 else Direction.SURPLUS]
        prices = HourPrices(
            Decimal(ptf), Decimal(smf), Direction.SHORT if day.year == 2026 else Direction.SURPLUS
        )
        assert deviation_cost(Decimal(7), Decimal(8), prices, rates.deviation_terms) == (
            135 if day.year == 2027 else 81
        )
        assert imbalance_cost(Decimal(7), Decimal(8), prices, terms) == (
            Decimal("611.25" if day.year == 2027 else "508.50")
        )
        assert shortage_price(prices, terms) == (
            Decimal("8111.25" if day.year == 2027 else "5008.50")
        )
        for a, b in [(ptf + Decimal(".01"), smf), (ptf, smf + Decimal(".01")), (-1, 0)]:
            invalid = HourPrices(Decimal(str(a)), Decimal(str(b)), prices.direction)
            assert imbalance_cost(Decimal(9), Decimal(8), invalid, terms) == "price_out_of_range"


def test_delivery_changes_inheritance_and_reversed_caps() -> None:
    from pyracast.market_rules.rates import day_rates, price_limits
    from pyracast.market_rules.register import valid_prices

    ptf, smf, floor = "market.priceCeiling", "market.balancingPriceCeiling", "market.priceFloor"
    first = date(2027, 1, 1)
    for day, expected in [
        (date(2024, 7, 1), 3000),
        (date(2025, 4, 4), 3000),
        (date(2025, 4, 5), 3400),
        (date(2026, 4, 3), 3400),
        (date(2026, 4, 4), 4500),
    ]:
        limits = price_limits(on_day(timeline(history()), day))
        assert limits.floor == 0
        assert limits.day_ahead == limits.balancing == expected
    change = proposal(0)
    change.decision.first_day = first + timedelta(days=1)
    change.values.clear()
    change.values.update({ptf: Decimal(5000)})
    assert record(change, revision())
    assert valid_prices(history())
    changed = day_rates(timeline(history()), change.decision.first_day)
    assert changed.imbalance_terms
    assert changed.imbalance_terms[Direction.SHORT].limits.balancing == 6000
    assert changed.used_entries[smf].decision.first_day == first
    backdate = proposal(0)
    backdate.decision.first_day = first
    backdate.values.clear()
    backdate.values.update({floor: Decimal(6000)})
    assert not valid_prices([backdate, *history()])
    assert not day_rates(timeline([backdate, *history()]), first).complete
    backdate.values.clear()
    backdate.values.update({floor: Decimal(5200)})
    assert not valid_prices([backdate, *history()])
    change_end = proposal(0)
    change_end.decision.first_day = first + timedelta(days=2)
    change_end.values.clear()
    change_end.values.update({smf: None})
    assert record(change_end, revision())
    lines = timeline(history())
    ended = day_rates(lines, change_end.decision.first_day)
    assert smf not in ended.used_entries
    assert ended.used_entries[ptf].decision == change.decision
    assert ended.imbalance_terms
    assert ended.imbalance_terms[Direction.SHORT].limits.balancing == 5000
    for code in (ptf, floor):
        assert not day_rates({k: v for k, v in lines.items() if k != code}, first).complete


def test_split_limits_step_at_the_day_ahead_limit_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from pyracast.error_cost import imbalance_cost, imbalance_open, shortage_price
    from pyracast.market_rules.rates import day_rates

    day = date(2027, 1, 1)
    lines = timeline(history())
    terms = day_rates(lines, day).imbalance_terms
    assert terms
    stepped = terms[Direction.SHORT]
    plain = replace(stepped, steps=None)
    for a, b, price in [
        (7500, 6000, "8347.5"),
        (7500, 5900, "8347.5"),
        (5900, 6000, "6360"),
        (6000, 5900, "6360"),
        (6000, 6000, "6360"),
    ]:
        hour = HourPrices(Decimal(a), Decimal(b), Direction.SHORT)
        assert imbalance_cost(Decimal(7), Decimal(8), hour, stepped) == Decimal(price) - a
        assert imbalance_cost(Decimal(8), Decimal(8), hour, stepped) == 0
        assert imbalance_cost(Decimal(9), Decimal(8), hour, stepped) == a - min(a, b) * Decimal(
            "0.97"
        )
        assert shortage_price(hour, plain) == max(a, b) * Decimal("1.06")
        assert not imbalance_open(Decimal(0), hour, stepped)
        assert not imbalance_open(Decimal(-1), hour, replace(stepped, provisional=False))
        # A provisional plain formula is open as a whole.
        assert imbalance_open(Decimal(-1), hour, plain)
    for high in ["5999.999999", "6000.000001", "6100", "6500", "7499.999999"]:
        ptf = Decimal(high)
        hour = HourPrices(ptf, min(ptf, Decimal(6000)), Direction.SHORT)
        for rule in (plain, stepped):
            assert shortage_price(hour, rule) == ptf * Decimal("1.06")
            assert imbalance_cost(Decimal(7), Decimal(8), hour, rule) == ptf * Decimal("0.06")
    for direction in Direction:
        hour = HourPrices(Decimal(7000), Decimal(7000), direction)
        assert imbalance_cost(Decimal(7), Decimal(8), hour, terms[direction]) == (
            "price_out_of_range"
        )
    capped = HourPrices(Decimal(7000), Decimal(6000), Direction.BALANCED)
    assert imbalance_cost(Decimal(7), Decimal(8), capped, terms[Direction.BALANCED]) == 210
    rates = on_day(lines, day)
    peak = HourPrices(Decimal(7500), Decimal(6000), Direction.SURPLUS)
    old = day_rates(lines, date(2026, 12, 31)).imbalance_terms
    assert old
    assert (
        imbalance_cost(Decimal(8), Decimal(10), peak, old[Direction.SURPLUS])
        == "price_out_of_range"
    )
    monkeypatch.setattr(preview, "month_prices", lambda start, stop: [peak])
    effect = preview.preview(rates, rates, "imbalance", day)
    assert isinstance(effect, preview.Effect)
    assert (effect.hours, effect.changed) == (1, 0)
    assert imbalance_cost(Decimal(7), Decimal(8), peak, plain) == 450
    assert shortage_price(peak, plain) == 7950


def test_the_console_asks_for_the_grid_fees_of_a_new_year(monkeypatch: pytest.MonkeyPatch) -> None:
    path = reverse("admin:workspace_market_rules")
    client, user = verified_admin()
    key = PasskeyDevice().seed(user, "Console")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=key.type, id=key.pk)
    transmission, distribution = "grid.fee.transmission", "grid.fee.distribution"

    def asked(today: date) -> list[Any]:
        monkeypatch.setattr(timezone, "localdate", lambda: today)
        page = client.get(path)
        found = [alert[1:] for alert in page.context["alerts"] if alert[4] == "renew"]
        shown = "has no value for this year yet" in page.content.decode()
        assert shown == bool(found)
        return found

    new_year = date(2027, 1, 1)
    assert asked(date(2026, 12, 31)) == []
    assert asked(new_year) == [(new_year, "grid", distribution, "renew")]
    assert [alert[2] for alert in asked(date(2028, 1, 3))] == [transmission, distribution]

    monkeypatch.setattr(timezone, "localdate", lambda: date(2027, 2, 1))
    form = {
        "revision": revision(),
        "group": "grid",
        "first_day": "2027-01-01",
        "title": "Tariff",
        "gazette_url": URL,
        "article": "1",
        "final": "yes",
        distribution: "273,2",
    }
    slipped = client.post(path, {**form, distribution: "2732"})
    assert slipped.context["form"].errors.keys() == {distribution}
    check = client.post(path, form)
    page = check.content.decode()
    assert "223.43 TL/MWh → 273.2 TL/MWh" in page
    assert "plants paid the market price are expected to stand below this fee" in page
    assert "Example for a licensed solar plant" not in page
    assert "Past months will change too." not in page
    saved = client.post(path, {"ticket": check.context["ticket"], "confirm": "yes"})
    assert saved.status_code == 302
    assert on_day(timeline(history()), new_year)[distribution].values == {
        distribution: Decimal("273.2")
    }
    assert asked(new_year) == []


def price_ceilings_of_2027() -> Entry:
    return next(entry for entry in history() if entry.decision.title.startswith("15201 "))


def test_source_only_confirmation_preserves_rates_and_undo_republishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.market_rules.publication import published_revision

    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", str(tmp_path))
    path = reverse("admin:workspace_market_rules")
    client, user = verified_admin()
    key = PasskeyDevice().seed(user, "Console")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=key.type, id=key.pk)
    source = price_ceilings_of_2027()
    data = {"revision": revision(), "source": source.decision.pk}
    assert client.post(path, {**data, "source": 0, "gazette_url": URL}).status_code == 400
    unchanged = client.post(path, {**data, "gazette_url": source.decision.gazette_url})
    assert unchanged.status_code == 302
    assert revision() == data["revision"]
    for url in [
        "epdk.gov.tr/a",
        "http://epdk.gov.tr/a",
        "https://epias.com.tr.example.com/a",
        "https://user@epias.com.tr/a",
        "https://www.epdk.gov.tr/",
        "https://epdk.gov.tr:8443/a",
    ]:
        assert client.post(path, {**data, "gazette_url": url}).status_code == 302
    for domain in ["epdk.gov.tr", "resmigazete.gov.tr", "epias.com.tr"]:
        for prefix in ["", "www."]:
            url = f"https://{prefix}{domain}/test"
            assert client.post(path, {**data, "gazette_url": url}).context["ticket"]
    ticket = client.post(
        path, {**data, "gazette_url": URL, "market.priceCeiling": "1", "first_day": "2020-01-01"}
    ).context["ticket"]
    save = {"ticket": ticket, "confirm": "yes"}
    assert client.post(path, save).status_code == 302
    latest = revision()
    assert client.post(path, save).status_code == 302
    assert revision() == latest
    corrected = history()[0]
    assert corrected.values == source.values
    assert corrected.decision.first_day == source.decision.first_day
    assert corrected.decision.gazette_url == URL
    assert corrected.decision.is_final
    publish()
    file = tmp_path / "TR.json"
    assert published_revision(file) == latest
    decisions = json.loads(file.read_text())["decisions"]
    assert decisions[-1]["source"]["url"] == URL
    assert decisions[-1]["sourceId"] == source.decision.source_id
    assert len(decisions) == len(history()) - 1
    move = client.post(path, {"revision": latest, "move": latest, "first_day": "2027-01-02"})
    assert client.post(path, {**save, "ticket": move.context["ticket"]}).status_code == 302
    lines = timeline(history())
    code = "market.priceCeiling"
    assert on_day(lines, date(2027, 1, 1))[code].values[code] == 4500
    assert on_day(lines, date(2027, 1, 2))[code].values == corrected.values
    back = client.post(path, {"revision": revision(), "undo": revision()})
    assert client.post(path, {**save, "ticket": back.context["ticket"]}).status_code == 302
    assert on_day(timeline(history()), date(2027, 1, 1))[code] == corrected
    undo = client.post(path, {"revision": revision(), "undo": latest}).context["ticket"]
    assert client.post(path, {**save, "ticket": undo}).status_code == 302
    publish()
    assert published_revision(file) == revision()
    assert (
        on_day(timeline(history()), source.decision.first_day)["market.priceCeiling"].decision
        == source.decision
    )


def test_source_edit_cannot_revive_a_superseded_ceiling() -> None:
    original = price_ceilings_of_2027().decision
    correction = proposal(7000).decision
    correction.first_day = original.first_day
    assert record(Entry(correction, {"market.priceCeiling": Decimal(7000)}), revision())
    path = reverse("admin:workspace_market_rules")
    client, _ = verified_admin()
    assert (
        f'name="source" value="{original.pk}"'
        not in client.get(path, {"history": "1"}).content.decode()
    )
    response = client.post(
        path, {"revision": revision(), "source": original.pk, "gazette_url": URL}
    )
    assert response.status_code == 302
    assert revision() == correction.pk


def test_official_links_ignore_case_in_scheme_and_host() -> None:
    from pyracast.platform_admin.rate_forms import OfficialSourceField

    assert OfficialSourceField().clean("HTTPS://www.EPDK.gov.tr/Detay/1").endswith("/Detay/1")
