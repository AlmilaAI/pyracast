"""Conformance gate for every Excel workbook Pyracast writes (browser and server)."""

from __future__ import annotations

import gzip
import math
import os
import posixpath
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from django.utils import translation

from pyracast.accounts.management.commands.check_mail import sample_workbook
from pyracast.notifications.presentation import ForecastReport, ReportDay, ReportInterval
from pyracast.notifications.workbook import build_workbook
from pyracast.outreach.comparison_table import comparison_table
from pyracast.outreach.figures import Errors, Hour, Month, Origin, Period
from pyracast.plants.comparison_workbook import comparison_workbook
from pyracast.plants.display_units import display_units_for
from pyracast.plants.performance import ComparedDay, ComparedInterval, ComparisonResult
from pyracast.plants.refused_rows_workbook import refused_rows_workbook

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PROJECT = ROOT / "scripts" / "excel_validator" / "ExcelValidator.csproj"
BROWSER_FIXTURES_DIR = ROOT / "tests" / "fixtures" / "browser_exports"

SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
SS = f"{{{SS_NS}}}"
REL = f"{{{REL_NS}}}"
PKG_REL = f"{{{PKG_REL_NS}}}"

MAX_CELL_CHARS = 32_767
MAX_SHEET_NAME = 31
INVALID_SHEET_CHARS = re.compile(r"[\\/?*\[\]:]")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
LOCALE_TAG = re.compile(r"\[\$-")
ALLOWED_CUSTOM_FORMATS = (
    re.compile(r"^@$"),
    re.compile(r"^General$"),
    re.compile(r"^dd mmm yyyy$"),
    re.compile(r'^hh:mm(?:" \(UTC[+-]\d\d:\d\d\)")?$'),
    re.compile(r'^dd mmm yyyy hh:mm(?:" \(UTC[+-]\d\d:\d\d\)")?$'),
    re.compile(r"^#,##0(?:\.0{1,5})?$"),
)
ALLOWED_BUILTIN_NUMFMTS = frozenset({0, 3, 4, 49})
MIN_WIDTH = 8.0
MAX_WIDTH = 40.0
HEADER_FILL_RGB = "FF09383A"
HEADER_WHITE_RGBS = frozenset({"FFFFFFFF", "FFFFFF"})


@dataclass(frozen=True)
class Profile:
    """Per-kind rule profile where a document differs on purpose (ruling section 2)."""

    font_sizes: frozenset[float] = frozenset({11.0})
    header_sheets: frozenset[int] | None = None  # None means all sheets have a row-1 table header
    repeat_header_sheets: frozenset[int] | None = None  # None means all sheets repeat row 1
    allow_filter: bool = False
    check_widths: bool = True
    check_print: bool = True


BROWSER_SAMPLES: dict[str, tuple[str, ...]] = {
    "browser:production": (
        "production-hourly-en.xlsx",
        "production-hourly-tr.xlsx",
        "production-quarter-en.xlsx",
        "production-quarter-tr.xlsx",
        "production-clock-change-en.xlsx",
        "production-clock-change-tr.xlsx",
    ),
    "browser:forecast": (
        "forecast-hourly-en.xlsx",
        "forecast-hourly-tr.xlsx",
        "forecast-quarter-tr.xlsx",
        "forecast-clock-change-en.xlsx",
    ),
    "browser:retrospective": (
        "retrospective-en.xlsx",
        "retrospective-tr.xlsx",
    ),
    "browser:all_plants": (
        "all-plants-en.xlsx",
        "all-plants-tr.xlsx",
    ),
    "browser:outages": (
        "outages-en.xlsx",
        "outages-tr.xlsx",
    ),
    "browser:settings": (
        "settings-en.xlsx",
        "settings-tr.xlsx",
    ),
}


def _build_server_comparison() -> bytes:
    start = datetime(2026, 8, 6, 5, tzinfo=UTC)
    end = start + timedelta(hours=1)
    interval = ComparedInterval(
        start=start,
        end=end,
        actual_energy_mwh=Decimal("10.000"),
        forecast_energy_mwh=Decimal("10.500"),
        planned_energy_mwh=None,
        forecast_error_mwh=Decimal("0.500"),
        plan_error_mwh=None,
        lower_error=None,
        provisional_production=False,
        outage=False,
        curtailed=False,
        scored=True,
    )
    day = ComparedDay(
        date=date(2026, 8, 6),
        reason=None,
        forecast_slot_at=datetime(2026, 8, 5, 9, tzinfo=UTC),
        forecast_updated_at=None,
        forecast_calculated_afterwards=False,
        assumed_state=None,
        provisional_production="none",
        production_sources=frozenset({"meter"}),
        provisional_record_days=None,
        plan_state="none",
        daylight_intervals=1,
        compared_intervals=1,
        forecast_error_total_mwh=Decimal("0.500"),
        forecast_error_average_mwh=Decimal("0.500"),
        forecast_error_share=Decimal("0.05"),
        plan_error_total_mwh=None,
        plan_error_average_mwh=None,
        lower_error=None,
        plan_matches_forecast=None,
        hours=(interval,),
    )
    result = ComparisonResult(
        tenant_id=1,
        workspace_name="Delta",
        region_id=11,
        plant_id=21,
        plant_name="Doğu",
        configuration_id=1,
        timezone="Europe/Istanbul",
        start_date=date(2026, 8, 6),
        end_date=date(2026, 8, 6),
        first_forecast_date=date(2026, 8, 1),
        first_daily_forecast_date=date(2026, 8, 1),
        evaluated_at=datetime(2026, 8, 7, 6, tzinfo=UTC),
        forecast_times=(),
        forecast_time=None,
        comparison_interval_minutes=60,
        requested_days=1,
        compared_days=1,
        daylight_intervals=1,
        compared_intervals=1,
        plan_state="none",
        all_provisional=False,
        forecast_error_total_mwh=Decimal("0.500"),
        forecast_error_average_mwh=Decimal("0.500"),
        forecast_error_share=Decimal("0.05"),
        plan_error_total_mwh=None,
        plan_error_average_mwh=None,
        lower_error=None,
        display_units=display_units_for(20.0, "licensed"),
        days=(day,),
    )
    with translation.override("tr"):
        return comparison_workbook(result)


