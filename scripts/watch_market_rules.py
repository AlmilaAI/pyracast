# ruff: noqa: RUF001 -- Turkish regulatory terms contain dotless i and en-dashes.
import argparse
import html
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

USER_AGENT = "pyracast-market-rule-watch/1.0 (+https://pyracast.app)"
ISTANBUL = ZoneInfo("Europe/Istanbul")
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
# epdk.gov.tr refuses plain HTTP clients (HTTP 418); binding EPDK acts appear in Resmi Gazete.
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
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    req = urllib.request.Request(  # noqa: S310 -- scheme restricted to https above
        url, headers={"User-Agent": USER_AGENT, "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.5"}
    )
    with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:  # noqa: S310
        return resp.read(), {k.lower(): v for k, v in resp.headers.items()}


def decode_html(raw: bytes, headers: dict[str, str]) -> str:
    for src in (headers.get("content-type", ""), raw[:4096].decode("ascii", errors="ignore")):
        if m := re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", src, re.I):
            return raw.decode(m.group(1), errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1254", errors="replace")


def plain_text(fragment: str, limit: int = 350) -> str:
    cleaned = re.sub(r"<(script|style|head)\b[^>]*>.*?</\1>", " ", fragment, flags=re.I | re.S)
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", cleaned))).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _run(exe: str, args: list[str], cwd: Path | None = None) -> str:
    if not (path := shutil.which(exe)):
        raise FileNotFoundError(f"{exe} not found on PATH")
    return subprocess.check_output([path, *args], cwd=cwd, text=True)  # noqa: S603


def load_register(root: Path = ROOT, fetch: FetchFn = http_get) -> dict[str, list[dict[str, Any]]]:
    code = (
        'import("./web/content-tools/market-register.ts")'
        ".then(m => console.log(JSON.stringify(m.loadMarketRegister())))"
    )
    out = _run("node", ["--disable-warning=MODULE_TYPELESS_PACKAGE_JSON", "-e", code], root)
    data: dict[str, list[dict[str, Any]]] = json.loads(out)
    raw, _ = fetch("https://pyracast.app/market-rules.json")
    rates: dict[str, dict[date, dict[str, Any] | None]] = {}
    for row in json.loads(raw)["decisions"]:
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


def parse_fihrist(body: str, day: date) -> tuple[bool, list[int], list[tuple[str, str, str, str]]]:
    unesc = html.unescape(body)
    expected = f"{day.day} {MONTHS_TR[day.month - 1]} {day.year}"
    muks = sorted(
        {int(n) for n in re.findall(rf"tarih={day}(?:&amp;|&)mukerrer=(\d+)", body, re.I)}
    )
    if expected not in unesc[:15000]:
        return False, muks, []
    sec, sub, items = "", "", []
    for part in body.split("<div")[1:]:
        attributes, _, rest = part.partition(">")
        inner = rest.partition("</div>")[0]
        txt = plain_text(inner, limit=1000)
        if "html-title" in attributes:
            sec, sub = txt, ""
        elif "html-subtitle" in attributes:
            sub = txt
        elif "fihrist-item" in attributes and (href := re.search(r'href="([^"]+)"', inner, re.I)):
            url = urllib.parse.urljoin(GAZETTE, html.unescape(href.group(1)))
            items.append((sec, sub, re.sub(r"^[\s–-]+", "", txt).strip(), url))
    return True, muks, items


def classify_rg(section: str, subsection: str, title: str, url: str) -> str | None:
    if "ilan bölümü" in fold_tr(section):
        return None
    tf, sf = fold_tr(title), fold_tr(subsection)
    if "enerji piyasası düzenleme kurulu" in tf and "kurul karar" in sf:
        return "epdk"
    if RG_EXCLUDE.search(tf):
        return None
    if RG_INCLUDE.search(tf):
        return "rule"
    return "omnibus" if sf in ("kanun", "kanunlar") and url.lower().endswith(".htm") else None


def watch_gazette(
    today: date, rule_ids: tuple[str, ...], fetch: FetchFn, days: int = 7
) -> tuple[list[Finding], list[str]]:
    findings: list[Finding] = []
    errors: list[str] = []
    seen: set[str] = set()
    total = 0
    for offset in range(days):
        day = today - timedelta(days=offset)
        base = f"{GAZETTE}/fihrist?tarih={day}"
        try:
            ok, muks, items = parse_fihrist(decode_html(*fetch(base)), day)
        except Exception as exc:
            errors.append(f"Resmî Gazete {day}: {exc}")
            continue
        for num in muks if ok else []:
            try:
                items.extend(parse_fihrist(decode_html(*fetch(f"{base}&mukerrer={num}")), day)[2])
            except Exception as exc:
                errors.append(f"Resmî Gazete {day} M{num}: {exc}")
        total += len(items)
        for sec, sub, title, url in items:
            kind = None if url in seen else classify_rg(sec, sub, title, url)
            if kind is None:
                continue
            excerpt, ctx, is_htm = PDF_NOTE, title, url.lower().endswith(".htm")
            if is_htm:
                try:
                    text = plain_text(decode_html(*fetch(url)), limit=50000)
                    if kind == "omnibus" and not OMNIBUS_RE.search(fold_tr(text)):
                        continue
                    m = re.search(r"(MADDE\s+1\s*[-–—:].+?)(?:\s+MADDE\s+2\s*[-–—:]|$)", text)
                    excerpt = plain_text(m.group(1) if m else text)
                    ctx = f"{title} {excerpt}"
                except Exception as exc:
                    errors.append(f"Resmî Gazete item {url}: {exc}")
                    if kind == "omnibus":
                        continue
                    excerpt = f"Could not fetch HTML ({exc}); open the link."
            seen.add(url)
            rows = () if kind == "epdk" and not is_htm else rows_touched(ctx, rule_ids)
            findings.append(Finding(f"rg:{url}", title, str(day), url, excerpt, rows))
    if total == 0 and not errors:
        errors.append(f"Resmî Gazete returned 0 items across {days} days ending {today}.")
    return findings, errors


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
    findings: list[Finding], repo: str, gh: RunGhFn = lambda a: _run("gh", a)
) -> list[str]:
    base = ["-R", repo, "-l", LABEL]
    listed = gh(["issue", "list", *base, "-s", "all", "-L", "1000", "--json", "body"])
    seen = {
        k for item in json.loads(listed) for k in MARKER_RE.findall(str(item.get("body") or ""))
    }
    pending = [f for f in findings if f.key not in seen]
    if pending:
        gh(["label", "create", LABEL, "--force", "-R", repo])
    for f in pending:
        title = f"[Market rule] {f.day}: {f.title}"
        title = title if len(title) <= 180 else title[:179].rstrip() + "…"
        gh(["issue", "create", *base, "-t", title, "-b", format_body(f)])
    return [f.key for f in pending]


