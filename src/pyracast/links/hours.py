from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps

from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from pyracast.accounts.authorization import Member, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.links.accounts import active_grants
from pyracast.links.models import Device, HourUse, LinkedHour, SourceGrant
from pyracast.plants.capacity import (
    capacity_rows,
    capacity_rows_subquery,
    current_capacity,
    in_force,
    local_day,
)
from pyracast.plants.measurement_policy import LinkedPin
from pyracast.plants.measurements import Measurement, published_meter_snapshots
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    eligible_update_plant,
)
from pyracast.plants.reading_checks import day_conditions

HOUR = timedelta(hours=1)
POINT: dict[str, str] = {
    MeasurementBasis.AC_GENERATION: "inverter",
    MeasurementBasis.NET_EXPORT: "grid",
}


@dataclass(frozen=True)
class Scope:
    periods: tuple[HourUse, ...]
    pin: LinkedPin


def latest_use(plant_id: int) -> Subquery:
    return Subquery(HourUse.objects.filter(plant_id=plant_id).order_by("-pk").values("pk")[:1])


def _grants(plant_id: int) -> list[SourceGrant]:
    # Settings and mail can already hold the account while waiting for the workspace.
    return list(
        active_grants()
        .filter(plant_id=plant_id)
        .select_related("account")
        .only("account__lost_at", "missing", "refusal", "denied_at", "progress")
        .select_for_update(of=("self",))
        .order_by("pk")
    )


