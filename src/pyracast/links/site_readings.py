from collections import defaultdict
from datetime import datetime
from typing import TYPE_CHECKING, cast

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Case, Exists, F, OuterRef, Q, When
from django.db.models.functions import JSONObject

from pyracast.links.accounts import active_grants
from pyracast.links.contract import Row
from pyracast.links.inverters import STEP, Unit, snapshot, with_samples
from pyracast.links.models import Device, SourceGrant
from pyracast.links.overview import STATES, WAIT, Health, Monitored, monitored, summaries

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class SiteHealth(Health):
    peers: list[Row] | None


type SiteGrant = WithAnnotations[SourceGrant, SiteHealth]


def _peers(plants: list[int], now: datetime) -> Case:
    # Account-wide silence spans pages. Only bring back peers for a candidate on this page.
    fleet = Device.objects.filter(
        grant__plant_id=OuterRef("plant_id"),
        grant__revoked_at=None,
        point="inverter",
        retired_at=None,
    )
    candidates = fleet.filter(
        Q(fresh=True, latest__power_kw=0, last_data_at__gte=now - 3 * STEP)
        | Q(missed_since__lte=F("polled_at") - WAIT)
    )
    peers = Device.objects.filter(grant_id=OuterRef("pk"), point="inverter", retired_at=None)
    fields = JSONObject(
        id="id",
        serial="serial",
        rated_kw="rated_kw",
        polled_at="polled_at",
        last_data_at="last_data_at",
        missed_since="missed_since",
        fresh="fresh",
        power_kw="latest__power_kw",
        powers="powers",
        connected="connected",
    )
    rows = with_samples(peers, now).values(reading=fields)
    return Case(When(Exists(candidates), plant_id__in=plants, then=ArraySubquery(rows)))


def _site_grants(tenant: int, plants: list[int], now: datetime) -> list[Monitored]:
    grants = (
        active_grants()
        .filter(plant__region__tenant_id=tenant)
        .select_related("account", "plant__region")
        .only(
            "granted_at",
            "last_data_at",
            "last_poll_at",
            "denied_at",
            "repaired_at",
            "missed_since",
            "account__lost_at",
            "account__deadline",
            "plant__region__latitude",
            "plant__region__longitude",
        )
    )
    return monitored(grants.annotate(peers=_peers(plants, now)), now)


def _exceptions(grants: list[Monitored], now: datetime) -> Row:
    devices = []
    for grant in grants:
        for row in cast("SiteGrant", grant).peers or []:
            for key in ("polled_at", "last_data_at", "missed_since"):
                if row[key]:
                    row[key] = datetime.fromisoformat(row[key])
            powers, connected = row.pop("powers"), row.pop("connected")
            device = cast(
                "Unit", Device(grant_id=grant.pk, latest={"power_kw": row.pop("power_kw")}, **row)
            )
            device.powers = powers
            device.connected = connected
            devices.append(device)
    if not devices:
        return {}
    readings = snapshot(devices, {g.pk: g for g in grants}, now)
    counts: Row = {}
    for kind, ids in (("idle", readings.idle), ("missing", readings.missing)):
        if ids:
            counts[kind] = len(ids)
            dates = [d.last_data_at for d in devices if d.pk in ids and d.last_data_at]
            counts[kind + "_last"] = min(dates, default=None)
    if counts and any(grant.covered for grant in grants):
        counts["excess"] = True
    return counts


def site_links(tenant: int, plants: list[int], now: datetime) -> dict[int, Row]:
    grants = _site_grants(tenant, plants, now)
    rows = summaries(grants, now)
    groups: dict[int, list[Monitored]] = defaultdict(list)
    for grant in grants:
        groups[grant.plant_id].append(grant)
    result = {}
    for plant, group in groups.items():
        primary = min((rows[g.pk] for g in group), key=lambda row: STATES.index(row["state"]))
        if primary["state"] not in {"lost", "denied", "silent"}:
            primary.update(_exceptions(group, now))
        result[plant] = primary
    return result
