import logging
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Max, Q, QuerySet, Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform, WorkspaceAccess
from pyracast.hosted_weather.capacity import (
    ACCESS_CODES,
    FREE_ROAD_SHARE,
    capacity,
    fingerprints,
    free_window_usage,
    lock_service,
    reset_after,
    weather_credential_condition,
)
from pyracast.hosted_weather.incidents import (
    REQUEST_ACCEPTED,
    RETURNING_REFUSALS,
    closed_by_itself,
)
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    OPERATIONS,
    AttemptStatus,
    IncidentKind,
    Reset,
    WeatherIncident,
    WeatherPeriod,
    WeatherReceipt,
    WeatherService,
    WeatherTerms,
    WeatherUsage,
)
from pyracast.hosted_weather.roads import primary_road
from pyracast.openmeteo.access import Access, Mode, Road, configured_access
from pyracast.openmeteo.client import ExchangeKind, OpenMeteoError

from .morning_weather import morning_weather
from .operator import configured_facts_mode
from .weather_history_operations import _locked_platform

logger = logging.getLogger(__name__)


def _revise(service: WeatherService, *changed: str) -> None:
    service.revision += 1
    service.save(update_fields=["revision", *changed])


def _audit(actor: Platform, service: WeatherService, message: str, *changed: str) -> None:
    _revise(service, *changed)
    LogEntry.objects.create(
        user=actor.user,
        content_type=ContentType.objects.get_for_model(service),
        object_id=str(service.pk),
        object_repr="Weather service access",
        action_flag=CHANGE,
        change_message=message,
    )


def _current(version: int, expected: int, reference: str) -> None:
    if version != expected:
        raise ValidationError(_("The settings changed. Reload this page before saving."))
    if not reference.strip() or len(reference) > 200:
        raise ValidationError(_("Enter a reference."))


def _amount(amount: Decimal) -> None:
    if (
        not amount.is_finite()
        or amount < 0
        or amount >= 10**12
        or amount.as_tuple().exponent not in range(-4, 13)
    ):
        raise ValidationError(_("Enter a valid weight."))


@transaction.atomic
def set_weather_unverified_exposure(
    access: WorkspaceAccess,
    *,
    expected_revision: int,
    unverified_opening_weight: Decimal | None,
    reference: str,
) -> None:
    actor = _locked_platform(access)
    service = lock_service("paid")
    _current(service.revision, expected_revision, reference)
    if unverified_opening_weight is not None:
        _amount(unverified_opening_weight)
    service.unverified_opening_weight = unverified_opening_weight
    _audit(
        actor,
        service,
        f"Unverified exposure set to {unverified_opening_weight}. Reference {reference}.",
        "unverified_opening_weight",
    )


@transaction.atomic
def update_weather_terms(
    access: WorkspaceAccess,
    *,
    expected_version: int,
    monthly_allowance: Decimal,
    reset_day: int,
    reset_hour_utc: int,
    max_processing_slots: int,
    max_pending_queue: int,
    weight_rules: dict[str, object],
    reference: str,
) -> None:
    actor = _locked_platform(access)
    service = lock_service("paid")
    current = service.active_terms
    _current(current.version if current else 0, expected_version, reference)
    _amount(monthly_allowance)
    if (
        not 1 <= reset_day <= 31
        or not 0 <= reset_hour_utc <= 23
        or not 1 <= max_processing_slots <= max_pending_queue <= 32767
    ):
        raise ValidationError(_("Check the reset and processing limits."))
    if not isinstance(weight_rules, dict) or weight_rules.keys() - {
        "base_variables",
        "base_hours",
        *ExchangeKind,
    }:
        raise ValidationError(_("Check the weight rules."))
    rules: dict[str, int | str] = {}
    for key, value in weight_rules.items():
        if key in ("base_variables", "base_hours"):
            if type(value) is not int or not 1 <= value <= 10000:
                raise ValidationError(_("Check the weight rules."))
            rules[key] = value
        else:
            try:
                amount = Decimal(str(value))
            except ArithmeticError as error:
                raise ValidationError(_("Enter a valid weight.")) from error
            _amount(amount)
            if amount > 10000 or (amount < 1 and not (key == "metadata" and amount == 0)):
                raise ValidationError(_("Check the weight rules."))
            rules[key] = str(amount)
    now = timezone.now()
    service.active_terms = WeatherTerms.objects.create(
        service=service,
        version=expected_version + 1,
        monthly_allowance=monthly_allowance,
        reset_kind=Reset.MONTH if reset_day == 1 and not reset_hour_utc else Reset.SUBSCRIPTION,
        reset_day=reset_day,
        reset_hour_utc=reset_hour_utc,
        max_processing_slots=max_processing_slots,
        max_pending_queue=max_pending_queue,
        weight_rules=rules,
        verified=True,
        evidence_reference=reference,
        effective_from=now,
        recorded_at=now,
    )
    _audit(actor, service, f"Verified weather terms {expected_version + 1}.", "active_terms")


