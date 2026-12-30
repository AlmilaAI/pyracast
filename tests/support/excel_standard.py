"""Conformance rules and Open XML SDK runner for Pyracast Excel workbooks."""

from __future__ import annotations

import math
import os
import posixpath
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[2]
VALIDATOR_PROJECT = ROOT / "scripts" / "excel_validator" / "ExcelValidator.csproj"

SS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

MAX_CELL_CHARS = 32_767
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
LOCALE_TAG = re.compile(r"\[\$-")
ALLOWED_CUSTOM_FORMATS = (
    re.compile(r"^(@|General|dd mmm yyyy)$"),
    re.compile(r'^(?:dd mmm yyyy )?hh:mm(?:" \(UTC[+-]\d\d:\d\d\)")?$'),
    re.compile(r"^#,##0(?:\.0{1,5})?$"),
)
ALLOWED_BUILTIN_NUMFMTS = frozenset({0, 3, 4, 49})
BUILTIN_FORMAT_CODES: dict[int, str] = {0: "General", 3: "#,##0", 4: "#,##0.00", 49: "@"}
NUMBER_FORMAT_RE = re.compile(r"^#,##0(?:\.(0+))?$")
MIN_WIDTH, MAX_WIDTH = 8.0, 40.0
HEADER_FILL_RGB = "FF09383A"
HEADER_WHITE_RGBS = frozenset({"FFFFFFFF", "FFFFFF"})
ALLOWED_WRITER_FORMULAS = (
    re.compile(r"^ROUND\(SUM\('[^']+'!\$[A-Z]+\$2:\$[A-Z]+\$\d+\),[0-5]\)$"),
    re.compile(r"^ROUND\('[^']+'!\$[A-Z]+\$\d+,[0-5]\)$"),
    re.compile(
        r"^IF\(ISERROR\((?P<ref>'[^']+'!\$[A-Z]+\$\d+)\),NA\(\),"
        r"IF\(ISNUMBER\((?P=ref)\),IF\(AND\((?P=ref)>0,MOD\((?P=ref),1\)>1/172800,"
        r"SUMPRODUCT\(\(ABS\(MOD\((?P=ref),1\)-\$C\$2:\$C\$(?P<n>\d+)\)<1/172800\)\*1\)=1\),"
        r"SUMPRODUCT\(\(ABS\(MOD\((?P=ref),1\)-\$C\$2:\$C\$(?P=n)\)<1/172800\)\*\$B\$2:\$B\$(?P=n)\),NA\(\)\),"
        r"IF\(SUMPRODUCT\(EXACT\(\$A\$2:\$A\$(?P=n),(?P=ref)\)\*1\)=1,"
        r"SUMPRODUCT\(EXACT\(\$A\$2:\$A\$(?P=n),(?P=ref)\)\*\$B\$2:\$B\$(?P=n)\),NA\(\)\)\)\)$"
    ),
    re.compile(
        r"^INDEX\(\$D\$\d+:\$[A-Z]+\$\d+,1\+(?:IF\(\$B\$\d+>\d+,[124],0\)(?:\+(?=IF))?){1,3}\)$"
    ),
)


_TRIAL_RESULTS = r"'(?:Results|Sonuç)'"
_TRIAL_HOURS = r"'(?:Hours|Saatler)'"
_TRIAL_STR = r'"[^"\\\[\]]+"'
_TRIAL_B3 = r"INDEX\(\$B\$2:\$B\$4,2\)"
_TRIAL_D3 = r"INDEX\(\$D\$2:\$D\$4,2\)"
_TRIAL_IDX_C = r"INDEX\(\$C\$1:\$C\$512,(?P=r)\)"
_TRIAL_IDX_D = r"INDEX\(\$D\$1:\$D\$512,(?P=r)\)"
_TRIAL_IDX_E = r"INDEX\(\$E\$1:\$E\$512,(?P=r)\)"
_TRIAL_IDX_F = r"INDEX\(\$F\$1:\$F\$512,(?P=r)\)"


