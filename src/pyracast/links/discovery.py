import json
from datetime import datetime, timedelta
from typing import cast

from django.conf import settings
from django.db.models import F
from django.views.decorators.debug import sensitive_variables

from pyracast.encryption import secret_cipher
from pyracast.links.contract import RefusalError, Row, Site
from pyracast.links.models import SourceAccount


def clear_stations(account: SourceAccount) -> None:
    account.discovery = b""
    account.discard_at = None
    account.page = 1


def expire_stations(now: datetime, limit: int | None = None) -> int:
    expired = SourceAccount.objects.filter(discard_at__lte=now)
    if limit is not None:
        expired = expired.filter(pk__in=expired.order_by("discard_at").values("pk")[:limit])
    return expired.update(discovery=b"", discard_at=None, page=1, revision=F("revision") + 1)


_next_check: dict[str, datetime] = {}


def expire_disabled_stations(now: datetime, limit: int) -> int:
    # While enabled the collector dispatcher expires lists. While off no new list
    # can arrive, so sleep until the first remaining deadline or check again tomorrow.
    if settings.PYRACAST_PLANT_LINKS:
        _next_check.clear()
        return 0
    if now < _next_check.get("stations", now):
        return 0
    count = expire_stations(now, limit)
    _next_check["stations"] = (
        SourceAccount.objects.filter(discard_at__isnull=False)
        .order_by("discard_at")
        .values_list("discard_at", flat=True)
        .first()
    ) or now + timedelta(days=1)
    return count


@sensitive_variables()
def stations(account: SourceAccount, now: datetime) -> dict[str, Row]:
    if not account.discard_at or account.discard_at <= now:
        return {}
    data = secret_cipher(b"link-sites").decrypt(bytes(account.discovery))
    return cast(dict[str, Row], json.loads(data))


# Maker identifiers exclude @. The marker lives only inside an unfinished encrypted list.
_LOCATION = "@location"


def request_location(account: SourceAccount, code: str, now: datetime) -> None:
    clear_stations(account)
    account.discovery = secret_cipher(b"link-sites").encrypt(
        json.dumps({_LOCATION: {"code": code}}).encode()
    )
    account.discard_at = now + timedelta(days=1)
    account.phase = "checking"


@sensitive_variables()
def append_page(
    account: SourceAccount, page: int, answer: tuple[list[Site], int], now: datetime
) -> None:
    rows, count = answer
    if page != account.page or (page > 1 and (not account.discard_at or account.discard_at <= now)):
        clear_stations(account)
        return
    found = stations(account, now)
    if count < 0 or (count and count < page) or len(rows) > 100 or (page < count and not rows):
        raise RefusalError("schema")
    for site in rows:
        if site.code in found or "\x00" in site.name:
            raise RefusalError("schema")
        found[site.code] = {"name": site.name[:256] or site.code, "capacity_kwp": site.capacity_kwp}
        if site.code == found.get(_LOCATION, {}).get("code"):
            found[site.code]["location"] = {"latitude": site.latitude, "longitude": site.longitude}
    if page >= count:
        found.pop(_LOCATION, None)
    account.discovery = secret_cipher(b"link-sites").encrypt(json.dumps(found).encode())
    account.discard_at = account.discard_at or now + timedelta(days=1)
    account.page += 1
    account.failure = ""
    account.renewing = False
    if page >= count:
        account.phase = "choose"
        account.revision += 1
