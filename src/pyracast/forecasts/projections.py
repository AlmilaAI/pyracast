import logging
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from pyracast.connections.contracts import Calculator, ProviderData
from pyracast.connections.models import SiteBinding

logger = logging.getLogger(__name__)


def prepare_daily_payloads(
    binding: SiteBinding,
    target_date: date,
    data: ProviderData,
    calculator: Calculator,
    target_payload: dict[str, object],
) -> dict[str, dict[str, object]]:
    payloads = {target_date.isoformat(): target_payload}
    if data.collected_at is None:
        return payloads
    zone = ZoneInfo(binding.timezone)
    first = data.collected_at.astimezone(zone).date()
    last = first + timedelta(days=2)
    days: set[date] = set()
    for interval in data.intervals:
        start, end = interval.start, interval.end
        if end <= start:
            continue
        day = max(first, start.astimezone(zone).date())
        final = min(last, (end - timedelta(microseconds=1)).astimezone(zone).date())
        while day <= final:
            days.add(day)
            day += timedelta(days=1)
    for day in sorted(days - {target_date}):
        try:
            payloads[day.isoformat()] = calculator(binding, day, data)
        except Exception as error:
            logger.warning(
                "Supplemental forecast calculation failed local_date=%s error_type=%s",
                day.isoformat(),
                type(error).__name__,
            )
    return payloads
