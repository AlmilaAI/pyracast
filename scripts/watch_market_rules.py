# ruff: noqa: RUF001 -- Turkish regulatory terms contain dotless i and en-dashes.
import argparse
import html
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

USER_AGENT = "pyracast-market-rule-watch/1.0 (+https://pyracast.app)"
ISTANBUL = ZoneInfo("Europe/Istanbul")
ROOT = Path(__file__).resolve().parents[1]
REGISTER_PATH = ROOT / "web" / "src" / "lib" / "market-rules.ts"
MARKET_RULES_LABEL = "market-rules"
GAZETTE_WINDOW_DAYS = 7
FEED_WINDOW_DAYS = 30
EXPIRY_NOTICE_DAYS = 30
CUTOVER_RULE_IDS = frozenset({"balancing.quarterHour"})
REQUEST_TIMEOUT_SECONDS = 20.0
MARKER_PREFIX = "<!-- market-rule-watch: "
MARKER_SUFFIX = " -->"
MARKER_PATTERN = re.compile(r"<!-- market-rule-watch: ([^\s>]+) -->")

# Verified 2026-12-25: epdk.gov.tr returns HTTP 418 to plain HTTP clients on /, /robots.txt,
# and its JS loaders; legally binding EPDK regulations and decisions are watched via Resmi Gazete.
REFUSED_SOURCES: dict[str, str] = {
    "epdk.gov.tr": (
        "Refuses plain HTTP clients (HTTP 418); binding acts are watched via Resmi Gazete."
    ),
}

GAZETTE_ORIGIN = "https://www.resmigazete.gov.tr"
EPIAS_POSTS_URL = (
    "https://www.epias.com.tr/wp-json/wp/v2/posts"
    "?per_page=50&_fields=date,link,title,excerpt,content"
)
TEIAS_LIST_URL = "https://www.teias.gov.tr/duyurular"

TURKISH_MONTHS = {
    1: "Ocak",
    2: "Şubat",
    3: "Mart",
    4: "Nisan",
    5: "Mayıs",
    6: "Haziran",
    7: "Temmuz",
    8: "Ağustos",
    9: "Eylül",
    10: "Ekim",
    11: "Kasım",
    12: "Aralık",
}

TURKISH_FOLD_TABLE = str.maketrans(
    {
        "İ": "i",
        "I": "ı",
        "Â": "a",
        "â": "a",
        "Î": "i",
        "î": "i",
        "Û": "u",
        "û": "u",
    }
)

GAZETTE_TITLE_EXCLUDES = (
    "kamulaştır",
    "atama",
    "görevden",
    "özelleştir",
    "orman sınır",
    "teknoloji geliştirme",
    "sanayi bölgesi",
    "serbest bölge",
    "idari para cezaları",
    "üniversitesi",
    "elektrikli skuter",
    "kablosuz şarj",
    "batarya şarj",
    "usb tip-c",
    "ev ve büro",
    "çamaşır kurutma",
    "binalarda enerji performansı",
    "enerji kimlik belgesi",
    "elektrik, su ve gaz sayaç",
    "su, elektrik ve gaz sayaç",
    "4646 sayılı",
    "5307 sayılı",
    "5015 sayılı",
    "doğal gaz piyasası",
    "petrol piyasası",
    "sıvılaştırılmış petrol",
    "rüzgar kaynağına dayalı",
    "hidroelektrik santrali (hes)",
)

GAZETTE_TITLE_INCLUDES = (
    "dengeleme ve uzlaştırma",
    "lisanssız elektrik",
    "elektrik piyasası",
    "elektrik piyasasında",
    "yenilenebilir enerji kaynaklarının",
    "yekdem",
    "yeka",
    "mahsuplaşma",
    "küpst",
    "küpsm",
    "dengesizlik",
    "şarj hizmeti",
    "depolama faaliyetleri",
    "toplayıcılık",
    "6446 sayılı",
    "5346 sayılı",
)

OMNIBUS_LAW_KEYWORDS = (
    "6446 sayılı",
    "5346 sayılı",
    "elektrik piyasası kanun",
    "yenilenebilir enerji kaynaklarının elektrik",
    "dengeleme ve uzlaştırma",
    "lisanssız elektrik",
    "yekdem",
    "mahsuplaşma",
)

EPIAS_EXCLUDES = (
    "uzlaştırma bildirimi",
    "ön uzlaştırma bildirimi",
    "serbest tüketici",
    "planlı bakım",
    "organize yek-g",
    "avans ödeme",
    "teminat hesaplama",
    "takasbank ücret",
    "profil katsayıları",
    "mevsimsellik katsayıları",
    "toplayıcı hareketleri listelerinin",
    "işletmeye girecek yek belgeli",
    "karbon piyasalarına yönelik",
)