@transaction.atomic
def record_weather_opening_balance(
    access: WorkspaceAccess,
    *,
    expected_revision: int,
    starts_at: datetime,
    ends_at: datetime,
    opening_calls: int,
    opening_weight: Decimal,
    opening_lag_buffer: Decimal,
    opening_evidence_at: datetime,
    reference: str,
) -> None:
    actor = _locked_platform(access)
    service = lock_service("paid")
    _current(service.revision, expected_revision, reference)
    terms = service.active_terms
    now = timezone.now()
    _amount(opening_weight)
    _amount(opening_lag_buffer)
    if (
        not terms
        or not terms.verified
        or not terms.reset_day
        or any(timezone.is_naive(value) for value in (starts_at, ends_at, opening_evidence_at))
        or not starts_at <= opening_evidence_at <= now < ends_at
        or opening_calls < 0
        or reset_after(
            starts_at.astimezone(UTC) - datetime.resolution,
            terms.reset_day,
            terms.reset_hour_utc or 0,
        )
        != starts_at
        or reset_after(starts_at.astimezone(UTC), terms.reset_day, terms.reset_hour_utc or 0)
        != ends_at
        or WeatherPeriod.objects.filter(
            service=service, starts_at__lt=ends_at, ends_at__gt=starts_at
        ).exists()
        or WeatherReceipt.objects.filter(service=service, status__in=ACTIVE_CLAIMS).exists()
    ):
        raise ValidationError(_("Check the billing dates, existing periods and pending requests."))
    period = WeatherPeriod(
        service=service,
        starts_at=starts_at,
        ends_at=ends_at,
        opening_calls=opening_calls,
        opening_weight=opening_weight,
        opening_lag_buffer=opening_lag_buffer,
        opening_verified=True,
        opening_evidence_at=opening_evidence_at,
        opening_reference=reference,
    )
    # Include the complete first UTC day since satellite and pre-cutover usage have no finer clock.
    for usage in WeatherUsage.objects.filter(
        service=service, utc_date__gte=starts_at.astimezone(UTC).date()
    ):
        if usage.usage_class in OPERATIONS:
            period.ops_calls += usage.calls
            period.ops_weight += usage.billed_weight
            period.ops_reported_weight += usage.reported_weight
        else:
            period.non_ops_calls += usage.calls
            period.non_ops_weight += usage.billed_weight
            period.non_ops_reported_weight += usage.reported_weight
        period.ambiguous_calls += usage.ambiguous_calls
        period.ambiguous_weight += usage.ambiguous_weight
    period.save()
    _audit(actor, service, f"Recorded opening balance for period {period.pk}.")


