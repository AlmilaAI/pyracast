import json
from datetime import datetime, timedelta
from typing import cast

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


@sensitive_variables()
def stations(account: SourceAccount, now: datetime) -> dict[str, Row]:
    if not account.discard_at or account.discard_at <= now:
        return {}
    data = secret_cipher(b"link-sites").decrypt(bytes(account.discovery))
    return cast(dict[str, Row], json.loads(data))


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
        found[site.code] = {
            "name": site.name[:256] or site.code,
            "capacity_kwp": site.capacity_kwp,
            "location": {"latitude": site.latitude, "longitude": site.longitude},
        }
    account.renewing = False
    if not found:
        clear_stations(account)
        account.phase = "choose"
        account.failure = "no_plants"
        return
    account.discovery = secret_cipher(b"link-sites").encrypt(json.dumps(found).encode())
    account.discard_at = account.discard_at or now + timedelta(days=1)
    account.page += 1
    account.failure = ""
    if page >= count:
        account.phase = "choose"
        account.revision += 1
