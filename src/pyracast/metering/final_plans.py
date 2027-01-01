from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

from django.db.models import Exists, OuterRef, Q, QuerySet, Subquery

from pyracast.epias import FINAL_PLAN_BATCH, TIMEZONE
from pyracast.metering.market_priority import provider_pause_ended
from pyracast.metering.models import (
    OfficialAttempt,
    OfficialEdition,
    OfficialReceipt,
    OfficialRequest,
    OfficialScheduleMapping,
    OfficialScheduleUnit,
)
from pyracast.metering.official_acquisition import Scope, demand, final_resume_at
from pyracast.metering.official_evidence import FinalUnit, UnitIdentity, as_day
from pyracast.metering.official_publication_models import CONTRACT, FINAL_CONTRACT
from pyracast.metering.official_schedule_knowledge import (
    available_knowledge,
    known_mappings,
    standing_basis_confirmations,
)
from pyracast.metering.official_schedule_policy import DAY
from pyracast.metering.official_schedule_precedence import preferred_schedule_days
from pyracast.metering.official_subscriptions import (
    reconcile_subscriptions,
    streams,
)
from pyracast.metering.plausibility import implausible_energy
from pyracast.plants.capacity import in_force, plant_capacity
from pyracast.plants.error_cost_month import DeviationPlans
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.past_start import oldest_first_day, recorded_first_day


def _known_links(plant: Plant | None = None) -> QuerySet[OfficialScheduleMapping]:
    meter = (
        available_knowledge(plant, None)
        .filter(plant_id=OuterRef("plant_id"))
        .order_by("-available_at", "-sequence", "-pk")
        .values("comparison_eic")[:1]
    )
    return OfficialScheduleMapping.objects.filter(
        pk__in=known_mappings(plant, None).values("mapping_id"),
        plant_eic=Subquery(meter),
    )


def _links(
    first: date, last: date, plant: Plant | None = None
) -> dict[date, list[OfficialScheduleMapping]]:
    mappings = _known_links(plant).filter(
        Q(ends_before=None) | Q(ends_before__gt=first),
        starts_on__lte=last,
    )
    by_plant: dict[int, list[OfficialScheduleMapping]] = defaultdict(list)
    for mapping in mappings.prefetch_related("units"):
        by_plant[mapping.plant_id].append(mapping)
    days: dict[date, list[OfficialScheduleMapping]] = defaultdict(list)
    for links in by_plant.values():
        for day, link in preferred_schedule_days(links, first, last).items():
            if link.catalogue_contradicted_on is None:
                days[day].append(link)
    return days


def seed_final_plans(now: datetime) -> None:
    today = now.astimezone(TIMEZONE).date()
    links = _links(oldest_first_day(), today - DAY)
    if not links:
        return
    first = recorded_first_day()
    reconcile_subscriptions(
        now,
        contract=FINAL_CONTRACT,
        mappings=_known_links().filter(
            catalogue_contradicted_on__isnull=True,
            pk__in={mapping.pk for day_links in links.values() for mapping in day_links},
        ),
    )
    resources = {r.uevcb_eic: r for r in streams(FINAL_CONTRACT).filter(state="active")}
    resume = final_resume_at(now)
    first_plan = OfficialEdition.objects.filter(
        contract_version=CONTRACT,
        target_date=OuterRef("target_date"),
        uevcb_eic=OuterRef("resource__uevcb_eic"),
    )
    held = (
        OfficialRequest.objects.filter(
            contract_version=FINAL_CONTRACT, target_date__range=(first, today - DAY)
        )
        .exclude(status="superseded")
        .annotate(
            late_first=Q(status="succeeded", last_error="unpublished_data") & Exists(first_plan)
        )
        .order_by("resource_id", "target_date", "-pk")
        .distinct("resource_id", "target_date")
    )
    # A first observation on D+2 or later already covers the late check.
    covered = {
        (resource, day)
        for resource, day, status, at, late_first in held.values_list(
            "resource_id", "target_date", "status", "finished_at", "late_first"
        )
        if not late_first
        and (
            status != "succeeded"
            or day == today - DAY
            or cast(datetime, at).astimezone(TIMEZONE).date() >= day + 2 * DAY
        )
    }
    pending: list[OfficialRequest] = []
    for day in sorted((d for d in links if d >= first), reverse=True):
        for mapping in links[day]:
            for unit in mapping.units.all():
                resource = resources.get(unit.uevcb_eic)
                if resource is None or (resource.pk, day) in covered:
                    continue
                scope = Scope.plan(resource, day)
                pending.append(
                    OfficialRequest(
                        contract_version=FINAL_CONTRACT,
                        product="plan",
                        resource=resource,
                        target_date=day,
                        scope_key=scope.key,
                        scope_params=scope.params,
                        purpose="history",
                        available_at=resume,
                    )
                )
                covered.add((resource.pk, day))
        if len(pending) >= FINAL_PLAN_BATCH:
            break
    OfficialRequest.objects.bulk_create(pending, ignore_conflicts=True)


