from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import httpx
from django.db import transaction
from django.utils import timezone

from pyracast.background.deadlines import LEASE, PROVIDER_REQUEST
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
from pyracast.hosted_weather.roads import ask_open_road
from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import Endpoint, ExchangeOutcome, ExchangeSpec, OpenMeteoError
from pyracast.openmeteo.satellite import (
    SatelliteLight,
    SatelliteRequest,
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
    purpose: str = "diagnostic"
    request_points: list[tuple[float, float]] | None = None
    lock_authority: Callable[[], bool] | None = None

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
        if self.lock_authority is not None and not self.lock_authority():
            raise OpenMeteoError("centre_demand_changed", retryable=True)
        service = lock_service(self.access.road, self.access)
        now = self.clock()
        if self.usage == Usage.DIAGNOSTIC and live_priority(now):
            raise OpenMeteoError("live_priority", retryable=True)
        if self.usage == Usage.SATELLITE_BACKFILL and morning_forecast_active(now, LEASE):
            raise OpenMeteoError("live_priority", retryable=True)
        if self.usage == Usage.ENTRY and update_windows(now, PROVIDER_REQUEST):
            raise OpenMeteoError("live_priority", retryable=True)
        decision = self.admit(service, spec, now)
        if isinstance(decision, str):
            raise OpenMeteoError(decision, retryable=True)
        receipt = reserve_receipt(
            service,
            decision,
            spec,
            self.usage,
            now,
            purpose=self.purpose,
            request_points=self.request_points,
        )
        return PendingExchange(self, spec, receipt.token)


@dataclass(frozen=True)
class PendingExchange:
    meter: DatabaseExchangeMeter
    spec: ExchangeSpec
    token: UUID

    def before_send(self) -> None:
        with transaction.atomic(durable=True):
            authorized = self.meter.lock_authority is None or self.meter.lock_authority()
            receipt = lock_receipt(self.token)
            now = self.meter.clock()
            if receipt.status != AttemptStatus.RESERVED:
                raise OpenMeteoError("reservation_expired", retryable=True)
            result = (
                self.meter.admit(receipt.service, self.spec, now, receipt)
                if authorized
                else "centre_demand_changed"
            )
            if (
                (receipt.usage_class == Usage.DIAGNOSTIC and live_priority(now))
                or (
                    receipt.usage_class == Usage.SATELLITE_BACKFILL
                    and morning_forecast_active(now, LEASE)
                )
                or (receipt.usage_class == Usage.ENTRY and update_windows(now, PROVIDER_REQUEST))
            ):
                result = "live_priority"
            final = self.meter.clock()
            if (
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


def fetch_outage_light(
    request: SatelliteRequest,
    access: Access,
    *,
    now: Callable[[], datetime],
    usage: Usage,
    transport: httpx.BaseTransport | None = None,
    within_time: Callable[[], bool] = lambda: True,
) -> SatelliteLight:
    return ask_open_road(
        access,
        Endpoint.SATELLITE,
        lambda by_road: fetch_satellite_light(
            request,
            by_road,
            now=now,
            transport=transport,
            meter=DatabaseExchangeMeter(by_road, usage, now),
        ),
        now=now,
        within_time=within_time,
    )


def centre_run_meter(
    access: Access,
    *,
    purpose: str = "centre_run",
    points: list[tuple[float, float]] | None = None,
    lock_authority: Callable[[], bool] | None = None,
) -> DatabaseExchangeMeter:
    # Low priority would yield to the morning's work, which can last through the only hours in
    # which a run is there.
    return DatabaseExchangeMeter(
        access,
        Usage.ENTRY if points is not None else Usage.MORNING,
        timezone.now,
        purpose,
        points,
        lock_authority,
    )
