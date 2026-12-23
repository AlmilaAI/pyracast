from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import httpx
from django.db import transaction

from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.accounting import (
    arm_receipt,
    lock_receipt,
    refund_unsent,
    reserve_receipt,
    settle_receipt,
)
from pyracast.hosted_weather.capacity import (
    Admission,
    admission,
    lock_service,
    reservation_current,
)
from pyracast.hosted_weather.models import (
    AttemptStatus,
    Usage,
    WeatherReceipt,
    WeatherService,
)
from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import ExchangeOutcome, ExchangeSpec, OpenMeteoError
from pyracast.openmeteo.satellite import (
    SatelliteLight,
    SatelliteRequest,
    SatelliteSeries,
    fetch_satellite,
    fetch_satellite_light,
)
from pyracast.update_clock import update_windows

from .morning_schedule import morning_opportunity_open
from .retrospective_throttle import live_priority
from .slots import open_method_slots


def morning_forecast_active(now: datetime, horizon: timedelta = LEASE) -> bool:
    lookahead = now + horizon
    return bool(
        update_windows(now, horizon)
        or open_method_slots(now, lookahead).exists()
        or morning_opportunity_open(now, lookahead)
    )


@dataclass(frozen=True)
class DatabaseExchangeMeter:
    access: Access
    usage: Usage
    clock: Callable[[], datetime]
    debit_day: date | None = None
    purpose: str = "diagnostic"

    def admit(
        self,
        service: WeatherService,
        spec: ExchangeSpec,
        now: datetime,
        own: WeatherReceipt | None = None,
    ) -> Admission | str:
        return admission(service, self.access, spec, self.usage, now, own=own)

    @transaction.atomic(durable=True)
    def prepare(self, spec: ExchangeSpec, at: datetime) -> PendingExchange:
        service = lock_service(self.access.mode, self.access)
        now = self.clock()
        if self.debit_day is not None and now.astimezone(UTC).date() != self.debit_day:
            raise OpenMeteoError("debit_day_changed", retryable=True)
        if self.usage == Usage.DIAGNOSTIC and live_priority(now):
            raise OpenMeteoError("live_priority", retryable=True)
        if self.usage == Usage.SATELLITE_BACKFILL and morning_forecast_active(now, LEASE):
            raise OpenMeteoError("live_priority", retryable=True)
        decision = self.admit(service, spec, now)
        if isinstance(decision, str):
            raise OpenMeteoError(decision, retryable=True)
        receipt = reserve_receipt(service, decision, spec, self.usage, now, purpose=self.purpose)
        return PendingExchange(self, spec, receipt.token)


@dataclass(frozen=True)
class PendingExchange:
    meter: DatabaseExchangeMeter
    spec: ExchangeSpec
    token: UUID

    def before_send(self) -> None:
        with transaction.atomic(durable=True):
            receipt = lock_receipt(self.token)
            now = self.meter.clock()
            if receipt.status != AttemptStatus.RESERVED:
                raise OpenMeteoError("reservation_expired", retryable=True)
            result = self.meter.admit(receipt.service, self.spec, now, receipt)
            if (receipt.usage_class == Usage.DIAGNOSTIC and live_priority(now)) or (
                receipt.usage_class == Usage.SATELLITE_BACKFILL
                and morning_forecast_active(now, LEASE)
            ):
                result = "live_priority"
            final = self.meter.clock()
            if (
                self.meter.debit_day is not None
                and final.astimezone(UTC).date() != self.meter.debit_day
            ):
                result = "debit_day_changed"
            elif (
                not receipt.expires_at
                or final >= receipt.expires_at
                or not reservation_current(receipt, final)
            ):
                result = "reservation_expired"
            if not isinstance(result, str):
                arm_receipt(receipt, final)
                return
            refund_unsent(receipt, final, AttemptStatus.CANCELLED_UNSENT)
        raise OpenMeteoError(result, retryable=True)

    @transaction.atomic(durable=True)
    def finish(self, outcome: ExchangeOutcome, received_at: datetime) -> None:
        receipt = lock_receipt(self.token)
        settle_receipt(receipt, outcome, max(received_at, self.meter.clock()))


def fetch_outage_satellite(
    request: SatelliteRequest,
    access: Access,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    usage: Usage = Usage.SATELLITE,
    debit_day: date | None = None,
) -> SatelliteSeries:
    return fetch_satellite(
        request,
        access,
        now=now,
        transport=transport,
        meter=DatabaseExchangeMeter(access, usage, now, debit_day=debit_day),
    )


def fetch_outage_light(
    request: SatelliteRequest,
    access: Access,
    *,
    now: Callable[[], datetime],
    usage: Usage,
    transport: httpx.BaseTransport | None = None,
) -> SatelliteLight:
    return fetch_satellite_light(
        request,
        access,
        now=now,
        transport=transport,
        meter=DatabaseExchangeMeter(access, usage, now),
    )


def diagnostic_meter(access: Access, clock: Callable[[], datetime]) -> DatabaseExchangeMeter:
    return DatabaseExchangeMeter(access, Usage.DIAGNOSTIC, clock)
