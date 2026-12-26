"""Download EPDK YEKDEM Excel and ETKB acceptance PDFs and print diffs against known_plants."""

from __future__ import annotations

import argparse
import io
import json
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import openpyxl
from pypdf import PdfReader

KNOWN_PATH = Path("src/pyracast/plants/known_plants/known_plants.json")
EPDK_YEKDEM_URL = "https://www.epdk.gov.tr/Detay/Icerik/3-0-72/yekdem"
ETKB_REPORTS_URL = "https://enerji.gov.tr/eigm-raporlari"
TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; solar-catalog-refresh/1.0)"}
DAY_RE = r"\d{1,2}[./]\d{1,2}[./]\d{4}"
ACC_ROW_RE = re.compile(rf"^\s*\d+\s+({DAY_RE})\s+(E\S*/\S+)(\s.*?)({DAY_RE})\s*$")
YEK_XLSX_RE = re.compile(
    r'href="([^"]*DownloadDocument\?id=[^"]+)"[^>]*title="([^"]*nihai[^"]*yek[^"]*)"[^>]*>'
    r"\s*<img[^>]*excel\.png",
    re.I,
)
MONTH_RE = re.compile(
    r"(ocak|subat|mart|nisan|mayis|haziran|temmuz|agustos|eylul|ekim|kasim|aralik)"
)
MONTH_INDEX = {m: i for i, m in enumerate(MONTH_RE.pattern[1:-1].split("|"), 1)}
type YekRow = tuple[bool, str, str, str, Any, Any, str, Any]


def _norm(text: str) -> str:
    folded = text.replace("\u0130", "I").replace("\u0131", "i").lower()
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", folded) if not unicodedata.combining(c)
    )
    plain = re.sub(r"\b(depolamali|dges|ges|res|bes|ve|elektrik|uretim)\b", " ", plain)
    return re.sub(r"[^a-z0-9]+", " ", plain).strip()


def _parse_yekdem(raw: bytes) -> list[YekRow]:
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    rows: list[YekRow] = []
    for sheet in wb.sheetnames:
        for r in wb[sheet].iter_rows(min_row=3, values_only=True):
            if not r or not any(r):
                continue
            main_src, aux_src = str(r[5] or ""), str(r[6] or "")
            if "Güneş" not in main_src and "Güneş" not in aux_src:
                continue
            start = str(r[14])[:10] if r[14] else ""
            rows.append(
                (
                    "Güneş" in main_src,
                    str(r[1] or "").strip(),
                    str(r[2] or "").strip(),
                    str(r[4] or "").strip(),
                    r[8],
                    r[10],
                    start,
                    r[15],
                )
            )
    return rows


def _month_rank(url: str) -> int:
    m = MONTH_RE.search(_norm(url))
    return MONTH_INDEX[m.group(1)] if m else 0


def _latest_etkb_pdfs(client: httpx.Client, year: int, limit: int) -> list[str]:
    found = re.findall(rf'href="([^"]*EYÖRA/{year}/[^"]+\.pdf)"', client.get(ETKB_REPORTS_URL).text)
    urls = {urljoin(ETKB_REPORTS_URL, u.replace(" ", "%20")) for u in found}
    return sorted(urls, key=_month_rank)[-limit:]


def _parse_acceptance_pdf(raw: bytes) -> list[tuple[str, str, str, float, str]]:
    hits: list[tuple[str, str, str, float, str]] = []
    for page in PdfReader(io.BytesIO(raw)).pages:
        for line in (page.extract_text(extraction_mode="layout") or "").splitlines():
            m = ACC_ROW_RE.match(line)
            if not m:
                continue
            fields = [s.group() for s in re.finditer(r"\S+(?: \S+)*", m[3])]
            if len(fields) < 3 or not re.search("GES|GÜNEŞ", fields[-2]):
                continue
            num = fields[-1].replace(",", ".")
            mwe = float(num) if re.fullmatch(r"[\d.]+", num) else 0.0
            hits.append((m[2], " ".join(fields[:-3]), fields[-3], mwe, m[4]))
    return hits


def _diff_yekdem(known: list[dict[str, Any]], yek_rows: list[YekRow]) -> list[str]:
    by_eic, by_norm = {p["eic"]: p for p in known}, {_norm(p["name"]): p for p in known}
    diffs: list[str] = []
    for main_solar, lic, eic, name, mwm, mwe, start, end_year in yek_rows:
        match = by_eic.get(eic) or by_norm.get(_norm(name))
        if match is None:
            if main_solar:
                diffs.append(
                    f"NEW YEKDEM: {name} | eic={eic or '-'} | lic={lic}"
                    f" | MWm={mwm} MWe={mwe} start={start} end={end_year}"
                )
            continue
        if isinstance(end_year, int) and match.get("scheme_ends_on") != (
            expected := f"{end_year}-12-31"
        ):
            diffs.append(f"SCHEME END: {match['eic']} {match['name']} -> {expected}")
        if (
            isinstance(mwe, int | float)
            and "permitted_power_mw" in match
            and abs(float(mwe) - float(match["permitted_power_mw"])) > 0.05
        ):
            diffs.append(
                f"MWe DIFF:   {match['eic']} {match['name']} "
                f"file={match['permitted_power_mw']} yekdem={mwe}"
            )
    return diffs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--months", type=int, default=3)
    args = parser.parse_args()
    known = json.loads(KNOWN_PATH.read_text(encoding="utf-8"))["plants"]
    with httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
        if match := YEK_XLSX_RE.search(client.get(EPDK_YEKDEM_URL).text):
            yek_url = urljoin(EPDK_YEKDEM_URL, str(match.group(1)).replace("&amp;", "&"))
            print(f"EPDK YEKDEM: {yek_url}")
            for line in _diff_yekdem(known, _parse_yekdem(client.get(yek_url).content)):
                print(" ", line)
        for url in _latest_etkb_pdfs(client, args.year, args.months):
            hits = _parse_acceptance_pdf(client.get(url).content)
            print(f"\nETKB {url.rsplit('/', 1)[-1]} ({len(hits)} solar rows):")
            for lic, text, prov, mwe, accepted in hits:
                print(f"  {accepted} | {lic} | {prov} | {mwe} MWe | {text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