def _build_server_refused_rows() -> bytes:
    payload = gzip.compress(
        b"Sayfa1,2,2026-08-06 08:00,=1+1,bad_value\n",
        mtime=0,
    )
    return refused_rows_workbook(
        payload,
        ("Sayfa", "Satır", "Zaman", "Değer", "Neden"),  # noqa: RUF001 -- Turkish heading.
        {"bad_value": "Geçersiz sayı"},  # noqa: RUF001 -- Turkish message.
    )


def _build_server_mail() -> bytes:
    start = datetime(2026, 8, 6, 5, tzinfo=UTC)
    report = ForecastReport(
        tenant_id=1,
        region_id=11,
        workspace_name="Delta",
        show_plant_id=False,
        plant_name="Doğu",
        timezone="Europe/Istanbul",
        prepared_at=datetime(2026, 8, 5, 9, tzinfo=UTC),
        days=(
            ReportDay(
                day=date(2026, 8, 6),
                slot_at=datetime(2026, 8, 5, 9, tzinfo=UTC),
                total=12.5,
                partial=0.0,
                coverage=1.0,
                outage_total=None,
                outage_partial=0.0,
                outage_coverage=0.0,
                has_outage=False,
                intervals=(
                    ReportInterval(
                        start=start,
                        end=start + timedelta(hours=1),
                        energy=12.5,
                        outage_energy=None,
                        complete=True,
                        outage_complete=False,
                    ),
                ),
                outage_status=None,
            ),
        ),
        display_units=display_units_for(20.0, "licensed"),
        stale=False,
    )
    with translation.override("tr"):
        return build_workbook(report)


def _build_server_offer_table() -> bytes:
    hour = Hour(
        day=date(2026, 8, 6),
        start=datetime(2026, 8, 6, 5, tzinfo=UTC),
        production=Decimal("10.000"),
        plan=Decimal("11.000"),
        forecast=Decimal("10.200"),
        issued_at=datetime(2026, 8, 5, 9, tzinfo=UTC),
    )
    month = Month(first=date(2026, 8, 1), origin=Origin.ISSUED, hours=(hour,))
    period = Period(
        months=(month,),
        counted=(hour,),
        errors=Errors(plan=Decimal("1.000"), ours=Decimal("0.200")),
        reason=None,
    )
    return comparison_table("Doğu", [period], datetime(2026, 9, 1, 9, tzinfo=UTC), public=True)


SERVER_BUILDERS: dict[str, tuple[str, Callable[[], bytes], Profile]] = {
    "server:comparison": (
        "src/pyracast/plants/comparison_workbook.py",
        _build_server_comparison,
        Profile(header_sheets=frozenset({1}), repeat_header_sheets=frozenset({1})),
    ),
    "server:refused_rows": (
        "src/pyracast/plants/refused_rows_workbook.py",
        _build_server_refused_rows,
        Profile(),
    ),
    "server:mail": (
        "src/pyracast/notifications/workbook.py",
        _build_server_mail,
        Profile(
            font_sizes=frozenset({11.0, 12.0, 14.0}),
            header_sheets=frozenset(),
            repeat_header_sheets=frozenset(),
        ),
    ),
    "server:offer_table": (
        "src/pyracast/outreach/comparison_table.py",
        _build_server_offer_table,
        Profile(header_sheets=frozenset({1}), repeat_header_sheets=frozenset({1})),
    ),
    "server:mail_probe": (
        "src/pyracast/accounts/management/commands/check_mail.py",
        sample_workbook,
        Profile(
            header_sheets=frozenset(),
            repeat_header_sheets=frozenset(),
            check_widths=False,
            check_print=False,
        ),
    ),
}