def _available(grant: SourceGrant) -> bool:
    return not (grant.missing or grant.refusal or grant.denied_at or grant.account.lost_at)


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
    rating = Decimal(0)
    capacity = current_capacity(plant_id)
    if ids:
        grants = _grants(plant_id)
        if (
            ids != [g.pk for g in grants]
            or not all(_available(g) for g in grants)
            or published_meter_snapshots(now).filter(job__plant_id=plant_id).exists()
        ):
            raise ValueError("Unavailable linked grants")
        expected, digest, rating = _inventory(ids, basis, starts_at)
        if rating and not capacity_confirmed:
            day = local_day(now, configuration.timezone)
            row = in_force(capacity_rows(capacity), day)
            mw = row.inverter_capacity_mw if row else None
            declared_kw = Decimal(str(mw or 0)) * 1000
            if abs(rating - declared_kw) > declared_kw * Decimal("0.02"):
                raise ValueError("Confirm the inverter capacity difference")
        _take_changes(grants)
    return HourUse.objects.create(
        plant_id=plant_id,
        capacity_id=capacity.pk,
        confirmed_kw=float(rating),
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


def _changed_at(grant: SourceGrant, key: str) -> datetime | None:
    value = grant.progress.get(key)
    return datetime.fromisoformat(value) if value else None


def _take_changes(grants: list[SourceGrant]) -> datetime | None:
    changes = []
    for grant in grants:
        if at := _changed_at(grant, "equipment_changed_at"):
            changes.append(at)
            del grant.progress["equipment_changed_at"]
            grant.save(update_fields=["progress"])
    return min(changes, default=None)


def advance_equipment(now: datetime, limit: int) -> None:
    pending = active_grants().filter(
        progress__has_key="equipment_changed_at",
        plant_id__in=HourUse.objects.values("plant_id"),
    )
    for pk in pending.order_by("plant_id").values_list("plant_id", flat=True).distinct()[:limit]:
        _advance_plant(pk, now)


@transaction.atomic
def _advance_plant(plant_id: int, now: datetime) -> None:
    plant = Plant.objects.select_for_update(skip_locked=True).filter(pk=plant_id).first()
    if not plant:
        return
    grants = _grants(plant_id)
    changed = _take_changes(grants)
    if not changed:
        return
    use = HourUse.objects.filter(plant_id=plant_id).order_by("-pk").first()
    if (
        not use
        or use.needs_confirmation
        or use.grant_ids != [g.pk for g in grants]
        or (use.ends_at and changed >= use.ends_at)
    ):
        return
    start = max(use.starts_at, changed)
    try:
        expected, digest, rating = _inventory(use.grant_ids, use.basis, start)
    except ValueError:
        expected, digest, rating = use.expected, "", Decimal(0)
    if digest == use.inventory_sha256:
        return
    # Compare every replacement with the last administrator-confirmed fleet to avoid drift.
    confirmed = Decimal(str(use.confirmed_kw))
    HourUse.objects.create(
        plant_id=plant_id,
        tenant_id=use.tenant_id,
        configuration_id=use.configuration_id,
        capacity_id=use.capacity_id,
        basis=use.basis,
        minutes=use.minutes,
        grant_ids=use.grant_ids,
        expected=expected,
        inventory_sha256=digest,
        decided_at=now,
        starts_at=start,
        ends_at=use.ends_at,
        confirmed_kw=use.confirmed_kw,
        capacity_confirmed=use.capacity_confirmed,
        needs_confirmation=not digest or abs(rating - confirmed) > confirmed * Decimal("0.02"),
    )


def _stop(use: HourUse, grants: list[SourceGrant]) -> datetime | None:
    stops: list[datetime] = []
    for grant in grants:
        if grant.pk in use.grant_ids:
            stops.extend(
                at
                for at in (
                    grant.revoked_at,
                    grant.denied_at,
                    grant.account.lost_at,
                    _changed_at(grant, "equipment_changed_at"),
                    _changed_at(grant, "station_missing_at"),
                )
                if at is not None
            )
        elif grant.granted_at > use.decided_at:
            # After a station joins, the old set no longer represents the whole plant.
            stops.append(grant.granted_at)
    return min(stops, default=None)


def current_use(
    plant_id: int, basis: str | None, cutoff: datetime, *, lock: bool = False
) -> Scope | None:
    periods = tuple(
        HourUse.objects.filter(
            plant_id=plant_id, basis=basis, decided_at__lte=cutoff, starts_at__lte=cutoff
        ).order_by("-pk")
    )
    ids = {pk for use in periods for pk in use.grant_ids}
    if not ids:
        return None
    grants = (
        SourceGrant.objects.filter(plant_id=plant_id)
        .select_related("account")
        .only(
            "account__lost_at", "hour_revision", "progress", "revoked_at", "granted_at", "denied_at"
        )
        .order_by("pk")
    )
    if lock:
        grants = grants.select_for_update(of=("self",))
    held = list(grants)
    revisions = tuple((g.pk, g.hour_revision or 0) for g in held if g.pk in ids)
    if len(revisions) != len(ids):
        raise ValueError("Missing linked grant")
    stops = tuple((use.pk, at) for use in periods if (at := _stop(use, held)))
    pin = LinkedPin(tuple(use.pk for use in periods), cutoff, revisions, stops)
    return Scope(periods, pin)


def _complete(hour: LinkedHour | None, expected: int) -> bool:
    return (
        hour is not None
        and hour.quality == "complete"
        and hour.withdrawn_at is None
        and hour.mwh is not None
        and hour.reported == hour.expected == expected
    )


def _selected(
    plant_id: int,
    basis: str | None,
    pin: LinkedPin,
    start: datetime,
    end: datetime,
    *,
    replay: bool,
) -> dict[tuple[int, datetime, int], LinkedHour]:
    visible = Q(pk__in=[])
    for grant, revision in pin.grants:
        visible |= Q(grant_id=grant, grant_revision__lte=revision)
    rows = LinkedHour.objects.filter(visible, grant__plant_id=plant_id)
    # Each committed grant sequence is contiguous. This also detects a lost withdrawal.
    if replay and rows.count() != sum(revision for _, revision in pin.grants):
        raise ValueError("Missing linked hour evidence")
    rows = (
        rows.filter(
            basis="export" if basis == MeasurementBasis.NET_EXPORT else "inverter",
            start__gte=start,
            start__lt=end,
            available_at__lte=pin.cutoff,
            arrived_at__lte=pin.cutoff,
        )
        .order_by("grant_id", "start", "minutes", "-revision")
        .distinct("grant_id", "start", "minutes")
    )
    return {(r.grant_id, r.start, r.minutes): r for r in rows}


def _possible(use: HourUse, values: list[Measurement]) -> list[Measurement]:
    if not values:
        return []
    config = PlantConfiguration.objects.get(plant_id=use.plant_id, pk=use.configuration_id)
    capacity = PlantCapacity.objects.annotate(
        snapshot_rows=capacity_rows_subquery(OuterRef("pk"))
    ).get(plant_id=use.plant_id, pk=use.capacity_id)
    rows = capacity_rows(capacity)
    days = [local_day(v.starts_at, config.timezone) for v in values]
    conditions = day_conditions(
        config,
        {day: row for day in set(days) if (row := in_force(rows, day)) is not None},
        config.timezone,
        config.latitude,
        config.longitude,
    )
    return [
        v
        for day, v in zip(days, values, strict=True)
        if (limits := conditions.get(day))
        and v.energy_mwh <= limits.maximum_mw
        and (not v.energy_mwh or not limits.solar_only or not limits.is_dark(v))
    ]


def read_hours(
    scope: Scope | LinkedPin,
    plant_id: int,
    basis: str | None,
    start: datetime,
    end: datetime,
    cutoff: datetime,
) -> tuple[list[Measurement], LinkedPin]:
    if isinstance(scope, Scope):
        periods, pin = scope.periods, scope.pin
    else:
        pin = scope
        periods = tuple(
            HourUse.objects.filter(
                pk__in=pin.decisions, plant_id=plant_id, basis=basis, decided_at__lte=cutoff
            ).order_by("-pk")
        )
        if (
            pin.cutoff != cutoff
            or tuple(p.pk for p in periods) != pin.decisions
            or {pk for p in periods for pk in p.grant_ids} != {pk for pk, _ in pin.grants}
        ):
            raise ValueError("Missing linked decision")
    first = max(start, min(p.starts_at for p in periods)).astimezone(UTC)
    first = first.replace(minute=0, second=0, microsecond=0)
    last = min(end, cutoff).astimezone(UTC)
    selected = _selected(plant_id, basis, pin, first, last, replay=isinstance(scope, LinkedPin))
    values = []
    stops = dict(pin.stops)
    # Each complete hour must have a first part. A later stop or gap masks earlier decisions.
    candidates = {
        hour for _, hour, _ in selected if _on_hour(hour) and start <= hour and hour + HOUR <= last
    }
    for use in periods:
        covered = {
            h
            for h in candidates
            if use.starts_at < h + HOUR and (not use.ends_at or h < use.ends_at)
        }
        candidates -= covered
        if not covered or not use.grant_ids or use.needs_confirmation:
            continue
        slots = [
            (grant, expected, timedelta(minutes=m))
            for grant, expected in zip(use.grant_ids, use.expected, strict=True)
            for m in range(0, 60, use.minutes)
        ]
        chosen = []
        until = stops.get(use.pk, last)
        for hour in covered:
            if hour < use.starts_at or hour + HOUR > until:
                continue
            parts = [
                selected.get((grant, hour + minute, use.minutes)) for grant, _, minute in slots
            ]
            if not all(_complete(p, n) for p, (_, n, _) in zip(parts, slots, strict=True)):
                continue
            energy = sum(p.mwh for p in parts if p and p.mwh is not None)
            arrived = max(p.available_at for p in parts if p)
            chosen.append(
                Measurement(hour, hour + HOUR, float(energy), "valid", "linked", None, arrived)
            )
        values.extend(_possible(use, chosen))
    return sorted(values, key=lambda v: v.starts_at), pin


def comparison_hours(
    configuration: PlantConfiguration, start: datetime | None, end: datetime, cutoff: datetime
) -> list[Measurement]:
    plant_id, basis = configuration.plant_id, configuration.measurement_basis
    scope = current_use(plant_id, basis, cutoff)
    if scope is None:
        return []
    first = start or min(p.starts_at for p in scope.periods)
    return read_hours(scope, plant_id, basis, first, end, cutoff)[0]
