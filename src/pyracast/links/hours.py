from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps

from django.db import transaction
from django.db.models import Exists, Subquery
from django.utils import timezone

from pyracast.accounts.authorization import Member, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.links.accounts import active_grants
from pyracast.links.models import Device, HourUse, LinkedHour, SourceAccount, SourceGrant
from pyracast.plants.capacity import capacity_rows, current_capacity, in_force, local_day
from pyracast.plants.measurement_policy import LinkedPin
from pyracast.plants.measurements import Measurement, published_meter_snapshots
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    eligible_update_plant,
)

HOUR = timedelta(hours=1)
POINT: dict[str, str] = {
    MeasurementBasis.AC_GENERATION: "inverter",
    MeasurementBasis.NET_EXPORT: "grid",
}


@dataclass(frozen=True)
class Scope:
    use: HourUse
    revision: int


def latest_use(plant_id: int) -> Subquery:
    return Subquery(HourUse.objects.filter(plant_id=plant_id).order_by("-pk").values("pk")[:1])


def _grants(
    plant_id: int, tenant_id: int, configuration_id: int, cutoff: datetime, *, lock: bool
) -> list[SourceGrant]:
    readings = published_meter_snapshots(cutoff).filter(job__plant_id=plant_id)
    grants = (
        active_grants()
        .filter(
            plant_id=plant_id,
            plant__region__tenant_id=tenant_id,
            plant__current_configuration_id=configuration_id,
        )
        .order_by("pk")
    )
    if lock:
        # Match the collector's account-before-grant order, including a lost login.
        accounts = SourceAccount.objects.filter(pk__in=grants.values("account_id")).order_by("pk")
        if any(accounts.select_for_update().values_list("lost_at", flat=True)):
            return []
        grants = grants.select_for_update(of=("self",))
    return list(grants.filter(account__lost_at=None).exclude(Exists(readings)))


def _available(grant: SourceGrant, since: datetime) -> bool:
    return (
        not grant.missing
        and not grant.refusal
        and grant.denied_at is None
        and (grant.repaired_at is None or grant.repaired_at <= since)
        and grant.granted_at <= since
    )


def _inventory(grants: list[int], basis: str, start: datetime) -> tuple[list[int], str, Decimal]:
    devices = Device.objects.filter(grant_id__in=grants, point=POINT[basis], retired_at=None)
    units = list(
        devices.order_by("pk").values_list("pk", "grant_id", "serial", "rated_kw", "present_from")
    )
    counts = Counter(row[1] for row in units)
    expected = [counts[pk] for pk in grants]
    if (
        not all(expected)
        or len({row[2] for row in units}) != len(units)
        or any(not serial or (since and since > start) for _, _, serial, _, since in units)
        or (basis == MeasurementBasis.NET_EXPORT and any(n != 1 for n in expected))
    ):
        raise ValueError("Incomplete linked equipment")
    rating = Decimal(0)
    if basis == MeasurementBasis.AC_GENERATION:
        for _, _, _, kw, _ in units:
            if not kw or kw <= 0:
                raise ValueError("Missing inverter rating")
            rating += Decimal(str(kw))
    return expected, sha256(dumps(units, default=str).encode()).hexdigest(), rating


def _on_hour(at: datetime) -> bool:
    if timezone.is_naive(at):
        return False
    utc = at.astimezone(UTC)
    return utc.minute == utc.second == utc.microsecond == 0


@transaction.atomic
def record_use(
    member: Member,
    tenant_id: int,
    plant_id: int,
    *,
    basis: MeasurementBasis,
    grant_ids: tuple[int, ...],
    minutes: int,
    starts_at: datetime,
    ends_at: datetime | None = None,
    capacity_confirmed: bool = False,
) -> HourUse:
    authorize_change(member, tenant_id, role=WorkspaceRole.ADMIN)
    plant = (
        Plant.objects.filter(
            eligible_update_plant(),
            pk=plant_id,
            region__tenant_id=tenant_id,
        )
        .select_for_update(of=("self",))
        .select_related("current_configuration")
        .get()
    )
    configuration = plant.current_configuration
    if (
        configuration is None
        or basis != configuration.measurement_basis
        or minutes not in (15, 60)
        or not _on_hour(starts_at)
        or (ends_at is not None and (not _on_hour(ends_at) or ends_at <= starts_at))
    ):
        raise ValueError("Invalid linked measurement scope")
    ids = sorted(grant_ids)
    now = timezone.now()
    expected: list[int] = []
    digest = ""
    # An empty decision ends use. No older decision can become current again.
    if ids:
        grants = _grants(plant_id, tenant_id, configuration.pk, now, lock=True)
        if ids != [g.pk for g in grants] or not all(_available(g, now) for g in grants):
            raise ValueError("Unavailable linked grants")
        expected, digest, rating = _inventory(ids, basis, starts_at)
        if rating and not capacity_confirmed:
            day = local_day(now, configuration.timezone)
            row = in_force(capacity_rows(current_capacity(plant_id)), day)
            mw = row.inverter_capacity_mw if row else None
            declared_kw = Decimal(str(mw or 0)) * 1000
            if abs(rating - declared_kw) > declared_kw * Decimal("0.02"):
                raise ValueError("Confirm the inverter capacity difference")
    return HourUse.objects.create(
        plant_id=plant_id,
        tenant_id=tenant_id,
        user_id=member.user.pk,
        configuration_id=configuration.pk,
        basis=basis,
        grant_ids=ids,
        minutes=minutes,
        starts_at=starts_at,
        ends_at=ends_at,
        decided_at=now,
        expected=expected,
        inventory_sha256=digest,
        capacity_confirmed=capacity_confirmed,
    )