# Known faults in today's openpyxl server builders; step 3 and step 4 empty this table.
# An unlisted fault or a listed fault that has been fixed fails the gate.
KNOWN_SERVER_FAULTS: dict[str, frozenset[str]] = {
    "server:comparison": frozenset(
        {
            "sdk",
            "fonts_named",
            "visible_font",
            "header_style",
            "number_formats",
            "no_table_or_filter",
            "print_setup",
        }
    ),
    "server:refused_rows": frozenset(
        {
            "sdk",
            "fonts_named",
            "text_cells_are_text",
            "visible_font",
            "header_style",
            "print_setup",
        }
    ),
    "server:mail": frozenset(
        {
            "sdk",
            "fonts_named",
            "visible_font",
            "number_formats",
            "print_setup",
        }
    ),
    "server:offer_table": frozenset(
        {
            "sdk",
            "fonts_named",
            "visible_font",
            "header_style",
            "number_formats",
            "no_table_or_filter",
            "print_setup",
        }
    ),
    "server:mail_probe": frozenset(
        {
            "sdk",
            "fonts_named",
            "visible_font",
        }
    ),
}


def _xml(archive: ZipFile, member: str) -> ET.Element:
    return ET.fromstring(archive.read(member))  # noqa: S314 -- workbooks built by our own writers.


def _workbook_sheets(archive: ZipFile) -> list[tuple[str, str]]:
    """Return `(sheet_name, archive_path)` in workbook tab order."""
    book = _xml(archive, "xl/workbook.xml")
    rels = _xml(archive, "xl/_rels/workbook.xml.rels")
    targets: dict[str, str] = {}
    for rel in rels.findall(f"{PKG_REL}Relationship"):
        if rel.attrib.get("TargetMode") == "External":
            continue
        target = rel.attrib["Target"]
        resolved = (
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.normpath(posixpath.join("xl", target))
        )
        targets[rel.attrib["Id"]] = resolved
    found: list[tuple[str, str]] = []
    for sheet in book.findall(f".//{SS}sheets/{SS}sheet"):
        name = sheet.attrib.get("name", "")
        rel_id = sheet.attrib.get(f"{REL}id", "")
        target = targets.get(rel_id, "")
        found.append((name, target))
    return found


def _styles(archive: ZipFile) -> ET.Element:
    return _xml(archive, "xl/styles.xml")


