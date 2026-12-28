# ruff: noqa: RUF001 -- Turkish regulatory terms contain dotless i and en-dashes.
import argparse
import hashlib
import html
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from scripts import gazette_checkpoint as cp
else:
    import gazette_checkpoint as cp

USER_AGENT = "pyracast-market-rule-watch/1.0 (+https://pyracast.app)"
ROOT = Path(__file__).resolve().parents[1]
LABEL = "market-rules"
GAZETTE = "https://www.resmigazete.gov.tr"
MARKER_RE = re.compile(r"<!-- market-rule-watch: ([^\s>]+) -->")
MONTHS_TR = re.findall(
    r"\S+", "Ocak Şubat Mart Nisan Mayıs Haziran Temmuz Ağustos Eylül Ekim Kasım Aralık"
)
FOLD_TR = str.maketrans(
    {"İ": "i", "I": "ı", "Â": "a", "â": "a", "Î": "i", "î": "i", "Û": "u", "û": "u"}
)
RG_EXCLUDE = re.compile(r"kamulaştır|idari para cezaları|üniversitesi")
RG_INCLUDE = re.compile(
    r"dengeleme ve uzlaştırma|lisanssız elektrik|elektrik piyasas[ıa]|yenilenebilir enerji"
    r" kaynaklarının|yekdem|yeka|mahsuplaşma|küpst|küpsm|dengesizlik|şarj hizmeti"
    r"|depolama faaliyetleri|toplayıcılık|6446 sayılı|5346 sayılı"
)
OMNIBUS_RE = re.compile(
    r"6446 sayılı|5346 sayılı|elektrik piyasası kanun|dengeleme ve uzlaştırma"
    r"|lisanssız elektrik|yekdem|mahsuplaşma"
)
TOPIC_ROWS = (
    (r"dengeleme ve uzlaştırma|küpst|küpsm", ("kupst.", "plan.", "balancing.")),
    (r"lisanssız|mahsuplaşma", ("kupst.tolerance.unlicensed", "kupst.coefficient.unlicensed")),
    (r"depolama", ("kupst.tolerance.storage", "kupst.coefficient.storage")),
    (r"kgüp|gün içi|69/1", ("plan.updateAfterIntradayGate",)),
    (r"15 dakika|uzlaştırma dönemi|geçici madde 40", ("balancing.quarterHour",)),
)
PDF_NOTE = "Primary text is a Resmî Gazete PDF (scanned or custom font); open the link to read."
FetchFn = Callable[[str], tuple[bytes, dict[str, str]]]
RunGhFn = Callable[[list[str]], str]


@dataclass(frozen=True)
class Finding:
    key: str
    title: str
    day: str
    url: str
    excerpt: str
    rows: tuple[str, ...] = ()


def fold_tr(text: str) -> str:
    return text.translate(FOLD_TR).lower().replace("\u0307", "")


def http_get(url: str) -> tuple[bytes, dict[str, str]]:
    if not url.startswith("https://"):
        raise ValueError(f"Refusing non-HTTPS URL: {url}")
    if url.startswith(GAZETTE):
        time.sleep(0.25)
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    req = urllib.request.Request(  # noqa: S310 -- scheme restricted to https above
        url, headers={"User-Agent": USER_AGENT, "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.5"}
    )
    started = time.monotonic()
    phase = "open (DNS through response headers)"
    try:
        with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:  # noqa: S310
            phase = "read"
            print(f"{url} headers after {time.monotonic() - started:.2f}s")
            return resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except (urllib.error.URLError, TimeoutError) as exc:
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise TimeoutError(f"{phase}: {exc}") from exc
        raise


