import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.backends.utils import CursorWrapper
from django.utils import timezone

from pyracast.orchestration.delivery_health import (
    DISPATCH_LAG,
    BrokerState,
    HealthReport,
    Window,
    delivery_health,
    read_broker,
)
from pyracast.orchestration.fault_observation import observation
from pyracast.orchestration.standing_faults import (
    Notice,
    Observation,
    only_report,
    record,
)
from pyracast.orchestration.statement_share import measure_statements
from pyracast.platform_admin.health import notice_texts


@contextmanager
def _bounded() -> Iterator[CursorWrapper]:
    # The host watchdog gives this check a bounded slot; a slow query must fail inside it.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '10s'")
        yield cursor


def _read(
    window: Window, broker: BrokerState, *, faults: bool
) -> tuple[HealthReport, Observation | None]:
    with _bounded() as cursor:
        # One picture of the database, so that a count and its plants agree.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        report = delivery_health(window.now, broker=broker, window=window)
        return report, observation(report, window) if faults else None


def _reported(lag: timedelta, *, faults: bool) -> tuple[HealthReport, list[Notice]]:
    window = Window(timezone.now(), lag)
    if faults:
        with _bounded():
            measure_statements(window.now)
    report, seen = _read(window, read_broker(), faults=faults)
    if seen is None:
        return report, []
    with _bounded():
        return report, record(seen, window.now)


def _printed(notice: Notice) -> dict[str, object]:
    faults, advice = notice_texts(notice)
    return {"number": notice.number, "ended": notice.ended, "faults": faults, "advice": advice}


class Command(BaseCommand):
    help = "Report dispatcher and delivery health as JSON; fail for missing or degraded work."
    requires_system_checks = ()

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--max-lag-minutes", type=int, default=int(DISPATCH_LAG.total_seconds() // 60)
        )
        parser.add_argument(
            "--record",
            action="store_true",
            help="Also follow each fault from its beginning to its end and print the mails due; "
            "for the host watchdog.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        minutes = options["max_lag_minutes"]
        if minutes < 1:
            raise CommandError("--max-lag-minutes must be positive")
        lag = timedelta(minutes=minutes)
        with only_report() if options["record"] else nullcontext():
            report, notices = _reported(lag, faults=options["record"])
        printed = report.as_json()
        if options["record"]:
            printed["notices"] = [_printed(notice) for notice in notices]
        self.stdout.write(json.dumps(printed, sort_keys=True))
        if not report.healthy:
            raise CommandError("Collection or notification delivery needs attention.")