EPIAS_INCLUDES = (
    "yönetmelik",
    "kurul kararı",
    "usul ve esas",
    "küpst",
    "küpsm",
    "dengesizlik",
    "mahsuplaşma",
    "kgüp",
    "kudüp",
    "eak",
    "dengeleme ve uzlaştırma",
    "lisanssız",
    "depolama",
    "yekdem",
    "dahili bilgi platformu",
    "piyasa bozucu davranışlar rehberi",
    "şeffaflık platformu",
    "ticket (tgt)",
    "web servis",
)

TEIAS_EXCLUDES = (
    "ihale",
    "zeyilname",
    "kpss",
    "personel",
    "engelli işçi",
    "staj",
    "iş yeri eğitimi",
    "çevresel ve sosyal",
    "kapasite mekanizması",
    "erken pazar istişaresi",
)

TEIAS_INCLUDES = (
    "lisanssız",
    "yönetmelik",
    "kurul kararı",
    "usul ve esas",
    "şebeke yönetmeliği",
    "dengeleme",
    "yan hizmet",
    "depolama",
    "kgüp",
    "ytbs",
    "kapasite tahsis",
    "bağlantı",
)

SCANNED_PDF_NOTE = (
    "Primary document is a Resmî Gazete PDF (scanned image or custom font encoding); "
    "open the link to read and compare directly."
)

FetchFn = Callable[[str], tuple[bytes, dict[str, str]]]


@dataclass(frozen=True)
class RuleVersion:
    rule_id: str
    valid_from: str
    valid_until: str | None
    applies_to: str
    source_url: str
    read_on: str
    article: str


@dataclass(frozen=True)
class GazetteItem:
    published_on: str
    mukerrer: int | None
    header: str
    section: str
    subsection: str
    title: str
    url: str


@dataclass(frozen=True)
class Finding:
    key: str
    source: str
    title: str
    published_on: str
    url: str
    excerpt: str
    touched_rules: tuple[str, ...]
    gazette_header: str = ""


@dataclass(frozen=True)
class WatchReport:
    findings: tuple[Finding, ...]
    errors: tuple[str, ...]


def fold_tr(text: str) -> str:
    return text.translate(TURKISH_FOLD_TABLE).lower().replace("\u0307", "")


def http_get(url: str) -> tuple[bytes, dict[str, str]]:
    if not url.startswith("https://"):
        raise ValueError(f"Refusing non-HTTPS URL: {url}")
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    request = urllib.request.Request(  # noqa: S310 -- scheme restricted to https above
        url,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.5"},
    )
    with urllib.request.urlopen(  # noqa: S310 -- scheme restricted to https above
        request, timeout=REQUEST_TIMEOUT_SECONDS, context=context
    ) as response:
        headers = {k.lower(): v for k, v in response.headers.items()}
        return response.read(), headers


