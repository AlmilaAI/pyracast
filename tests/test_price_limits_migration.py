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
