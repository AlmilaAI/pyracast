from dataclasses import replace
from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from pypdf import PdfReader

from pyracast.outreach.models import OutreachKind, OutreachMail
from pyracast.outreach.offer_document import OfferDocument, lira, total_with_vat
from pyracast.outreach.offer_mail import compose_offer
from pyracast.outreach.offer_pdf import draw
from tests.support.offers import OFFER


def pages(offer: OfferDocument) -> list[str]:
    reader = PdfReader(BytesIO(draw(offer)))
    return [" ".join(page.extract_text().split()) for page in reader.pages]


@pytest.mark.parametrize(
    ("net", "total"),
    [
        ("84000", "100800.00"),
        ("1000.02", "1200.02"),
        ("1000.03", "1200.04"),
        ("9999999.99", "11999999.99"),
    ],
)
def test_vat_is_rounded_to_the_nearest_kurus(net: str, total: str) -> None:
    assert total_with_vat(Decimal(net), Decimal(20)) == Decimal(total)


def test_half_a_kurus_rounds_up() -> None:
    assert total_with_vat(Decimal("0.25"), Decimal(10)) == Decimal("0.28")


def test_an_amount_shows_kurus_only_when_it_has_any() -> None:
    assert lira(Decimal("84000.00")) == "84.000 TL"
    assert lira(Decimal("1234567.50")) == "1.234.567,50 TL"


def test_the_pdf_and_the_mail_say_the_same() -> None:
    first, second = pages(OFFER)
    mail = compose_offer(OutreachMail(kind=OutreachKind.OFFER, subject=OFFER.subject), OFFER, None)
    for value in ("2026-13", "Örnek GES", "84.000 TL + KDV", "%20 KDV ile 100.800 TL"):
        assert value in first
        assert value in mail.text
        assert value in mail.html
    for value in ("31 Ocak 2027", "1 Ocak – 31 Aralık 2027"):  # noqa: RUF001 -- Turkish copy.
        assert value in first
        assert value in second
        assert value in mail.text
    for text in (first, second, mail.text, mail.html):
        assert "31 Ocak 2027 günü sonuna kadar" in text
        assert "2027 gününe kadar" not in text
    assert "yıllık bedel olan 84.000 TL’yi aşmaz" in second  # noqa: RUF001 -- Turkish copy.
    assert "sayfasındadır.\n\nSaygılarımla,\n" in mail.text  # noqa: RUF001 -- Turkish copy.
    assert "Deniz Örnek" in first
    assert "Örnek Enerji Üretim A.Ş." in second


def test_the_offer_promises_no_accuracy_and_names_no_invoicer() -> None:
    text = " ".join(pages(OFFER)).casefold()
    assert "doğruluk, üretim veya gelir garantisi vermeyiz" in text
    for word in ("mwh", "tasarruf", "daha doğru", "bütçe", "kesecek"):
        assert word not in text


def test_the_longest_names_and_price_stay_on_two_pages() -> None:
    offer = replace(
        OFFER,
        legal_name=("Örnek Güneş Enerjisi Üretim Sanayi ve Ticaret Anonim Şirketi " * 4)[:200],
        plant_name=("Uzun Adlı Güneş Enerjisi Santrali " * 6)[:200],  # noqa: RUF001 -- Turkish copy.
        net_price=Decimal("9999999.99"),
        total_price=Decimal("11999999.99"),
        starts_on=date(2027, 9, 15),
        ends_on=date(2029, 9, 14),
    )
    first, second = pages(offer)
    assert "9.999.999,99 TL + KDV" in first
    assert "Teklifi veren" in first
    assert "dönem bedeli olan 9.999.999,99 TL" in second
    assert second.endswith("yetkili mahkemeyi kanun belirler.")
    assert len(offer.subject) <= 120


def test_one_offer_gives_the_same_file_each_time() -> None:
    assert draw(OFFER) == draw(replace(OFFER))
    assert OFFER.file_name == "Pyracast-Teklif-2026-13.pdf"
