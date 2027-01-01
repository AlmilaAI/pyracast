from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import cast

from django.db.models import Q

from pyracast.epias import FINAL_PLAN_BATCH, TIMEZONE
from pyracast.metering.market_priority import provider_pause_ended
from pyracast.metering.models import (
    OfficialAttempt,
    OfficialReceipt,
    OfficialRequest,
    OfficialScheduleMapping,
)
from pyracast.metering.official_acquisition import Scope, demand
from pyracast.metering.official_evidence import UnitIdentity, as_day
from pyracast.metering.official_publication_models import CONTRACT, FINAL_CONTRACT
from pyracast.metering.official_schedule_knowledge import standing_basis_confirmations
from pyracast.metering.official_schedule_policy import DAY
from pyracast.metering.official_schedule_precedence import preferred_schedule_days
from pyracast.metering.official_subscriptions import (
    eligible_collection_mappings,
    production_plant_code_expression,
    reconcile_subscriptions,
    streams,
)
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.past_start import oldest_first_day, recorded_first_day


def _links(
    first: date, last: date, plant: Plant | None = None
) -> dict[date, list[OfficialScheduleMapping]]:
    mappings = eligible_collection_mappings().filter(
        Q(ends_before=None) | Q(ends_before__gt=first),
        starts_on__lte=last,
    )
    if plant is not None:
        mappings = mappings.filter(plant=plant, plant_eic=production_plant_code_expression("plant"))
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
    reconcile_subscriptions(now, contract=FINAL_CONTRACT)
    resources = {r.uevcb_eic: r for r in streams(FINAL_CONTRACT).filter(state="active")}
    held = (
        OfficialRequest.objects.filter(
            contract_version=FINAL_CONTRACT, target_date__range=(first, today - DAY)
        )
        .exclude(status="superseded")
        .order_by("resource_id", "target_date", "-pk")
        .distinct("resource_id", "target_date")
    )
    # A first observation on D+2 or later already covers the late check.
    covered = {
        (resource, day)
        for resource, day, status, at in held.values_list(
            "resource_id", "target_date", "status", "finished_at"
        )
        if status != "succeeded"
        or day == today - DAY
        or cast(datetime, at).astimezone(TIMEZONE).date() >= day + 2 * DAY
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
                        available_at=now,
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


def final_units(day: date) -> dict[str, UnitIdentity]:
    return _dated_units(day, _links(day, day)[day])


def _dated_units(day: date, links: list[OfficialScheduleMapping]) -> dict[str, UnitIdentity]:
    units = {
        u.uevcb_eic: UnitIdentity(u.organization_id, u.uevcb_id, u.uevcb_eic)
        for link in links
        for u in link.units.all()
    }
    for (_, eic), identity in _identities(day, day, set(units)).items():
        units[eic] = identity
    return units


def final_batch(day: date, now: datetime) -> list[tuple[OfficialRequest, UnitIdentity]]:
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
    for peer in streams(FINAL_CONTRACT).filter(
        uevcb_eic__in=selected - ready.keys(), state="active"
    ):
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
    links = _links(first, last, plant)
    eics = {u.uevcb_eic for mappings in links.values() for m in mappings for u in m.units.all()}
    dated = _identities(first, last, eics)
    reads = (
        OfficialReceipt.objects.filter(
            edition__uevcb_eic__in=eics,
            edition__contract_version=FINAL_CONTRACT,
            edition__target_date__range=(first, last),
        )
        .select_related("edition", "attempt")
        .order_by("edition__scope_key", "-pk")
        .distinct("edition__scope_key")
    )
    latest = {(r.edition.target_date, r.edition.uevcb_eic): r for r in reads}
    confirmations = list(
        standing_basis_confirmations()
        .filter(mapping__plant=plant, starts_on__lte=last)
        .order_by("-starts_on", "-confirmed_at", "-pk")
    )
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
        hours: list[FinalPlanHour] = []
        tokens = set()
        for unit in mapping.units.all():
            key = day, unit.uevcb_eic
            if (read := latest.get(key)) is None:
                break
            edition = read.edition
            identity = dated.get(
                key, UnitIdentity(unit.organization_id, unit.uevcb_id, unit.uevcb_eic)
            )
            if (edition.organization_id, edition.uevcb_id) != (
                identity.organization_id,
                identity.uevcb_id,
            ):
                break
            tokens.add(read.attempt.permit_token)
            hours.extend(
                FinalPlanHour(
                    h.interval_start,
                    unit.uevcb_eic,
                    h.planned_mwh,
                    read.observed_at,
                    MeasurementBasis(basis) if basis else None,
                )
                for h in as_day(edition).hours
            )
        else:
            if len(tokens) == 1:
                result.extend(hours)
    return result
