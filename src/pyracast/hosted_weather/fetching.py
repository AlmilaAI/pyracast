from collections.abc import Callable
from datetime import datetime

import httpx

from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import KeptConnections
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_run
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
