import datetime
from decimal import Decimal

import pytest
from django.db import connections
from django.db.migrations.executor import MigrationExecutor

from pyracast.market_rules.models import MarketDecision, MarketRuleValue
from tests.support.disposable_database import disposable_database

pytestmark = pytest.mark.django_db(transaction=True)


def test_price_limits_skip_an_operator_decision_on_the_same_day() -> None:
    with disposable_database("limits") as alias:
        db = connections[alias]
        MigrationExecutor(db).migrate([("market_rules", "0002_rates")])
        decisions = MarketDecision.objects.using(alias)
        day = datetime.date(2027, 1, 1)
        operator = decisions.create(
            first_day=day,
            title="Correction",
            read_on=day,
            article="1",
            is_final=True,
            gazette_url="https://epdk.gov.tr/test",
        )
        rates = MarketRuleValue.objects.using(alias)
        rates.create(decision=operator, code="market.priceCeiling", number=Decimal("7000"))
        for target in ["0003_price_limits", "0002_rates", "0003_price_limits"]:
            MigrationExecutor(db).migrate([("market_rules", target)])
            assert (
                rates.filter(decision__first_day=day, code__startswith="market.").get().decision_id
                == operator.pk
            )


def test_price_limits_fill_vacated_days_and_respect_an_undone_move() -> None:
    with disposable_database("limits") as alias:
        db = connections[alias]
        MigrationExecutor(db).migrate([("market_rules", "0002_rates")])
        decisions = MarketDecision.objects.using(alias)
        rates = MarketRuleValue.objects.using(alias)
        january = datetime.date(2027, 1, 1)
        july = datetime.date(2024, 7, 1)

        def change(
            day: datetime.date, target: MarketDecision | None = None, *, cancel: bool = False
        ) -> MarketDecision:
            decision = decisions.create(
                first_day=day,
                title="Draft",
                read_on=day,
                article="1",
                is_final=True,
                gazette_url="https://epdk.gov.tr/test",
                undoes=target,
            )
            if not cancel:
                rates.create(decision=decision, code="market.priceCeiling", number=Decimal(2800))
            return decision

        change(january, change(january), cancel=True)
        moved = change(datetime.date(2024, 7, 2), change(july, change(july)))
        MigrationExecutor(db).migrate([("market_rules", "0003_price_limits")])
        assert decisions.filter(source_id="priceLimits15201").count() == 1
        assert decisions.filter(source_id="priceLimits12716").count() == 1
        MigrationExecutor(db).migrate([("market_rules", "0002_rates")])
        change(moved.first_day, moved, cancel=True)
        MigrationExecutor(db).migrate([("market_rules", "0003_price_limits")])
        assert decisions.filter(source_id="priceLimits15201").count() == 3
        assert decisions.filter(source_id="priceLimits12716").count() == 2