def _trial_idx_num_check(col: str) -> str:
    ref = rf"INDEX\(\${col}\$1:\${col}\$512,(?P=r)\)"
    return rf'IF\(ISERROR\({ref}\),1,IF\({ref}="",0,IF\(ISNUMBER\({ref}\),IF\({ref}<0,1,0\),1\)\)\)'


ALLOWED_TRIAL_FORMULAS: tuple[re.Pattern[str], ...] = (
    # Results: setup validation, scalar totals, relative lead, and verdict banner.
    re.compile(
        rf"^IF\(ISERROR\({_TRIAL_B3}\),0,IF\(ISNUMBER\({_TRIAL_B3}\),"
        rf"IF\(AND\({_TRIAL_B3}>=1,{_TRIAL_B3}<=2958436,INT\({_TRIAL_B3}\)={_TRIAL_B3}\),"
        rf"{_TRIAL_B3},0\),0\)\)$"
    ),
    re.compile(
        rf'^IF\(ISERROR\({_TRIAL_D3}\),0,IF\(TRIM\({_TRIAL_D3}\)="MWh",1000000,'
        rf'IF\(TRIM\({_TRIAL_D3}\)="kWh",1000,0\)\)\)$'
    ),
    re.compile(r"^IF\(AND\(\$K\$1>0,\$K\$2>0\),1,0\)$"),
    re.compile(r"^SUM\(\$[MNOPT]\$2:\$[MNOPT]\$31\)$"),
    re.compile(rf"^SUM\({_TRIAL_HOURS}!\$[IJKL]\$\d+:\$[IJKL]\$\d+\)$"),
    re.compile(rf"^SUM\({_TRIAL_HOURS}!\$M\$2:\$M\$511\)$"),
    re.compile(
        r"^IF\(OR\(\$K\$4=0,\$K\$5=\$K\$6\),0,"
        r"IF\(\$K\$6<\$K\$5,"
        r"IF\(\$K\$6=0,1000,IF\(ROUND\(1000\*\(\$K\$5-\$K\$6\)/\$K\$5,0\)>=1000,1001,"
        r"ROUND\(1000\*\(\$K\$5-\$K\$6\)/\$K\$5,0\)\)\),"
        r"IF\(\$K\$5=0,1000,IF\(ROUND\(1000\*\(\$K\$6-\$K\$5\)/\$K\$6,0\)>=1000,1001,"
        r"ROUND\(1000\*\(\$K\$6-\$K\$5\)/\$K\$6,0\)\)\)\)\)$"
    ),
    re.compile(
        rf"^IF\(ISERROR\({_TRIAL_B3}\),{_TRIAL_STR},"
        rf'IF\(AND\({_TRIAL_B3}="",\$K\$2>0\),{_TRIAL_STR},'
        rf"IF\(\$K\$3=0,{_TRIAL_STR},"
        rf"IF\(\$K\$4=0,{_TRIAL_STR},"
        rf"IF\(\$K\$5=\$K\$6,{_TRIAL_STR},"
        rf"IF\(\$K\$6<\$K\$5,"
        rf'IF\(\$K\$8=0,{_TRIAL_STR},IF\(\$K\$8=1001,{_TRIAL_STR},{_TRIAL_STR}&IF\(MOD\(\$K\$8,10\)=0,INT\(\$K\$8/10\),INT\(\$K\$8/10\)&"[.,]"&MOD\(\$K\$8,10\)\)&{_TRIAL_STR}\)\),'
        rf'IF\(\$K\$8=0,{_TRIAL_STR},IF\(\$K\$8=1001,{_TRIAL_STR},{_TRIAL_STR}&IF\(MOD\(\$K\$8,10\)=0,INT\(\$K\$8/10\),INT\(\$K\$8/10\)&"[.,]"&MOD\(\$K\$8,10\)\)&{_TRIAL_STR}\)\)\)\)\)\)\)\)$'
    ),
    # Results: summary metrics, coverage, and daily chart/win helpers.
    re.compile(r"^(\$K\$[49])$"),
    re.compile(r'^\$K\$10&" / 30"$'),
    re.compile(r'^IF\(\$K\$4>0,\$K\$[567]/1000000,"—"\)$'),
    re.compile(r'^IF\(AND\(\$K\$4>0,\$K\$7>0\),100\*\$K\$[56]/\$K\$7,"—"\)$'),
    re.compile(r'^IF\(\$K\$4>0,COUNTIF\(\$S\$2:\$S\$31,"[YPT]"\),"—"\)$'),
    re.compile(rf'^IF\(\$K\$9>0,{_TRIAL_STR},"—"\)$'),
    re.compile(r"^IF\(\$K\$1>0,\$K\$1\+\d+,NA\(\)\)$"),
    re.compile(r"^IF\(M(?P<r>\d+)>0,[NO](?P=r)/1000000,NA\(\)\)$"),
    re.compile(
        r'^IF\(M(?P<r>\d+)=0,"—",IF\(O(?P=r)<N(?P=r),"P",IF\(N(?P=r)<O(?P=r),"Y","T"\)\)\)$'
    ),
    re.compile(r"^IF\(M\d+>0,1,0\)$"),
    # Hours: dynamic unit headings, dates, row validation, shared scoring test, and Wh helpers.
    re.compile(
        rf"^IF\({_TRIAL_RESULTS}!\$K\$2=1000,{_TRIAL_STR},"
        rf"IF\({_TRIAL_RESULTS}!\$K\$2=1000000,{_TRIAL_STR},{_TRIAL_STR}\)\)$"
    ),
    re.compile(rf'^IF\({_TRIAL_RESULTS}!\$K\$1>0,{_TRIAL_RESULTS}!\$K\$1\+\d+,"—"\)$'),
    re.compile(
        r"^IF\(IF\(ISERROR\(INDEX\(\$F\$1:\$F\$512,(?P<r>\d+)\)\),1,"
        rf'IF\(OR\(TRIM\({_TRIAL_IDX_F}\)="",TRIM\({_TRIAL_IDX_F}\)="x"\),0,1\)\)=1,'
        rf"{_TRIAL_STR},"
        rf"IF\({_trial_idx_num_check('C')}\+{_trial_idx_num_check('D')}\+"
        rf"{_trial_idx_num_check('E')}>0,{_TRIAL_STR},"
        rf'IF\(TRIM\({_TRIAL_IDX_F}\)="x",{_TRIAL_STR},"—"\)\)\)$'
    ),
    re.compile(
        rf"^IF\({_TRIAL_RESULTS}!\$K\$3=0,0,"
        r"IF\(ISERROR\(INDEX\(\$F\$1:\$F\$512,(?P<r>\d+)\)\),0,"
        rf'IF\(TRIM\({_TRIAL_IDX_F}\)<>"",0,'
        rf"IF\(ISERROR\({_TRIAL_IDX_C}\),0,IF\(ISERROR\({_TRIAL_IDX_D}\),0,"
        rf"IF\(ISERROR\({_TRIAL_IDX_E}\),0,"
        rf"IF\(AND\(ISNUMBER\({_TRIAL_IDX_C}\),ISNUMBER\({_TRIAL_IDX_D}\),ISNUMBER\({_TRIAL_IDX_E}\)\),"
        rf"IF\(AND\({_TRIAL_IDX_C}>=0,{_TRIAL_IDX_D}>=0,{_TRIAL_IDX_E}>=0\),1,0\),0\)\)\)\)\)\)\)$"
    ),
    re.compile(
        rf"^IF\(I(?P<r>\d+)=1,ABS\(ROUND\(INDEX\(\$[CD]\$1:\$[CD]\$512,(?P=r)\)\*{_TRIAL_RESULTS}!\$K\$2,0\)-"
        rf"ROUND\({_TRIAL_IDX_E}\*{_TRIAL_RESULTS}!\$K\$2,0\)\),0\)$"
    ),
    re.compile(rf"^IF\(I(?P<r>\d+)=1,ROUND\({_TRIAL_IDX_E}\*{_TRIAL_RESULTS}!\$K\$2,0\),0\)$"),
    re.compile(rf'^IF\(OR\(G(?P<r>\d+)="—",G(?P=r)={_TRIAL_STR}\),0,1\)$'),
)