def _identities(first: date, last: date, eics: set[str]) -> dict[tuple[date, str], UnitIdentity]:
    # A first-plan attempt records the dated owner even when no first plan was published.
    attempts = OfficialAttempt.objects.filter(
        request__resource__uevcb_eic__in=eics,
        request__contract_version=CONTRACT,
        request__target_date__range=(first, last),
        uevcb_id__isnull=False,
    ).order_by("pk")
    return {
        (day, eic): UnitIdentity(cast(int, org), cast(int, unit), eic)
        for day, eic, org, unit in attempts.values_list(
            "request__target_date", "request__resource__uevcb_eic", "organization_id", "uevcb_id"
        )
    }


def _final_unit(unit: OfficialScheduleUnit, dated: UnitIdentity | None) -> FinalUnit:
    if dated is not None:
        return FinalUnit(dated, dated_organization=True)
    return FinalUnit(
        UnitIdentity(unit.organization_id, unit.uevcb_id, unit.uevcb_eic),
        dated_organization=False,
    )


def final_units(day: date) -> dict[str, FinalUnit]:
    return _dated_units(day, _links(day, day)[day])


def _dated_units(day: date, links: list[OfficialScheduleMapping]) -> dict[str, FinalUnit]:
    units = [u for link in links for u in link.units.all()]
    dated = _identities(day, day, {u.uevcb_eic for u in units})
    return {u.uevcb_eic: _final_unit(u, dated.get((day, u.uevcb_eic))) for u in units}


def final_batch(day: date, now: datetime) -> list[tuple[OfficialRequest, FinalUnit]]:
    # A manual recheck or concurrent seed can arrive after the backlog was deferred.
    resume = final_resume_at(now)
    if resume > now:
        OfficialRequest.objects.filter(
            contract_version=FINAL_CONTRACT, status="pending", available_at__lt=resume
        ).update(available_at=resume)
        return []
    links = (
        _links(day, day)[day]
        if recorded_first_day() <= day < now.astimezone(TIMEZONE).date()
        else []
    )
    units = _dated_units(day, links)
    pending = OfficialRequest.objects.filter(
        provider_pause_ended(now),
        contract_version=FINAL_CONTRACT,
        target_date=day,
        status="pending",
        available_at__lte=now,
    )
    pending.exclude(resource__uevcb_eic__in=units).update(status="superseded", finished_at=now)
    ready = {r.scope_params["uevcb_eic"]: r for r in pending}
    selected: set[str] = set()
    # A retry must put every unit of the plant back in one response.
    for link in links:
        group = {u.uevcb_eic for u in link.units.all()}
        if group & ready.keys() and len(selected | group) <= FINAL_PLAN_BATCH:
            selected.update(group)
    peers = selected - ready.keys()
    latest = (
        OfficialRequest.objects.filter(
            contract_version=FINAL_CONTRACT,
            target_date=day,
            resource__uevcb_eic__in=peers,
            status="succeeded",
        )
        .order_by("resource_id", "-pk")
        .distinct("resource_id")
    )
    unpublished = {
        eic
        for eic, error in latest.values_list("resource__uevcb_eic", "last_error")
        if error == "unpublished_data"
    }
    for peer in streams(FINAL_CONTRACT).filter(uevcb_eic__in=peers - unpublished, state="active"):
        request = demand(Scope.plan(peer, day), now, "history", refresh=True)
        if request.status == "pending" and request.available_at <= now:
            ready[peer.uevcb_eic] = request
    return sorted(
        ((ready[eic], units[eic]) for eic in selected & ready.keys()),
        key=lambda pair: pair[0].resource_id or 0,
    )