def run_watch(
    today: date, fetch: FetchFn = http_get, root: Path = ROOT
) -> tuple[list[Finding], list[str]]:
    expiries: list[Finding] = []
    errors: list[str] = []
    rule_ids: tuple[str, ...] = ()
    try:
        rules = load_register(root, fetch)
        rule_ids = tuple(sorted(rules))
        expiries = expiring_rules(rules, today)
    except Exception as exc:
        errors.append(f"Register load failed: {exc}")
    rg_findings, rg_errors = watch_gazette(today, rule_ids, fetch)
    return expiries + rg_findings, errors + rg_errors


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watch Turkish power market rules.")
    parser.add_argument("--today", help="Override Istanbul date (YYYY-MM-DD).")
    parser.add_argument("--dry-run", action="store_true", help="Print findings without gh writes.")
    args = parser.parse_args(arguments)
    today = date.fromisoformat(args.today) if args.today else datetime.now(ISTANBUL).date()
    findings, errors = run_watch(today)
    if args.dry_run:
        for f in findings:
            print(f"{f.day} {f.title} -> {f.url}")
    else:
        if not (repo := os.environ.get("GITHUB_REPOSITORY", "").strip()):
            print("GITHUB_REPOSITORY is required unless --dry-run.", file=sys.stderr)
            return 1
        created = publish_issues(findings, repo)
        print(f"{today}: {len(findings)} findings, {len(created)} created, {len(errors)} errors.")
    for err in errors:
        print(f"ERROR: {err}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