@dataclass(frozen=True)
class Profile:
    """Per-kind rule profile where a document differs on purpose."""

    font_sizes: frozenset[float] = frozenset({11.0})
    header_sheets: frozenset[int] | None = None
    repeat_header_sheets: frozenset[int] | None = None
    allow_filter: bool = False
    allow_formulas: bool = False
    allowed_formulas: tuple[re.Pattern[str], ...] = ALLOWED_WRITER_FORMULAS
    check_widths: bool = True
    check_print: bool = True


def _xml(archive: ZipFile, member: str) -> ET.Element:
    return ET.fromstring(archive.read(member))  # noqa: S314 -- workbooks built by our own writers.


def _col_index(ref: str) -> int:
    total = 0
    for ch in ref:
        if ch.isalpha():
            total = total * 26 + (ord(ch.upper()) - ord("A") + 1)
    return total


def _sheets(archive: ZipFile) -> tuple[ET.Element, list[tuple[str, ET.Element]]]:
    book, rels = _xml(archive, "xl/workbook.xml"), _xml(archive, "xl/_rels/workbook.xml.rels")
    targets = {
        r.attrib["Id"]: (
            r.attrib["Target"].lstrip("/")
            if r.attrib["Target"].startswith("/")
            else posixpath.normpath(posixpath.join("xl", r.attrib["Target"]))
        )
        for r in rels.findall(f"{PKG_REL}Relationship")
        if r.attrib.get("TargetMode") != "External"
    }
    members = set(archive.namelist())
    return book, [
        (s.attrib.get("name", ""), _xml(archive, target))
        for s in book.findall(f".//{SS}sheets/{SS}sheet")
        if (target := targets.get(s.attrib.get(f"{REL}id", ""), "")) in members
    ]


