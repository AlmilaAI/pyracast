import calendar
import hmac
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal

from django.db.models import F, Q, QuerySet, Sum
from django.views.decorators.debug import sensitive_variables

from pyracast.encryption import derived_keys
from pyracast.openmeteo.access import OPEN_FILES, Access, Mode, Road, configured_access
from pyracast.openmeteo.client import (
    FORECAST_PATH,
    Endpoint,
    ExchangeKind,
    ExchangeSpec,
    OpenMeteoError,
)
from pyracast.openmeteo.public_store.child import RUNS_SIDE_BY_SIDE
from pyracast.openmeteo.series import VARIABLES

from .models import (
    ACTIVE_CLAIMS,
    HISTORY,
    OPERATIONS,
    SATELLITE_USAGES,
    IncidentKind,
    Usage,
    WeatherHistorySettings,
    WeatherIncident,
    WeatherPeriod,
    WeatherReceipt,
    WeatherService,
    WeatherTerms,
    WeatherUsage,
    monthly_history_limit,
)

ZERO = Decimal(0)
GUARD = timedelta(seconds=60)
ACCESS_CODES = {
    IncidentKind.AUTH: "provider_authentication_failed",
    IncidentKind.DENIAL: "provider_access_denied",
    IncidentKind.QUOTA: "provider_quota_exceeded",
}
CREDENTIAL_ERRORS = (
    "admission_paused",
    "stale_credential_generation",
    "paid_mode_required",
)
# The service without a key counts by network address, which other programs may share.
FREE_ROAD_SHARE = Decimal("0.8")
# The free service works on one request of an address at a time and lets a few wait; one more is
# refused (open-meteo/open-meteo, docs/api-rate-limiting.md). Requests for the past use its queue,
# so that no time passes between two of them, and leave these places of it to live work.
FREE_HISTORY_AT_ONCE = 3
LIVE_QUEUE_PLACES = 2
# Why a request for the past may be made a moment later by the same road.
MINUTE_FULL = "minute_full"
PROCESSING_BUSY = "processing_busy"
logger = logging.getLogger(__name__)


@sensitive_variables()
def fingerprints(access: Access) -> list[str]:
    return [
        hmac.digest(key, access.key.encode(), "sha256").hex()
        for key in derived_keys(b"pyracast-weather-key-fingerprint-v1")
    ]


def weather_credential_condition(service: WeatherService, access: Access | None = None) -> str:
    if not service.in_use:
        return ""
    if service.admission_paused:
        return "admission_paused"
    if service.mode == Mode.PAID:
        try:
            current = access or configured_access()
        except OpenMeteoError:
            return (
                "stale_credential_generation"
                if service.credential_fingerprint
                else "invalid_api_key"
            )
        if current.mode == Mode.PAID and not current.key:
            return "paid_mode_required"
        if service.credential_fingerprint and (
            not current.key or service.credential_fingerprint not in fingerprints(current)
        ):
            return "stale_credential_generation"
    return ""


def lock_service(mode: str, access: Access | None = None) -> WeatherService:
    # Every account writer takes this lock first, including creation of a new daily bucket.
    service = (
        WeatherService.objects.select_for_update(of=("self",))
        .select_related("active_terms")
        .get(mode=mode)
    )
    if (
        access
        and mode == Mode.PAID
        and service.in_use
        and access.key
        and not service.admission_paused
    ):
        keys = fingerprints(access)
        if service.credential_fingerprint and service.credential_fingerprint not in keys:
            logger.warning(
                "weather_stale_credential_generation expected_generation=%s",
                service.credential_generation,
            )
        elif service.credential_fingerprint != keys[0]:
            service.credential_fingerprint = keys[0]
            service.save(update_fields=["credential_fingerprint"])
    return service


def item_spec(kind: str, mode: str = "paid") -> ExchangeSpec:
    endpoint = Endpoint.SINGLE_RUNS if kind == "single_run" else Endpoint.PREVIOUS_RUNS
    return ExchangeSpec(
        Mode(mode),
        endpoint,
        ExchangeKind(endpoint.value),
        FORECAST_PATH,
        len(VARIABLES),
        73 if kind == "single_run" else 24,
    )


