# ruff: noqa: RUF001 -- Turkish regulatory test fixtures contain dotless i and en-dashes.
import json
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from scripts import watch_market_rules as watcher

FIHRIST_TEMPLATE = """\
<html><body>
<div>{header}<br /></div>
{mukerrer_link}
<div class="card-title html-title">YÜRÜTME VE İDARE BÖLÜMÜ</div>
<div class="html-subtitle">{subsection}</div>
<div class="fihrist-item mb-1"><a href="{href}">–– {title}</a></div>
<div class="card-title html-title">İLÂN BÖLÜMÜ</div>
<div class="fihrist-item mb-1">
  <a href="https://www.resmigazete.gov.tr/ilanlar/1.htm">a - Yargı İlânları</a>
</div>
</body></html>
"""


def test_fold_tr_handles_turkish_dotted_dotless_i_and_circumflex() -> None:
    assert "lisanssız" in watcher.fold_tr("LİSANSSIZ ELEKTRİK ÜRETİMİ")
    assert "iletim" in watcher.fold_tr("İletim Sistemi")
    assert "dahili" in watcher.fold_tr("Dâhilî Bilgi Platformu")
    assert "dahili" in watcher.fold_tr("Dâhili Bilgi Platformu")


def test_parse_market_rules_matches_node_evaluation_of_register() -> None:
    parsed = watcher.parse_market_rules(watcher.REGISTER_PATH.read_text(encoding="utf-8"))
    assert len(parsed) >= 16
    assert parsed["kupst.priceFloor"][0].valid_until == "2026-12-31"
    assert parsed["kupst.priceFloor"][1].valid_from == "2027-01-01"
    assert parsed["kupst.priceFloor"][1].valid_until is None
    assert parsed["balancing.quarterHour"][0].valid_from == "2028-01-01"

    node = shutil.which("node")
    if node is not None:
        raw = subprocess.check_output(  # noqa: S603 -- fixed node evaluation of tracked register
            [
                node,
                "-e",
                'import("./web/src/lib/market-rules.ts")'
                ".then(m => console.log(JSON.stringify(m.marketRules)))",
            ],
            cwd=watcher.ROOT,
            text=True,
        )
        evaluated = json.loads(raw)
        assert set(parsed) == set(evaluated)
        for rule_id, versions in parsed.items():
            assert len(versions) == len(evaluated[rule_id])
            for py_version, ts_version in zip(versions, evaluated[rule_id], strict=True):
                assert py_version.valid_from == ts_version["validFrom"]
                assert py_version.valid_until == ts_version.get("validUntil")
                assert py_version.applies_to == ts_version["appliesTo"]
                assert py_version.source_url == ts_version["source"]["url"]
                assert py_version.read_on == ts_version["source"]["readOn"]
                assert py_version.article == ts_version["article"]


def test_parse_market_rules_fails_closed_on_unresolved_spread_or_bad_date() -> None:
    with pytest.raises(ValueError, match="Unresolved identifier"):
        watcher.parse_market_rules(
            'const registered = { "a": [{ ...missing, validFrom: "2026-01-01" }] };'
        )
    with pytest.raises(ValueError, match="Invalid ISO date"):
        watcher.parse_market_rules(
            """
            const s = { title: "t", url: "https://example.com", readOn: "2026-12-25" };
            const registered = {
                "a": [{ validFrom: "not-a-day", appliesTo: "x", source: s, article: "1" }]
            };
            """
        )