def decode_html(raw: bytes, headers: Mapping[str, str]) -> str:
    content_type = headers.get("content-type", "")
    header_match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type, re.IGNORECASE)
    if header_match:
        return raw.decode(header_match.group(1), errors="replace")
    head = raw[:4096].decode("ascii", errors="ignore")
    meta_match = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", head, re.IGNORECASE)
    if meta_match:
        return raw.decode(meta_match.group(1), errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1254", errors="replace")


def strip_html(fragment: str) -> str:
    without_noise = re.sub(
        r"<(script|style|head)\b[^>]*>.*?</\1>", " ", fragment, flags=re.IGNORECASE | re.DOTALL
    )
    text = re.sub(r"<[^>]+>", " ", without_noise)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def trim_sentence(text: str, limit: int = 350) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


# --- Fail-closed parser for web/src/lib/market-rules.ts ---

TS_TOKEN = re.compile(
    r"""
    (?P<ws>\s+)
    |(?P<comment>//[^\n]*|/\*.*?\*/)
    |(?P<spread>\.\.\.)
    |(?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
    |(?P<template>`(?:\\.|[^`\\])*`)
    |(?P<number>-?\d+(?:\.\d+)?)
    |(?P<ident>[A-Za-z_$][\w$]*)
    |(?P<punct>[{}\[\]:,;()=|?<>!.&/^*+-])
    """,
    re.VERBOSE | re.DOTALL,
)


class _TsParser:
    def __init__(self, source: str) -> None:
        self.source = source
        self.pos = 0
        self.tokens: list[tuple[str, str]] = []
        self.index = 0
        self.env: dict[str, Any] = {}

    def _next_token(self) -> tuple[str, str] | None:
        while self.pos < len(self.source):
            match = TS_TOKEN.match(self.source, self.pos)
            if match is None:
                snippet = self.source[self.pos : self.pos + 30]
                raise ValueError(f"Unsupported TypeScript token near {snippet!r}")
            self.pos = match.end()
            kind = match.lastgroup
            if kind in ("ws", "comment") or kind is None:
                continue
            return (kind, match.group())
        return None

    def peek(self, offset: int = 0) -> tuple[str, str] | None:
        target = self.index + offset
        while len(self.tokens) <= target:
            tok = self._next_token()
            if tok is None:
                return None
            self.tokens.append(tok)
        return self.tokens[target]

    def consume(self, expected: str | None = None) -> tuple[str, str]:
        token = self.peek()
        if token is None:
            raise ValueError("Unexpected end of TypeScript input")
        if expected is not None and token[1] != expected:
            raise ValueError(f"Expected {expected!r}, got {token[1]!r}")
        self.index += 1
        return token

    def skip_type_until(self, stops: set[str]) -> None:
        depth = 0
        while (token := self.peek()) is not None:
            _, value = token
            if value in ("{", "[", "("):
                depth += 1
            elif value in ("}", "]", ")"):
                if depth == 0 and value in stops:
                    return
                depth -= 1
            elif depth == 0 and value in stops:
                return
            self.index += 1

    def parse_value(self) -> Any:
        token = self.peek()
        if token is None:
            raise ValueError("Expected value in TypeScript expression")
        kind, value = token
        if kind == "string":
            self.index += 1
            return json.loads(value if value.startswith('"') else '"' + value[1:-1] + '"')
        if kind == "template":
            self.index += 1
            return self._eval_template(value[1:-1])
        if kind == "number":
            self.index += 1
            return float(value) if "." in value else int(value)
        if kind == "ident":
            self.index += 1
            if value == "true":
                return True
            if value == "false":
                return False
            if value == "null":
                return None
            if value not in self.env:
                raise ValueError(f"Unresolved identifier in market-rules.ts: {value!r}")
            return self.env[value]
        if value == "{":
            return self.parse_object()
        if value == "[":
            return self.parse_array()
        raise ValueError(f"Unsupported expression starting with {value!r}")

    def _eval_template(self, inner: str) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1).strip()
            if name not in self.env or not isinstance(self.env[name], str):
                raise ValueError(f"Unresolved template variable: {name!r}")
            return str(self.env[name])

        return re.sub(r"\$\{([^}]+)\}", replace, inner)

    def parse_object(self) -> dict[str, Any]:
        self.consume("{")
        result: dict[str, Any] = {}
        while (token := self.peek()) is not None and token[1] != "}":
            if token[0] == "spread":
                self.consume("...")
                spread_value = self.parse_value()
                if not isinstance(spread_value, dict):
                    raise ValueError(f"Spread value is not an object: {spread_value!r}")
                result.update(spread_value)
            else:
                key_kind, key_raw = self.consume()
                if key_kind == "string":
                    key = json.loads(
                        key_raw if key_raw.startswith('"') else '"' + key_raw[1:-1] + '"'
                    )
                elif key_kind == "ident":
                    key = key_raw
                else:
                    raise ValueError(f"Unexpected object key token: {key_raw!r}")
                next_tok = self.peek()
                if next_tok is not None and next_tok[1] == ":":
                    self.consume(":")
                    result[key] = self.parse_value()
                else:
                    if key not in self.env:
                        raise ValueError(f"Unresolved shorthand property: {key!r}")
                    result[key] = self.env[key]
            if (sep := self.peek()) is not None and sep[1] == ",":
                self.consume(",")
        self.consume("}")
        return result

    def parse_array(self) -> list[Any]:
        self.consume("[")
        items: list[Any] = []
        while (token := self.peek()) is not None and token[1] != "]":
            items.append(self.parse_value())
            if (sep := self.peek()) is not None and sep[1] == ",":
                self.consume(",")
        self.consume("]")
        return items

    def parse_registered(self) -> dict[str, list[dict[str, Any]]]:
        while (token := self.peek()) is not None:
            if token == ("ident", "export"):
                self.index += 1
                token = self.peek()
                if token is None:
                    break
            if token == ("ident", "type"):
                self.skip_type_until({";"})
                if self.peek() == ("punct", ";"):
                    self.consume(";")
                continue
            if token == ("ident", "function"):
                break
            if token == ("ident", "const"):
                self.consume("const")
                _, name = self.consume()
                if self.peek() == ("punct", ":"):
                    self.consume(":")
                    self.skip_type_until({"="})
                self.consume("=")
                if name == "registered":
                    value = self.parse_value()
                    if not isinstance(value, dict):
                        raise ValueError("registered must be an object")
                    return value
                if self.peek() and self.peek() in (("punct", "("),):
                    self.skip_type_until({";"})
                else:
                    self.env[name] = self.parse_value()
                self.skip_type_until({";"})
                if self.peek() == ("punct", ";"):
                    self.consume(";")
                continue
            self.index += 1
        raise ValueError("Could not find `const registered = { ... }` in market-rules.ts")