def current_use(
    plant_id: int, configuration_id: int, basis: str | None, cutoff: datetime, *, lock: bool = False
) -> Scope | None:
    use = HourUse.objects.filter(plant_id=plant_id).order_by("-pk").first()
    if (
        not use
        or not use.grant_ids
        or use.decided_at > cutoff
        or use.basis != basis
        or use.configuration_id != configuration_id
        or use.starts_at > cutoff
        or (use.ends_at is not None and use.ends_at <= cutoff)
    ):
        return None
    grants = _grants(plant_id, use.tenant_id, configuration_id, cutoff, lock=lock)
    if [g.pk for g in grants] != use.grant_ids or not all(
        _available(g, use.decided_at) for g in grants
    ):
        return None
    try:
        _, digest, _ = _inventory(use.grant_ids, use.basis, use.starts_at)
    except ValueError:
        return None
    if digest != use.inventory_sha256:
        return None
    return Scope(use, sum(g.hour_revision or 0 for g in grants))


def _selected(
    use: HourUse, start: datetime, end: datetime, cutoff: datetime, pin: LinkedPin | None
) -> dict[tuple[int, datetime], LinkedHour]:
    step = timedelta(minutes=use.minutes)
    rows = LinkedHour.objects.filter(
        grant_id__in=use.grant_ids,
        grant__plant_id=use.plant_id,
        minutes=use.minutes,
        basis="export" if use.basis == MeasurementBasis.NET_EXPORT else "inverter",
        start__gte=start,
        start__lte=end - step,
        available_at__lte=cutoff,
        arrived_at__lte=cutoff,
    )
    if pin is None:
        # A withdrawal must win before quality is tested, or the previous value comes back.
        rows = rows.order_by("grant_id", "start", "-revision").distinct("grant_id", "start")
    else:
        rows = rows.filter(pk__in=[pk for hour in pin.ids for pk in hour if pk is not None])
    return {(row.grant_id, row.start): row for row in rows}


def _complete(hour: LinkedHour | None, expected: int) -> bool:
    return (
        hour is not None
        and hour.quality == "complete"
        and hour.withdrawn_at is None
        and hour.mwh is not None
        and hour.reported == hour.expected == expected
    )


def read_hours(
    scope: Scope | LinkedPin,
    plant_id: int,
    basis: str | None,
    start: datetime,
    end: datetime,
    cutoff: datetime,
) -> tuple[list[Measurement], LinkedPin]:
    pin = scope if isinstance(scope, LinkedPin) else None
    if isinstance(scope, Scope):
        use = scope.use
    else:
        decision = HourUse.objects.filter(pk=scope.decision, plant_id=plant_id).first()
        if decision is None or scope.cutoff != cutoff:
            raise ValueError("Missing linked decision")
        use = decision
    if (
        use.plant_id != plant_id
        or use.basis != basis
        or use.decided_at > cutoff
        or not use.grant_ids
    ):
        raise ValueError("Invalid linked decision")
    first = max(start, use.starts_at).astimezone(UTC)
    last = min(end, cutoff, use.ends_at or end).astimezone(UTC)
    if pin is not None:
        first = pin.start
        last = first + len(pin.ids) * HOUR
    selected = _selected(use, first, last, cutoff, pin)
    slots = [
        (grant, expected, timedelta(minutes=m))
        for grant, expected in zip(use.grant_ids, use.expected, strict=True)
        for m in range(0, 60, use.minutes)
    ]
    values = []
    ids = []
    for offset in range((last - first) // HOUR):
        at = first + offset * HOUR
        parts = [selected.get((grant, at + minute)) for grant, _, minute in slots]
        ids.append(tuple(part.pk if part else None for part in parts))
        if (
            at < start
            or at + HOUR > end
            or not all(
                _complete(part, expected)
                for part, (_, expected, _) in zip(parts, slots, strict=True)
            )
        ):
            continue
        energy = sum(p.mwh for p in parts if p and p.mwh is not None)
        arrived = max(p.available_at for p in parts if p)
        values.append(Measurement(at, at + HOUR, float(energy), "valid", "linked", None, arrived))
    evidence = LinkedPin(use.pk, scope.revision, first, cutoff, tuple(ids))
    if pin is not None and evidence != pin:
        raise ValueError("Missing linked hour evidence")
    return values, evidence


def comparison_hours(
    configuration: PlantConfiguration, start: datetime | None, end: datetime, cutoff: datetime
) -> list[Measurement]:
    scope = current_use(
        configuration.plant_id, configuration.pk, configuration.measurement_basis, cutoff
    )
    if scope is None:
        return []
    return read_hours(
        scope,
        configuration.plant_id,
        configuration.measurement_basis,
        start or scope.use.starts_at,
        end,
        cutoff,
    )[0]