def test_find_expiring_rules_warns_30_days_before_valid_until_and_quarter_hour_cutover() -> None:
    rules = {
        "kupst.priceFloor": (
            watcher.RuleVersion(
                rule_id="kupst.priceFloor",
                valid_from="2025-01-01",
                valid_until="2026-12-31",
                applies_to="all",
                source_url="https://www.resmigazete.gov.tr/eskiler/2024/12/20241217-22.htm",
                read_on="2026-12-25",
                article="madde 23",
            ),
        ),
        "kupst.covered": (
            watcher.RuleVersion(
                rule_id="kupst.covered",
                valid_from="2025-01-01",
                valid_until="2026-12-31",
                applies_to="all",
                source_url="https://www.resmigazete.gov.tr/eskiler/2024/12/20241217-22.htm",
                read_on="2026-12-25",
                article="madde 1",
            ),
            watcher.RuleVersion(
                rule_id="kupst.covered",
                valid_from="2027-01-01",
                valid_until=None,
                applies_to="all",
                source_url="https://www.resmigazete.gov.tr/eskiler/2025/01/20250121-3.htm",
                read_on="2026-12-25",
                article="madde 2",
            ),
        ),
        "balancing.quarterHour": (
            watcher.RuleVersion(
                rule_id="balancing.quarterHour",
                valid_from="2028-01-01",
                valid_until=None,
                applies_to="balancing",
                source_url="https://www.resmigazete.gov.tr/eskiler/2026/12/20261205-10.htm",
                read_on="2026-12-25",
                article="madde 5",
            ),
        ),
    }

    assert watcher.find_expiring_rules(rules, date(2026, 11, 30)) == []

    dec_findings = watcher.find_expiring_rules(rules, date(2026, 12, 1))
    assert [f.key for f in dec_findings] == ["expiry:kupst.priceFloor:2026-12-31"]

    cutover_findings = watcher.find_expiring_rules(rules, date(2027, 12, 2))
    assert {f.key for f in cutover_findings} == {
        "expiry:kupst.priceFloor:2026-12-31",
        "cutover:balancing.quarterHour:2028-01-01",
    }


@pytest.mark.parametrize(
    ("subsection", "title", "url", "expected"),
    [
        (
            "KURUL KARARLARI",
            "Enerji Piyasası Düzenleme Kurulunun 24/09/2026 Tarihli ve 14907 Sayılı Kararı",
            "https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
            "epdk_decision",
        ),
        (
            "YÖNETMELİKLER",
            "Elektrik Piyasası Dengeleme ve Uzlaştırma Yönetmeliğinde Değişiklik "
            "Yapılmasına Dair Yönetmelik",
            "https://www.resmigazete.gov.tr/eskiler/2026/12/20261205-10.htm",
            "gazette_rule",
        ),
        (
            "KURUL KARARLARI",
            "Enerji Piyasası Düzenleme Kurulunun 19/11/2026 Tarihli ve 15046 Sayılı Kararı",
            "https://www.resmigazete.gov.tr/eskiler/2026/12/20261205-12.pdf",
            "epdk_decision",
        ),
        (
            "KURUL KARARLARI",
            "Enerji Piyasası Düzenleme Kurulunun 17/12/2026 Tarihli ve 15129 Sayılı Kararı",
            "https://www.resmigazete.gov.tr/eskiler/2026/12/20261223-12.pdf",
            "epdk_decision",
        ),
        (
            "CUMHURBAŞKANI KARARLARI",
            "Yenilenebilir Enerji Kaynaklarının Elektrik Enerjisi Üretimi Amaçlı "
            "Kullanımına İlişkin Karar (11415)",
            "https://www.resmigazete.gov.tr/eskiler/2026/06/20260613-3.pdf",
            "gazette_rule",
        ),
        (
            "KANUN",
            "Vergi Kanunları ile Bazı Kanunlarda Değişiklik Yapılmasına Dair Kanun",
            "https://www.resmigazete.gov.tr/eskiler/2026/12/20261215-1.htm",
            "omnibus_candidate",
        ),
        (
            "CUMHURBAŞKANI KARARLARI",
            "400 kV Konya Kuzey-İGA GES Enerji İletim Hattı Acele Kamulaştırılması Hakkında Karar",
            "https://www.resmigazete.gov.tr/eskiler/2026/10/20261010-5.pdf",
            None,
        ),
        (
            "YÖNETMELİKLER",
            "Elektrikli Skuter Yönetmeliğinde Değişiklik Yapılmasına Dair Yönetmelik",
            "https://www.resmigazete.gov.tr/eskiler/2026/10/20261013-1.htm",
            None,
        ),
        (
            "TEBLİĞLER",
            "6446 Sayılı Elektrik Piyasası Kanununun 16 ncı Maddesi Uyarınca "
            "2027 İdari Para Cezaları Hakkında Tebliğ",
            "https://www.resmigazete.gov.tr/eskiler/2026/12/20261225-14.htm",
            None,
        ),
    ],
)
def test_classify_gazette_item_catches_required_rules_and_drops_noise(
    subsection: str, title: str, url: str, expected: str | None
) -> None:
    item = watcher.GazetteItem(
        published_on="2026-12-05",
        mukerrer=None,
        header="5 Aralık 2026 Tarihli ve 33451 Sayılı Resmî Gazete",
        section="YÜRÜTME VE İDARE BÖLÜMÜ",
        subsection=subsection,
        title=title,
        url=url,
    )
    assert watcher.classify_gazette_item(item) == expected