def _proof(
    service: WeatherService, incident: WeatherIncident, kind: str, note: str, now: datetime
) -> bool:
    terms = service.active_terms
    if incident.kind == IncidentKind.QUOTA:
        if not terms or not terms.verified or not terms.monthly_allowance:
            return False
        room = capacity(service, terms, now)
        if room.operations <= 0:
            raise ValidationError(
                _("Available account capacity must be positive before resolving a quota incident.")
            )
        if kind == "quota_renewal":
            return bool(
                room.period
                and room.period.opening_verified
                and room.period.starts_at > incident.last_observed_at
            )
        return kind == "capacity_available" and terms.recorded_at >= incident.last_observed_at
    if incident.kind == IncidentKind.AUTH:
        if kind == "credential_rotated":
            if service.credential_generation <= (incident.credential_generation or 0):
                raise ValidationError(
                    _("Deploy and attest a new credential generation before confirming rotation.")
                )
            return not weather_credential_condition(service)
        return kind == "provider_reactivated"
    if incident.kind == IncidentKind.DENIAL:
        return kind == "provider_clarification" and bool(note.strip())
    if incident.kind == IncidentKind.PRICE:
        return bool(
            kind == "pricing_updated"
            and terms
            and terms.verified
            and terms.recorded_at >= incident.last_observed_at
            and Decimal(terms.weight_rules.get(incident.exchange_kind, "0"))
            >= (incident.observed_weight or 0)
        )
    return kind == "endpoint_fixed"


def _close(
    incidents: Iterable[WeatherIncident],
    now: datetime,
    *,
    evidence_kind: str,
    evidence_at: datetime,
    evidence_reference: str,
    remedy_note: str = "",
) -> None:
    for incident in incidents:
        incident.status = "resolved"
        incident.resolution_evidence_at = evidence_at
        incident.resolution_reference = evidence_reference
        incident.resolution_evidence_kind = evidence_kind
        incident.remedy_note = remedy_note
        incident.resolved_at = now
        incident.save()


@transaction.atomic
def resolve_weather_incident(
    access: WorkspaceAccess,
    incident_id: int,
    *,
    expected_generation: int,
    evidence_kind: str,
    evidence_at: datetime,
    evidence_reference: str,
    remedy_note: str = "",
    now: datetime | None = None,
) -> bool:
    actor = _locked_platform(access)
    mode = (
        WeatherIncident.objects.filter(pk=incident_id)
        .values_list("service__mode", flat=True)
        .first()
    )
    if not mode:
        return False
    service = lock_service(mode)
    incident = (
        WeatherIncident.objects.select_for_update()
        .filter(pk=incident_id, service=service, status="open", generation=expected_generation)
        .first()
    )
    if not incident:
        return False
    current = now or timezone.now()
    if (
        not evidence_reference.strip()
        or len(evidence_reference) > 200
        or len(remedy_note) > 300
        or timezone.is_naive(evidence_at)
        or not incident.last_observed_at <= evidence_at <= current + timedelta(minutes=5)
        or not _proof(service, incident, evidence_kind, remedy_note, current)
    ):
        raise ValidationError(_("Provide dated evidence matching this incident."))
    _close(
        [incident],
        current,
        evidence_kind=evidence_kind,
        evidence_at=evidence_at,
        evidence_reference=evidence_reference,
        remedy_note=remedy_note,
    )
    _audit(
        actor,
        service,
        f"Resolved weather incident {incident.pk}, generation {expected_generation}.",
    )
    return True


@transaction.atomic(durable=True)
def reopen_accepted_access(
    access: Access,
    receipt: WeatherReceipt,
    still_open: QuerySet[WeatherIncident],
    answered: Mapping[int, datetime],
    now: datetime,
) -> bool:
    """Close the refusals an accepted request was sent for, unless anything happened to them since.

    `answered` holds each refusal open when the request was sent and when it was last observed;
    `still_open` selects the same kind of refusals now.
    """
    service = lock_service(access.road, access)
    refusals = list(still_open.select_for_update(of=("self",)).order_by("pk"))
    if (
        receipt.status != AttemptStatus.SETTLED
        or receipt.credential_generation != service.credential_generation
        or weather_credential_condition(service, access)
        or {row.pk: row.last_observed_at for row in refusals} != answered
    ):
        return False
    _close(
        refusals,
        now,
        evidence_kind=REQUEST_ACCEPTED,
        # The receipt of a satellite request keeps no times.
        evidence_at=receipt.settled_at or now,
        evidence_reference=str(receipt.token),
    )
    _revise(service)
    logger.info(
        "weather_access_reopened incidents=%s receipt=%s",
        ",".join(str(row.pk) for row in refusals),
        receipt.token,
    )
    return True