def _check_styles(
    styles: ET.Element,
    custom: dict[int, str],
    xfs: list[ET.Element],
    used_xfs: set[int],
    profile: Profile,
    add: defaultdict[str, list[str]],
) -> None:
    for i, font in enumerate(styles.findall(f"{SS}fonts/{SS}font")):
        name_el, size_el = font.find(f"{SS}name"), font.find(f"{SS}sz")
        family = name_el.attrib.get("val", "").strip() if name_el is not None else ""
        size = (
            float(size_el.attrib["val"])
            if size_el is not None and "val" in size_el.attrib
            else None
        )
        if family != "Arial":
            add["fonts"].append(f"font[{i}]: {family!r}, expected 'Arial'")
        if size not in profile.font_sizes:
            add["fonts"].append(f"font[{i}]: size {size!r} not in {sorted(profile.font_sizes)}")
        if font.find(f"{SS}scheme") is not None:
            add["fonts"].append(f"font[{i}]: theme <scheme>")
        if any("theme" in c.attrib for c in font.findall(f"{SS}color")):
            add["fonts"].append(f"font[{i}]: theme color")

    style_xfs = styles.findall(f"{SS}cellStyleXfs/{SS}xf")
    normals = [
        s
        for s in styles.findall(f"{SS}cellStyles/{SS}cellStyle")
        if s.attrib.get("name") == "Normal"
    ]
    if not style_xfs or not normals:
        add["normal_style"].append("missing Normal style or <cellStyleXfs>")
    elif not (0 <= int(normals[0].attrib.get("xfId", "-1")) < len(style_xfs)):
        add["normal_style"].append("Normal style xfId out of range")

    for xf_i in sorted(used_xfs):
        fmt_id = int(xfs[xf_i].attrib.get("numFmtId", "0"))
        if fmt_id in ALLOWED_BUILTIN_NUMFMTS:
            continue
        code = custom.get(fmt_id)
        if code is None:
            add["number_formats"].append(f"xf[{xf_i}]: disallowed numFmtId={fmt_id}")
        elif LOCALE_TAG.search(code):
            add["number_formats"].append(f"xf[{xf_i}]: locale tag in {code!r}")
        elif not any(p.fullmatch(code) for p in ALLOWED_CUSTOM_FORMATS):
            add["number_formats"].append(f"xf[{xf_i}]: disallowed format {code!r}")