def test_watch_gazette_follows_mukerrer_decodes_cp1254_and_checks_omnibus_law() -> None:
    cp1254_duy = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=Windows-1254">'
        "</head><body><p>MADDE 1- Elektrik Piyasası Dengeleme ve Uzlaştırma Yönetmeliğinin "
        "91 inci maddesi 15 dakika olarak değiştirilmiştir.</p>"
        "<p>MADDE 2- Yürürlük.</p></body></html>"
    ).encode("cp1254")
    omnibus_html = (
        "<html><body><p>MADDE 1- 6446 sayılı Elektrik Piyasası Kanununun geçici maddesi "
        "değiştirilmiştir.</p></body></html>"
    ).encode()

    day_html = FIHRIST_TEMPLATE.format(
        header="5 Aralık 2026 Tarihli ve 33451 Sayılı Resmî Gazete",
        mukerrer_link='<a href="/fihrist?tarih=2026-12-05&amp;mukerrer=1">1. Mükerrer</a>',
        subsection="YÖNETMELİKLER",
        href="https://www.resmigazete.gov.tr/eskiler/2026/12/20261205-10.htm",
        title="Elektrik Piyasası Dengeleme ve Uzlaştırma Yönetmeliğinde Değişiklik",
    )
    muk_html = FIHRIST_TEMPLATE.format(
        header="5 Aralık 2026 Tarihli ve 33451 Sayılı 1. Mükerrer Resmî Gazete",
        mukerrer_link="",
        subsection="KANUN",
        href="https://www.resmigazete.gov.tr/eskiler/2026/12/20261205M1-1.htm",
        title="Bazı Kanunlarda Değişiklik Yapılmasına Dair Kanun",
    )
    empty_holiday = (
        "<html><body><div>5 Aralık 2026 Tarihli ve 33451 Sayılı Resmî Gazete</div></body></html>"
    )

    pages: dict[str, tuple[bytes, dict[str, str]]] = {
        "https://www.resmigazete.gov.tr/fihrist?tarih=2026-12-05": (
            day_html.encode("utf-8"),
            {"content-type": "text/html; charset=utf-8"},
        ),
        "https://www.resmigazete.gov.tr/fihrist?tarih=2026-12-05&mukerrer=1": (
            muk_html.encode("utf-8"),
            {"content-type": "text/html; charset=utf-8"},
        ),
        "https://www.resmigazete.gov.tr/eskiler/2026/12/20261205-10.htm": (
            cp1254_duy,
            {"content-type": "text/html"},
        ),
        "https://www.resmigazete.gov.tr/eskiler/2026/12/20261205M1-1.htm": (
            omnibus_html,
            {"content-type": "text/html; charset=utf-8"},
        ),
    }

    def fake_fetch(url: str) -> tuple[bytes, dict[str, str]]:
        return pages.get(url, (empty_holiday.encode("utf-8"), {"content-type": "text/html"}))

    rule_ids = ("kupst.priceFloor", "plan.updateAfterIntradayGate", "balancing.quarterHour")
    findings, errors = watcher.watch_gazette(date(2026, 12, 5), rule_ids, fake_fetch, window_days=7)

    assert errors == []
    assert len(findings) == 2
    assert "15 dakika olarak değiştirilmiştir" in findings[0].excerpt
    assert "balancing.quarterHour" in findings[0].touched_rules
    assert findings[1].url.endswith("20261205M1-1.htm")
    assert "6446 sayılı" in findings[1].excerpt