@transaction.atomic
def change_weather_credential(access: WorkspaceAccess, action: str, deployment_ref: str) -> None:
    actor = _locked_platform(access)
    current = configured_access()
    service = lock_service("paid", current if action == "pause" and current.key else None)
    changed = ["admission_paused"]
    if action == "pause":
        service.admission_paused = True
    elif action == "resume":
        if service.credential_fingerprint not in fingerprints(current):
            raise ValidationError("The deployed credential does not match.")
        service.admission_paused = False
    else:
        keys = fingerprints(current)
        if (
            action != "attest"
            or not service.admission_paused
            or not current.key
            or not deployment_ref.strip()
            or len(deployment_ref) > 120
            or current.key in deployment_ref
            or service.credential_fingerprint in keys
            or WeatherReceipt.objects.filter(service=service, status__in=ACTIVE_CLAIMS).exists()
        ):
            raise ValidationError("Pause, drain requests and deploy a different credential first.")
        service.credential_generation += 1
        service.credential_fingerprint = keys[0]
        service.credential_deployment_ref = deployment_ref
        service.credential_attested_at = timezone.now()
        service.admission_paused = False
        changed += [
            "credential_generation",
            "credential_fingerprint",
            "credential_deployment_ref",
            "credential_attested_at",
        ]
    _audit(
        actor,
        service,
        f"Credential action {action} at generation {service.credential_generation}.",
        *changed,
    )


def _has_paid_key() -> bool:
    try:
        return bool(configured_access().key)
    except OpenMeteoError:
        return False


@transaction.atomic
def set_paid_weather_in_use(
    access: WorkspaceAccess, *, expected_revision: int, in_use: bool
) -> None:
    actor = _locked_platform(access)
    service = lock_service("paid")
    if service.revision != expected_revision:
        raise ValidationError(_("The settings changed. Reload this page before saving."))
    if in_use and not _has_paid_key():
        raise ValidationError(
            _(
                "No paid weather service key is configured. Once a key is added, "
                "you can switch it on here."
            )
        )
    if service.in_use == in_use:
        return
    service.in_use = in_use
    service.in_use_changed_at = timezone.now()
    _audit(
        actor,
        service,
        "Paid weather road switched on." if in_use else "Paid weather road switched off.",
        "in_use",
        "in_use_changed_at",
    )


class AccountStep(StrEnum):
    MISSING_PAID_KEY = "missing_paid_key"
    FINISH_KEY_CHANGE = "finish_key_change"
    RESTORE_ACCESS = "restore_access"
    RESOLVE_INCIDENT = "resolve_incident"


def _next_step(
    condition: str, incidents: Sequence[WeatherIncident], *, active_mode: Road
) -> AccountStep | None:
    if condition == "paid_mode_required":
        return AccountStep.MISSING_PAID_KEY
    if condition:
        return AccountStep.FINISH_KEY_CHANGE
    if configured_facts_mode() == Mode.FREE:
        # Refused access is asked for again only with a key.
        return AccountStep.RESOLVE_INCIDENT if incidents else None
    active = [incident for incident in incidents if incident.service.mode == active_mode]
    refusals = [incident for incident in active if incident.kind in ACCESS_CODES]
    # A refusal of an earlier key never closes by itself, so only a person can open the access.
    if refusals and all(
        incident.credential_generation == incident.service.credential_generation
        for incident in refusals
    ):
        return AccountStep.RESTORE_ACCESS
    return AccountStep.RESOLVE_INCIDENT if active else None