def estimated_weight(terms: WeatherTerms, spec: ExchangeSpec) -> Decimal:
    rules = terms.weight_rules
    bound = Decimal(rules.get(spec.kind.value, "1"))
    if terms.verified and bound == 0 and spec.kind == ExchangeKind.METADATA:
        return ZERO
    # The free host charges combined satellite variables as one unit; the paid service multiplies by
    # models.
    combined = terms.free_per_day is not None
    variables = max(
        Decimal(1),
        Decimal(spec.variable_count * (spec.model_count if combined else 1))
        / int(rules.get("base_variables", 10)),
    )
    hours = max(Decimal(1), Decimal(spec.hour_count) / int(rules.get("base_hours", 336)))
    models = 1 if combined else spec.model_count
    return max(bound, variables * hours * spec.location_count * models).quantize(
        Decimal("0.0001"), rounding=ROUND_CEILING
    )


def reset_after(at: datetime, day: int, hour: int) -> datetime:
    def boundary(month: int) -> datetime:
        offset, index = divmod(month - 1, 12)
        year = at.year + offset
        return datetime(
            year, index + 1, min(day, calendar.monthrange(year, index + 1)[1]), hour, tzinfo=UTC
        )

    current = boundary(at.month)
    return current if current > at else boundary(at.month + 1)


def active_period(service: WeatherService, at: datetime) -> WeatherPeriod | None:
    return WeatherPeriod.objects.filter(service=service, starts_at__lte=at, ends_at__gt=at).first()


def history_guard(terms: WeatherTerms) -> int:
    if terms.monthly_allowance is not None:
        monthly = terms.monthly_allowance
    elif terms.free_per_day is not None:
        monthly = terms.free_per_day * FREE_ROAD_SHARE * 31
    else:
        monthly = ZERO
    return monthly_history_limit(int(monthly * (1 - terms.operations_reserve_fraction)))


@dataclass(frozen=True)
class Capacity:
    period: WeatherPeriod | None
    rolling: bool
    known_ops: Decimal
    known_other: Decimal
    operations: Decimal
    other: Decimal
    history_calls: int
    history_weight: Decimal
    guard: int


def capacity(service: WeatherService, terms: WeatherTerms, now: datetime) -> Capacity:
    period = active_period(service, now)
    rolling = (
        not terms.verified
        or not period
        or not period.opening_verified
        or not terms.reset_day
        or period.ends_at
        != reset_after(period.starts_at, terms.reset_day, terms.reset_hour_utc or 0)
    )
    day = now.astimezone(UTC).date()
    totals = WeatherUsage.objects.filter(
        service=service, utc_date__range=(day - timedelta(days=31), day)
    ).aggregate(
        ops=Sum("billed_weight", filter=Q(usage_class__in=OPERATIONS), default=0),
        other=Sum("billed_weight", filter=~Q(usage_class__in=OPERATIONS), default=0),
        calls=Sum(
            "calls", filter=Q(usage_class__in=HISTORY, utc_date__gte=day.replace(day=1)), default=0
        ),
        weight=Sum(
            "billed_weight",
            filter=Q(usage_class__in=HISTORY, utc_date__gte=day.replace(day=1)),
            default=0,
        ),
    )
    known_ops, known_other = totals["ops"], totals["other"]
    q = terms.monthly_allowance or ZERO
    reserve = q * terms.operations_reserve_fraction
    remaining = q
    other = q - reserve
    if period:
        base = period.opening_weight + period.opening_lag_buffer + period.non_ops_weight
        remaining -= base + period.ops_weight
        other -= base
    if rolling:
        buffer = service.unverified_opening_weight
        if buffer is None:
            other = ZERO
            remaining = min(remaining, reserve - known_ops, q - known_ops - known_other)
        else:
            remaining = min(remaining, q - known_ops - known_other - buffer)
            other = min(other, q - reserve - known_other - buffer)
    limit = (
        WeatherHistorySettings.objects.filter(pk=1)
        .values_list("calls_per_month", flat=True)
        .first()
        or 10000
    )
    return Capacity(
        period,
        rolling,
        known_ops,
        known_other,
        remaining,
        min(remaining, other),
        totals["calls"],
        totals["weight"],
        min(limit, history_guard(terms)),
    )


