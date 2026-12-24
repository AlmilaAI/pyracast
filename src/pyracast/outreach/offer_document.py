"""One offer as its reader sees it. The mail, the PDF and the stored record take every value and
every shown amount and date from here."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.utils import translation
from django.utils.formats import date_format

# The general rate on the day of the offer; the invoice uses the rate of its own day.
VAT_RATE = Decimal(20)
CENT = Decimal("0.01")
_SUBJECT_NAME = 70


def total_with_vat(net: Decimal, rate: Decimal) -> Decimal:
    return net + (net * rate / 100).quantize(CENT, ROUND_HALF_UP)


def lira(amount: Decimal) -> str:
    """84.000 TL; the kuruş are shown only when there are any."""
    whole, _, cents = f"{amount:,.2f}".partition(".")
    return f"{whole.replace(',', '.')}{f',{cents}' if cents != '00' else ''} TL"


def day(value: date, *, year: bool = True) -> str:
    with translation.override("tr"):
        return date_format(value, "j F Y" if year else "j F")


@dataclass(frozen=True)
class Seller:
    name: str
    phone: str
    mailbox: str
    registration: str = ""


@dataclass(frozen=True)
class OfferDocument:
    number: str
    issued_on: date
    seller: Seller
    legal_name: str
    plant_name: str
    net_price: Decimal
    vat_rate: Decimal
    total_price: Decimal
    starts_on: date
    ends_on: date
    valid_until: date
    terms_version: str
    # Only then do the mail and the PDF speak of the plant's KGÜP.
    reads_plan: bool

    @property
    def calendar_year(self) -> bool:
        return self.starts_on == date(self.starts_on.year, 1, 1) and self.ends_on == date(
            self.starts_on.year, 12, 31
        )

    @property
    def years(self) -> str:
        first, last = self.starts_on.year, self.ends_on.year
        return str(first) if first == last else f"{first}-{last}"

    @property
    def subject(self) -> str:
        name = self.plant_name
        plant = name if len(name) <= _SUBJECT_NAME else f"{name[: _SUBJECT_NAME - 1]}…"
        return f"{plant} için {self.years} tahmin hizmeti teklifi"

    @property
    def file_name(self) -> str:
        return f"Pyracast-Teklif-{self.number}.pdf"

    @property
    def net(self) -> str:
        return lira(self.net_price)

    @property
    def total(self) -> str:
        return lira(self.total_price)

    @property
    def vat(self) -> str:
        return f"%{self.vat_rate.normalize():f}".replace(".", ",")

    @property
    def fee(self) -> str:
        return "yıllık bedel" if self.calendar_year else "dönem bedeli"  # noqa: RUF001 -- Turkish copy.

    @property
    def year_or_period(self) -> str:
        return "yıl" if self.calendar_year else "dönem"  # noqa: RUF001 -- Turkish copy.

    @property
    def start(self) -> str:
        return day(self.starts_on)

    @property
    def price_label(self) -> str:
        return "Yıllık" if self.calendar_year else "Dönem bedeli"  # noqa: RUF001 -- Turkish copy.

    @property
    def period(self) -> str:
        same_year = self.starts_on.year == self.ends_on.year
        return f"{day(self.starts_on, year=not same_year)} – {day(self.ends_on)}"  # noqa: RUF001 -- Turkish copy.

    @property
    def valid(self) -> str:
        return day(self.valid_until)