def _shared_strings(archive: ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = _xml(archive, "xl/sharedStrings.xml")
    return ["".join(t.text or "" for t in si.iter(f"{SS}t")) for si in root.findall(f"{SS}si")]


def _cell_formats(styles: ET.Element) -> tuple[dict[int, str], list[ET.Element]]:
    custom = {
        int(fmt.attrib["numFmtId"]): fmt.attrib["formatCode"]
        for fmt in styles.findall(f"{SS}numFmts/{SS}numFmt")
    }
    xfs = styles.findall(f"{SS}cellXfs/{SS}xf")
    return custom, xfs


def check_pane_and_selection(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    for name, path in _workbook_sheets(archive):
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        for view in root.findall(f".//{SS}sheetViews/{SS}sheetView"):
            pane = view.find(f"{SS}pane")
            if pane is None:
                continue
            x_raw = pane.attrib.get("xSplit")
            y_raw = pane.attrib.get("ySplit")
            x = int(float(x_raw)) if x_raw is not None else 0
            y = int(float(y_raw)) if y_raw is not None else 0
            if x_raw is not None and x == 0:
                errors.append(f"{name}: pane has xSplit=0")
            if y_raw is not None and y == 0:
                errors.append(f"{name}: pane has ySplit=0")
            if x > 0 and y > 0:
                expected = "bottomRight"
            elif y > 0:
                expected = "bottomLeft"
            elif x > 0:
                expected = "topRight"
            else:
                expected = None
            active = pane.attrib.get("activePane")
            if expected and active != expected:
                errors.append(f"{name}: activePane={active!r}, expected {expected!r}")
            selections = {sel.attrib.get("pane") for sel in view.findall(f"{SS}selection")}
            if expected and expected not in selections:
                errors.append(f"{name}: missing <selection pane={expected!r}>")
    return errors


def check_fonts_named(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    styles = _styles(archive)
    for index, font in enumerate(styles.findall(f"{SS}fonts/{SS}font")):
        name = font.find(f"{SS}name")
        if name is None or not name.attrib.get("val", "").strip():
            errors.append(f"font[{index}]: missing <name>")
        if font.find(f"{SS}scheme") is not None:
            errors.append(f"font[{index}]: references theme <scheme>")
        for color in font.findall(f"{SS}color"):
            if "theme" in color.attrib:
                errors.append(f"font[{index}]: references theme color")
    return errors


def check_normal_style(archive: ZipFile) -> list[str]:
    styles = _styles(archive)
    style_xfs = styles.findall(f"{SS}cellStyleXfs/{SS}xf")
    if not style_xfs:
        return ["missing <cellStyleXfs>"]
    normals = [
        style
        for style in styles.findall(f"{SS}cellStyles/{SS}cellStyle")
        if style.attrib.get("name") == "Normal"
    ]
    if not normals:
        return ["missing Normal <cellStyle>"]
    xf_id = int(normals[0].attrib.get("xfId", "-1"))
    if xf_id < 0 or xf_id >= len(style_xfs):
        return [f"Normal style xfId={xf_id} out of range (0..{len(style_xfs) - 1})"]
    return []


def check_part_references(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    members = set(archive.namelist())
    for member in sorted(members):
        if not member.endswith(".rels"):
            continue
        root = _xml(archive, member)
        rels_dir = posixpath.dirname(member)
        base = posixpath.dirname(rels_dir) if posixpath.basename(rels_dir) == "_rels" else ""
        for rel in root.findall(f"{PKG_REL}Relationship"):
            if rel.attrib.get("TargetMode") == "External":
                continue
            target = rel.attrib.get("Target", "")
            resolved = (
                target.lstrip("/")
                if target.startswith("/")
                else posixpath.normpath(posixpath.join(base, target))
            )
            if resolved not in members:
                errors.append(f"{member}: missing target {resolved!r}")
    book = _xml(archive, "xl/workbook.xml")
    book_rels = _xml(archive, "xl/_rels/workbook.xml.rels")
    rel_ids = {rel.attrib["Id"] for rel in book_rels.findall(f"{PKG_REL}Relationship")}
    for sheet in book.findall(f".//{SS}sheets/{SS}sheet"):
        rid = sheet.attrib.get(f"{REL}id")
        if rid not in rel_ids:
            errors.append(f"workbook.xml: sheet {sheet.attrib.get('name')!r} has unknown {rid!r}")
    return errors


def check_no_nan_or_infinity(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    for name, path in _workbook_sheets(archive):
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        for cell in root.iter(f"{SS}c"):
            cell_type = cell.attrib.get("t", "n")
            if cell_type != "n":
                continue
            value_el = cell.find(f"{SS}v")
            if value_el is None or value_el.text is None:
                continue
            raw = value_el.text.strip()
            try:
                parsed = float(raw)
            except ValueError:
                errors.append(f"{name}!{cell.attrib.get('r')}: non-numeric value {raw!r}")
                continue
            if not math.isfinite(parsed):
                errors.append(f"{name}!{cell.attrib.get('r')}: non-finite value {raw!r}")
    return errors


def check_text_length(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    for index, text in enumerate(_shared_strings(archive)):
        if len(text) > MAX_CELL_CHARS:
            errors.append(f"sharedStrings[{index}]: length {len(text)} > {MAX_CELL_CHARS}")
    for name, path in _workbook_sheets(archive):
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        for cell in root.iter(f"{SS}c"):
            inline = cell.find(f"{SS}is")
            if inline is None:
                continue
            text = "".join(t.text or "" for t in inline.iter(f"{SS}t"))
            if len(text) > MAX_CELL_CHARS:
                errors.append(
                    f"{name}!{cell.attrib.get('r')}: length {len(text)} > {MAX_CELL_CHARS}"
                )
    return errors


def check_text_cells_are_text(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    shared = _shared_strings(archive)
    custom, xfs = _cell_formats(_styles(archive))
    for name, path in _workbook_sheets(archive):
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        for cell in root.iter(f"{SS}c"):
            ref = cell.attrib.get("r", "?")
            if cell.find(f"{SS}f") is not None:
                errors.append(f"{name}!{ref}: contains formula <f>")
                continue
            cell_type = cell.attrib.get("t")
            text: str | None = None
            if cell_type == "s":
                v = cell.find(f"{SS}v")
                if v is not None and v.text is not None:
                    text = shared[int(v.text)]
            elif cell_type == "inlineStr":
                inline = cell.find(f"{SS}is")
                if inline is not None:
                    text = "".join(t.text or "" for t in inline.iter(f"{SS}t"))
            if text and text.startswith(FORMULA_PREFIXES):
                style_index = int(cell.attrib.get("s", "0"))
                fmt_id = int(xfs[style_index].attrib.get("numFmtId", "0"))
                fmt_code = "@" if fmt_id == 49 else custom.get(fmt_id, "")
                if fmt_code != "@":
                    errors.append(f"{name}!{ref}: formula-like text {text[:16]!r} lacks '@' format")
    return errors


def check_sheet_names(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    seen: set[str] = set()
    for name, _ in _workbook_sheets(archive):
        if not name or len(name) > MAX_SHEET_NAME:
            errors.append(f"sheet name {name!r}: invalid length {len(name)}")
        if INVALID_SHEET_CHARS.search(name):
            errors.append(f"sheet name {name!r}: forbidden character")
        if name.startswith("'") or name.endswith("'"):
            errors.append(f"sheet name {name!r}: leading or trailing apostrophe")
        lowered = name.casefold()
        if lowered in seen:
            errors.append(f"duplicate sheet name {name!r}")
        seen.add(lowered)
    return errors


def check_visible_font(archive: ZipFile, *, allowed_sizes: frozenset[float]) -> list[str]:
    errors: list[str] = []
    styles = _styles(archive)
    for index, font in enumerate(styles.findall(f"{SS}fonts/{SS}font")):
        name_el = font.find(f"{SS}name")
        size_el = font.find(f"{SS}sz")
        family = name_el.attrib.get("val") if name_el is not None else None
        size = (
            float(size_el.attrib["val"])
            if size_el is not None and "val" in size_el.attrib
            else None
        )
        if family != "Arial":
            errors.append(f"font[{index}]: font is {family!r}, expected 'Arial'")
        if size not in allowed_sizes:
            errors.append(
                f"font[{index}]: size is {size!r}, expected one of {sorted(allowed_sizes)}"
            )
    return errors


def check_header_style(archive: ZipFile, *, header_sheets: frozenset[int] | None) -> list[str]:
    errors: list[str] = []
    styles = _styles(archive)
    fonts = styles.findall(f"{SS}fonts/{SS}font")
    fills = styles.findall(f"{SS}fills/{SS}fill")
    xfs = styles.findall(f"{SS}cellXfs/{SS}xf")

    for sheet_index, (name, path) in enumerate(_workbook_sheets(archive)):
        if header_sheets is not None and sheet_index not in header_sheets:
            continue
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        pane = root.find(f".//{SS}sheetViews/{SS}sheetView/{SS}pane")
        if pane is None or pane.attrib.get("state") != "frozen" or pane.attrib.get("ySplit") != "1":
            errors.append(f"{name}: row 1 is not frozen")
        row1 = root.find(f".//{SS}sheetData/{SS}row[@r='1']")
        if row1 is None:
            errors.append(f"{name}: missing row 1 header")
            continue
        for cell in row1.findall(f"{SS}c"):
            ref = cell.attrib.get("r", "?")
            xf = xfs[int(cell.attrib.get("s", "0"))]
            font = fonts[int(xf.attrib.get("fontId", "0"))]
            fill = fills[int(xf.attrib.get("fillId", "0"))]
            align = xf.find(f"{SS}alignment")
            if font.find(f"{SS}b") is None:
                errors.append(f"{name}!{ref}: header not bold")
            color_el = font.find(f"{SS}color")
            rgb = (color_el.attrib.get("rgb", "") if color_el is not None else "").upper()
            if rgb not in HEADER_WHITE_RGBS:
                errors.append(f"{name}!{ref}: header font color {rgb!r}, expected white")
            fg = fill.find(f"{SS}patternFill/{SS}fgColor")
            fill_rgb = (fg.attrib.get("rgb", "") if fg is not None else "").upper()
            if fill_rgb != HEADER_FILL_RGB:
                errors.append(f"{name}!{ref}: header fill {fill_rgb!r}, expected {HEADER_FILL_RGB}")
            if align is None or align.attrib.get("wrapText") not in {"1", "true"}:
                errors.append(f"{name}!{ref}: header not wrapped")
    return errors


def check_number_formats(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    custom, xfs = _cell_formats(_styles(archive))
    used_xfs: set[int] = set()
    for _, path in _workbook_sheets(archive):
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        for cell in root.iter(f"{SS}c"):
            if "s" in cell.attrib:
                used_xfs.add(int(cell.attrib["s"]))
    for xf_index in sorted(used_xfs):
        fmt_id = int(xfs[xf_index].attrib.get("numFmtId", "0"))
        if fmt_id in ALLOWED_BUILTIN_NUMFMTS:
            continue
        code = custom.get(fmt_id)
        if code is None:
            errors.append(f"xf[{xf_index}]: disallowed built-in numFmtId={fmt_id}")
            continue
        if LOCALE_TAG.search(code):
            errors.append(f"xf[{xf_index}]: locale tag in format {code!r}")
            continue
        if not any(pattern.fullmatch(code) for pattern in ALLOWED_CUSTOM_FORMATS):
            errors.append(f"xf[{xf_index}]: disallowed number format {code!r}")
    return errors


def _col_index(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha())
    total = 0
    for ch in letters:
        total = total * 26 + (ord(ch.upper()) - ord("A") + 1)
    return total


def check_column_widths(archive: ZipFile) -> list[str]:
    errors: list[str] = []
    for name, path in _workbook_sheets(archive):
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        used_cols = {
            _col_index(cell.attrib["r"]) for cell in root.iter(f"{SS}c") if "r" in cell.attrib
        }
        widths: dict[int, float] = {}
        for col in root.findall(f".//{SS}cols/{SS}col"):
            lo = int(col.attrib["min"])
            hi = int(col.attrib["max"])
            width = float(col.attrib.get("width", "0"))
            for index in range(lo, hi + 1):
                widths[index] = width
        for col_idx in sorted(used_cols):
            col_width = widths.get(col_idx)
            if col_width is None:
                errors.append(f"{name}: column {col_idx} has no explicit width")
            elif not (MIN_WIDTH <= col_width <= MAX_WIDTH):
                errors.append(
                    f"{name}: column {col_idx} width {col_width} outside [{MIN_WIDTH}, {MAX_WIDTH}]"
                )
    return errors


def check_no_table_or_filter(archive: ZipFile, *, allow_filter: bool = False) -> list[str]:
    errors: list[str] = []
    for member in archive.namelist():
        if member.startswith("xl/tables/"):
            errors.append(f"contains table part {member}")
    for name, path in _workbook_sheets(archive):
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        if root.find(f"{SS}tableParts") is not None:
            errors.append(f"{name}: contains <tableParts>")
        if not allow_filter and root.find(f"{SS}autoFilter") is not None:
            errors.append(f"{name}: unexpected <autoFilter>")
    return errors


def check_print_setup(
    archive: ZipFile, *, repeat_header_sheets: frozenset[int] | None
) -> list[str]:
    errors: list[str] = []
    book = _xml(archive, "xl/workbook.xml")
    print_titles = {
        int(item.attrib["localSheetId"]): (item.text or "")
        for item in book.findall(f".//{SS}definedNames/{SS}definedName")
        if item.attrib.get("name") == "_xlnm.Print_Titles" and "localSheetId" in item.attrib
    }
    for sheet_index, (name, path) in enumerate(_workbook_sheets(archive)):
        if path not in archive.namelist():
            continue
        root = _xml(archive, path)
        fit = root.find(f"{SS}sheetPr/{SS}pageSetUpPr")
        if fit is None or fit.attrib.get("fitToPage") not in {"1", "true"}:
            errors.append(f"{name}: missing fitToPage=1")
        setup = root.find(f"{SS}pageSetup")
        if setup is None:
            errors.append(f"{name}: missing <pageSetup>")
        else:
            if setup.attrib.get("paperSize") != "9":
                errors.append(f"{name}: paperSize={setup.attrib.get('paperSize')!r}, expected '9'")
            if setup.attrib.get("fitToWidth") != "1":
                errors.append(
                    f"{name}: fitToWidth={setup.attrib.get('fitToWidth')!r}, expected '1'"
                )
            if setup.attrib.get("fitToHeight") != "0":
                errors.append(
                    f"{name}: fitToHeight={setup.attrib.get('fitToHeight')!r}, expected '0'"
                )
        if repeat_header_sheets is None or sheet_index in repeat_header_sheets:
            formula = print_titles.get(sheet_index, "")
            if not formula.endswith("!$1:$1"):
                errors.append(f"{name}: missing _xlnm.Print_Titles for row 1")
    return errors


def evaluate_own_rules(data: bytes, profile: Profile) -> dict[str, list[str]]:
    with ZipFile(BytesIO(data)) as archive:
        results: dict[str, list[str]] = {
            "pane_and_selection": check_pane_and_selection(archive),
            "fonts_named": check_fonts_named(archive),
            "normal_style": check_normal_style(archive),
            "part_references": check_part_references(archive),
            "no_nan_or_infinity": check_no_nan_or_infinity(archive),
            "text_length": check_text_length(archive),
            "text_cells_are_text": check_text_cells_are_text(archive),
            "sheet_names": check_sheet_names(archive),
            "visible_font": check_visible_font(archive, allowed_sizes=profile.font_sizes),
            "header_style": check_header_style(archive, header_sheets=profile.header_sheets),
            "number_formats": check_number_formats(archive),
            "no_table_or_filter": check_no_table_or_filter(
                archive, allow_filter=profile.allow_filter
            ),
        }
        if profile.check_widths:
            results["column_widths"] = check_column_widths(archive)
        if profile.check_print:
            results["print_setup"] = check_print_setup(
                archive, repeat_header_sheets=profile.repeat_header_sheets
            )
    return {rule: msgs for rule, msgs in results.items() if msgs}


def _rewrite_zip(data: bytes, edits: dict[str, bytes | None]) -> bytes:
    """Return a copy of an xlsx archive with selected parts replaced, added, or removed."""
    out = BytesIO()
    with ZipFile(BytesIO(data), "r") as src, ZipFile(out, "w", ZIP_DEFLATED) as dst:
        seen: set[str] = set()
        for item in src.infolist():
            if item.filename in edits:
                replacement = edits[item.filename]
                seen.add(item.filename)
                if replacement is not None:
                    dst.writestr(item.filename, replacement)
            else:
                dst.writestr(item.filename, src.read(item.filename))
        for name, content in edits.items():
            if name not in seen and content is not None:
                dst.writestr(name, content)
    return out.getvalue()


def _clean_sample() -> bytes:
    return (BROWSER_FIXTURES_DIR / "forecast-hourly-tr.xlsx").read_bytes()


def _run_sdk_validator(paths: list[Path], out_dir: Path) -> dict[Path, list[str]]:
    dotnet = shutil.which("dotnet")
    if dotnet is None:
        if os.environ.get("CI"):
            pytest.fail("dotnet is required in CI to run scripts/excel_validator.")
        pytest.skip("dotnet is not installed locally")
    subprocess.run(  # noqa: S603 -- locked local .NET Open XML validator.
        [dotnet, "restore", "--locked-mode", str(VALIDATOR_PROJECT)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    subprocess.run(  # noqa: S603 -- locked local .NET Open XML validator.
        [
            dotnet,
            "build",
            "--no-restore",
            "-c",
            "Release",
            "-o",
            str(out_dir),
            str(VALIDATOR_PROJECT),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    result = subprocess.run(  # noqa: S603 -- locked local .NET Open XML validator.
        [dotnet, str(out_dir / "ExcelValidator.dll"), *(str(p) for p in paths)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode in {0, 1}, result.stderr
    errors_by_path: dict[Path, list[str]] = {path: [] for path in paths}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        file_str, part, message = line.split("\t", 2)
        errors_by_path[Path(file_str)].append(f"{part}: {message}")
    return errors_by_path


@pytest.fixture(scope="module")
def all_workbooks(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[list[tuple[str, str, Path, Profile]], dict[Path, list[str]]]:
    work_dir = tmp_path_factory.mktemp("excel_gate")
    entries: list[tuple[str, str, Path, Profile]] = []
    for kind, filenames in BROWSER_SAMPLES.items():
        for filename in filenames:
            entries.append((kind, filename, BROWSER_FIXTURES_DIR / filename, Profile()))
    for kind, (_, builder, profile) in SERVER_BUILDERS.items():
        path = work_dir / f"{kind.replace(':', '_')}.xlsx"
        path.write_bytes(builder())
        entries.append((kind, path.name, path, profile))
    sdk_errors = _run_sdk_validator([entry[2] for entry in entries], work_dir / "validator")
    return entries, sdk_errors


def test_every_browser_fixture_and_server_writer_is_registered_in_the_gate() -> None:
    on_disk = {path.name for path in BROWSER_FIXTURES_DIR.glob("*.xlsx")}
    listed = {name for names in BROWSER_SAMPLES.values() for name in names}
    assert on_disk == listed

    writer_pattern = re.compile(r"\bWorkbook\(|import xlsxwriter\b")
    found_modules = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "src" / "pyracast").rglob("*.py")
        if writer_pattern.search(path.read_text(encoding="utf-8"))
    }
    registered_modules = {module for module, _, _ in SERVER_BUILDERS.values()}
    assert found_modules == registered_modules


def test_every_workbook_passes_the_sdk_validator_and_standard_rules(
    all_workbooks: tuple[list[tuple[str, str, Path, Profile]], dict[Path, list[str]]],
) -> None:
    entries, sdk_errors = all_workbooks
    for kind, label, path, profile in entries:
        faults = evaluate_own_rules(path.read_bytes(), profile)
        if sdk_errors[path]:
            faults["sdk"] = sdk_errors[path]
        expected = KNOWN_SERVER_FAULTS.get(kind, frozenset())
        actual = frozenset(faults)
        unexpected = actual - expected
        fixed = expected - actual
        unexpected_details = {k: faults[k] for k in sorted(unexpected)}
        assert not unexpected, f"{kind} ({label}) has unexpected faults: {unexpected_details}"
        assert not fixed, (
            f"{kind} ({label}) no longer fails {sorted(fixed)}: remove from KNOWN_SERVER_FAULTS"
        )


# --- Dedicated broken-file tests: one per Section-2 rule ---


def test_rule_pane_and_selection_rejects_wrong_active_pane_and_zero_split() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_pane_and_selection(z) == []
        sheet1 = z.read("xl/worksheets/sheet1.xml").decode()
    broken = _rewrite_zip(
        clean,
        {
            "xl/worksheets/sheet1.xml": sheet1.replace(
                'ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/>',
                'xSplit="0" ySplit="1" topLeftCell="A2" activePane="bottomRight" state="frozen"/>',
            ).encode()
        },
    )
    with ZipFile(BytesIO(broken)) as z:
        msgs = check_pane_and_selection(z)
    assert any("xSplit=0" in m for m in msgs)
    assert any("activePane" in m for m in msgs)
    assert any("missing <selection" in m for m in msgs)


def test_rule_fonts_named_rejects_unnamed_font_and_theme_scheme() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_fonts_named(z) == []
        styles = z.read("xl/styles.xml").decode()
    broken = _rewrite_zip(
        clean,
        {
            "xl/styles.xml": styles.replace(
                '<name val="Arial"/>', '<scheme val="minor"/>', 1
            ).encode()
        },
    )
    with ZipFile(BytesIO(broken)) as z:
        msgs = check_fonts_named(z)
    assert any("missing <name>" in m for m in msgs)
    assert any("<scheme>" in m for m in msgs)


def test_rule_normal_style_rejects_missing_normal_style() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_normal_style(z) == []
        styles = z.read("xl/styles.xml").decode()
    broken = _rewrite_zip(
        clean,
        {"xl/styles.xml": re.sub(r"<cellStyles[^>]*>.*?</cellStyles>", "", styles).encode()},
    )
    with ZipFile(BytesIO(broken)) as z:
        assert check_normal_style(z)


def test_rule_part_references_rejects_missing_part() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_part_references(z) == []
    broken = _rewrite_zip(clean, {"xl/worksheets/sheet2.xml": None})
    with ZipFile(BytesIO(broken)) as z:
        msgs = check_part_references(z)
    assert any("sheet2.xml" in m for m in msgs)


def test_rule_no_nan_or_infinity_rejects_non_finite_cell() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_no_nan_or_infinity(z) == []
        sheet1 = z.read("xl/worksheets/sheet1.xml").decode()
    broken = _rewrite_zip(
        clean,
        {"xl/worksheets/sheet1.xml": sheet1.replace("<v>0.425</v>", "<v>NaN</v>", 1).encode()},
    )
    with ZipFile(BytesIO(broken)) as z:
        msgs = check_no_nan_or_infinity(z)
    assert any("NaN" in m for m in msgs)


def test_rule_text_length_rejects_string_over_excel_limit() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_text_length(z) == []
        sst = z.read("xl/sharedStrings.xml").decode()
    broken = _rewrite_zip(
        clean,
        {
            "xl/sharedStrings.xml": sst.replace(
                "<t>Doğu</t>", f"<t>{'x' * (MAX_CELL_CHARS + 1)}</t>", 1
            ).encode()
        },
    )
    with ZipFile(BytesIO(broken)) as z:
        assert check_text_length(z)


def test_rule_text_cells_are_text_rejects_formula_cell_and_unquoted_formula_prefix() -> None:
    outages = (BROWSER_FIXTURES_DIR / "outages-tr.xlsx").read_bytes()
    with ZipFile(BytesIO(outages)) as z:
        assert check_text_cells_are_text(z) == []
        sheet1 = z.read("xl/worksheets/sheet1.xml").decode()
    with_formula = _rewrite_zip(
        outages,
        {
            "xl/worksheets/sheet1.xml": re.sub(
                r'<c r="A2"[^>]*>.*?</c>',
                '<c r="A2" s="2"><f>1+1</f><v>2</v></c>',
                sheet1,
                count=1,
            ).encode()
        },
    )
    with ZipFile(BytesIO(with_formula)) as z:
        assert any("formula" in m for m in check_text_cells_are_text(z))

    without_text_fmt = _rewrite_zip(
        outages,
        {
            "xl/worksheets/sheet1.xml": re.sub(
                r'(<c r="A2" )s="\d+"',
                r'\1s="0"',
                sheet1,
                count=1,
            ).encode()
        },
    )
    with ZipFile(BytesIO(without_text_fmt)) as z:
        assert any("lacks '@' format" in m for m in check_text_cells_are_text(z))


def test_rule_sheet_names_rejects_illegal_or_long_sheet_name() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_sheet_names(z) == []
        book = z.read("xl/workbook.xml").decode()
    broken = _rewrite_zip(
        clean,
        {"xl/workbook.xml": book.replace('name="Tahmin"', 'name="Bad/Name"', 1).encode()},
    )
    with ZipFile(BytesIO(broken)) as z:
        assert any("forbidden" in m for m in check_sheet_names(z))


def test_rule_visible_font_rejects_non_arial_font() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_visible_font(z, allowed_sizes=frozenset({11.0})) == []
        styles = z.read("xl/styles.xml").decode()
    broken = _rewrite_zip(
        clean,
        {"xl/styles.xml": styles.replace('val="Arial"', 'val="Calibri"', 1).encode()},
    )
    with ZipFile(BytesIO(broken)) as z:
        assert any("Calibri" in m for m in check_visible_font(z, allowed_sizes=frozenset({11.0})))


def test_rule_header_style_rejects_unfrozen_or_wrong_fill_header() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_header_style(z, header_sheets=None) == []
        styles = z.read("xl/styles.xml").decode()
    broken = _rewrite_zip(
        clean,
        {"xl/styles.xml": styles.replace('rgb="FF09383A"', 'rgb="FF123456"').encode()},
    )
    with ZipFile(BytesIO(broken)) as z:
        assert any("header fill" in m for m in check_header_style(z, header_sheets=None))


def test_rule_number_formats_rejects_locale_tag() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_number_formats(z) == []
        styles = z.read("xl/styles.xml").decode()
    broken = _rewrite_zip(
        clean,
        {
            "xl/styles.xml": styles.replace(
                'formatCode="dd mmm yyyy"', 'formatCode="[$-tr-TR]dd mmm yyyy"'
            ).encode()
        },
    )
    with ZipFile(BytesIO(broken)) as z:
        assert any("locale tag" in m for m in check_number_formats(z))


def test_rule_column_widths_rejects_out_of_range_width() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_column_widths(z) == []
        sheet1 = z.read("xl/worksheets/sheet1.xml").decode()
    broken = _rewrite_zip(
        clean,
        {
            "xl/worksheets/sheet1.xml": re.sub(
                r'width="[\d.]+"', 'width="5"', sheet1, count=1
            ).encode()
        },
    )
    with ZipFile(BytesIO(broken)) as z:
        assert any("outside" in m for m in check_column_widths(z))


def test_rule_no_table_or_filter_rejects_table_part() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_no_table_or_filter(z) == []
    broken = _rewrite_zip(clean, {"xl/tables/table1.xml": b"<table/>"})
    with ZipFile(BytesIO(broken)) as z:
        assert any("table part" in m for m in check_no_table_or_filter(z))


def test_rule_print_setup_rejects_missing_print_titles() -> None:
    clean = _clean_sample()
    with ZipFile(BytesIO(clean)) as z:
        assert check_print_setup(z, repeat_header_sheets=None) == []
        book = z.read("xl/workbook.xml").decode()
    broken = _rewrite_zip(
        clean,
        {"xl/workbook.xml": re.sub(r"<definedNames>.*?</definedNames>", "", book).encode()},
    )
    with ZipFile(BytesIO(broken)) as z:
        assert any("Print_Titles" in m for m in check_print_setup(z, repeat_header_sheets=None))


def test_missing_dotnet_skips_locally_and_fails_in_ci(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    monkeypatch.delenv("CI", raising=False)
    with pytest.raises(pytest.skip.Exception):
        _run_sdk_validator([], tmp_path)

    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception):
        _run_sdk_validator([], tmp_path)
