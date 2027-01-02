from collections import defaultdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, TypedDict

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Case, Count, Exists, F, OuterRef, Q, QuerySet, Subquery, Value, When
from django.db.models.functions import JSONObject

from pyracast.incidents.capacity_timeline import CapacityInService, PartialOutage
from pyracast.incidents.models import PARTIAL_EFFECTS, OutageEffect, PlantIncident
from pyracast.links.accounts import active_grants
from pyracast.links.contract import Row
from pyracast.links.models import Device, SourceGrant
from pyracast.links.schedule import DAY, ZONE, Task
from pyracast.plants.capacity import capacity_rows_subquery, covering, decode_capacity_rows
from pyracast.plants.models import PlantCapacity
from pyracast.solar import sun_degrees

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class Health(TypedDict):
    stopped: bool
    last_stop: datetime | None
    partial: Row
    units: int | None
    covered: int
    missing_times: list[datetime | None]


type Monitored = WithAnnotations[SourceGrant, Health]

STATES = ("lost", "denied", "silent", "delayed", "waiting", "latest")
WAIT = timedelta(hours=2)


def _silent(grant: SourceGrant) -> bool:
    return bool(
        grant.missed_since
        and grant.last_poll_at
        and grant.last_poll_at - grant.missed_since >= WAIT
    )


def record_poll(task: Task, now: datetime) -> None:
    if task.endpoint != "live":
        return
    reporting = {d.grant_id for d in task.devices if d.point == "inverter"}
    fresh: dict[int, datetime] = {}
    for device in task.devices:
        if device.point == "inverter" and device.fresh and device.last_data_at:
            at = device.last_data_at
            fresh[device.grant_id] = max(fresh.get(device.grant_id, at), at)
    changed = []
    rearmed: set[int] = set()
    for grant in task.grants:
        if grant.pk not in reporting:
            continue
        if grant.pk in fresh:
            at = fresh[grant.pk]
            previous = grant.last_data_at or at
            grant.last_data_at = max(previous, at)
            grant.data_since = grant.data_since or at
            if at - grant.data_since >= DAY and not grant.denied_at:
                grant.permission_notice_at = None
                if previous - grant.data_since < DAY:
                    rearmed.add(grant.plant.region.tenant_id)
            grant.missed_since = None
        elif grant.last_data_at and grant.last_data_at >= task.start:
            continue
        elif not _silent(grant) and (
            not grant.missed_since
            or not grant.last_poll_at
            or now - grant.last_poll_at > timedelta(minutes=60)
        ):
            grant.missed_since = now
        grant.last_poll_at = now
        if _silent(grant):
            grant.data_since = None
        changed.append(grant)
    if rearmed:
        SourceGrant.objects.filter(
            account_id=task.grants[0].account_id,
            plant__region__tenant_id__in=rearmed,
            login_notice_at__isnull=False,
        ).update(login_notice_at=None)
    SourceGrant.objects.bulk_update(
        changed,
        [
            "last_data_at",
            "last_poll_at",
            "missed_since",
            "data_since",
            "permission_notice_at",
        ],
    )


def _state(grant: Monitored, now: datetime) -> str:
    if grant.account.lost_at:
        return "lost"
    if grant.denied_at:
        return "denied"
    if not grant.stopped:
        if _silent(grant):
            return "silent"
        region = grant.plant.region
        if grant.missing_times or (
            now - (grant.last_poll_at or grant.repaired_at or grant.granted_at) >= WAIT
            and all(
                sun_degrees(region.latitude, region.longitude, at) > 0 for at in (now - WAIT, now)
            )
        ):
            return "delayed"
    return "latest" if grant.last_data_at else "waiting"


def _covered(partial: Row, now: datetime, units: int) -> int:
    day = now.astimezone(ZONE).date()
    row = covering(decode_capacity_rows(partial["rows"]), day)
    losses = tuple(
        PartialOutage(
            now, None, frozenset(item["stations"]), item["panels"], grid_limit_mw=item["grid"]
        )
        for item in partial["losses"]
    )
    share = CapacityInService(day, row, losses).share_out
    for loss in losses:
        if loss.grid_limit_mw is not None and row.export_limit_mw:
            share = max(share, 1 - loss.grid_limit_mw / row.export_limit_mw)
    # No serial mapping exists. Allow whole units up to the recorded share, once per plant.
    return int(round(units * share, 8))