def reservation_current(receipt: WeatherReceipt, now: datetime) -> bool:
    if not receipt.reserved_at or receipt.utc_date != now.date():
        return False
    if receipt.service.mode != Mode.PAID:
        return True
    deadline = now + GUARD
    terms = receipt.terms
    return (
        deadline < reset_after(receipt.reserved_at, 1, 0)
        and (not receipt.period or deadline < receipt.period.ends_at)
        and (
            not terms.reset_day
            or deadline
            < reset_after(receipt.reserved_at, terms.reset_day, terms.reset_hour_utc or 0)
        )
    )


def open_denials(*modes: str) -> QuerySet[WeatherIncident]:
    return WeatherIncident.objects.filter(
        service__mode__in=modes, status="open", kind__in=ACCESS_CODES
    )


def refused_access(*modes: str) -> QuerySet[WeatherIncident]:
    """The open refusals that one accepted request with the present credential disproves."""
    return open_denials(*modes).filter(
        credential_generation=F("service__credential_generation"),
    )


def refused_satellites(*modes: str) -> QuerySet[WeatherIncident]:
    """The open refusals of a satellite request that an accepted one disproves."""
    return WeatherIncident.objects.filter(
        service__mode__in=modes,
        status="open",
        kind=IncidentKind.ENDPOINT,
        endpoint=Endpoint.SATELLITE,
    )


def provider_denial(mode: str, passing: Collection[int] = ()) -> str:
    kind = (
        open_denials(mode)
        .exclude(pk__in=passing)
        .order_by("generation")
        .values_list("kind", flat=True)
        .first()
    )
    return ACCESS_CODES[IncidentKind(kind)] if kind else ""


def account_refusal(
    service: WeatherService, access: Access | None = None, passing: Collection[int] = ()
) -> str:
    return weather_credential_condition(service, access) or provider_denial(service.mode, passing)


def _free_share(access: Access, terms: WeatherTerms, usage: str) -> Decimal:
    if access.mode == Mode.FREE:
        return Decimal(1)
    reserve = ZERO if usage in OPERATIONS else terms.operations_reserve_fraction
    return FREE_ROAD_SHARE * (1 - reserve)


def free_window_usage(
    service: WeatherService, terms: WeatherTerms, now: datetime
) -> tuple[tuple[str, Decimal, int | None], ...]:
    rows = WeatherReceipt.objects.filter(service=service, billed_weight__gt=0)
    # Armed/settled satellite calls keep no receipt timestamps; their rolling weights live on the
    # service row so minute, hour and day windows hold for their full span without site data.
    charges = service.free_satellite_charges
    windows: list[tuple[str, Decimal, int | None]] = []
    for name, seconds, limit in (
        ("minute", 60, terms.free_per_minute),
        ("hour", 3600, terms.free_per_hour),
        ("day", 86400, terms.free_per_day),
    ):
        since = now - timedelta(seconds=seconds)
        used = rows.filter(
            Q(site_scoped=False, armed_at__gte=since) | Q(status="reserved")
        ).aggregate(total=Sum("billed_weight", default=0))["total"]
        cutoff = since.timestamp()
        used += sum((Decimal(str(entry["w"])) for entry in charges if entry["at"] >= cutoff), ZERO)
        windows.append((name, used, limit))
    return tuple(windows)


def _full_window(
    service: WeatherService, terms: WeatherTerms, now: datetime, delta: Decimal, share: Decimal
) -> str:
    """The longest window that has no room for `delta`; empty when all have."""
    full = [
        name
        for name, used, limit in free_window_usage(service, terms, now)
        if limit is None or used + delta > limit * share
    ]
    return full[-1] if full else ""


def _at_once(service: WeatherService, terms: WeatherTerms, usage: str) -> int:
    slots = terms.max_processing_slots
    if usage in HISTORY and service.mode == Mode.FREE:
        return max(slots, min(FREE_HISTORY_AT_ONCE, terms.max_pending_queue - LIVE_QUEUE_PLACES))
    if usage in HISTORY and service.mode == Road.STORE:
        return max(slots, RUNS_SIDE_BY_SIDE)
    return slots


