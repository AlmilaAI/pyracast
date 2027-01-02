from collections import defaultdict
from datetime import datetime, timedelta

from django.db.models import Q

from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.links.accounts import active_grants
from pyracast.links.contract import Row
from pyracast.links.models import SourceGrant
from pyracast.links.schedule import Task
from pyracast.solar import sun_degrees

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
    fresh = {d.grant_id for d in task.devices if d.point == "inverter" and d.fresh}
    changed = []
    for grant in task.grants:
        if grant.pk not in reporting:
            continue
        if grant.pk in fresh:
            grant.last_data_at = now
            grant.missed_since = None
        elif not _silent(grant) and (
            not grant.missed_since
            or not grant.last_poll_at
            or now - grant.last_poll_at > timedelta(minutes=60)
        ):
            grant.missed_since = now
        grant.last_poll_at = now
        changed.append(grant)
    SourceGrant.objects.bulk_update(changed, ["last_data_at", "last_poll_at", "missed_since"])


def _state(grant: SourceGrant, now: datetime, stopped: bool) -> str:
    if grant.account.lost_at:
        return "lost"
    if grant.denied_at:
        return "denied"
    if not stopped:
        if _silent(grant):
            return "silent"
        region = grant.plant.region
        if now - (grant.last_poll_at or grant.repaired_at or grant.granted_at) >= WAIT and all(
            sun_degrees(region.latitude, region.longitude, at) > 0 for at in (now - WAIT, now)
        ):
            return "delayed"
    return "latest" if grant.last_data_at else "waiting"


def summaries(grants: list[SourceGrant], now: datetime) -> dict[int, Row]:
    stopped = set(
        PlantIncident.objects.filter(
            Q(ends_at=None) | Q(ends_at__gt=now),
            plant_id__in=[g.plant_id for g in grants],
            starts_at__lte=now,
            cancelled_at=None,
            effect=OutageEffect.PLANT_STOPPED,
        ).values_list("plant_id", flat=True)
    )
    grouped: dict[int, list[SourceGrant]] = defaultdict(list)
    for grant in grants:
        grouped[grant.account_id].append(grant)
    result = {}
    for pk, group in grouped.items():
        states = {g.pk: _state(g, now, g.plant_id in stopped) for g in group}
        together = len({g.plant_id for g in group}) >= 3 and set(states.values()) == {"silent"}
        for grant in group:
            result[grant.pk] = {
                "account": pk,
                "state": "delayed" if together else states[grant.pk],
                "last": grant.last_data_at,
                "deadline": grant.account.deadline,
            }
    return result


def site_links(tenant: int, now: datetime) -> dict[int, Row]:
    grants = list(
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
        )
    )
    rows = summaries(grants, now)
    by_plant: dict[int, Row] = {}

    for grant in grants:
        next_row = rows[grant.pk]
        current = by_plant.get(grant.plant_id)
        if current is None or STATES.index(next_row["state"]) < STATES.index(current["state"]):
            by_plant[grant.plant_id] = next_row
    return by_plant