@dataclass(frozen=True, slots=True)
class FinalPlanHour:
    interval_start: datetime
    uevcb_eic: str
    planned_mwh: Decimal
    retrieved_at: datetime
    measurement_basis: MeasurementBasis | None


def final_plan_hours(plant: Plant, first: date, last: date) -> list[FinalPlanHour]:
    """Inclusive Istanbul days. Omit a plant-day without one complete bulk observation."""
    return _complete_hours(plant, first, last, _links(first, last, plant))


def deviation_plans(plant: Plant, first: date, last: date) -> DeviationPlans:
    links = _links(first, last, plant)
    hours = _complete_hours(plant, first, last, links)
    pooled = frozenset(day for day, (link,) in links.items() if len(link.units.all()) > 1)
    totals: dict[datetime, Decimal] = defaultdict(Decimal)
    config = plant.current_configuration
    for hour in hours:
        if config is not None and hour.measurement_basis == config.measurement_basis:
            totals[hour.interval_start] += hour.planned_mwh
    return DeviationPlans(totals or None, pooled)


def _complete_hours(
    plant: Plant, first: date, last: date, links: dict[date, list[OfficialScheduleMapping]]
) -> list[FinalPlanHour]:
    eics = {u.uevcb_eic for mappings in links.values() for m in mappings for u in m.units.all()}
    dated = _identities(first, last, eics)
    reads = (
        OfficialReceipt.objects.filter(
            attempt__permit_token__isnull=False,
            edition__uevcb_eic__in=eics,
            edition__contract_version=FINAL_CONTRACT,
            edition__target_date__range=(first, last),
        )
        .select_related("edition", "attempt")
        .exclude(edition__payload=[])
        .order_by("-pk")
    )
    calls: dict[date, dict[UUID, dict[str, OfficialReceipt]]] = defaultdict(dict)
    for read in reads:
        edition = read.edition
        token = cast(UUID, read.attempt.permit_token)
        calls[edition.target_date].setdefault(token, {})[edition.uevcb_eic] = read
    if not calls:
        return []
    confirmations = list(
        standing_basis_confirmations()
        .filter(
            mapping__plant=plant,
            starts_on__lte=last,
            knowledge__in=available_knowledge(plant, None),
        )
        .order_by("-starts_on", "-confirmed_at", "-pk")
    )
    config = plant.current_configuration
    _, capacities = plant_capacity(plant)
    result: list[FinalPlanHour] = []
    for day in sorted(links):
        (mapping,) = links[day]
        basis = next(
            (
                c.measurement_basis
                for c in confirmations
                if c.mapping_id == mapping.pk and c.starts_on <= day
            ),
            mapping.measurement_basis,
        )
        units = {
            u.uevcb_eic: _final_unit(u, dated.get((day, u.uevcb_eic))) for u in mapping.units.all()
        }
        for call in calls[day].values():
            if not units.keys() <= call.keys() or any(
                call[eic].edition.uevcb_id != target.unit.uevcb_id
                or (
                    target.dated_organization
                    and call[eic].edition.organization_id != target.unit.organization_id
                )
                for eic, target in units.items()
            ):
                continue
            by_unit = {eic: as_day(call[eic].edition).hours for eic in units}
            capacity = in_force(capacities, day)
            if any(
                implausible_energy(
                    config, capacity, sum((h.planned_mwh for h in group), Decimal(0))
                )
                for group in zip(*by_unit.values(), strict=True)
            ):
                break
            result.extend(
                FinalPlanHour(
                    h.interval_start,
                    eic,
                    h.planned_mwh,
                    call[eic].observed_at,
                    MeasurementBasis(basis) if basis else None,
                )
                for eic, hours in by_unit.items()
                for h in hours
            )
            break
    return result