def _check_header(
    name: str,
    root: ET.Element,
    fonts: list[ET.Element],
    fills: list[ET.Element],
    xfs: list[ET.Element],
    out: list[str],
) -> None:
    pane = root.find(f".//{SS}sheetViews/{SS}sheetView/{SS}pane")
    if pane is None or pane.attrib.get("state") != "frozen" or pane.attrib.get("ySplit") != "1":
        out.append(f"{name}: row 1 is not frozen")
    if (row_el := root.find(f".//{SS}sheetData/{SS}row[@r='1']")) is None:
        out.append(f"{name}: missing row 1 header")
        return
    for cell in row_el.findall(f"{SS}c"):
        ref, xf = cell.attrib.get("r", "?"), xfs[int(cell.attrib.get("s", "0"))]
        font, fill, align = (
            fonts[int(xf.attrib.get("fontId", "0"))],
            fills[int(xf.attrib.get("fillId", "0"))],
            xf.find(f"{SS}alignment"),
        )
        rgb = (
            c.attrib.get("rgb", "") if (c := font.find(f"{SS}color")) is not None else ""
        ).upper()
        fg = fill.find(f"{SS}patternFill/{SS}fgColor")
        if font.find(f"{SS}b") is None:
            out.append(f"{name}!{ref}: header not bold")
        if rgb not in HEADER_WHITE_RGBS:
            out.append(f"{name}!{ref}: header font color {rgb!r}")
        if (fg.attrib.get("rgb", "") if fg is not None else "").upper() != HEADER_FILL_RGB:
            out.append(f"{name}!{ref}: wrong header fill")
        if align is None or align.attrib.get("wrapText") not in {"1", "true"}:
            out.append(f"{name}!{ref}: header not wrapped")


def _shown_width(
    cell_type: str,
    raw_value: str | None,
    fmt: str,
    *,
    wrapped: bool,
) -> float:
    if raw_value is None or raw_value == "":
        return 0.0
    if cell_type == "n":
        if "dd mmm yyyy" in fmt or "hh:mm" in fmt:
            needed = 0
            if "dd mmm yyyy" in fmt:
                needed += 12  # Worst-case localized month such as "28 Sept 2026".
            if "hh:mm" in fmt:
                needed += (1 if needed else 0) + 5
            if "UTC" in fmt:
                needed += 12  # " (UTC+03:00)"
            return float(min(needed, MAX_WIDTH))
        if (match := NUMBER_FORMAT_RE.fullmatch(fmt)) is not None:
            try:
                value = float(raw_value)
            except ValueError:
                return 0.0
            if not math.isfinite(value):
                return 0.0
            decimals = len(match.group(1)) if match.group(1) else 0
            return float(min(len(f"{value:,.{decimals}f}"), MAX_WIDTH))
        return float(min(len(raw_value.strip()), MAX_WIDTH))
    if wrapped:
        longest = max(
            (len(word) for line in raw_value.splitlines() for word in line.split()),
            default=0,
        )
    else:
        longest = max((len(line) for line in raw_value.splitlines()), default=0)
    return float(min(longest, MAX_WIDTH))