def test_watch_gazette_alerts_when_all_7_days_are_silent() -> None:
    empty = (b"<html><body>No items</body></html>", {"content-type": "text/html; charset=utf-8"})
    findings, errors = watcher.watch_gazette(
        date(2026, 12, 25), (), lambda _url: empty, window_days=7
    )
    assert findings == []
    assert len(errors) == 1
    assert "0 fihrist items" in errors[0]


def test_watch_epias_and_teias_filter_and_detect_empty_feeds() -> None:
    epias_payload = json.dumps(
        [
            {
                "date": "2026-12-20T10:00:00",
                "link": "https://www.epias.com.tr/tum-duyurular/dbp/",
                "title": {"rendered": "Dâhilî Bilgi Platformu Duyurusu"},
                "excerpt": {"rendered": "<p>Piyasa Bozucu Davranışlar Rehberi güncellendi.</p>"},
                "content": {"rendered": "<p>Piyasa Bozucu Davranışlar Rehberi güncellendi.</p>"},
            },
            {
                "date": "2026-12-23T10:00:00",
                "link": "https://www.epias.com.tr/tum-duyurular/bakim/",
                "title": {"rendered": "Planlı Bakım Çalışması"},
                "excerpt": {"rendered": "<p>Dengeleme sistemi bakımda.</p>"},
                "content": {"rendered": "<p>Dengeleme sistemi bakımda.</p>"},
            },
        ]
    ).encode("utf-8")

    findings, errors = watcher.watch_epias(date(2026, 12, 25), (), lambda _url: (epias_payload, {}))
    assert errors == []
    assert [f.url for f in findings] == ["https://www.epias.com.tr/tum-duyurular/dbp/"]

    _, empty_epias_errors = watcher.watch_epias(date(2026, 12, 25), (), lambda _url: (b"[]", {}))
    assert len(empty_epias_errors) == 1

    teias_next = {
        "props": {
            "pageProps": {
                "payload": {
                    "data": [
                        {
                            "title": "Lisanssız Üretim Kapasite Tahsisleri",
                            "slug": "lisanssiz-kapasite",
                            "created_at": "2026-12-10T08:00:00Z",
                        },
                        {
                            "title": "DB.KAB.23 - İhale İlanı",
                            "slug": "ihale-ilani",
                            "created_at": "2026-12-25T08:00:00Z",
                        },
                    ]
                }
            }
        }
    }
    teias_html = f'<script id="__NEXT_DATA__">{json.dumps(teias_next)}</script>'.encode()
    teias_detail = (
        '<script id="__NEXT_DATA__">'
        '{"props":{"pageProps":{"payload":{"body":"<p>Güncel kapasite tablosu yayımlandı.</p>"}}}}'
        "</script>"
    ).encode()

    def fake_teias(url: str) -> tuple[bytes, dict[str, str]]:
        if url == watcher.TEIAS_LIST_URL:
            return teias_html, {"content-type": "text/html; charset=utf-8"}
        return teias_detail, {"content-type": "text/html; charset=utf-8"}

    t_findings, t_errors = watcher.watch_teias(
        date(2026, 12, 25), ("kupst.tolerance.unlicensedTransmission",), fake_teias
    )
    assert t_errors == []
    assert len(t_findings) == 1
    assert t_findings[0].excerpt == "Güncel kapasite tablosu yayımlandı."
    assert t_findings[0].touched_rules == ("kupst.tolerance.unlicensedTransmission",)

    empty_teias = (
        b'<script id="__NEXT_DATA__">{"props":{"pageProps":{"payload":{"data":[]}}}}</script>'
    )
    _, empty_teias_errors = watcher.watch_teias(
        date(2026, 12, 25), (), lambda _url: (empty_teias, {"content-type": "text/html"})
    )
    assert len(empty_teias_errors) == 1


