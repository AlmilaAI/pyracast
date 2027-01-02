from collections import defaultdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Case, Count, Exists, F, FloatField, OuterRef, Q, When
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce, JSONObject, NullIf

from pyracast.links.accounts import active_grants
from pyracast.links.contract import Row
from pyracast.links.inverters import RATED_SHARE, UNRATED_KW, Series, quarter_start, snapshot
from pyracast.links.models import Device, DeviceDay, SourceGrant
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
        Q(fresh=True, latest__power_kw=0) | Q(missed_since__lte=F("polled_at") - WAIT),
        polled_at__gte=now - timedelta(hours=1),
    )
    # The continuity check runs only for simultaneous polls. Count only readings
    # guaranteed to share their poll quarter when deciding to omit history.
    start = quarter_start(now)
    strong = (
        Q(
            fresh=True,
            grant__denied_at=None,
            grant__account__lost_at=None,
            polled_at__gte=now - timedelta(hours=1),
            kw__gte=Coalesce(NullIf(F("rated_kw"), 0.0) * RATED_SHARE, UNRATED_KW),
        )
        & (Q(last_data_at=F("polled_at")) | Q(last_data_at__gte=start))
        & (Q(grant__repaired_at=None) | Q(polled_at__gte=F("grant__repaired_at")))
    )
    clear = (
        fleet.alias(kw=Cast(KT("latest__power_kw"), FloatField()))
        .values("grant__plant_id")
        .annotate(strong=Count("pk", filter=strong), total=Count("pk"))
        .filter(strong__gte=(F("total") - 1) * 2.0 / 3)
    )

    history = DeviceDay.objects.filter(
        device_id=OuterRef("pk"), day=now.date(), step=15, quantity__in=("power_kw", "fresh")
    ).values(pair=JSONObject(key="quantity", slots="values"))
    peers = Device.objects.filter(grant_id=OuterRef("pk"), point="inverter", retired_at=None)
    fields = dict(
        id="id",
        serial="serial",
        rated_kw="rated_kw",
        polled_at="polled_at",
        last_data_at="last_data_at",
        missed_since="missed_since",
        fresh="fresh",
        power_kw="latest__power_kw",
    )
    current = peers.values(reading=JSONObject(**fields))
    full = peers.values(reading=JSONObject(**fields, history=ArraySubquery(history)))
    return Case(
        When(
            Exists(candidates),
            plant_id__in=plants,
            then=Case(
                When(Exists(clear), then=ArraySubquery(current)),
                default=ArraySubquery(full),
            ),
        )
    )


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
    series: Series = {}
    for grant in grants:
        for row in cast("SiteGrant", grant).peers or []:
            for pair in row.pop("history", []):
                series[row["id"], pair["key"]] = pair["slots"]
            for key in ("polled_at", "last_data_at", "missed_since"):
                if row[key]:
                    row[key] = datetime.fromisoformat(row[key])
            devices.append(
                Device(grant_id=grant.pk, latest={"power_kw": row.pop("power_kw")}, **row)
            )
    if not devices:
        return {}
    readings = snapshot(devices, {g.pk: g for g in grants}, now, series)
    counts: Row = {}
    for kind, ids in (("idle", readings.idle), ("missing", readings.missing)):
        if ids:
            counts[kind] = len(ids)
            dates = [d.last_data_at for d in devices if d.pk in ids and d.last_data_at]
            counts[kind + "_last"] = min(dates, default=None)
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