def _merged_spans(root: ET.Element) -> dict[str, tuple[int, int]]:
    spans: dict[str, tuple[int, int]] = {}
    for merge in root.findall(f".//{SS}mergeCells/{SS}mergeCell"):
        ref = merge.attrib.get("ref", "")
        if ":" in ref:
            start, end = ref.split(":", 1)
            spans[start] = (_col_index(start), _col_index(end))
    return spans


def _check_cells(
    name: str,
    root: ET.Element,
    shared: list[str],
    custom: dict[int, str],
    xfs: list[ET.Element],
    used_xfs: set[int],
    add: defaultdict[str, list[str]],
    *,
    allow_formulas: bool = False,
    allowed_formulas: tuple[re.Pattern[str], ...] = ALLOWED_WRITER_FORMULAS,
) -> tuple[set[int], dict[tuple[int, int], float]]:
    used_cols: set[int] = set()
    required_widths: dict[tuple[int, int], float] = {}
    merged = _merged_spans(root)
    for row_el in root.findall(f".//{SS}sheetData/{SS}row"):
        row_day: int | None = None
        for cell in row_el.findall(f"{SS}c"):
            ref = cell.attrib.get("r", "?")
            col_i = _col_index(ref) if "r" in cell.attrib else 0
            if col_i:
                used_cols.add(col_i)
            xf_i = int(cell.attrib.get("s", "0"))
            if "s" in cell.attrib:
                used_xfs.add(xf_i)
            if (f := cell.find(f"{SS}f")) is not None:
                if not allow_formulas:
                    add["text_cells_are_text"].append(f"{name}!{ref}: contains formula <f>")
                    continue
                formula_text = (f.text or "").strip()
                if not any(p.fullmatch(formula_text) for p in allowed_formulas):
                    add["text_cells_are_text"].append(
                        f"{name}!{ref}: disallowed formula {formula_text!r}"
                    )
                v_el = cell.find(f"{SS}v")
                if v_el is None or v_el.text is None or not v_el.text.strip():
                    add["text_cells_are_text"].append(f"{name}!{ref}: formula missing cached <v>")
            xf = xfs[xf_i]
            fmt_id = int(xf.attrib.get("numFmtId", "0"))
            fmt = custom.get(fmt_id, BUILTIN_FORMAT_CODES.get(fmt_id, "General"))
            align = xf.find(f"{SS}alignment")
            wrapped = align is not None and align.attrib.get("wrapText") in {"1", "true"}
            cell_type = cell.attrib.get("t", "n")
            raw_value: str | None = None
            if cell_type == "n":
                if (v := cell.find(f"{SS}v")) is not None and v.text is not None:
                    raw_value = v.text
                    try:
                        if not math.isfinite(float(v.text.strip())):
                            add["no_nan_or_infinity"].append(f"{name}!{ref}: non-finite {v.text!r}")
                        elif "yyyy" in fmt:
                            shown_day = int(float(v.text))
                            if "hh" not in fmt:
                                row_day = shown_day
                            elif row_day is not None and shown_day in {0, row_day}:
                                add["date_once_per_row"].append(f"{name}!{ref}: repeats the date")
                    except ValueError:
                        add["no_nan_or_infinity"].append(f"{name}!{ref}: non-numeric {v.text!r}")
            else:
                if (
                    cell_type == "s"
                    and (v := cell.find(f"{SS}v")) is not None
                    and v.text is not None
                ):
                    raw_value = shared[int(v.text)]
                elif cell_type == "inlineStr" and (inline := cell.find(f"{SS}is")) is not None:
                    raw_value = "".join(t.text or "" for t in inline.iter(f"{SS}t"))
                    if len(raw_value) > MAX_CELL_CHARS:
                        add["text_length"].append(
                            f"{name}!{ref}: length {len(raw_value)} > {MAX_CELL_CHARS}"
                        )
                if raw_value and raw_value.startswith(FORMULA_PREFIXES) and fmt != "@":
                    add["text_cells_are_text"].append(f"{name}!{ref}: formula-like text lacks '@'")
            if col_i:
                span = merged.get(ref, (col_i, col_i))
                needed = _shown_width(cell_type, raw_value, fmt, wrapped=wrapped)
                if needed > required_widths.get(span, 0.0):
                    required_widths[span] = needed
    return used_cols, required_widths


