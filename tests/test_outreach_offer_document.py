from dataclasses import replace
from datetime import date
from decimal import Decimal
from io import BytesIO
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from django.utils.html import strip_tags
from pypdf import PageObject, PdfReader

from pyracast.accounts.terms import TERMS_VERSION as ACCOUNTS_TERMS_VERSION
from pyracast.outreach.composition import Composed
from pyracast.outreach.models import OutreachKind, OutreachMail
from pyracast.outreach.offer_document import OfferDocument, day, lira, total_with_vat
from pyracast.outreach.offer_mail import compose_offer
from pyracast.outreach.offer_pdf import draw
from tests.support.offers import OFFER

pytestmark = pytest.mark.django_db
# Points; about 7 mm.
MARGIN = 20


def read(offer: OfferDocument) -> list[PageObject]:
    return list(PdfReader(BytesIO(draw(offer))).pages)


def pages(offer: OfferDocument) -> list[str]:
    return [" ".join(page.extract_text().split()) for page in read(offer)]


def mail_of(offer: OfferDocument) -> Composed:
    mail = OutreachMail(pk=1, kind=OutreachKind.OFFER, subject=offer.subject)
    return compose_offer(mail, offer, None)


def baselines(page: PageObject) -> list[tuple[float, str]]:
    """How far each piece of text stands above the lower edge of the page, in the order drawn."""
    found: list[tuple[float, str]] = []

    def visit(text: str, _cm: Any, matrix: list[float], *_font: object) -> None:
        if text.strip():
            found.append((matrix[5], text))

    page.extract_text(visitor_text=visit)
    return found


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


def test_the_offer_binds_the_trade_name_and_names_its_signer() -> None:
    seller = replace(OFFER.seller, trade_name="Örnek Yazılım Ltd. Şti.")  # noqa: RUF001 -- Turkish copy.
    first, second = pages(replace(OFFER, seller=seller))
    assert "Teklifi veren: Örnek Yazılım Ltd. Şti. · Pyracast Deniz Örnek" in first  # noqa: RUF001 -- Turkish copy.
    assert "teklifi veren Örnek Yazılım Ltd. Şti. (Pyracast)" in second  # noqa: RUF001 -- Turkish copy.


def test_the_pdf_and_the_mail_say_the_same() -> None:
    first, second = pages(OFFER)
    mail = mail_of(OFFER)
    for value in ("2026-13", "Örnek GES", "84.000 TL + KDV", "%20 KDV ile 100.800 TL"):
        assert value in first
        assert value in mail.text
        assert value in mail.html
    for value in ("31 Ocak 2027", "1 Ocak – 31 Aralık 2027"):  # noqa: RUF001 -- Turkish copy.
        assert value in first
        assert value in second
        assert value in mail.text
    for text in (first, second, mail.text, mail.html):
        assert "31 Ocak 2027 Pazar günü sonuna kadar" in text
        assert "2027 gününe kadar" not in text
    for text in (first, mail.text, strip_tags(mail.html)):
        assert "deniz@posta.example adresine" in text
        assert (
            "“2026-13 sayılı teklifi ve sorumluluk sınırı dâhil hizmet koşullarını kabul ediyoruz”"  # noqa: RUF001 -- Turkish copy.
            in text
        )
        assert "sona erer" not in text
    assert "Kabul etmezseniz ücret doğmaz." in first
    assert (
        "Diğer zararlar için toplam sorumluluğumuz yıllık bedel olan 84.000 TL’yi aşmaz."  # noqa: RUF001 -- Turkish copy.
        in second
    )
    assert "Dış sağlayıcıların ve yardımcı kişilerimizin kusurundan sorumlu değiliz." in second  # noqa: RUF001 -- Turkish copy.
    assert "kendi kastımızdan veya ağır kusurumuzdan doğan zararlara" in second  # noqa: RUF001 -- Turkish copy.
    assert "santralinizi tanıtacak biçimde paylaşmayız" in second  # noqa: RUF001 -- Turkish copy.
    assert "çelişkide teklif geçerlidir" in second
    assert (
        "Gecikmede, ihtar gerekmeden, TCMB’nin TTK m. 1530/7 uyarınca ilan ettiği faiz işler."  # noqa: RUF001 -- Turkish copy.
        in second
    )
    assert "Fatura ödenmezse e-postayla bildirerek yeni tahminleri durdurabiliriz" in second
    assert "kesinti için başka tazminat veya indirim istenemez" in second
    assert "taahhütsüz" not in second
    assert "kadar geçerlidir.\n\nSaygılarımla,\n" in mail.text  # noqa: RUF001 -- Turkish copy.
    assert "Deniz Örnek" in first
    assert "Örnek Mah. No: 1" in first
    assert "Örnek Enerji Üretim A.Ş." in second


