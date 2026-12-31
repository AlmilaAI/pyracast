"""One offer as its reader sees it. The mail, the PDF and the stored record take every value and
every shown amount and date from here."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import quote, urlencode

from django.utils import translation
from django.utils.formats import date_format

# The general rate on the day of the offer; the invoice uses the rate of its own day.
VAT_RATE = Decimal(20)
CENT = Decimal("0.01")
_SUBJECT_NAME = 70
# Name and role stay empty: whoever is not authorised should stop there.
_READY_EMAIL = """\
{acceptance}. Şirketi temsile yetkiliyim.
Ad soyad:
Görev:
Fatura unvanı ve adresi:
Vergi dairesi ve numarası:
Faturada yazacak sipariş numarası (varsa):
Ödeme gününüz (belliyse):
"""  # noqa: RUF001 -- Turkish copy.


def total_with_vat(net: Decimal, rate: Decimal) -> Decimal:
    return net + (net * rate / 100).quantize(CENT, ROUND_HALF_UP)


def lira(amount: Decimal) -> str:
    """84.000 TL; the kuruş are shown only when there are any."""
    whole, _, cents = f"{amount:,.2f}".partition(".")
    return f"{whole.replace(',', '.')}{f',{cents}' if cents != '00' else ''} TL"


def day(value: date, *, year: bool = True, weekday: bool = False) -> str:
    form = f"j F{' Y' if year else ''}{' l' if weekday else ''}"
    with translation.override("tr"):
        return date_format(value, form)


@dataclass(frozen=True)
class Seller:
    name: str
    phone: str
    mailbox: str
    registration: str = ""
    # Only a draft is drawn, so a sent offer keeps these in its PDF alone.
    address: str = ""
    trade_name: str = ""

    @property
    def party(self) -> str:
        """Whom the offer binds."""
        return self.trade_name or self.name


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
    # Only then does the PDF speak of the plant's KGÜP.
    reads_plan: bool
    # The number of the offer whose place this one takes.
    replaces: str = ""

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

    @property
    def last_day(self) -> str:
        return day(self.valid_until, weekday=True)

    @property
    def acceptance(self) -> str:
        return (
            f"{self.number} sayılı teklifi ve sorumluluk sınırı dâhil "  # noqa: RUF001 -- Turkish copy.
            "hizmet koşullarını kabul ediyoruz"  # noqa: RUF001 -- Turkish copy.
        )

    @property
    def ready_email(self) -> str:
        """The link that opens the acceptance, written but for its empty fields."""
        body = _READY_EMAIL.format(acceptance=self.acceptance).replace("\n", "\r\n")
        fields = {"subject": f"{self.number} sayılı teklifin kabulü", "body": body}  # noqa: RUF001 -- Turkish copy.
        return f"mailto:{quote(self.seller.mailbox, safe='@')}?{urlencode(fields, quote_via=quote)}"