def monitored(grants: QuerySet[SourceGrant], now: datetime) -> list[Monitored]:
    records = PlantIncident.objects.filter(
        plant_id=OuterRef("plant_id"), starts_at__lte=now, cancelled_at=None
    )
    current = records.filter(Q(ends_at=None) | Q(ends_at__gt=now))
    partial = current.filter(effect__in=PARTIAL_EFFECTS)
    capacity = PlantCapacity.objects.filter(plant_id=OuterRef("plant_id")).order_by("-revision")
    losses = partial.values(
        item=JSONObject(stations="stations_out", panels="available_dc_mw", grid="grid_limit_mw")
    )
    coverage = capacity.values(
        item=JSONObject(rows=capacity_rows_subquery(OuterRef("pk")), losses=ArraySubquery(losses))
    )
    devices = Device.objects.filter(grant_id=OuterRef("pk"), retired_at=None, point="inverter")
    missing = devices.filter(
        Q(grant__repaired_at=None) | Q(polled_at__gte=F("grant__repaired_at")),
        missed_since__lte=F("polled_at") - WAIT,
    )
    stops = records.filter(effect=OutageEffect.PLANT_STOPPED, ends_at__lte=now)
    rows: list[Monitored] = list(
        grants.annotate(
            stopped=Exists(current.filter(effect=OutageEffect.PLANT_STOPPED)),
            last_stop=Subquery(stops.order_by("-ends_at").values("ends_at")[:1]),
            partial=Case(When(Exists(partial), then=Subquery(coverage[:1]))),
            units=Case(
                When(
                    Exists(partial),
                    then=Subquery(devices.values("grant_id").annotate(n=Count("*")).values("n")),
                )
            ),
            covered=Value(0),
            missing_times=ArraySubquery(
                missing.order_by(F("last_data_at").asc(nulls_first=True)).values("last_data_at")
            ),
        )
    )
    by_plant: dict[int, list[Monitored]] = defaultdict(list)
    for grant in rows:
        if grant.partial:
            by_plant[grant.plant_id].append(grant)
    for group in by_plant.values():
        first = group[0]
        first.covered = _covered(first.partial, now, sum(g.units or 0 for g in group))
        left = first.covered
        for grant in group:
            count = min(left, len(grant.missing_times))
            grant.missing_times = grant.missing_times[count:]
            left -= count
    return rows


def summaries(grants: list[Monitored], now: datetime) -> dict[int, Row]:
    grouped: dict[int, list[Monitored]] = defaultdict(list)
    for grant in grants:
        grouped[grant.account_id].append(grant)
    result = {}
    for pk, group in grouped.items():
        states = {g.pk: _state(g, now) for g in group}
        together = len({g.plant_id for g in group}) >= 3 and set(states.values()) == {"silent"}
        for grant in group:
            result[grant.pk] = {
                "account": pk,
                "state": "delayed" if together else states[grant.pk],
                "last": grant.missing_times[0]
                if grant.missing_times and states[grant.pk] == "delayed"
                else grant.last_data_at,
                "deadline": grant.account.deadline,
            }
    return result


def site_links(tenant: int, now: datetime) -> dict[int, Row]:
    grants = monitored(
        active_grants()
        .filter(plant__region__tenant_id=tenant)
        .select_related("account", "plant__region")
        .defer(
            "account__secret",
            "account__candidate",
            "account__session",
            "account__discovery",
            "account__username",
            "account__pace",
        ),
        now,
    )
    rows = summaries(grants, now)
    by_plant: dict[int, Row] = {}

    for grant in grants:
        next_row = rows[grant.pk]
        current = by_plant.get(grant.plant_id)
        if current is None or STATES.index(next_row["state"]) < STATES.index(current["state"]):
            by_plant[grant.plant_id] = next_row
    return by_plant
