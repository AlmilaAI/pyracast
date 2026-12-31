from collections.abc import Callable, Sequence
from datetime import datetime

import httpx

from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import KeptConnections, OpenMeteoError
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_days_by_lead, fetch_run
from pyracast.openmeteo.series import ModelSeries, Point

from .plan import LEAD_DAYS, HistoryItem


def fetch_history_item(
    item: HistoryItem,
    access: Access,
    point: Point,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    before_send: Callable[[], None] | None = None,
    kept: KeptConnections | None = None,
) -> ModelSeries:
    if item.run_time is not None:
        return fetch_run(
            access,
            item.model,
            point,
            item.run_time,
            item.window,
            now=now,
            transport=transport,
            before_send=before_send,
            kept=kept,
        )
    return fetch_by_lead(
        access,
        item.model,
        point,
        item.window,
        LEAD_DAYS[item.kind],
        now=now,
        transport=transport,
        before_send=before_send,
        kept=kept,
    )


def fetch_fixed_days(
    days: Sequence[HistoryItem],
    access: Access,
    point: Point,
    *,
    now: Callable[[], datetime],
    before_send: Callable[[], None] | None = None,
    kept: KeptConnections | None = None,
) -> list[ModelSeries | OpenMeteoError]:
    """Following days of one model at one fixed lead, by one request."""
    return fetch_days_by_lead(
        access,
        days[0].model,
        point,
        [item.window for item in days],
        LEAD_DAYS[days[0].kind],
        now=now,
        before_send=before_send,
        kept=kept,
    )