def weather_account(now: datetime) -> dict[str, object]:
    paid = WeatherService.objects.select_related("active_terms").get(mode="paid")
    active_mode = primary_road(Mode.PAID)
    service = (
        paid
        if active_mode == Road.PAID
        else WeatherService.objects.select_related("active_terms").get(mode=active_mode)
    )
    terms = service.active_terms
    if terms is None:
        raise ValidationError(_("Check the weather account terms."))
    room = capacity(service, terms, now)
    period = room.period
    closings = closed_by_itself(service, now).count()
    day = period.starts_at.date() if period else now.date() - timedelta(days=31)
    totals: dict[str, list[int | Decimal]] = {
        key: [0, Decimal(0)] for key in ("operations", "history", "diagnostics", "uncertain")
    }
    for usage in WeatherUsage.objects.filter(service=service, utc_date__range=(day, now.date())):
        key = (
            "operations"
            if usage.usage_class in OPERATIONS
            else "diagnostics"
            if usage.usage_class == "diagnostic"
            else "history"
        )
        totals[key][0] += usage.calls
        totals[key][1] += usage.billed_weight
        totals["uncertain"][0] += usage.ambiguous_calls
        totals["uncertain"][1] += usage.ambiguous_weight
    if period:
        totals["operations"] = [period.ops_calls, period.ops_weight]
        totals["uncertain"] = [period.ambiguous_calls, period.ambiguous_weight]
        diagnostics = WeatherReceipt.objects.filter(
            Q(period=period) | Q(period__isnull=True, utc_date__gte=day),
            service=service,
            usage_class="diagnostic",
            charge_refunded=False,
        ).aggregate(calls=Count("pk"), weight=Sum("billed_weight", default=0))
        count = diagnostics["calls"]
        amount = diagnostics["weight"]
        totals["diagnostics"] = [count, amount]
        totals["history"] = [period.non_ops_calls - count, period.non_ops_weight - amount]
    condition = weather_credential_condition(service)
    open_incidents = (
        WeatherIncident.objects.filter(status="open").select_related("service").order_by("pk")
    )
    if not paid.in_use:
        open_incidents = open_incidents.filter(service=service)
    incidents = list(open_incidents)
    free_windows = (
        [
            {
                "window": name,
                "used": used,
                "ops_limit": int(limit * FREE_ROAD_SHARE) if limit is not None else 0,
                "history_limit": int(
                    limit * FREE_ROAD_SHARE * (1 - terms.operations_reserve_fraction)
                )
                if limit is not None
                else 0,
            }
            for name, used, limit in free_window_usage(service, terms, now)
        ]
        if not paid.in_use
        else []
    )
    return dict(
        terms=terms,
        revision=paid.revision,
        paid_in_use=paid.in_use,
        paid_in_use_since=paid.in_use_changed_at,
        has_paid_key=_has_paid_key(),
        free_windows=free_windows,
        slots=terms.max_processing_slots,
        period=period,
        rolling=room.rolling,
        credential_generation=service.credential_generation,
        deployment=service.credential_deployment_ref,
        condition=condition,
        next_step=_next_step(condition, incidents, active_mode=active_mode),
        morning=morning_weather(now),
        known=room.known_ops + room.known_other,
        buffer=service.unverified_opening_weight,
        guard=room.guard,
        monthly_weight=room.history_weight,
        ops=max(0, room.operations),
        other=max(0, room.other),
        totals=totals,
        cooldown=service.rate_limited_until
        if service.rate_limited_until and service.rate_limited_until > now
        else None,
        incidents=incidents,
        reopened_at=WeatherIncident.objects.filter(
            service=service, resolution_evidence_kind=REQUEST_ACCEPTED
        ).aggregate(at=Max("resolved_at"))["at"],
        returning_refusals=closings if closings >= RETURNING_REFUSALS else 0,
        pending=WeatherReceipt.objects.filter(service=service, status__in=ACTIVE_CLAIMS).count(),
    )