def evaluate_own_rules(data: bytes, profile: Profile = Profile()) -> dict[str, list[str]]:
    add: defaultdict[str, list[str]] = defaultdict(list)
    with ZipFile(BytesIO(data)) as archive:
        book, sheets = _sheets(archive)
        styles = _xml(archive, "xl/styles.xml")
        shared = (
            [
                "".join(t.text or "" for t in si.iter(f"{SS}t"))
                for si in _xml(archive, "xl/sharedStrings.xml").findall(f"{SS}si")
            ]
            if "xl/sharedStrings.xml" in archive.namelist()
            else []
        )
        add["text_length"].extend(
            f"sharedStrings[{i}]: length {len(t)} > {MAX_CELL_CHARS}"
            for i, t in enumerate(shared)
            if len(t) > MAX_CELL_CHARS
        )
        add["no_table_or_filter"].extend(
            f"table part {m}" for m in archive.namelist() if m.startswith("xl/tables/")
        )
        custom = {
            int(f.attrib["numFmtId"]): f.attrib["formatCode"]
            for f in styles.findall(f"{SS}numFmts/{SS}numFmt")
        }
        fonts, fills, xfs = (
            styles.findall(f"{SS}fonts/{SS}font"),
            styles.findall(f"{SS}fills/{SS}fill"),
            styles.findall(f"{SS}cellXfs/{SS}xf"),
        )
        print_titles = {
            int(n.attrib["localSheetId"]): (n.text or "")
            for n in book.findall(f".//{SS}definedNames/{SS}definedName")
            if n.attrib.get("name") == "_xlnm.Print_Titles" and "localSheetId" in n.attrib
        }

        used_xfs: set[int] = set()
        for idx, (name, root) in enumerate(sheets):
            for view in root.findall(f".//{SS}sheetViews/{SS}sheetView"):
                if (pane := view.find(f"{SS}pane")) is None:
                    continue
                x_raw, y_raw = pane.attrib.get("xSplit"), pane.attrib.get("ySplit")
                x, y = (int(float(x_raw)) if x_raw else 0), (int(float(y_raw)) if y_raw else 0)
                if (x_raw is not None and x == 0) or (y_raw is not None and y == 0):
                    add["pane_and_selection"].append(f"{name}: zero split")
                expected = (
                    "bottomRight" if x and y else "bottomLeft" if y else "topRight" if x else None
                )
                if expected and pane.attrib.get("activePane") != expected:
                    add["pane_and_selection"].append(
                        f"{name}: activePane={pane.attrib.get('activePane')!r}"
                    )
                if expected and expected not in {
                    s.attrib.get("pane") for s in view.findall(f"{SS}selection")
                }:
                    add["pane_and_selection"].append(
                        f"{name}: missing <selection pane={expected!r}>"
                    )

            used_cols, required_widths = _check_cells(
                name,
                root,
                shared,
                custom,
                xfs,
                used_xfs,
                add,
                allow_formulas=profile.allow_formulas,
                allowed_formulas=profile.allowed_formulas,
            )
            if profile.header_sheets is None or idx in profile.header_sheets:
                _check_header(name, root, fonts, fills, xfs, add["header_style"])
            if root.find(f"{SS}tableParts") is not None:
                add["no_table_or_filter"].append(f"{name}: contains <tableParts>")
            if not profile.allow_filter and root.find(f"{SS}autoFilter") is not None:
                add["no_table_or_filter"].append(f"{name}: unexpected <autoFilter>")
            if profile.check_widths:
                widths = {
                    i: float(c.attrib.get("width", "0"))
                    for c in root.findall(f".//{SS}cols/{SS}col")
                    for i in range(int(c.attrib["min"]), int(c.attrib["max"]) + 1)
                }
                for col_i in sorted(used_cols):
                    w = widths.get(col_i)
                    if w is None or not (MIN_WIDTH <= w <= MAX_WIDTH):
                        add["column_widths"].append(
                            f"{name}: col {col_i} width {w} outside [{MIN_WIDTH}, {MAX_WIDTH}]"
                        )
                for (start_col, end_col), needed in sorted(required_widths.items()):
                    if any(widths.get(c) is None for c in range(start_col, end_col + 1)):
                        continue
                    total = sum(widths[c] for c in range(start_col, end_col + 1))
                    if total < needed:
                        col_label = (
                            f"col {start_col}"
                            if start_col == end_col
                            else f"cols {start_col}..{end_col}"
                        )
                        add["column_widths"].append(
                            f"{name}: {col_label} width {total} narrower than shown value "
                            f"({needed:.0f})"
                        )
            if profile.check_print:
                fit, setup = root.find(f"{SS}sheetPr/{SS}pageSetUpPr"), root.find(f"{SS}pageSetup")
                if fit is None or fit.attrib.get("fitToPage") not in {"1", "true"}:
                    add["print_setup"].append(f"{name}: missing fitToPage=1")
                if (
                    setup is None
                    or setup.attrib.get("paperSize") != "9"
                    or setup.attrib.get("fitToWidth", "1") != "1"
                    or setup.attrib.get("fitToHeight") != "0"
                ):
                    add["print_setup"].append(f"{name}: invalid <pageSetup>")
                if (
                    profile.repeat_header_sheets is None or idx in profile.repeat_header_sheets
                ) and not print_titles.get(idx, "").endswith("!$1:$1"):
                    add["print_setup"].append(f"{name}: missing Print_Titles for row 1")

        _check_styles(styles, custom, xfs, used_xfs, profile, add)
    return {rule: msgs for rule, msgs in add.items() if msgs}


