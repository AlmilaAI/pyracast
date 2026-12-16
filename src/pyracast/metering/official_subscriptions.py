from datetime import datetime

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone

from pyracast.metering.market_controls import reopen_locked_unit
from pyracast.metering.models import (
    OfficialScheduleMapping,
    OfficialScheduleUnit,
    OfficialSubscription,
)
from pyracast.metering.official_publication_models import (
    CONTRACT,
    MARKET_ZONE,
    PROVIDER,
    OfficialResource,
)
from pyracast.plants.models import Plant
from pyracast.regions.models import Region


def streams() -> QuerySet[OfficialResource]:
    return OfficialResource.objects.filter(
        provider=PROVIDER, market_zone=MARKET_ZONE, contract_version=CONTRACT
    )


def enroll_units(mappings: QuerySet[OfficialScheduleMapping], now: datetime) -> None:
    locked = list(
        mappings.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True)
    )
    units = list(
        OfficialScheduleUnit.objects.filter(mapping_id__in=locked)
        .select_related("mapping")
        .order_by("uevcb_eic", "mapping__starts_on", "pk")
    )
    if not units:
        return
    eics = sorted({unit.uevcb_eic for unit in units})
    for eic in eics:
        streams().get_or_create(uevcb_eic=eic, defaults={"opened_at": now})
    # Lock all parent rows before inserting any subscription, including reactivation.
    by_eic = {
        r.uevcb_eic: r
        for r in streams().filter(uevcb_eic__in=eics).select_for_update().order_by("pk")
    }
    for unit in units:
        resource = by_eic[unit.uevcb_eic]
        if resource.state == "stopped":
            reopen_locked_unit(resource, now)
        if (
            resource.last_identity_date is None
            or unit.mapping.starts_on > resource.last_identity_date
        ):
            resource.last_org_id = unit.organization_id
            resource.last_uevcb_id = unit.uevcb_id
            resource.last_identity_date = unit.mapping.starts_on
            resource.save()
        subscription, created = OfficialSubscription.objects.get_or_create(
            mapping_id=unit.mapping_id, resource=resource
        )
        if not created and not subscription.active:
            subscription.active = True
            subscription.deactivated_at = None
            subscription.save(update_fields=("active", "deactivated_at"))


def subscribe(mapping: OfficialScheduleMapping) -> None:
    enroll_units(OfficialScheduleMapping.objects.filter(pk=mapping.pk), timezone.now())


def verified_by_current_meter() -> Q:
    return Q(
        verified_revision__connection__enabled=True,
        verified_revision__connection__plant_id=F("plant_id"),
        verified_revision__connection__revision=F("verified_revision__revision"),
        verified_revision__connection__provider_plant_id=F("verified_revision__provider_plant_id"),
        verified_revision__connection__eic=F("plant_eic"),
        verified_revision__eic=F("plant_eic"),
    )


def _eligible() -> QuerySet[OfficialScheduleMapping]:
    return OfficialScheduleMapping.objects.filter(
        Q(source="manual") | verified_by_current_meter(),
        revoked_at__isnull=True,
        plant__region__deleted_at__isnull=True,
    )


def reconcile_subscriptions(
    now: datetime, *, region_id: int | None = None, mapping_id: int | None = None
) -> None:
    candidates = _eligible()
    if region_id is not None:
        candidates = candidates.filter(plant__region_id=region_id)
    if mapping_id is not None:
        candidates = candidates.filter(pk=mapping_id)
    subscribed = OfficialSubscription.objects.filter(
        mapping_id=OuterRef("mapping_id"),
        active=True,
        resource__state="active",
        resource__in=streams().filter(uevcb_eic=OuterRef(OuterRef("uevcb_eic"))),
    )
    missing = OfficialScheduleUnit.objects.filter(mapping__in=candidates).exclude(
        Exists(subscribed)
    )
    for region, plant in missing.values_list(
        "mapping__plant__region_id", "mapping__plant_id"
    ).distinct():
        with transaction.atomic():
            Region.objects.select_for_update().filter(pk=region).first()
            Plant.objects.select_for_update().filter(pk=plant).first()
            enroll_units(_eligible().filter(plant_id=plant), now)