@dataclass(frozen=True)
class Admission:
    terms: WeatherTerms
    period: WeatherPeriod | None
    weight: Decimal


def admission(  # noqa: C901
    service: WeatherService,
    access: Access,
    spec: ExchangeSpec,
    usage: str,
    now: datetime,
    *,
    own: WeatherReceipt | None = None,
    item_key: str = "",
    passing: Collection[int] = (),
) -> Admission | str:
    if not service.in_use:
        return "road_not_in_use"
    if service.mode == Mode.PAID and not access.key:
        return "paid_mode_required"
    if reason := account_refusal(service, access, passing):
        return reason
    if service.rate_limited_until and service.rate_limited_until > now:
        return "rate_limited"
    terms = service.active_terms
    if not terms or access.road != service.mode:
        return "no_safe_capacity_bound"
    ops = usage in OPERATIONS
    blocked = Q()
    if usage in (Usage.DIAGNOSTIC, *SATELLITE_USAGES):
        blocked |= Q(kind=IncidentKind.ENDPOINT, endpoint=spec.endpoint)
    if usage in HISTORY and item_key:
        blocked |= Q(kind=IncidentKind.POINT, scope_key=item_key)
    if not ops:
        blocked |= Q(kind=IncidentKind.PRICE, endpoint=spec.endpoint, exchange_kind=spec.kind)
    refusals = WeatherIncident.objects.filter(service=service, status="open")
    if blocked and refusals.filter(blocked).exclude(pk__in=passing).exists():
        return "request_refused"
    active = WeatherReceipt.objects.filter(
        service=service, status__in=ACTIVE_CLAIMS, processing_released=False
    )
    if service.mode not in OPEN_FILES:
        # The further parts of a request take no place of their own.
        active = active.exclude(attempt__isnull=False, estimated_weight=0)
    others = [
        status for pk, status in active.values_list("pk", "status") if own is None or pk != own.pk
    ]
    # Without an account a group is reserved before any of it is armed, so all of it counts.
    at_work = others.count("armed") if service.mode == Mode.PAID else len(others)
    if len(others) >= terms.max_pending_queue or (
        not ops and at_work >= _at_once(service, terms, usage)
    ):
        return PROCESSING_BUSY
    amount = ZERO if service.mode in OPEN_FILES else estimated_weight(terms, spec)
    delta = ZERO if own else amount
    period = None
    if service.mode == Mode.FREE:
        if full := _full_window(service, terms, now, delta, _free_share(access, terms, usage)):
            return MINUTE_FULL if full == "minute" and usage in HISTORY else "rate_limited"
        if usage in HISTORY and access.mode == Mode.PAID:
            room = capacity(service, terms, now)
            if (
                room.history_weight + delta > room.guard
                or room.history_calls + int(own is None) > room.guard
            ):
                return "monthly_limit"
    elif service.mode == Mode.PAID:
        room = capacity(service, terms, now)
        period = room.period
        if (
            reset_after(now, 1, 0) - now <= GUARD
            or (period and period.ends_at - now <= GUARD)
            or (
                terms.reset_day
                and reset_after(now, terms.reset_day, terms.reset_hour_utc or 0) - now <= GUARD
            )
        ):
            return "reset_pending"
        if terms.monthly_allowance is None or (
            room.rolling and service.unverified_opening_weight is None and not ops
        ):
            return "no_safe_capacity_bound"
        available = room.operations if ops else room.other
        if available < delta:
            return "insufficient_capacity"
        if usage in HISTORY and (
            room.history_weight + delta > room.guard
            or room.history_calls + int(own is None) > room.guard
        ):
            return "monthly_limit"
    if own and (
        own.utc_date != now.date()
        or own.period != period
        or own.terms_id != terms.pk
        or own.credential_generation != service.credential_generation
        or own.estimated_weight != amount
    ):
        return "reservation_changed"
    return Admission(terms, period, amount)