def decode_html(raw: bytes, headers: dict[str, str]) -> str:
    for src in (headers.get("content-type", ""), raw[:4096].decode("ascii", errors="ignore")):
        if m := re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", src, re.I):
            return raw.decode(m.group(1), errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1254", errors="replace")


def plain_text(fragment: str, limit: int | None = 350) -> str:
    cleaned = re.sub(r"<(script|style|head)\b[^>]*>.*?</\1>", " ", fragment, flags=re.I | re.S)
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", cleaned))).strip()
    return text if limit is None or len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _run(exe: str, args: list[str], cwd: Path | None = None) -> str:
    if not (path := shutil.which(exe)):
        raise FileNotFoundError(f"{exe} not found on PATH")
    return subprocess.check_output([path, *args], cwd=cwd, text=True, timeout=25)  # noqa: S603


def load_register(root: Path = ROOT, fetch: FetchFn = http_get) -> dict[str, list[dict[str, Any]]]:
    code = (
        'import("./web/content-tools/market-register.ts")'
        ".then(m => console.log(JSON.stringify(m.loadMarketRegister())))"
    )
    out = _run("node", ["--disable-warning=MODULE_TYPELESS_PACKAGE_JSON", "-e", code], root)
    data: dict[str, list[dict[str, Any]]] = json.loads(out)
    raw, _ = fetch("https://pyracast.app/market-rules.json")
    rates: dict[str, dict[date, dict[str, Any] | None]] = {}
    snapshot = json.loads(raw)
    decisions = snapshot["decisions"]
    payload = json.dumps(decisions, ensure_ascii=False, separators=(",", ":"))
    if not data or hashlib.sha256(payload.encode()).hexdigest() != snapshot["checksum"]:
        raise ValueError("Missing guide rules or damaged market export")
    for row in decisions:
        for code, (value, _unit) in row["values"].items():
            start = date.fromisoformat(row["firstDay"])
            rates.setdefault(code, {})[start] = (
                None
                if value is None
                else {
                    "validFrom": str(start),
                    "source": row["source"],
                    "article": row["article"],
                    "appliesTo": code,
                }
            )
    if not rates:
        raise ValueError("Empty market register")
    for code, by_day in rates.items():
        versions: list[dict[str, Any]] = []
        for day, current in sorted(by_day.items()):
            if versions and "validUntil" not in versions[-1]:
                versions[-1]["validUntil"] = str(day - timedelta(days=1))
            if current:
                versions.append(current)
        if versions:
            data[code] = versions
    return data


def rows_touched(text: str, rule_ids: tuple[str, ...]) -> tuple[str, ...]:
    folded = fold_tr(text)
    hits = [
        r for pat, ps in TOPIC_ROWS if re.search(pat, folded) for r in rule_ids if r.startswith(ps)
    ]
    return tuple(dict.fromkeys(hits))


def expiring_rules(
    rules: dict[str, list[dict[str, Any]]], today: date, days: int = 30
) -> list[Finding]:
    horizon, day_s, out = today + timedelta(days=days), str(today), []
    for rid, versions in sorted(rules.items()):
        last = versions[-1]
        if (
            isinstance(until := last.get("validUntil"), str)
            and date.fromisoformat(until) <= horizon
        ):
            left, url = (date.fromisoformat(until) - today).days, str(last["source"]["url"])
            key, title = f"expiry:{rid}:{until}", f"{rid} ends {until}"
            msg = f"`{rid}` ({last['appliesTo']}) ends on `{until}` ({left}d)."
            out.append(Finding(key, title, day_s, url, msg, (rid,)))
        if rid == "balancing.quarterHour":
            for v in versions:
                start = str(v["validFrom"])
                if today <= date.fromisoformat(start) <= horizon:
                    key, title = f"cutover:{rid}:{start}", f"{rid} starts {start}"
                    url, msg = str(v["source"]["url"]), f"`{rid}` starts `{start}`, ending hourly."
                    out.append(Finding(key, title, day_s, url, msg, (rid,)))
    return out


def day_label(day: date, *, padded: bool = False) -> str:
    number = day.strftime("%d") if padded else str(day.day)
    return f"{number} {MONTHS_TR[day.month - 1]} {day.year}"


def parse_fihrist(
    body: str, day: date, edition: int
) -> tuple[set[int], list[tuple[str, str, str, str]]]:
    page = html.unescape(body)
    supplements = {int(n) for n in re.findall(rf"tarih={day}&mukerrer=(\d+)", page)}
    if "</html>" not in page.lower() or "\ufffd" in page:
        raise ValueError("incomplete index")
    if (
        not edition
        and "fihrist-item" not in page
        and re.search(rf"""defaultDate:\s*['"]{day}['"]""", page)
        and "bugün Resmî Gazete yayımlanmamaktadır." in page
        and "Kararname Numarası:10" in page
    ):
        return supplements, []
    suffix = f" {edition}. Mükerrer" if edition else ""
    heading = (
        rf"{day_label(day, padded=True)} Tarihli ve \d+ Sayılı Resmî Gazete{re.escape(suffix)}"
    )
    if not re.search(rf">\s*{heading}\s*<", page):
        raise ValueError("wrong date or edition")
    items = []
    stem = f"{GAZETTE}/eskiler/{day:%Y/%m/%Y%m%d}" + (f"M{edition}" if edition else "")
    sec = sub = ""
    for part in body.split("<div")[1:]:
        attributes, _, rest = part.partition(">")
        inner, end, _ = rest.partition("</div>")
        txt = plain_text(inner, limit=None)
        if "html-title" in attributes:
            sec, sub = txt, ""
        elif "html-subtitle" in attributes:
            sub = txt
        elif "fihrist-item" in attributes:
            href = re.search(r"""href=["']([^"']+)["']""", inner, re.I)
            if not (sec and txt and href and end and "</a>" in inner):
                raise ValueError("malformed index entry")
            url = urllib.parse.urljoin(GAZETTE, html.unescape(href.group(1)))
            if url.startswith(f"{GAZETTE}/fihrist?tarih={day}&mukerrer="):
                continue
            if not url.startswith(stem + "-") and not (
                "ilan bölümü" in fold_tr(sec) and url.startswith(f"{GAZETTE}/ilan")
            ):
                raise ValueError(f"unexpected item URL {url}")
            items.append((sec, sub, re.sub(r"^[\s–-]+", "", txt).strip(), url))
    if not items:
        raise ValueError("empty index")
    return supplements, items


def classify_rg(section: str, subsection: str, title: str, url: str) -> str | None:
    if "ilan bölümü" in fold_tr(section):
        return None
    tf, sf = fold_tr(title), fold_tr(subsection)
    if "enerji piyasası düzenleme kurulu" in tf and "kurul karar" in sf:
        return "epdk"
    if "elektrik, su ve gaz sayaçları muayene" in tf or (
        "6446 sayılı elektrik piyasası" in tf and "idari para cezaları" in tf
    ):
        return "rule"
    if sf not in ("kanun", "kanunlar") and RG_EXCLUDE.search(tf):
        return None
    if RG_INCLUDE.search(tf):
        return "rule"
    if sf in ("kanun", "kanunlar"):
        return "omnibus" if url.lower().endswith((".htm", ".html")) else "rule"
    return None


@dataclass(frozen=True)
class Request:
    day: date
    edition: int
    url: str
    kind: str = "index"
    title: str = ""


@dataclass
class Scan:
    receipt: cp.Receipt
    editions: set[int] = field(default_factory=set)
    links: set[str] = field(default_factory=set)
    findings: dict[str, Finding] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def finding(self, request: Request, excerpt: str, context: str, ids: tuple[str, ...]) -> None:
        key = f"rg:{request.url}"
        self.findings[key] = Finding(
            key, request.title, str(request.day), request.url, excerpt, rows_touched(context, ids)
        )


def index_request(day: date, edition: int = 0) -> Request:
    suffix = f"&mukerrer={edition}" if edition else ""
    return Request(day, edition, f"{GAZETTE}/fihrist?tarih={day}{suffix}")


def read_index(
    scan: Scan, req: Request, body: str, queue: deque[Request], rule_ids: tuple[str, ...]
) -> None:
    supplements, items = parse_fihrist(body, req.day, req.edition)
    scan.editions.add(req.edition)
    for num in sorted(supplements - scan.receipt.editions):
        queue.append(index_request(req.day, num))
    scan.receipt.observe(supplements, set())
    for sec, sub, title, url in items:
        kind = classify_rg(sec, sub, title, url)
        if not kind or url in scan.links:
            continue
        scan.links.add(url)
        scan.receipt.observe(set(), {url})
        item = Request(req.day, req.edition, url, kind, title)
        if url.lower().endswith((".htm", ".html")):
            queue.append(item)
        else:
            scan.finding(item, PDF_NOTE, title, rule_ids)


def read_item(scan: Scan, req: Request, body: str, ids: tuple[str, ...]) -> None:
    text = plain_text(body, limit=None)
    if req.kind == "omnibus":
        number = re.match(r"(\d+)\b", req.title)
        law = re.search(r"Kanun No\.?\s*(\d+)", text, re.I)
        supplement = re.search(r"\((?:(\d+)\. )?Mükerrer\)", text[:120])
        edition = int(supplement.group(1) or 1) if supplement else 0
        if (
            not text.startswith(day_label(req.day) + " ")
            or not re.search(r"Resmî Gazete Sayı\s*:\s*\d+", text[:120])
            or edition != req.edition
            or not law
            or (number and law.group(1) != number.group(1))
            or not re.search(r"MADDE\s+1\s*[-–—:]", text, re.I)
            or "</body>" not in body.lower()
            or "\ufffd" in text
        ):
            raise ValueError("invalid law body")
        if not OMNIBUS_RE.search(fold_tr(text)):
            return
    match = re.search(r"(MADDE\s+1\s*[-–—:].+?)(?:\s+MADDE\s+2\s*[-–—:]|$)", text)
    scan.finding(req, plain_text(match.group(1) if match else text), f"{req.title} {text}", ids)


def watch_gazette(
    today: date, rule_ids: tuple[str, ...], fetch: FetchFn, history: dict[date, cp.Receipt]
) -> dict[date, Scan]:
    queue: deque[Request] = deque()
    scans = {}
    for day in cp.scan_dates(today, history):
        entry = history[day]
        entry.attempted = today
        scans[day] = Scan(entry)
        queue.append(index_request(day))
        queue.extend(index_request(day, n) for n in sorted(entry.editions))
    deadline = time.monotonic() + 300
    retried: set[str] = set()
    position = 0
    while queue:
        position += 1
        req = queue.popleft()
        scan = scans[req.day]
        started = time.monotonic()
        outcome = "OK"
        try:
            if started >= deadline:
                raise ValueError("scan budget exhausted")
            body = decode_html(*fetch(req.url))
            if req.kind == "index":
                read_index(scan, req, body, queue, rule_ids)
            else:
                read_item(scan, req, body, rule_ids)
        except Exception as exc:
            if isinstance(exc, TimeoutError) and req.url not in retried:
                outcome = f"timeout, retry once ({exc})"
                retried.add(req.url)
                queue.append(req)
            elif req.kind not in ("index", "omnibus"):
                outcome = f"WARNING: optional excerpt unavailable ({exc})"
                scan.finding(req, "Open the primary text at the link above.", req.title, rule_ids)
            else:
                outcome = f"WARNING: {exc}"
                scan.errors.append(f"{req.kind} M{req.edition} {req.url}: {exc}")
        elapsed = time.monotonic() - started
        print(f"{position} {req.day} M{req.edition} {req.url} {outcome} {elapsed:.2f}s")
    return scans


def format_body(f: Finding) -> str:
    rows = "\n".join(f"- `{r}`" for r in f.rows) if f.rows else "- not placed"
    return (
        f"<!-- market-rule-watch: {f.key} -->\n- **Date:** {f.day}\n- **Link:** {f.url}\n\n"
        f"### Changed sentence / excerpt\n> {f.excerpt}\n\n"
        f"### Register rows it may touch\n{rows}\n\n"
        "### Next step\nCompare the primary text with the register. Enter rates in the console "
        "with their first day and article. Update filing times, notices and guides on `content`.\n"
    )


def publish_issues(
    findings: list[Finding], repo: str, confirmed: set[str], gh: RunGhFn = lambda a: _run("gh", a)
) -> None:
    base = ["-R", repo, "-l", LABEL]
    path = f"repos/{repo}/issues?labels={LABEL}&state=all&per_page=100"
    listed = gh(["api", "--paginate", "--jq", ".[].body", path])
    confirmed.update(MARKER_RE.findall(listed))
    deadline = time.monotonic() + 120
    label_ready = False
    for f in findings:
        if f.key in confirmed:
            continue
        if time.monotonic() >= deadline:
            raise TimeoutError(f"publication budget exhausted at {f.key}")
        if not label_ready:
            gh(["label", "create", LABEL, "--force", "-R", repo])
            label_ready = True
        title = f"[Market rule] {f.day}: {f.title}"
        title = title if len(title) <= 180 else title[:179].rstrip() + "…"
        try:
            gh(["issue", "create", *base, "-t", title, "-b", format_body(f)])
        except Exception as exc:
            raise RuntimeError(f"{f.day} {f.key}: {exc}") from exc
        confirmed.add(f.key)


def assess(
    now: datetime, history: dict[date, cp.Receipt], scans: dict[date, Scan], confirmed: set[str]
) -> list[str]:
    errors = []
    today = now.date()
    last_day = cp.window(today)[-1]
    if not any(scan.editions for scan in scans.values()):
        errors.append(f"{today}: no valid Gazette index or no-issue notice")
    for day, scan in scans.items():
        receipt = scan.receipt
        problems = scan.errors.copy()
        for url in receipt.links - scan.links:
            problems.append(f"missing item {url}")
        for key in scan.findings.keys() - confirmed:
            problems.append(f"unpublished {key}")
        if problems:
            print(f"WARNING: {day} {'; '.join(problems)}", file=sys.stderr)
        elif day < today:
            receipt.checked = today
            if day < last_day:
                print(f"Recovered {day} on {today}")
    evening = (now.hour, now.minute) >= (18, 15)
    for day, receipt in sorted(history.items()):
        if not receipt.checked and (day < last_day or (day == last_day and evening)):
            reason = "waiting for catch-up"
            if day in scans:
                scan = scans[day]
                reason = next(iter(scan.errors), "missing or unpublished item")
            errors.append(f"{day}: Gazette coverage overdue ({reason})")
    return errors


def run_watch(now: datetime, history: dict[date, cp.Receipt], *, dry_run: bool) -> list[str]:
    today = now.date()
    errors: list[str] = []
    findings: list[Finding] = []
    ids: tuple[str, ...] = ()
    try:
        rules = load_register(ROOT, http_get)
        ids = tuple(sorted(rules))
        findings = expiring_rules(rules, today)
    except Exception as exc:
        errors.append(f"{today} register load failed: {exc}")
    scans = watch_gazette(today, ids, http_get, history)
    findings.extend(f for scan in scans.values() for f in scan.findings.values())
    confirmed: set[str] = set()
    if dry_run:
        for f in findings:
            print(f"{f.day} {f.key} {f.title}")
            confirmed.add(f.key)
    elif not errors and findings:
        try:
            publish_issues(findings, os.environ["GITHUB_REPOSITORY"], confirmed)
        except Exception as exc:
            errors.append(f"{today} publication failed: {exc}")
    errors.extend(assess(now, history, scans, confirmed))
    if not dry_run:
        cp.save(today, history)
    print(f"{today}: {len(findings)} findings, {len(errors)} errors.")
    return errors


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watch Turkish power market rules.")
    parser.add_argument("--today", help="Preview the final pass on an Istanbul date (YYYY-MM-DD).")
    parser.add_argument("--dry-run", action="store_true", help="Print findings without writes.")
    args = parser.parse_args(arguments)
    now = datetime.now(cp.ISTANBUL)
    if args.today:
        if not args.dry_run:
            parser.error("--today requires --dry-run")
        now = datetime.fromisoformat(f"{args.today}T18:15").replace(tzinfo=cp.ISTANBUL)
    print(f"{now.isoformat()} schedule={os.getenv('SCHEDULE')} client={USER_AGENT}")
    try:
        history: dict[date, cp.Receipt] = {}
        start = os.getenv("RECOVER_FROM")
        if start and (args.dry_run or os.getenv("GITHUB_RUN_ATTEMPT", "1") == "1"):
            first = date.fromisoformat(start)
            if first > now.date():
                raise ValueError("recovery date is in the future")
            history[first] = cp.Receipt()
        elif not args.dry_run or (os.getenv("GITHUB_RUN_ID") and not args.today):
            history = cp.restore(dry_run=args.dry_run)
        errors = run_watch(now, history, dry_run=args.dry_run)
    except Exception as exc:
        errors = [f"{now.date()} checkpoint failed: {exc}"]
    for err in errors:
        print(f"::error::{err}", file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
