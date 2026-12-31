from datetime import date
from decimal import Decimal
from importlib import import_module

import pytest
from django.apps import apps
from django.db import connections
from django.db.migrations.executor import MigrationExecutor

from pyracast.market_rules.models import MarketDecision, MarketRuleValue
from pyracast.market_rules.register import Entry, timeline
from tests.support.disposable_database import disposable_database

pytestmark = pytest.mark.django_db(transaction=True)

TRANSMISSION, DISTRIBUTION = "grid.fee.transmission", "grid.fee.distribution"
PUBLISHED = {
    TRANSMISSION: [
        (date(2025, 1, 1), Decimal("128.28")),
        (date(2026, 1, 1), Decimal("170.39")),
        (date(2027, 1, 1), Decimal("273.62")),
    ],
    DISTRIBUTION: [(date(2026, 4, 4), Decimal("223.43"))],
}


def fees(alias: str) -> dict[str, list[tuple[date, Decimal | str | None]]]:
    entries = [
        Entry(row, {value.code: value.number for value in row.rates.all()})
        for row in MarketDecision.objects.using(alias).order_by("-pk")
    ]
    return {
        code: [(entry.decision.first_day, entry.values[code]) for entry in versions]
        for code, versions in timeline(entries).items()
        if code in PUBLISHED
    }


def test_the_published_fees_enter_the_register_once() -> None:
    with disposable_database("fees") as alias:
        db = connections[alias]
        MigrationExecutor(db).migrate([("market_rules", "0003_price_limits")])
        assert fees(alias) == {}
        MigrationExecutor(db).migrate([("market_rules", "0004_grid_fees")])
        assert fees(alias) == PUBLISHED

        decisions = MarketDecision.objects.using(alias)
        count = decisions.count()
        with db.schema_editor() as editor:
            import_module("pyracast.market_rules.migrations.0004_grid_fees").append_fees(
                apps, editor
            )
        assert decisions.count() == count


def test_the_published_fees_leave_the_entries_of_an_operator_in_force() -> None:
    with disposable_database("fees") as alias:
        db = connections[alias]
        MigrationExecutor(db).migrate([("market_rules", "0003_price_limits")])

        def enter(day: date, code: str, number: str) -> None:
            decision = MarketDecision.objects.using(alias).create(
                first_day=day,
                title="Correction",
                read_on=day,
                article="1",
                is_final=True,
                gazette_url="https://epdk.gov.tr/test",
            )
            MarketRuleValue.objects.using(alias).create(
                decision=decision, code=code, number=Decimal(number)
            )

        same, later = date(2027, 1, 1), date(2027, 5, 1)
        enter(same, TRANSMISSION, "280")
        enter(later, DISTRIBUTION, "310.5")
        kept = {
            TRANSMISSION: [*PUBLISHED[TRANSMISSION][:2], (same, Decimal(280))],
            DISTRIBUTION: [*PUBLISHED[DISTRIBUTION], (later, Decimal("310.5"))],
        }
        MigrationExecutor(db).migrate([("market_rules", "0004_grid_fees")])
        assert fees(alias) == kept
        MigrationExecutor(db).migrate([("market_rules", "0003_price_limits")])
        assert fees(alias) == {
            TRANSMISSION: [(same, Decimal(280))],
            DISTRIBUTION: [(later, Decimal("310.5"))],
        }
