from datetime import UTC, datetime

import pytest
from django.db import IntegrityError, connections
from django.db.migrations.executor import MigrationExecutor

from pyracast.incidents.price_calls import latest_price_stop_settings
from tests.support.disposable_database import disposable_database

pytestmark = pytest.mark.django_db(transaction=True)


def test_what_a_firm_had_switched_becomes_the_first_of_its_choices() -> None:
    switched = datetime(2026, 12, 30, 9, 15, tzinfo=UTC)
    with disposable_database("choices") as alias:
        db = connections[alias]
        MigrationExecutor(db).migrate([("incidents", "0009_system_price_stops")])
        with db.cursor() as cursor:
            # The rows alone: neither their plants nor their people matter here.
            cursor.execute("SET session_replication_role = replica")
            cursor.executemany(
                "INSERT INTO incidents_pricestopsetting VALUES (%s, %s, %s, %s)",
                [(7, False, switched, 3), (8, True, switched, 4)],
            )
        MigrationExecutor(db).migrate([("incidents", "0010_price_stop_choices")])

        def latest() -> list[tuple[object, ...]]:
            rows = latest_price_stop_settings().using(alias)
            return list(
                rows.values_list(
                    "plant_id", "automatic", "own_limit", "changed_at", "changed_by_id"
                )
            )

        assert latest() == [(7, False, None, switched, 3), (8, True, None, switched, 4)]
        with db.cursor() as cursor:
            cursor.execute(
                "INSERT INTO incidents_pricestopsetting "
                "(plant_id, automatic, own_limit, changed_at, changed_by_id) "
                "VALUES (7, true, 90, %s, 5)",
                [switched],
            )
            cursor.execute("SET session_replication_role = origin")
            with pytest.raises(IntegrityError, match="immutable"):
                cursor.execute("UPDATE incidents_pricestopsetting SET own_limit = 80")
        assert latest() == [(7, True, 90, switched, 5), (8, True, None, switched, 4)]