def _require_iso_day(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise ValueError(f"Invalid ISO date for {label}: {raw!r}")
    date.fromisoformat(raw)
    return raw


def parse_market_rules(source: str) -> dict[str, tuple[RuleVersion, ...]]:
    registered = _TsParser(source).parse_registered()
    if not registered:
        raise ValueError("market-rules.ts registered object is empty")
    parsed: dict[str, tuple[RuleVersion, ...]] = {}
    for rule_id, entries in registered.items():
        if not isinstance(entries, list) or not entries:
            raise ValueError(f"Rule {rule_id!r} must have at least one version")
        versions: list[RuleVersion] = []
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ValueError(f"Rule {rule_id!r}[{idx}] must be an object")
            source_obj = entry.get("source")
            if not isinstance(source_obj, dict):
                raise ValueError(f"Rule {rule_id!r}[{idx}] missing source object")
            valid_from = _require_iso_day(entry.get("validFrom"), f"{rule_id}[{idx}].validFrom")
            raw_until = entry.get("validUntil")
            valid_until = (
                _require_iso_day(raw_until, f"{rule_id}[{idx}].validUntil")
                if raw_until is not None
                else None
            )
            read_on = _require_iso_day(source_obj.get("readOn"), f"{rule_id}[{idx}].source.readOn")
            source_url = source_obj.get("url")
            applies_to = entry.get("appliesTo")
            article = entry.get("article")
            if not all(isinstance(v, str) and v for v in (source_url, applies_to, article)):
                raise ValueError(f"Rule {rule_id!r}[{idx}] missing required string fields")
            versions.append(
                RuleVersion(
                    rule_id=rule_id,
                    valid_from=valid_from,
                    valid_until=valid_until,
                    applies_to=str(applies_to),
                    source_url=str(source_url),
                    read_on=read_on,
                    article=str(article),
                )
            )
        parsed[rule_id] = tuple(versions)
    return parsed


def find_expiring_rules(
    rules: Mapping[str, tuple[RuleVersion, ...]],
    today: date,
    notice_days: int = EXPIRY_NOTICE_DAYS,
) -> list[Finding]:
    horizon = today + timedelta(days=notice_days)
    findings: list[Finding] = []
    for rule_id, versions in sorted(rules.items()):
        last = versions[-1]
        if last.valid_until is not None:
            until = date.fromisoformat(last.valid_until)
            if until <= horizon:
                days_left = (until - today).days
                status = (
                    f"ended {-days_left} day(s) ago"
                    if days_left < 0
                    else f"ends in {days_left} day(s)"
                )
                findings.append(
                    Finding(
                        key=f"expiry:{rule_id}:{last.valid_until}",
                        source="Register expiry",
                        title=f"{rule_id} ends on {last.valid_until} without a successor",
                        published_on=today.isoformat(),
                        url=last.source_url,
                        excerpt=(
                            f"`{rule_id}` ({last.applies_to}) has `validUntil: {last.valid_until}` "
                            f"({status}) with no successor row in `web/src/lib/market-rules.ts`."
                        ),
                        touched_rules=(rule_id,),
                    )
                )
        if rule_id in CUTOVER_RULE_IDS:
            for version in versions:
                start = date.fromisoformat(version.valid_from)
                if today <= start <= horizon:
                    days_left = (start - today).days
                    findings.append(
                        Finding(
                            key=f"cutover:{rule_id}:{version.valid_from}",
                            source="Register cutover",
                            title=f"{rule_id} enters force on {version.valid_from}",
                            published_on=today.isoformat(),
                            url=version.source_url,
                            excerpt=(
                                f"`{rule_id}` ({version.applies_to}) enters force in "
                                f"{days_left} day(s) on `{version.valid_from}`, ending hourly "
                                "KÜPST calculations unless updated."
                            ),
                            touched_rules=(rule_id,),
                        )
                    )
    return findings


# --- Resmî Gazete ---


def parse_gazette_fihrist(
    body: str, day: date, mukerrer: int | None = None
) -> tuple[bool, str, list[int], list[GazetteItem]]:
    unescaped = html.unescape(body)
    expected_tr = f"{day.day} {TURKISH_MONTHS[day.month]} {day.year}"
    header_match = re.search(
        r"(\d{1,2}\s+\S+\s+\d{4}\s+Tarihli\s+ve\s+\d+\s+Sayılı\s+"
        r"(?:\d+\.\s*Mükerrer\s+)?Resmî\s+Gazete)",
        unescaped,
    )
    header = header_match.group(1) if header_match else ""
    matches_date = expected_tr in header or expected_tr in unescaped[:15000]
    mukerrer_matches = re.findall(
        rf"tarih={day.isoformat()}(?:&amp;|&)mukerrer=(\d+)", body, re.IGNORECASE
    )
    mukerrers = sorted({int(num) for num in mukerrer_matches})
    if not matches_date:
        return False, header, mukerrers, []

    items: list[GazetteItem] = []
    section = ""
    subsection = ""
    pattern = re.compile(
        r'<div[^>]+class="([^"]*(?:html-title|html-subtitle|fihrist-item)[^"]*)"[^>]*>(.*?)</div>',
        re.IGNORECASE | re.DOTALL,
    )
    for cls, inner in pattern.findall(body):
        text = strip_html(inner)
        if "html-title" in cls:
            section = text
            subsection = ""
        elif "html-subtitle" in cls:
            subsection = text
        elif "fihrist-item" in cls:
            href_match = re.search(r'href="([^"]+)"', inner, re.IGNORECASE)
            if not href_match:
                continue
            url = urllib.parse.urljoin(GAZETTE_ORIGIN, html.unescape(href_match.group(1)))
            title = re.sub(r"^[\s–-]+", "", text).strip()
            items.append(
                GazetteItem(
                    published_on=day.isoformat(),
                    mukerrer=mukerrer,
                    header=header,
                    section=section,
                    subsection=subsection,
                    title=title,
                    url=url,
                )
            )
    return True, header, mukerrers, items


def classify_gazette_item(item: GazetteItem) -> str | None:
    if "ilan bölümü" in fold_tr(item.section):
        return None
    title_f = fold_tr(item.title)
    sub_f = fold_tr(item.subsection)
    if "enerji piyasası düzenleme kurulu" in title_f and "kurul karar" in sub_f:
        return "epdk_decision"
    if any(ex in title_f for ex in GAZETTE_TITLE_EXCLUDES):
        return None
    if any(inc in title_f for inc in GAZETTE_TITLE_INCLUDES):
        return "gazette_rule"
    if sub_f in ("kanun", "kanunlar") and item.url.lower().endswith(".htm"):
        return "omnibus_candidate"
    return None


def extract_gazette_clause(html_text: str) -> str:
    plain = strip_html(html_text)
    madde = re.search(r"(MADDE\s+1\s*[-–—:].+?)(?:\s+MADDE\s+2\s*[-–—:]|$)", plain)
    if madde:
        return trim_sentence(madde.group(1))
    return trim_sentence(plain)


def touched_register_rows(
    text: str,
    rule_ids: tuple[str, ...],
    *,
    is_epdk_scanned_decision: bool = False,
) -> tuple[str, ...]:
    if is_epdk_scanned_decision:
        return rule_ids
    folded = fold_tr(text)
    touched: list[str] = []
    if any(
        k in folded
        for k in ("dengeleme ve uzlaştırma", "küpst", "küpsm", "sapma tutarı", "sapma miktarı")
    ):
        touched.extend(rid for rid in rule_ids if rid.startswith("kupst."))
    if any(k in folded for k in ("lisanssız", "mahsuplaşma")):
        touched.extend(rid for rid in rule_ids if "unlicensed" in rid)
    if "depolama" in folded:
        touched.extend(rid for rid in rule_ids if rid.endswith(".storage"))
    if any(k in folded for k in ("kgüp", "gün içi", "69 uncu", "69/1", "dengeleme ve uzlaştırma")):
        touched.extend(rid for rid in rule_ids if rid == "plan.updateAfterIntradayGate")
    if any(
        k in folded
        for k in (
            "15 dakika",
            "çeyrek saat",
            "uzlaştırma dönemi",
            "geçici madde 40",
            "91 inci",
            "dengeleme ve uzlaştırma",
        )
    ):
        touched.extend(rid for rid in rule_ids if rid == "balancing.quarterHour")
    return tuple(dict.fromkeys(touched))


def watch_gazette(
    today: date,
    rule_ids: tuple[str, ...],
    fetch: FetchFn,
    *,
    window_days: int = GAZETTE_WINDOW_DAYS,
) -> tuple[list[Finding], list[str]]:
    findings: list[Finding] = []
    errors: list[str] = []
    total_items = 0
    seen_urls: set[str] = set()

    for offset in range(window_days):
        day = today - timedelta(days=offset)
        base_url = f"{GAZETTE_ORIGIN}/fihrist?tarih={day.isoformat()}"
        try:
            raw, headers = fetch(base_url)
        except Exception as exc:
            errors.append(f"Resmî Gazete fetch failed for {day.isoformat()}: {exc}")
            continue
        matched, _, mukerrers, items = parse_gazette_fihrist(decode_html(raw, headers), day, None)
        all_day_items = list(items)
        if matched:
            for num in mukerrers:
                muk_url = f"{base_url}&mukerrer={num}"
                try:
                    mraw, mheaders = fetch(muk_url)
                except Exception as exc:
                    errors.append(
                        f"Resmî Gazete Mükerrer {num} fetch failed for {day.isoformat()}: {exc}"
                    )
                    continue
                _, _, _, mitems = parse_gazette_fihrist(decode_html(mraw, mheaders), day, num)
                all_day_items.extend(mitems)

        total_items += len(all_day_items)
        for item in all_day_items:
            if item.url in seen_urls:
                continue
            kind = classify_gazette_item(item)
            if kind is None:
                continue
            excerpt = SCANNED_PDF_NOTE
            body_for_mapping = item.title
            if item.url.lower().endswith(".htm"):
                try:
                    iraw, iheaders = fetch(item.url)
                    decoded = decode_html(iraw, iheaders)
                    if kind == "omnibus_candidate":
                        folded_body = fold_tr(strip_html(decoded))
                        if not any(k in folded_body for k in OMNIBUS_LAW_KEYWORDS):
                            continue
                    excerpt = extract_gazette_clause(decoded)
                    body_for_mapping = f"{item.title} {excerpt}"
                except Exception as exc:
                    errors.append(f"Resmî Gazete item fetch failed ({item.url}): {exc}")
                    if kind == "omnibus_candidate":
                        continue
                    excerpt = f"Could not fetch item HTML ({exc}); open the link to read."
            elif kind == "omnibus_candidate":
                continue

            seen_urls.add(item.url)
            is_epdk_pdf = kind == "epdk_decision" and item.url.lower().endswith(".pdf")
            findings.append(
                Finding(
                    key=f"rg:{item.url}",
                    source="Resmî Gazete",
                    title=item.title,
                    published_on=item.published_on,
                    url=item.url,
                    excerpt=excerpt,
                    touched_rules=touched_register_rows(
                        body_for_mapping, rule_ids, is_epdk_scanned_decision=is_epdk_pdf
                    ),
                    gazette_header=item.header,
                )
            )

    if total_items == 0 and not errors:
        errors.append(
            f"Resmî Gazete returned 0 fihrist items across all {window_days} days ending "
            f"{today.isoformat()} (layout change or silence)."
        )
    return findings, errors


# --- EPİAŞ ---


def match_epias_post(title: str, body_text: str) -> bool:
    title_f = fold_tr(title)
    if any(ex in title_f for ex in EPIAS_EXCLUDES):
        return False
    combined = fold_tr(f"{title} {body_text}")
    return any(inc in combined for inc in EPIAS_INCLUDES)


def watch_epias(
    today: date,
    rule_ids: tuple[str, ...],
    fetch: FetchFn,
    *,
    window_days: int = FEED_WINDOW_DAYS,
) -> tuple[list[Finding], list[str]]:
    try:
        raw, _ = fetch(EPIAS_POSTS_URL)
        posts = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return [], [f"EPİAŞ feed failed: {exc}"]

    if not isinstance(posts, list) or not posts:
        return [], ["EPİAŞ feed returned 0 posts (endpoint or format changed)."]

    cutoff = today - timedelta(days=window_days)
    findings: list[Finding] = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        raw_date = str(post.get("date", ""))[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
            continue
        if date.fromisoformat(raw_date) < cutoff:
            continue
        title = strip_html(str(post.get("title", {}).get("rendered", "")))
        content = strip_html(str(post.get("content", {}).get("rendered", "")))
        excerpt = strip_html(str(post.get("excerpt", {}).get("rendered", "")))
        link = str(post.get("link", "")).strip()
        if not title or not link:
            continue
        if not match_epias_post(title, content or excerpt):
            continue
        findings.append(
            Finding(
                key=f"epias:{link}",
                source="EPİAŞ",
                title=title,
                published_on=raw_date,
                url=link,
                excerpt=trim_sentence(content or excerpt or title),
                touched_rules=touched_register_rows(f"{title} {content}", rule_ids),
            )
        )
    return findings, []


# --- TEİAŞ ---


def parse_teias_next_data(page_html: str) -> list[dict[str, Any]]:
    match = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page_html, re.IGNORECASE | re.DOTALL
    )
    if not match:
        raise ValueError("TEİAŞ page missing __NEXT_DATA__ script")
    payload = json.loads(match.group(1))
    rows = payload["props"]["pageProps"]["payload"]["data"]
    if not isinstance(rows, list):
        raise ValueError("TEİAŞ payload.data is not a list")
    return [row for row in rows if isinstance(row, dict)]


def match_teias_title(title: str) -> bool:
    folded = fold_tr(title)
    if any(ex in folded for ex in TEIAS_EXCLUDES):
        return False
    return any(inc in folded for inc in TEIAS_INCLUDES)


def watch_teias(
    today: date,
    rule_ids: tuple[str, ...],
    fetch: FetchFn,
    *,
    window_days: int = FEED_WINDOW_DAYS,
) -> tuple[list[Finding], list[str]]:
    try:
        raw, headers = fetch(TEIAS_LIST_URL)
        rows = parse_teias_next_data(decode_html(raw, headers))
    except Exception as exc:
        return [], [f"TEİAŞ announcements fetch/parse failed: {exc}"]

    if not rows:
        return [], ["TEİAŞ announcements returned 0 items before filtering (layout changed)."]

    cutoff = today - timedelta(days=window_days)
    findings: list[Finding] = []
    for row in rows:
        title = str(row.get("title", "")).strip()
        slug = str(row.get("slug", "")).strip().lstrip("/")
        raw_date = str(row.get("publish_at") or row.get("created_at") or "")[:10]
        if not title or not slug or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
            continue
        if date.fromisoformat(raw_date) < cutoff:
            continue
        if not match_teias_title(title):
            continue
        url = f"https://www.teias.gov.tr/duyurular/{slug}"
        excerpt = title
        try:
            draw, dheaders = fetch(url)
            detail_html = decode_html(draw, dheaders)
            dmatch = re.search(
                r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
                detail_html,
                re.IGNORECASE | re.DOTALL,
            )
            if dmatch:
                djson = json.loads(dmatch.group(1))
                body = djson.get("props", {}).get("pageProps", {}).get("payload", {}).get("body")
                if isinstance(body, str) and strip_html(body):
                    excerpt = trim_sentence(strip_html(body))
        except Exception:  # noqa: S110 -- detail excerpt is best-effort; link is already recorded
            pass

        findings.append(
            Finding(
                key=f"teias:{url}",
                source="TEİAŞ",
                title=title,
                published_on=raw_date,
                url=url,
                excerpt=excerpt,
                touched_rules=touched_register_rows(f"{title} {excerpt}", rule_ids),
            )
        )
    return findings, []


# --- Issue formatting & GitHub API ---


def format_issue_title(finding: Finding) -> str:
    raw = f"[Market rule] {finding.published_on}: {finding.source} — {finding.title}"
    return raw if len(raw) <= 180 else raw[:179].rstrip() + "…"


def format_issue_body(finding: Finding) -> str:
    rows = (
        "\n".join(f"- `{rule_id}`" for rule_id in finding.touched_rules)
        if finding.touched_rules
        else "- None in `web/src/lib/market-rules.ts` yet (check `docs/MARKET.md`)."
    )
    lines = [
        f"{MARKER_PREFIX}{finding.key}{MARKER_SUFFIX}",
        f"- **Source:** {finding.source}",
        f"- **Date:** {finding.published_on}",
    ]
    if finding.gazette_header:
        lines.append(f"- **Issue:** {finding.gazette_header}")
    lines.extend(
        [
            f"- **Link:** {finding.url}",
            "",
            "### Changed sentence / excerpt",
            f"> {finding.excerpt}",
            "",
            "### Register rows it may touch",
            rows,
            "",
            "### Next step",
            "Compare with the primary text; if a rule changed, add a new dated version in "
            "`web/src/lib/market-rules.ts` (keep the old row with its `validUntil`), have the "
            "other model family compare against the primary text, update copy/tests, and release.",
        ]
    )
    return "\n".join(lines) + "\n"


def format_health_body(errors: tuple[str, ...], today: date) -> str:
    items = "\n".join(f"- {err}" for err in errors)
    return (
        f"{MARKER_PREFIX}health{MARKER_SUFFIX}\n"
        f"Market rules watcher reported source errors on **{today.isoformat()}**:\n\n"
        f"{items}\n\n"
        "Refused sources (intentionally skipped):\n"
        + "\n".join(f"- `{host}`: {reason}" for host, reason in sorted(REFUSED_SOURCES.items()))
        + "\n"
    )


def github_request(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, str]]:
    if not url.startswith("https://api.github.com/"):
        raise ValueError(f"Refusing non-GitHub API URL: {url}")
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(  # noqa: S310 -- restricted to https://api.github.com/ above
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
            **({"Content-Type": "application/json"} if data is not None else {}),
        },
    )
    with urllib.request.urlopen(  # noqa: S310 -- restricted to https://api.github.com/ above
        request, timeout=REQUEST_TIMEOUT_SECONDS, context=context
    ) as response:
        headers = {k.lower(): v for k, v in response.headers.items()}
        body = response.read().decode("utf-8")
        return (json.loads(body) if body else None), headers


