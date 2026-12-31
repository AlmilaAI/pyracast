import warnings
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from pyracast.outreach.offer_document import OfferDocument, day
from pyracast.outreach.offer_terms import headed, paragraphs
from pyracast.outreach.wording import one_line

with warnings.catch_warnings():
    # The lockfile leaves Pillow out (pyproject.toml).
    warnings.filterwarnings("ignore", "Pillow could not be imported")
    from fpdf import FPDF
    from fpdf.enums import MethodReturnValue, XPos, YPos
    from fpdf.fonts import TTFFont

PACKED = Path(__file__).parent / "offer_files"
INK, MUTED, DEEP = (23, 47, 42), (92, 109, 101), (9, 56, 58)
LINE, FRAME, PAPER, AMBER = (223, 230, 223), (168, 196, 183), (243, 247, 243), (255, 181, 69)
LEFT, RIGHT, SELLER_TOP, PAGE_BOTTOM = 20, 190, 268, 288


class _Pages(FPDF):
    def __init__(self, offer: OfferDocument) -> None:
        super().__init__()
        self.offer = offer
        self.set_margins(LEFT, 17, 210 - RIGHT)
        self.set_auto_page_break(False)
        for style, name in (("", "Regular"), ("B", "Bold")):
            self.add_font("Noto", style, PACKED / f"NotoSans-{name}.ttf")
        self.set_title(offer.subject)
        self.set_author(offer.seller.name)
        self.set_lang("tr")
        # The same offer gives the same bytes, so the file that leaves is the one that was read.
        self.set_creation_date(datetime.combine(offer.issued_on, datetime.min.time(), UTC))

    def header(self) -> None:
        offer = self.offer
        self.image(PACKED / "logo.svg", x=LEFT, y=17, w=41)
        lines = ["Hizmet teklifi", f"No {offer.number} · {day(offer.issued_on)}"]
        if offer.replaces:
            lines.append(f"{offer.replaces} sayılı teklifin yerini alır")  # noqa: RUF001 -- Turkish copy.
        self.set_xy(110, 14 if offer.replaces else 16)
        self._write("\n".join(lines), 9.5, color=MUTED, align="R")
        self._rule(31)

    def _rule(self, y: float, color: tuple[int, int, int] = LINE) -> None:
        self.set_draw_color(*color)
        self.line(LEFT, y, RIGHT, y)

    def _write(
        self,
        text: str,
        size: float,
        *,
        bold: bool = False,
        color: tuple[int, int, int] = INK,
        align: str = "L",
        markup: bool = False,
        leading: float = 1.45,
    ) -> None:
        self.set_font("Noto", "B" if bold else "", size)
        self.set_text_color(*color)
        self.multi_cell(
            0,
            size * leading / self.k,
            text,
            align=align,
            markdown=markup,
            new_x=XPos.LMARGIN,
            new_y=YPos.NEXT,
        )

    def _fitting(self, text: str, size: float, width: float) -> float:
        """The size at which the bold text takes at most `width`."""
        self.set_font("Noto", "B", size)
        return min(size, size * width / self.get_string_width(text))

    def _height(self, text: str, size: float, *, bold: bool = False) -> float:
        self.set_font("Noto", "B" if bold else "", size)
        height = self.multi_cell(
            0, size * 1.45 / self.k, text, dry_run=True, output=MethodReturnValue.HEIGHT
        )
        assert isinstance(height, float)  # noqa: S101 -- the one value asked for.
        return height

    def _indent(self, left: float, right: float = RIGHT) -> None:
        self.set_left_margin(left)
        self.set_right_margin(210 - right)
        self.set_x(left)

    def summary(self) -> None:
        offer = self.offer
        self.add_page()
        self.set_y(41)
        self._write(f"{offer.years} üretim tahmini hizmeti", 24, bold=True, color=DEEP)
        self.ln(1)
        names = f"{offer.plant_name} için · {offer.legal_name}"
        # At most three lines, so that the seller's stay on the page.
        self._write(names, 12.5 if self._height(names, 12.5) < 20 else 9.5, color=MUTED)
        self.ln(6)
        self._services()
        self._price()
        self._acceptance()
        self._seller()

    def _services(self) -> None:
        for name, promise in headed("services", self.offer):
            self.set_fill_color(*AMBER)
            self.ellipse(LEFT, self.get_y() + 2, 2.4, 2.4, "F")
            self._indent(27)
            self._write(f"**{name}:** {promise}", 12, markup=True)
            self._indent(LEFT)
            self.ln(2.0)

    def _price(self) -> None:
        offer = self.offer
        self.ln(3)
        top = self.get_y()
        self.set_fill_color(*PAPER)
        self.rect(LEFT, top, RIGHT - LEFT, 31, "F")
        self.set_fill_color(*AMBER)
        self.rect(LEFT, top, 1.6, 31, "F")
        price = f"{offer.net} + KDV"
        self.set_xy(28, top + 5)
        self._indent(28, 118)
        self._write(price, self._fitting(price, 24, 86), bold=True, color=DEEP)
        self.set_y(top + 19)
        fee = offer.fee[0].upper() + offer.fee[1:]
        self._write(f"{fee} · bugünkü {offer.vat} KDV ile {offer.total}", 10, color=MUTED)
        self._indent(118, 184)
        self.set_y(top + 7)
        self._write(offer.period, 10.5, bold=True, align="R")
        self._write("Tek fatura, 30 gün vade", 10.5, align="R")
        self._indent(LEFT)
        self.set_y(top + 38)

    def _acceptance(self) -> None:
        top = self.get_y()
        self._indent(27, 183)
        self.set_y(top + 4)
        heading, *body = paragraphs(f"acceptance-{self.offer.terms_version}", self.offer)
        self._write(heading, 14.5, bold=True, color=DEEP)
        for paragraph in body:
            self.ln(1)
            self._write(paragraph, 11, markup=True)
        self._indent(LEFT)
        self.set_draw_color(*FRAME)
        height = self.get_y() + 5 - top
        self.rect(LEFT, top, RIGHT - LEFT, height, round_corners=True, corner_radius=3)

    def _seller(self) -> None:
        seller = self.offer.seller
        contact = (seller.phone, seller.mailbox, seller.registration)
        signer = seller.name if seller.trade_name else ""
        details = [signer, seller.address, " · ".join(part for part in contact if part)]
        name = f"Teklifi veren: {seller.party} · Pyracast"
        text = "\n".join(line for line in details if line)
        height = 3 + self._height(name, 10, bold=True) + self._height(text, 10)
        top = min(SELLER_TOP, PAGE_BOTTOM - height)
        self._rule(top, FRAME)
        self.set_y(top + 3)
        self._write(name, 10, bold=True, color=DEEP)
        self._write(text, 10)

    def conditions(self) -> None:
        self.add_page()
        self.set_y(35)
        self._write("Hizmet koşulları", 18, bold=True, color=DEEP)  # noqa: RUF001 -- Turkish copy.
        seller, buyer = self.offer.seller.party, self.offer.legal_name
        self._write(f"“Biz”: teklifi veren {seller} (Pyracast). “Siz”: {buyer}", 9.5, color=MUTED)
        self.ln(1)
        for heading, text in headed(f"terms-{self.offer.terms_version}", self.offer):
            top = self.get_y() + 1.5
            self._rule(top)
            self.set_xy(LEFT, top + 1.3)
            self.set_font("Noto", "B", 9.5)
            self.set_text_color(*DEEP)
            self.cell(30, 9.5 * 1.36 / self.k, heading)
            self._indent(50)
            self._write(text, 9.5, markup=True, leading=1.36)
            self._indent(LEFT)


def draw(offer: OfferDocument) -> bytes:
    pages = _Pages(offer)
    pages.summary()
    pages.conditions()
    return bytes(pages.output())


@cache
def _drawable() -> frozenset[int]:
    pdf = FPDF()
    cmaps: list[frozenset[int]] = []
    for style, name in (("", "Regular"), ("B", "Bold")):
        pdf.add_font("Noto", style, PACKED / f"NotoSans-{name}.ttf")
    for font in pdf.fonts.values():
        assert isinstance(font, TTFFont)  # noqa: S101 -- only NotoSans TTF fonts are added above.
        cmaps.append(frozenset(font.cmap))
        font.close()
    return frozenset.intersection(*cmaps)


def refuse_undrawable(text: str) -> None:
    supported = _drawable()
    for character in one_line(text):
        if ord(character) not in supported:
            raise ValidationError(
                _("“%(character)s” cannot be printed on the offer PDF. Write it another way."),
                code="undrawable",
                params={"character": character},
            )
