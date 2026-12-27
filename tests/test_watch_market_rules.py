# ruff: noqa: RUF001 -- Turkish regulatory test fixtures contain dotless i and en-dashes.
import json
from datetime import date

import pytest

from scripts import watch_market_rules as w

FIHRIST = (
    "<html><body><div>{hdr}</div>{muk}"
    '<div class="card-title html-title">YÜRÜTME VE İDARE BÖLÜMÜ</div>'
    '<div class="html-subtitle">{sub}</div>'
    '<div class="fihrist-item"><a href="{href}">–– {title}</a></div>'
    '<div class="card-title html-title">İLÂN BÖLÜMÜ</div>'
    '<div class="fihrist-item"><a href="/ilan/1.htm">Yargı İlânları</a></div></body></html>'
)


def test_fold_tr_and_register_load_and_expiry() -> None:
    assert "lisanssız" in w.fold_tr("LİSANSSIZ")
    assert "iletim" in w.fold_tr("İletim")
    assert "dahili" in w.fold_tr("Dâhilî")

    def fetch(url: str) -> tuple[bytes, dict[str, str]]:
        assert url == "https://pyracast.app/market-rules.json"
        return (w.ROOT / "src/pyracast/market_rules/migrations/TR.json").read_bytes(), {}

    real = w.load_register(fetch=fetch)
    assert len(real) >= 16
    assert real["kupst.priceFloor"][0]["validUntil"] == "2026-12-31"
    quarter_hour = {"balancing.quarterHour": real["balancing.quarterHour"]}
    assert w.expiring_rules(quarter_hour, date(2026, 12, 25)) == []
    assert [f.key for f in w.expiring_rules(quarter_hour, date(2027, 12, 2))] == [
        "cutover:balancing.quarterHour:2028-01-01"
    ]

    ending = {
        "kupst.priceFloor": [real["kupst.priceFloor"][0]],
        "kupst.covered": real["kupst.priceFloor"],
    }
    assert w.expiring_rules(ending, date(2026, 11, 30)) == []
    assert [f.key for f in w.expiring_rules(ending, date(2026, 12, 1))] == [
        "expiry:kupst.priceFloor:2026-12-31"
    ]


@pytest.mark.parametrize(
    ("sub", "title", "url", "expected"),
    [
        (
            "KURUL KARARLARI",
            "Enerji Piyasası Düzenleme Kurulunun 14907 Sayılı Kararı",
            "a.pdf",
            "epdk",
        ),
        (
            "KURUL KARARLARI",
            "Enerji Piyasası Düzenleme Kurulunun 15046 Sayılı Kararı",
            "b.pdf",
            "epdk",
        ),
        (
            "KURUL KARARLARI",
            "Enerji Piyasası Düzenleme Kurulunun 15129 Sayılı Kararı",
            "c.pdf",
            "epdk",
        ),
        ("YÖNETMELİKLER", "Elektrik Piyasası Dengeleme ve Uzlaştırma Yönetmeliği", "d.htm", "rule"),
        (
            "CUMHURBAŞKANI KARARLARI",
            "Yenilenebilir Enerji Kaynaklarının Kararı (11415)",
            "e.pdf",
            "rule",
        ),
        ("KANUN", "Vergi Kanunları ile Bazı Kanunlarda Değişiklik Kanunu", "f.htm", "omnibus"),
        (
            "CUMHURBAŞKANI KARARLARI",
            "400 kV GES Hattı Acele Kamulaştırılması Kararı",
            "g.pdf",
            None,
        ),
        ("YÖNETMELİKLER", "Elektrikli Skuter Yönetmeliği", "h.htm", None),
        ("TEBLİĞLER", "6446 Sayılı Kanun 2027 İdari Para Cezaları Tebliği", "i.htm", None),
    ],
)
def test_classify_rg_catches_rules_and_drops_noise(
    sub: str, title: str, url: str, expected: str | None
) -> None:
    assert w.classify_rg("YÜRÜTME VE İDARE BÖLÜMÜ", sub, title, url) == expected


def test_watch_gazette_mukerrer_cp1254_omnibus_and_silence() -> None:
    duy = (
        '<head><meta http-equiv="Content-Type" content="text/html; charset=Windows-1254"></head>'
        "<body>MADDE 1- Dengeleme ve Uzlaştırma 15 dakika oldu. MADDE 2- Son.</body>"
    ).encode("cp1254")
    omnibus = "<body>MADDE 1- 6446 sayılı Kanun değişti.</body>".encode()
    day_html = FIHRIST.format(
        hdr="5 Aralık 2026 Tarihli ve 33451 Sayılı Resmî Gazete",
        muk='<a href="/fihrist?tarih=2026-12-05&amp;mukerrer=1">M1</a>',
        sub="YÖNETMELİKLER",
        href="https://www.resmigazete.gov.tr/eskiler/2026/12/20261205-10.htm",
        title="Elektrik Piyasası Dengeleme ve Uzlaştırma Yönetmeliği",
    )
    muk_html = FIHRIST.format(
        hdr="5 Aralık 2026 Tarihli ve 33451 Sayılı 1. Mükerrer Resmî Gazete",
        muk="",
        sub="KANUN",
        href="https://www.resmigazete.gov.tr/eskiler/2026/12/20261205M1-1.htm",
        title="Bazı Kanunlarda Değişiklik Kanunu",
    )
    hdrs: dict[str, str] = {}
    pages = {
        "https://www.resmigazete.gov.tr/fihrist?tarih=2026-12-05": (day_html.encode(), hdrs),
        "https://www.resmigazete.gov.tr/fihrist?tarih=2026-12-05&mukerrer=1": (
            muk_html.encode(),
            hdrs,
        ),
        "https://www.resmigazete.gov.tr/eskiler/2026/12/20261205-10.htm": (duy, hdrs),
        "https://www.resmigazete.gov.tr/eskiler/2026/12/20261205M1-1.htm": (omnibus, hdrs),
    }
    empty = (b"<div>empty</div>", hdrs)
    ids = ("kupst.priceFloor", "balancing.quarterHour")
    found, errs = w.watch_gazette(date(2026, 12, 5), ids, lambda u: pages.get(u, empty))

    assert errs == []
    assert len(found) == 2
    assert "15 dakika oldu" in found[0].excerpt
    assert "balancing.quarterHour" in found[0].rows
    assert found[1].url.endswith("20261205M1-1.htm")

    _, silent_errs = w.watch_gazette(date(2026, 12, 5), (), lambda _u: empty)
    assert len(silent_errs) == 1
    assert "0 items" in silent_errs[0]


def test_publish_issues_dedupes_via_gh_and_marks_unplaced() -> None:
    calls: list[list[str]] = []

    def fake_gh(args: list[str]) -> str:
        calls.append(args)
        if args[:2] == ["issue", "list"]:
            return json.dumps([{"body": "<!-- market-rule-watch: rg:old -->"}])
        return ""

    findings = [
        w.Finding("rg:old", "Old", "2026-12-20", "https://a", "x", ()),
        w.Finding("rg:new", "15129", "2026-12-23", "https://b", w.PDF_NOTE, ()),
    ]
    assert w.publish_issues(findings, "org/repo", gh=fake_gh) == ["rg:new"]
    assert [c[:2] for c in calls] == [["issue", "list"], ["label", "create"], ["issue", "create"]]
    body = calls[2][calls[2].index("-b") + 1]
    assert "<!-- market-rule-watch: rg:new -->" in body
    assert "- not placed" in body
