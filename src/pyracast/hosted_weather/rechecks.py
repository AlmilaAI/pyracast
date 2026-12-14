from datetime import UTC, datetime, timedelta

from .contracts import contract_sha256
from .models import HostedRunRecheck, WeatherHistoryLoad
from .plan import HistoryItem
from .selection import history_item_key, marker_time

HISTORY_RECHECK_INTERVAL = timedelta(days=30)


def record_named_recheck(
    load: WeatherHistoryLoad, item: HistoryItem, observed_at: datetime
) -> None:
    receipt, _ = HostedRunRecheck.objects.select_for_update().get_or_create(
        latitude=load.latitude,
        longitude=load.longitude,
        mode=load.mode,
        model=item.model,
        contract_sha256=contract_sha256(load.mode, item.model, item.kind),
        kind=item.kind,
        first_hour=item.window.start,
        defaults={"recorded_at": observed_at},
    )
    if observed_at > receipt.recorded_at:
        receipt.recorded_at = observed_at
        receipt.save(update_fields=("recorded_at",))


def record_fixed_recheck(
    load: WeatherHistoryLoad, item: HistoryItem, observed_at: datetime
) -> None:
    entry = load.set_aside.setdefault(history_item_key(item), {})
    recheck_at = observed_at.astimezone(UTC) + HISTORY_RECHECK_INTERVAL
    previous = marker_time(entry.get("recheck_at"))
    entry["recheck_at"] = max(recheck_at, previous or recheck_at).isoformat()
    load.save(update_fields=("set_aside",))