def rewrite_zip(data: bytes, edits: dict[str, bytes | None]) -> bytes:
    out = BytesIO()
    with ZipFile(BytesIO(data), "r") as src, ZipFile(out, "w", ZIP_DEFLATED) as dst:
        for item in src.infolist():
            if item.filename not in edits:
                dst.writestr(item.filename, src.read(item.filename))
            elif (replacement := edits[item.filename]) is not None:
                dst.writestr(item.filename, replacement)
        existing = {item.filename for item in src.infolist()}
        for name, content in edits.items():
            if name not in existing and content is not None:
                dst.writestr(name, content)
    return out.getvalue()


def run_sdk_validator(paths: list[Path], out_dir: Path) -> dict[Path, list[str]]:
    dotnet = shutil.which("dotnet")
    if dotnet is None:
        if os.environ.get("CI"):
            pytest.fail("dotnet is required in CI to run scripts/excel_validator.")
        pytest.skip("dotnet is not installed locally")
    for args in (
        ["restore", "--locked-mode", str(VALIDATOR_PROJECT)],
        ["build", "--no-restore", "-c", "Release", "-o", str(out_dir), str(VALIDATOR_PROJECT)],
    ):
        subprocess.run([dotnet, *args], check=True, capture_output=True, text=True, timeout=120)  # noqa: S603
    result = subprocess.run(  # noqa: S603 -- locked local .NET Open XML validator.
        [dotnet, str(out_dir / "ExcelValidator.dll"), *(str(p) for p in paths)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode in {0, 1}, result.stderr
    errors_by_path: dict[Path, list[str]] = {path: [] for path in paths}
    for line in result.stdout.splitlines():
        if line.strip():
            file_str, part, message = line.split("\t", 2)
            errors_by_path[Path(file_str)].append(f"{part}: {message}")
    return errors_by_path