def _next_link(headers: Mapping[str, str]) -> str | None:
    link = headers.get("link", "")
    match = re.search(r'<([^>]+)>;\s*rel="next"', link)
    return match.group(1) if match else None


def list_issues(
    repo: str,
    token: str,
    *,
    state: str,
    label: str | None = None,
    request_fn: Callable[
        [str, str, str, dict[str, Any] | None], tuple[Any, dict[str, str]]
    ] = github_request,
) -> list[dict[str, Any]]:
    query: dict[str, str] = {"state": state, "per_page": "100"}
    if label is not None:
        query["labels"] = label
    url: str | None = f"https://api.github.com/repos/{repo}/issues?{urllib.parse.urlencode(query)}"
    issues: list[dict[str, Any]] = []
    while url is not None:
        page, headers = request_fn("GET", url, token, None)
        if not isinstance(page, list):
            raise ValueError(f"Unexpected GitHub issues response: {page!r}")
        issues.extend(
            item for item in page if isinstance(item, dict) and "pull_request" not in item
        )
        url = _next_link(headers)
    return issues


def issue_markers(issues: list[dict[str, Any]]) -> dict[str, int]:
    found: dict[str, int] = {}
    for issue in issues:
        body = str(issue.get("body") or "")
        number = issue.get("number")
        if not isinstance(number, int):
            continue
        for key in MARKER_PATTERN.findall(body):
            found.setdefault(key, number)
    return found


