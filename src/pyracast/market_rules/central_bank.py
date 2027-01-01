import re
import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml.ElementTree import fromstring

from pyracast.outbound import TIMEOUT, UnboundedResponseError, read_bounded

# A bulletin has 9 KB.
_MOST_BYTES = 64 * 1024
_NUMBER = re.compile(r"[0-9]{4}/[0-9]{1,3}")
_RATE = re.compile(r"[1-9][0-9]{0,3}\.[0-9]{1,6}")


class BulletinError(Exception):
    """The bank's answer does not say what the rate of the day was. The text is a fixed reason."""


@dataclass(frozen=True, slots=True)
class Bulletin:
    number: str
    # TL for one US dollar; not the selling or the banknote rate.
    buying: Decimal


def bank_client() -> httpx.Client:
    return httpx.Client(
        base_url="https://www.tcmb.gov.tr/kurlar/",
        timeout=TIMEOUT,
        follow_redirects=False,
        trust_env=False,
    )


def read_bulletin(bank: httpx.Client, day: date) -> Bulletin | None:
    """The bulletin of a day that is over; None where the bank has none, as on a holiday."""
    started = time.monotonic()
    try:
        with bank.stream("GET", f"{day:%Y%m}/{day:%d%m%Y}.xml") as answer:
            if answer.status_code == httpx.codes.NOT_FOUND:
                return None
            if answer.status_code != httpx.codes.OK:
                raise BulletinError(f"status_{answer.status_code}")
            body = read_bounded(answer, started, limit=_MOST_BYTES)
    except (httpx.HTTPError, UnboundedResponseError) as error:
        raise BulletinError(type(error).__name__) from None
    return parse_bulletin(body, day)


def parse_bulletin(body: bytes, day: date) -> Bulletin:
    try:
        root = fromstring(body, forbid_dtd=True)
    except ParseError, LookupError, ValueError:
        # Also an entity, and an encoding that is not known or cannot be read.
        raise BulletinError("not_xml") from None
    number = root.get("Bulten_No", "")
    if root.get("Tarih") != f"{day:%d.%m.%Y}" or not _NUMBER.fullmatch(number):
        raise BulletinError("another_bulletin")
    units, rates = (
        [found.text or "" for found in root.findall(f"Currency[@Kod='USD']/{name}")]
        for name in ("Unit", "ForexBuying")
    )
    if units != ["1"] or len(rates) != 1 or not _RATE.fullmatch(rates[0]):
        raise BulletinError("no_dollar_rate")
    return Bulletin(number, Decimal(rates[0]))