def test_the_link_opens_the_acceptance_ready_to_send() -> None:
    # One, so its words stay on one line.
    (link,) = [
        note.get_object()["/A"]["/URI"]
        for note in read(OFFER)[0].annotations or ()
        if "/URI" in note.get_object()["/A"]
    ]
    assert link == OFFER.ready_email
    assert f'href="{OFFER.ready_email.replace("&", "&amp;")}"' in mail_of(OFFER).html
    opened = urlsplit(OFFER.ready_email)
    assert (opened.scheme, unquote(opened.path)) == ("mailto", "deniz@posta.example")
    assert "+" not in opened.query
    assert parse_qs(opened.query, strict_parsing=True) == {
        "subject": ["2026-13 sayılı teklifin kabulü"],  # noqa: RUF001 -- Turkish copy.
        "body": [
            "2026-13 sayılı teklifi ve sorumluluk sınırı dâhil hizmet koşullarını kabul ediyoruz. "  # noqa: RUF001 -- Turkish copy.
            "Şirketi temsile yetkiliyim.\r\n"
            "Ad soyad:\r\n"
            "Görev:\r\n"
            "Fatura unvanı ve adresi:\r\n"  # noqa: RUF001 -- Turkish copy.
            "Vergi dairesi ve numarası:\r\n"  # noqa: RUF001 -- Turkish copy.
            "Faturada yazacak sipariş numarası (varsa):\r\n"  # noqa: RUF001 -- Turkish copy.
            "Ödeme gününüz (belliyse):\r\n"
        ],
    }


def test_a_new_paper_names_the_one_it_replaces() -> None:
    offer = replace(OFFER, number="2026-14", replaces="2026-13")
    sentence = "2026-13 sayılı teklifin yerini alır"  # noqa: RUF001 -- Turkish copy.
    for page in pages(offer):
        assert f"No 2026-14 · 24 Aralık 2026 {sentence}" in page  # noqa: RUF001 -- Turkish copy.
    mail = mail_of(offer)
    assert f"ekte sunuyoruz; {sentence}." in mail.text
    assert f"ekte sunuyoruz; {sentence}." in mail.html
    assert "yerini alır" not in " ".join((*pages(OFFER)[:1], mail_of(OFFER).text))  # noqa: RUF001 -- Turkish copy.


def test_an_offer_of_the_first_terms_keeps_their_words() -> None:
    offer = replace(OFFER, seller=replace(OFFER.seller, address=""), terms_version="2026-12")
    first, second = pages(offer)
    assert (
        "Kabul için bir yanıt yeterli Şirketinizi temsile yetkili kişi, teklif e-postasını "  # noqa: RUF001 -- Turkish copy.
        "“Teklifi ve hizmet koşullarını kabul ediyoruz” diye yanıtlar; adını ve görevini ekler. "  # noqa: RUF001 -- Turkish copy.
        "Teklif 31 Ocak 2027 günü sonuna kadar geçerlidir. Sorumluluk"
    ) in first
    assert "31 Ocak 2027 günü sonuna kadar bize ulaşmalıdır. Yanıtlayan" in second  # noqa: RUF001 -- Turkish copy.
    assert "31 Ocak 2027 günü sonuna kadar kabul gelmezse biter, ücret istemeyiz." in second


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
        seller=replace(
            OFFER.seller,
            name=("Uzun Adlı Teklif Veren " * 4)[:80],  # noqa: RUF001 -- Turkish copy.
            mailbox=f"{'uzun.adli.teklif.kutusu' * 2}@uzun-alan-adi.posta.example",
            address=("Uzun Adlı Mahalle, Uzun Sokak No: 1, " * 6)[:200],  # noqa: RUF001 -- Turkish copy.
        ),
        net_price=Decimal("9999999.99"),
        total_price=Decimal("11999999.99"),
        starts_on=date(2027, 9, 15),
        ends_on=date(2029, 9, 14),
    )
    first, second = pages(offer)
    assert "9.999.999,99 TL + KDV" in first
    drawn = baselines(read(offer)[0])
    (seller,) = [at for at, (_, text) in enumerate(drawn) if "Teklifi veren" in text]
    assert min(place for place, _ in drawn) > MARGIN
    assert min(place for place, _ in drawn[:seller]) > drawn[seller][0] + MARGIN
    assert min(place for place, _ in baselines(read(offer)[1])) > MARGIN
    assert "dönem bedeli olan 9.999.999,99 TL" in second
    assert second.endswith("Türk hukuku uygulanır.")  # noqa: RUF001 -- Turkish copy.
    assert len(offer.subject) <= 120


def test_one_offer_gives_the_same_file_each_time() -> None:
    assert draw(OFFER) == draw(replace(OFFER))
    assert OFFER.file_name == "Pyracast-Teklif-2026-13.pdf"


def test_the_current_offer_terms_name_the_current_terms_date() -> None:
    expected = f"{day(ACCOUNTS_TERMS_VERSION)} tarihli kullanım koşullarıdır"  # noqa: RUF001 -- Turkish copy.
    assert expected in pages(OFFER)[1]