def sync_github_issues(
    report: WatchReport,
    today: date,
    repo: str,
    token: str,
    *,
    request_fn: Callable[
        [str, str, str, dict[str, Any] | None], tuple[Any, dict[str, str]]
    ] = github_request,
) -> tuple[list[str], list[str]]:
    labelled_all = list_issues(
        repo, token, state="all", label=MARKET_RULES_LABEL, request_fn=request_fn
    )
    open_all = list_issues(repo, token, state="open", label=None, request_fn=request_fn)
    seen_findings = set(issue_markers(labelled_all)) | set(issue_markers(open_all))
    open_markers = issue_markers(open_all)

    created: list[str] = []
    updated: list[str] = []
    issues_url = f"https://api.github.com/repos/{repo}/issues"

    for finding in report.findings:
        if finding.key in seen_findings:
            continue
        request_fn(
            "POST",
            issues_url,
            token,
            {
                "title": format_issue_title(finding),
                "body": format_issue_body(finding),
                "labels": [MARKET_RULES_LABEL],
            },
        )
        seen_findings.add(finding.key)
        created.append(finding.key)

    if report.errors:
        health_body = format_health_body(report.errors, today)
        if "health" in open_markers:
            number = open_markers["health"]
            request_fn(
                "PATCH",
                f"{issues_url}/{number}",
                token,
                {"body": health_body},
            )
            updated.append(f"health:#{number}")
        else:
            request_fn(
                "POST",
                issues_url,
                token,
                {
                    "title": "[Market rules watch] Source unreachable or silent",
                    "body": health_body,
                    "labels": [MARKET_RULES_LABEL],
                },
            )
            created.append("health")
    return created, updated