def test_sync_github_issues_dedupes_paginated_findings_and_reopens_closed_health() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_gh(
        method: str, url: str, _token: str, payload: dict[str, Any] | None
    ) -> tuple[Any, dict[str, str]]:
        calls.append((method, url, payload))
        if method == "GET" and "state=all" in url and "page=2" not in url:
            return (
                [
                    {"number": 10, "body": "<!-- market-rule-watch: rg:old -->"},
                    {"number": 11, "body": "<!-- market-rule-watch: health -->"},
                ],
                {"link": f'<{url}&page=2>; rel="next"'},
            )
        if method == "GET" and "page=2" in url:
            return ([{"number": 12, "body": "<!-- market-rule-watch: rg:page2 -->"}], {})
        if method == "GET" and "state=open" in url:
            # Note: health issue #11 was closed, so it is NOT in state=open!
            return ([{"number": 20, "body": "<!-- market-rule-watch: rg:unlabelled -->"}], {})
        return ({"number": 99}, {})

    report = watcher.WatchReport(
        findings=(
            watcher.Finding("rg:old", "Resmî Gazete", "Old", "2026-12-20", "https://a", "x", ()),
            watcher.Finding("rg:page2", "Resmî Gazete", "P2", "2026-12-21", "https://b", "x", ()),
            watcher.Finding(
                "rg:unlabelled", "Resmî Gazete", "U", "2026-12-22", "https://c", "x", ()
            ),
            watcher.Finding("rg:new", "Resmî Gazete", "New", "2026-12-25", "https://d", "x", ()),
        ),
        errors=("EPİAŞ feed failed: timeout",),
    )

    created, updated = watcher.sync_github_issues(
        report, date(2026, 12, 25), "org/repo", "tok", request_fn=fake_gh
    )
    assert created == ["rg:new", "health"]
    assert updated == []
    posts = [payload for method, _url, payload in calls if method == "POST"]
    assert len(posts) == 2
    assert posts[0] is not None
    assert "rg:new" in posts[0]["body"]
    assert posts[1] is not None
    assert "<!-- market-rule-watch: health -->" in posts[1]["body"]


def test_run_watch_isolates_source_failures_from_expiry_and_other_sources(tmp_path: Path) -> None:
    register = tmp_path / "market-rules.ts"
    register.write_text(
        """
        const src = {
            title: "t",
            url: "https://www.resmigazete.gov.tr/eskiler/1.htm",
            readOn: "2026-12-25",
        };
        const registered = {
            "kupst.priceFloor": [
                {
                    value: 750,
                    unit: "TL/MWh",
                    appliesTo: "all",
                    validFrom: "2025-01-01",
                    validUntil: "2026-12-31",
                    source: src,
                    article: "1",
                }
            ]
        };
        """,
        encoding="utf-8",
    )

    def failing_fetch(url: str) -> tuple[bytes, dict[str, str]]:
        raise OSError(f"blocked {url}")

    report = watcher.run_watch(
        date(2026, 12, 10), register_path=register, fetch=failing_fetch, gazette_window_days=1
    )
    assert [f.key for f in report.findings] == ["expiry:kupst.priceFloor:2026-12-31"]
    assert len(report.errors) == 3
