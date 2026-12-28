"""Whether one statement takes most of the database's time, measured from hour to hour."""

import logging
from collections.abc import Mapping
from datetime import datetime, timedelta

from django.db import DatabaseError, connection, transaction

from pyracast.orchestration.models import StatementTotals

logger = logging.getLogger(__name__)

MEASURED_OVER = timedelta(hours=1)
HEAVY_SHARE = 0.4
# Of the time that passed: on an idle database a large share means nothing.
BUSY_PART = 1 / 6
# Without the texts; `pyracast_app` may read it (deploy/bootstrap.sql).
TOTALS = """
SELECT queryid::text, SUM(total_exec_time) / 1000
FROM pg_stat_statements(false)
WHERE queryid IS NOT NULL
  AND dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
GROUP BY queryid
"""


def _read_totals() -> dict[str, float] | None:
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(TOTALS)
            return dict(cursor.fetchall())
    except DatabaseError as error:
        logger.warning("statement_totals_unreadable error_type=%s", type(error).__name__)
        return None


def _heaviest(
    before: Mapping[str, float], after: Mapping[str, float], elapsed: timedelta
) -> tuple[str, float] | None:
    """A total below the earlier one started again from zero after a reset."""
    spent = {
        statement: total - (earlier if (earlier := before.get(statement, 0.0)) <= total else 0.0)
        for statement, total in after.items()
    }
    statement = max(spent, key=spent.__getitem__, default="")
    share = spent[statement] / sum(spent.values()) if spent and spent[statement] else 0.0
    if share < HEAVY_SHARE or spent[statement] < elapsed.total_seconds() * BUSY_PART:
        return None
    return statement, share


def measure_statements(now: datetime) -> None:
    last = StatementTotals.objects.first()
    if last is not None and timedelta(0) <= now - last.taken_at < MEASURED_OVER:
        return
    if (totals := _read_totals()) is None:
        return
    heavy = (
        _heaviest(last.seconds, totals, max(now - last.taken_at, MEASURED_OVER)) if last else None
    )
    if heavy is not None:
        logger.warning("statement_takes_most_time queryid=%s share=%.2f", *heavy)
    StatementTotals.objects.update_or_create(
        pk=1,
        defaults={
            "taken_at": now,
            "seconds": totals,
            "heavy_share": heavy[1] if heavy else None,
        },
    )


def heavy_sample() -> tuple[float | None, datetime | None]:
    row = StatementTotals.objects.values_list("heavy_share", "taken_at").first()
    if row is None or row[0] is None:
        return None, None
    return row[0], row[1]


def heavy_share() -> float | None:
    return heavy_sample()[0]