def run_watch(
    today: date,
    *,
    register_path: Path = REGISTER_PATH,
    fetch: FetchFn = http_get,
    gazette_window_days: int = GAZETTE_WINDOW_DAYS,
    feed_window_days: int = FEED_WINDOW_DAYS,
) -> WatchReport:
    findings: list[Finding] = []
    errors: list[str] = []
    rule_ids: tuple[str, ...] = ()

    try:
        rules = parse_market_rules(register_path.read_text(encoding="utf-8"))
        rule_ids = tuple(sorted(rules))
        findings.extend(find_expiring_rules(rules, today))
    except Exception as exc:
        errors.append(f"Register parse failed ({register_path.name}): {exc}")

    watchers: tuple[Callable[[], tuple[list[Finding], list[str]]], ...] = (
        lambda: watch_gazette(today, rule_ids, fetch, window_days=gazette_window_days),
        lambda: watch_epias(today, rule_ids, fetch, window_days=feed_window_days),
        lambda: watch_teias(today, rule_ids, fetch, window_days=feed_window_days),
    )
    for watcher in watchers:
        try:
            found, errs = watcher()
            findings.extend(found)
            errors.extend(errs)
        except Exception as exc:
            errors.append(f"Unexpected watcher error: {exc}")

    return WatchReport(findings=tuple(findings), errors=tuple(errors))


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Watch Turkish power market rules and open GitHub issues on changes."
    )
    parser.add_argument("--today", help="Override today's Istanbul date (YYYY-MM-DD).")
    parser.add_argument("--gazette-days", type=int, default=GAZETTE_WINDOW_DAYS)
    parser.add_argument("--feed-days", type=int, default=FEED_WINDOW_DAYS)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print findings and errors without writing to GitHub.",
    )
    options = parser.parse_args(arguments)
    today = date.fromisoformat(options.today) if options.today else datetime.now(ISTANBUL).date()
    report = run_watch(
        today,
        gazette_window_days=options.gazette_days,
        feed_window_days=options.feed_days,
    )

    if options.dry_run:
        print(f"Findings ({len(report.findings)}) on {today.isoformat()}:")
        for finding in report.findings:
            print(f"  - [{finding.source}] {finding.published_on} {finding.title} -> {finding.url}")
        if report.errors:
            print(f"Errors ({len(report.errors)}):", file=sys.stderr)
            for err in report.errors:
                print(f"  - {err}", file=sys.stderr)
        return 1 if report.errors else 0

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        print("GITHUB_TOKEN and GITHUB_REPOSITORY are required unless --dry-run.", file=sys.stderr)
        return 1

    created, updated = sync_github_issues(report, today, repo, token)
    print(
        f"Watched {today.isoformat()}: {len(report.findings)} findings, "
        f"{len(created)} created, {len(updated)} updated, {len(report.errors)} errors."
    )
    for err in report.errors:
        print(f"ERROR: {err}", file=sys.stderr)
    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
