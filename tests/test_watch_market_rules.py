# ruff: noqa: RUF001 -- Turkish regulatory test fixtures contain dotless i and en-dashes.
import hashlib
import io
import json
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, Self

import pytest
import yaml

from scripts import gazette_checkpoint as cp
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
        (
            "TEBLİĞLER",
            "6446 Sayılı Elektrik Piyasası Kanununun 16 ncı Maddesi "
            "Uyarınca 2027 Yılında Uygulanacak İdari Para Cezaları Hakkında Tebliğ",
            "i.htm",
            "rule",
        ),
        (
            "YÖNETMELİKLER",
            "Elektrik, Su ve Gaz Sayaçları Muayene Yönetmeliğinde Değişiklik",
            "j.htm",
            "rule",
        ),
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
    omnibus = (
        "<body>5 Aralık 2026 CUMARTESİ Resmî Gazete Sayı : 33451 (Mükerrer) "
        "KANUN Kanun No. 7599 MADDE 1- 6446 sayılı Kanun değişti.</body>"
    ).encode()
    day_html = FIHRIST.format(
        hdr="05 Aralık 2026 Tarihli ve 33451 Sayılı Resmî Gazete",
        muk='<a href="/fihrist?tarih=2026-12-05&amp;mukerrer=1">M1</a>',
        sub="YÖNETMELİKLER",
        href="https://www.resmigazete.gov.tr/eskiler/2026/12/20261205-10.htm",
        title="Elektrik Piyasası Dengeleme ve Uzlaştırma Yönetmeliği",
    )
    muk_html = FIHRIST.format(
        hdr="05 Aralık 2026 Tarihli ve 33451 Sayılı Resmî Gazete 1. Mükerrer",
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
    day = date(2026, 12, 5)
    scans = w.watch_gazette(day, ids, lambda u: pages.get(u, empty), {})
    assert not scans[day].errors
    found = list(scans[day].findings.values())
    assert len(found) == 2
    assert "15 dakika oldu" in found[0].excerpt
    assert "balancing.quarterHour" in found[0].rows
    assert found[1].url.endswith("20261205M1-1.htm")
    assert scans[date(2026, 12, 4)].errors


def test_publish_issues_dedupes_via_gh_and_marks_unplaced() -> None:
    calls: list[list[str]] = []

    def fake_gh(args: list[str]) -> str:
        calls.append(args)
        if args[0] == "api":
            assert "state=all" in args[-1]
            assert "--paginate" in args
            return json.dumps([{"body": "<!-- market-rule-watch: rg:old -->"}])
        return ""

    findings = [
        w.Finding("rg:old", "Old", "2026-12-20", "https://a", "x", ()),
        w.Finding("rg:new", "15129", "2026-12-23", "https://b", w.PDF_NOTE, ()),
    ]
    confirmed: set[str] = set()
    w.publish_issues(findings, "org/repo", confirmed, gh=fake_gh)
    assert confirmed == {"rg:new", "rg:old"}
    assert [c[:2] for c in calls] == [
        ["api", "--paginate"],
        ["label", "create"],
        ["issue", "create"],
    ]
    body = calls[2][calls[2].index("-b") + 1]
    assert "<!-- market-rule-watch: rg:new -->" in body
    assert "- not placed" in body


def index(
    day: str,
    title: str = "Üniversite",
    edition: int = 0,
    supplements: int = 0,
    sub: str = "YÖNETMELİKLER",
    item: str = "1.pdf",
) -> bytes:
    suffix = f" {edition}. Mükerrer" if edition else ""
    links = "".join(
        f'<a href="/fihrist?tarih={day}&amp;mukerrer={i}">M{i}</a>'
        for i in range(1, supplements + 1)
    )
    d = date.fromisoformat(day)
    prefix = f"M{edition}" if edition else ""
    label = f"{d:%d} {w.MONTHS_TR[d.month - 1]} {d.year}"
    return FIHRIST.format(
        hdr=f"{label} Tarihli ve 33474 Sayılı Resmî Gazete{suffix}",
        muk=links,
        sub=sub,
        title=title,
        href=f"/eskiler/{d:%Y/%m/%Y%m%d}{prefix}-{item}",
    ).encode()


class Runner:
    def __init__(self, root: Path) -> None:
        self.file = root / "gazette.json"
        self.pages: dict[str, bytes] = {}
        self.runs: list[dict[str, Any]] = [
            {"id": 1, "updated_at": "01", "display_title": "Market rules watch"}
        ]
        self.previous: dict[str, Any] | None = None
        self.snapshots: dict[str, bytes] = {}
        self.uploads: list[str] = []
        self.expired: set[int] = set()
        self.issues: list[str] = []
        self.fail_at = -1
        self.urls: list[str] = []
        self.outage = False
        self.broken_register = False

    def fetch(self, url: str) -> tuple[bytes, dict[str, str]]:
        if url.endswith("market-rules.json"):
            if self.broken_register:
                raise TimeoutError
            return (w.ROOT / "src/pyracast/market_rules/migrations/TR.json").read_bytes(), {}
        self.urls.append(url)
        if self.outage:
            raise TimeoutError
        key = url.split("tarih=")[-1].split("/")[-1]
        if key in self.pages:
            return self.pages[key], {}
        return index(key), {}

    def gh(self, exe: str, args: list[str], cwd: Path | None = None) -> str:
        if exe == "node":
            return '{"plan.test": [{}]}'
        if args[0] == "api":
            return "\n".join(self.issues)
        if args[0] == "issue":
            if len(self.issues) == self.fail_at:
                raise RuntimeError("issue write failed")
            self.issues.append(args[args.index("-b") + 1])
        return ""

    def api(self, path: str) -> bytes:
        if path.startswith("workflows/market-rules-watch.yml/runs?branch=main&status=completed"):
            return json.dumps({"workflow_runs": self.runs}).encode()
        run = int(path.split("/")[1])
        if path.startswith("artifacts/"):
            return self.snapshots[self.uploads[run - 1]]
        if path.startswith(f"runs/{run}/attempts/"):
            assert self.previous
            assert self.previous["id"] == run
            assert path.endswith(f"/{self.previous['run_attempt']}")
            return json.dumps(self.previous).encode()
        if path == f"runs/{run}/jobs?filter=all&per_page=100":
            metadata = self.previous or next(r for r in self.runs if r["id"] == run)
            jobs = []
            for attempt in range(1, metadata["run_attempt"] + 1):
                uploaded = f"gazette-{run}-{attempt}" in self.uploads
                step = {
                    "name": "Preserve complete and pending dates even on failure",
                    "conclusion": "success" if uploaded else "skipped",
                }
                jobs.append({"run_attempt": attempt, "steps": [step]})
            return json.dumps({"jobs": jobs, "total_count": len(jobs)}).encode()
        assert path == f"runs/{run}/artifacts?per_page=100"
        artifacts = [
            {
                "id": i,
                "name": name,
                "created_at": f"{i * 2:02}",
                "expired": run in self.expired,
                "digest": "sha256:" + hashlib.sha256(self.snapshots[name]).hexdigest(),
            }
            for i, name in enumerate(self.uploads, 1)
            if name.startswith(f"gazette-{run}-") and name in self.snapshots
        ]
        return json.dumps({"artifacts": artifacts}).encode()

    def store_snapshot(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            z.writestr("gazette.json", self.file.read_bytes())
        name = json.loads(self.file.read_bytes())["name"]
        self.snapshots[name] = buffer.getvalue()
        self.uploads.append(name)
        self.file.unlink()

    def advance(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.store_snapshot()
        self.runs.extend(
            [
                {
                    "id": 2,
                    "display_title": "Gazette coverage",
                    "updated_at": "02",
                    "created_at": "2026-12-27T15:15:00Z",
                    "run_attempt": 1,
                    "conclusion": "failure",
                },
                {"id": 3, "display_title": "Gazette preview", "updated_at": "03"},
                {
                    "id": 4,
                    "display_title": "Gazette coverage",
                    "updated_at": "04",
                    "run_attempt": 1,
                    "conclusion": "failure",
                    "created_at": "2026-12-28T15:15:00Z",
                },
            ]
        )
        monkeypatch.setenv("GITHUB_RUN_ID", "4")

    def receipt(self, day: str) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.file.read_bytes())["days"][day]
        return data


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Runner:
    r = Runner(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_RUN_ID", "2")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.delenv("RECOVER_FROM", raising=False)
    monkeypatch.setattr(w, "http_get", r.fetch)
    monkeypatch.setattr(w, "_run", r.gh)
    monkeypatch.setattr(cp, "api", r.api)
    return r


def run_at(monkeypatch: pytest.MonkeyPatch, when: str, *args: str) -> int:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Self:
            return cls.fromisoformat(when).replace(tzinfo=tz)

    monkeypatch.setattr(w, "datetime", Clock)
    return w.main(list(args))


@pytest.mark.parametrize(
    "page",
    [
        b"<html>maintenance</html>",
        index("2026-12-21"),
        index("2026-12-22", edition=1),
        index("2026-12-22").replace(b"href=", b"lost="),
    ],
)
def test_a_broken_final_index_cannot_hide_behind_six_readable_days(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, page: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    runner.pages["2026-12-22"] = page
    assert run_at(monkeypatch, "2026-12-28T09:15") == 0
    assert run_at(monkeypatch, "2026-12-28T18:15") == 1
    assert "2026-12-22: Gazette coverage overdue" in capsys.readouterr().err
    assert runner.receipt("2026-12-22")["checked"] is None


@pytest.mark.parametrize("slot", ["09:15", "18:15"])
def test_red_or_dropped_last_slot_recovers_on_actual_date(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, slot: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runner.pages["2026-12-22"] = b""
    assert run_at(monkeypatch, f"2026-12-28T{slot}") == int(slot == "18:15")
    runner.advance(monkeypatch)
    assert run_at(monkeypatch, "2026-12-30T09:15") == 1
    assert "no checkpoint on 2026-12-29" in capsys.readouterr().out
    runner.pages.clear()
    assert run_at(monkeypatch, "2026-12-30T18:15") == 0
    assert "Recovered 2026-12-22 on 2026-12-30" in capsys.readouterr().out


def test_late_supplement_invalidates_only_its_day_even_if_later_unlisted(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = "2026-12-22"
    assert run_at(monkeypatch, "2026-12-23T18:15") == 0
    assert runner.receipt("2026-12-23")["checked"] is None
    runner.advance(monkeypatch)
    runner.pages[day] = b""
    assert run_at(monkeypatch, "2026-12-28T18:15") == 0
    runner.pages[day] = index(day, supplements=1)
    runner.pages[f"{day}&mukerrer=1"] = index(day)
    assert run_at(monkeypatch, "2026-12-28T18:15") == 1
    assert runner.receipt(day)["editions"] == [1]
    assert not runner.receipt(day)["checked"]
    runner.store_snapshot()
    runner.runs[-1].update(run_attempt=1, conclusion="failure")
    monkeypatch.setenv("GITHUB_RUN_ID", "6")
    runner.pages[day] = index(day)
    assert run_at(monkeypatch, "2026-12-29T09:15") == 1
    runner.pages[f"{day}&mukerrer=1"] = index(day, "Elektrik Piyasası", edition=1)
    assert run_at(monkeypatch, "2026-12-29T09:15") == 0
    assert "20261222M1-1.pdf" in runner.issues[0]


def test_omnibus_needs_full_body_and_optional_excerpt_can_fail(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = "2026-12-22"
    runner.pages[day] = index(day, "Bazı Kanunlarda Değişiklik", sub="KANUN", item="1.htm")
    runner.pages["20261222-1.htm"] = b"<body>maintenance</body>"
    runner.pages["2026-12-28"] = index("2026-12-28", "Elektrik Piyasası", item="2.htm")
    assert run_at(monkeypatch, "2026-12-28T18:15") == 1
    assert len(runner.issues) == 1
    assert "20261228-2.htm" in runner.issues[0]
    runner.advance(monkeypatch)
    runner.pages[day] = index(day)
    assert run_at(monkeypatch, "2026-12-29T09:15") == 1
    runner.pages[day] = index(day, "Bazı Kanunlarda Değişiklik", sub="KANUN", item="1.htm")
    runner.pages["20261222-1.htm"] = (
        "<body>22 Aralık 2026 SALI Resmî Gazete Sayı : 33468 KANUN Kanun No. 7599 MADDE 1- "
        + "A" * 51000
        + " MADDE 2- 6446 sayılı Kanun</body>"
    ).encode()
    assert run_at(monkeypatch, "2026-12-29T09:15") == 0
    assert len(runner.issues) == 2
    assert "20261222-1.htm" in runner.issues[1]


def test_no_issue_needs_the_requested_day_and_supplements_need_their_number(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = "2026-10-29"
    notice = (
        """<html><div class='html-subtitle'>Kararname Numarası:10)"uyarınca """
        "bugün Resmî Gazete yayımlanmamaktadır.</div>"
        """<script>defaultDate: '2026-10-29'</script></html>"""
    )
    runner.pages[day] = notice.encode()
    assert run_at(monkeypatch, "2026-11-04T18:15") == 0
    runner.pages[day] = notice.replace(day, "2026-10-28").encode()
    assert run_at(monkeypatch, "2026-11-04T18:15") == 1
    day = "2025-12-31"
    runner.pages[day] = index(day, supplements=6)
    for i in range(1, 7):
        runner.pages[f"{day}&mukerrer={i}"] = index(day, edition=i)
    assert run_at(monkeypatch, "2026-01-06T18:15") == 0
    assert runner.receipt(day)["editions"] == list(range(1, 7))
    runner.pages[f"{day}&mukerrer=6"] = index(day, edition=5)
    assert run_at(monkeypatch, "2026-01-06T18:15") == 1


def test_outage_retries_once_and_dry_run_never_writes(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner.pages["2026-12-28"] = index("2026-12-28", "Elektrik Piyasası")
    assert run_at(monkeypatch, "2026-12-28T09:15", "--dry-run") == 0
    assert not runner.issues
    assert not runner.file.exists()
    runner.outage = True
    runner.urls.clear()
    assert run_at(monkeypatch, "2026-12-28T09:15") == 1
    assert len(runner.urls) == 14
    assert runner.urls[:7] == runner.urls[7:]


def test_register_and_interrupted_publication_leave_unpublished_days_pending(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    for d in ("2026-12-22", "2026-12-23"):
        runner.pages[d] = index(d, "Elektrik Piyasası")
    runner.broken_register = True
    assert run_at(monkeypatch, "2026-12-28T09:15") == 1
    assert not runner.issues
    runner.broken_register = False
    runner.fail_at = 1
    assert run_at(monkeypatch, "2026-12-28T09:15") == 1
    assert runner.receipt("2026-12-23")["checked"] == "2026-12-28"
    assert runner.receipt("2026-12-22")["checked"] is None
    runner.advance(monkeypatch)
    runner.fail_at = -1
    assert run_at(monkeypatch, "2026-12-29T09:15") == 0
    assert len(runner.issues) == 2


def test_damaged_artifact_blocks_replacement(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_at(monkeypatch, "2026-12-28T09:15") == 0
    runner.advance(monkeypatch)
    runner.snapshots["gazette-2-1"] = b"damaged"
    assert run_at(monkeypatch, "2026-12-29T09:15") == 1
    assert not runner.file.exists()


def test_watch_upload_survives_failure_but_never_a_preview() -> None:
    workflow = yaml.safe_load((w.ROOT / ".github/workflows/market-rules-watch.yml").read_text())
    assert workflow["concurrency"] == {"group": "market-rules-watch", "cancel-in-progress": False}
    job = workflow["jobs"]["watch"]
    assert job["permissions"]["actions"] == "read"
    upload = job["steps"][-1]
    assert upload["name"] == cp.UPLOAD_STEP
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert "!cancelled() && !inputs.dry_run" in upload["if"]
    assert upload["with"]["retention-days"] == 30
    assert upload["with"]["name"] == "gazette-${{ github.run_id }}-${{ github.run_attempt }}"


def test_a_large_issue_scans_every_link_once_and_reruns_without_duplicates(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = "2026-12-23"
    items = "".join(
        f'<div class="fihrist-item"><a href="/eskiler/2026/12/20261223-{i}.pdf">'
        f"Elektrik Piyasası {i}</a></div>"
        for i in range(2, 141)
    )
    notices = '<div class="card-title html-title">İLÂN BÖLÜMÜ'.encode()
    runner.pages[day] = index(day, "Elektrik Piyasası").replace(notices, items.encode() + notices)
    assert run_at(monkeypatch, "2026-12-28T09:15") == 0
    assert len(runner.urls) == 7
    assert len(runner.receipt(day)["links"]) == 140
    runner.advance(monkeypatch)
    runner.previous = runner.runs.pop()
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert run_at(monkeypatch, "2026-12-28T18:15") == 0
    assert len(runner.issues) == 140
    assert json.loads(runner.file.read_bytes())["name"] == "gazette-4-2"


def test_a_long_pause_keeps_unattempted_gaps_until_the_next_batch(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_at(monkeypatch, "2026-12-01T18:15") == 0
    runner.advance(monkeypatch)
    runner.urls.clear()
    assert run_at(monkeypatch, "2026-12-28T09:15") == 1
    assert len(runner.urls) == 14
    assert runner.receipt("2026-12-20")["attempted"] is None
    assert runner.receipt("2026-12-20")["checked"] is None


def test_missing_snapshots_require_explicit_recovery(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_at(monkeypatch, "2026-12-28T09:15") == 0
    runner.advance(monkeypatch)

    runner.snapshots.clear()
    assert run_at(monkeypatch, "2026-12-29T09:15") == 1
    assert not runner.file.exists()
    monkeypatch.setenv("RECOVER_FROM", "2026-12-21")
    assert run_at(monkeypatch, "2026-12-29T09:15") == 0
    assert any(url.endswith("2026-12-21") for url in runner.urls)


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_failure_before_upload_preserves_last_receipts(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, conclusion: str
) -> None:
    assert run_at(monkeypatch, "2026-12-28T09:15") == 0
    runner.advance(monkeypatch)
    runner.runs[-1].update(run_attempt=1, conclusion=conclusion)
    monkeypatch.setenv("GITHUB_RUN_ID", "6")
    runner.pages["2026-12-23"] = b""
    assert run_at(monkeypatch, "2026-12-29T18:15") == 0
    assert runner.receipt("2026-12-23")["checked"] == "2026-12-28"


@pytest.mark.parametrize("conclusion", ["cancelled", "failure"])
def test_interrupted_rerun_does_not_rewind_newer_evidence(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, conclusion: str
) -> None:
    assert run_at(monkeypatch, "2026-12-28T09:15") == 0
    runner.advance(monkeypatch)
    assert run_at(monkeypatch, "2026-12-29T09:15") == 0
    runner.store_snapshot()
    runner.runs[-1].update(run_attempt=1, conclusion="success")
    runner.runs[1].update(run_attempt=2, updated_at="05", conclusion=conclusion)
    monkeypatch.setenv("GITHUB_RUN_ID", "6")
    runner.pages["2026-12-28"] = b""
    assert run_at(monkeypatch, "2026-12-30T09:15") == 0
    assert runner.receipt("2026-12-28")["checked"] == "2026-12-29"


def test_pdf_issue_places_register_rows_from_the_decision_title(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = "2026-12-28"
    runner.pages[day] = index(
        day,
        "Enerji Piyasası Düzenleme Kurulunun Lisanssız Mahsuplaşma Kararı",
        sub="KURUL KARARLARI",
    )
    assert run_at(monkeypatch, "2026-12-28T09:15") == 0
    assert "kupst.tolerance.unlicensedDistribution" in runner.issues[0]
    assert "kupst.coefficient.unlicensedTransmission" in runner.issues[0]


@pytest.mark.parametrize("lost", ["expired", "missing"])
def test_lost_successful_checkpoint_blocks_fallback_to_an_older_upload(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    assert run_at(monkeypatch, "2026-12-28T09:15") == 0
    runner.advance(monkeypatch)
    assert run_at(monkeypatch, "2026-12-29T09:15") == 0
    runner.store_snapshot()
    runner.runs[-1].update(run_attempt=1, conclusion="success")
    monkeypatch.setenv("GITHUB_RUN_ID", "6")
    if lost == "expired":
        runner.expired.add(4)
    else:
        del runner.snapshots["gazette-4-1"]
    assert run_at(monkeypatch, "2026-12-30T09:15") == 1
    assert not runner.file.exists()


@pytest.mark.parametrize("recovery", [False, True])
def test_same_run_reruns_keep_the_late_supplement_until_read(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, recovery: bool
) -> None:
    day = "2026-12-22"
    supplement = f"{day}&mukerrer=1"
    assert run_at(monkeypatch, "2026-12-27T18:15") == 0
    runner.advance(monkeypatch)
    if recovery:
        monkeypatch.setenv("RECOVER_FROM", day)
    runner.pages[day] = index(day, supplements=1)
    runner.pages[supplement] = b""
    assert run_at(monkeypatch, "2026-12-28T18:15") == 1
    runner.store_snapshot()
    runner.previous = runner.runs.pop()
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    runner.pages[day] = b""
    runner.urls.clear()
    assert run_at(monkeypatch, "2026-12-28T18:30") == 1
    assert any(url.endswith(supplement) for url in runner.urls)
    assert runner.receipt(day)["editions"] == [1]
    assert runner.receipt(day)["checked"] is None
    runner.store_snapshot()
    runner.previous.update(run_attempt=2, updated_at="06")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    runner.pages[day] = index(day)
    runner.pages[supplement] = index(day, "Elektrik Piyasası", edition=1)
    assert run_at(monkeypatch, "2026-12-28T19:00") == 0
    assert runner.receipt(day)["checked"] == "2026-12-28"
    assert "20261222M1-1.pdf" in runner.issues[0]


@pytest.mark.parametrize("same_run", [False, True])
def test_interrupted_first_run_rescans_its_window_after_a_skipped_day(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, same_run: bool
) -> None:
    first = {
        "id": 2,
        "display_title": "Gazette coverage",
        "run_attempt": 1,
        "conclusion": "failure",
        "created_at": "2026-12-27T22:15:00Z",
        "updated_at": "2026-12-27T22:16:00Z",
    }
    if same_run:
        runner.previous = first
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    else:
        runner.runs.append(first)
        monkeypatch.setenv("GITHUB_RUN_ID", "4")
    assert run_at(monkeypatch, "2026-12-30T09:15") == 0
    assert {url.split("tarih=")[1] for url in runner.urls} == {
        f"2026-12-{day}" for day in range(22, 31)
    }
    assert json.loads(runner.file.read_bytes())["days"]["2026-12-24"]["checked"] == "2026-12-30"


def test_lost_red_upload_cannot_be_mistaken_for_a_checkout_failure(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_at(monkeypatch, "2026-12-27T18:15") == 0
    runner.advance(monkeypatch)
    runner.pages["2026-12-22"] = index("2026-12-22", supplements=1)
    runner.pages["2026-12-22&mukerrer=1"] = b""
    assert run_at(monkeypatch, "2026-12-28T18:15") == 1
    runner.store_snapshot()
    del runner.snapshots["gazette-4-1"]
    monkeypatch.setenv("GITHUB_RUN_ID", "6")
    runner.urls.clear()
    assert run_at(monkeypatch, "2026-12-29T09:15") == 1
    assert not runner.urls
    assert not runner.file.exists()
