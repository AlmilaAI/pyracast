# ruff: noqa: RUF001 -- verifies Turkish workbook labels.
from __future__ import annotations

import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import date, datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.languages import Language
from pyracast.xlsx.blind_trial import (
    HOUR_CAPACITY,
    MISSING_DISPLAY,
    TRIAL_DAYS,
    blind_trial_workbook,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = REPO_ROOT / "web" / "public" / "samples"
SS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

_SHEET_NAMES: dict[Language, tuple[str, str, str]] = {
    "en": ("Summary", "Days", "Hours"),
    "tr": ("Özet", "Günler", "Saatler"),
}
_YES: dict[Language, str] = {"en": "Yes", "tr": "Evet"}
_EXCLUSION: dict[Language, str] = {
    "en": "Restricted meter (quarter/hour)",
    "tr": "Kısıtlı sayaç (çeyrek/saat)",
}


def _strip_formula_caches_and_force_recalc(xlsx_path: Path) -> None:
    data = xlsx_path.read_bytes()
    out = BytesIO()
    ET.register_namespace("", "http://schemas.openxmlformats.org/spreadsheetml/2006/main")
    with ZipFile(BytesIO(data), "r") as src, ZipFile(out, "w", ZIP_DEFLATED) as dst:
        for item in src.infolist():
            raw = src.read(item.filename)
            if item.filename.startswith("xl/worksheets/sheet") and item.filename.endswith(".xml"):
                root = ET.fromstring(raw)  # noqa: S314 -- test workbook built locally
                for cell in root.iter(f"{SS}c"):
                    if cell.find(f"{SS}f") is not None:
                        v = cell.find(f"{SS}v")
                        if v is not None:
                            cell.remove(v)
                raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            elif item.filename == "xl/workbook.xml":
                root = ET.fromstring(raw)  # noqa: S314 -- test workbook built locally
                calc = root.find(f"{SS}calcPr")
                if calc is None:
                    calc = ET.SubElement(root, f"{SS}calcPr")
                calc.set("fullCalcOnLoad", "1")
                raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            dst.writestr(item.filename, raw)
    xlsx_path.write_bytes(out.getvalue())


def _recalc_in_libreoffice(xlsx_path: Path, work_dir: Path) -> Path:
    soffice = shutil.which("soffice")
    if soffice is None:
        pytest.skip("soffice is not installed in this environment")
    _strip_formula_caches_and_force_recalc(xlsx_path)
    out_dir = work_dir / f"out_{xlsx_path.stem}"
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_dir = work_dir / f"profile_{xlsx_path.stem}"
    subprocess.run(  # noqa: S603 -- local headless LibreOffice recalculation proof
        [
            soffice,
            "--headless",
            "--norestore",
            f"-env:UserInstallation=file://{profile_dir}",
            "--convert-to",
            "xlsx",
            "--outdir",
            str(out_dir),
            str(xlsx_path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    return out_dir / xlsx_path.name


def _sample_path(language: Language) -> Path:
    filename = "pyracast-blind-trial.xlsx" if language == "en" else "pyracast-kor-deneme.xlsx"
    return SAMPLES_DIR / filename


def _fill_standard_30_day_fixture(
    language: Language,
    target_path: Path,
    *,
    day1_buyer_override: float | None = None,
) -> None:
    wb = load_workbook(_sample_path(language))
    s_name, d_name, h_name = _SHEET_NAMES[language]
    s_ws = cast(Worksheet, wb[s_name])
    d_ws = cast(Worksheet, wb[d_name])
    h_ws = cast(Worksheet, wb[h_name])

    start = date(2027, 2, 1)
    s_ws["B5"] = start
    s_ws["B6"] = time(12, 30)

    h_row = 2
    for d_idx in range(TRIAL_DAYS):
        day = start + timedelta(days=d_idx)
        prev = day - timedelta(days=1)
        r = d_idx + 2
        d_ws[f"C{r}"] = time(8, 0)
        d_ws[f"D{r}"] = time(17, 0)
        if d_idx < 28:
            d_ws[f"F{r}"] = datetime.combine(prev, time(11, 0))
            d_ws[f"H{r}"] = datetime.combine(prev, time(9, 0))
            d_ws[f"J{r}"] = datetime.combine(prev, time(11, 5))
        elif d_idx == 28:
            # Day 29: buyer freeze AT cutoff (12:30) -> late.
            d_ws[f"F{r}"] = datetime.combine(prev, time(12, 30))
            d_ws[f"H{r}"] = datetime.combine(prev, time(9, 0))
            d_ws[f"J{r}"] = datetime.combine(prev, time(12, 35))
        else:
            # Day 30: Pyracast mail arrived at 09:00 without a usable attachment.
            d_ws[f"F{r}"] = datetime.combine(prev, time(11, 0))
            d_ws[f"H{r}"] = datetime.combine(prev, time(9, 0))
            d_ws[f"I{r}"] = _YES[language]

        for hour in range(8, 18):
            h_ws[f"A{h_row}"] = day
            h_ws[f"B{h_row}"] = time(hour, 0)
            if d_idx < 26:
                buyer_val = (
                    day1_buyer_override if d_idx == 0 and day1_buyer_override is not None else 4.2
                )
                h_ws[f"C{h_row}"], h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = buyer_val, 4.1, 4.0
            elif d_idx == 26:
                slot = hour - 8
                if slot == 0:
                    h_ws[f"C{h_row}"], h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = 3.0, 0.0, 0.0
                elif slot == 1:
                    h_ws[f"C{h_row}"], h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = 4.0, 6.0, 5.0
                elif slot == 2:
                    h_ws[f"C{h_row}"], h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = 6.0, 4.0, 5.0
                elif slot in (3, 4, 5, 6):
                    h_ws[f"C{h_row}"], h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = 5.0, 5.0, 5.0
                elif slot == 7:
                    h_ws[f"C{h_row}"], h_ws[f"D{h_row}"] = 5.0, 5.0
                elif slot == 8:
                    h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = 5.0, 5.0
                else:
                    h_ws[f"C{h_row}"], h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = 5.0, 5.0, 5.0
                    h_ws[f"F{h_row}"] = _EXCLUSION[language]
            elif d_idx == 27:
                h_ws[f"C{h_row}"], h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = 0.0, 1.0, 0.0
            elif d_idx == 28:
                h_ws[f"C{h_row}"], h_ws[f"D{h_row}"], h_ws[f"E{h_row}"] = 4.2, 4.1, 4.0
            else:
                h_ws[f"C{h_row}"], h_ws[f"E{h_row}"] = 4.2, 4.0
            h_row += 1

    wb.save(target_path)


def test_blank_templates_keep_inputs_empty_and_use_nonnumeric_placeholders() -> None:
    for language in ("en", "tr"):
        raw = blind_trial_workbook(language)
        assert raw == _sample_path(language).read_bytes()
        wb_values = load_workbook(BytesIO(raw), data_only=True)
        wb_formulas = load_workbook(BytesIO(raw), data_only=False)
        s_name, d_name, h_name = _SHEET_NAMES[language]
        assert wb_values.sheetnames == [s_name, d_name, h_name]

        s_val = cast(Worksheet, wb_values[s_name])
        d_val = cast(Worksheet, wb_values[d_name])
        h_val = cast(Worksheet, wb_values[h_name])
        h_frm = cast(Worksheet, wb_formulas[h_name])

        # Setup inputs are genuinely empty.
        for ref in ("B5", "B6", "B7", "B8", "B9", "B10"):
            assert s_val[ref].value is None
        # Summary empty-state outputs use 0/30 counts and nonnumeric "—" for uncomputable metrics.
        assert s_val["B15"].value == 0
        assert s_val["B16"].value == 0
        assert s_val["B17"].value == MISSING_DISPLAY
        assert s_val["B19"].value == MISSING_DISPLAY
        assert s_val["C19"].value == MISSING_DISPLAY
        assert s_val["B20"].value == MISSING_DISPLAY
        assert s_val["C20"].value == MISSING_DISPLAY
        assert s_val["B27"].value == TRIAL_DAYS
        assert s_val["C27"].value == TRIAL_DAYS
        assert s_val["B33"].value == TRIAL_DAYS
        assert s_val["B48"].value == MISSING_DISPLAY
        assert s_val["B54"].value == MISSING_DISPLAY

        # Days inputs are empty; dates live on Days only; Hours has 720 blank input rows.
        for r in range(2, 32):
            for col in ("C", "D", "F", "G", "H", "I", "J"):
                assert d_val[f"{col}{r}"].value is None
            assert d_val[f"B{r}"].value == MISSING_DISPLAY
        assert h_val.max_row == HOUR_CAPACITY + 1
        for r in (2, 100, HOUR_CAPACITY + 1):
            for col in ("A", "B", "C", "D", "E", "F", "G"):
                assert h_val[f"{col}{r}"].value is None
            assert h_val[f"H{r}"].value == MISSING_DISPLAY
            assert str(h_frm[f"K{r}"].value).startswith("=IF(")


@pytest.mark.parametrize("language", ["en", "tr"])
def test_30_day_fixture_recalculates_exact_scores_in_libreoffice(
    language: Language, tmp_path: Path
) -> None:
    filled = tmp_path / f"fixture_{language}.xlsx"
    _fill_standard_30_day_fixture(language, filled)
    recalced = _recalc_in_libreoffice(filled, tmp_path)

    s_name, d_name, _ = _SHEET_NAMES[language]
    wb = load_workbook(recalced, data_only=True)
    s_ws = cast(Worksheet, wb[s_name])
    d_ws = cast(Worksheet, wb[d_name])

    # Independent arithmetic:
    # Days 1-26: 26*10=260h, meter=1040, buyer |err|=52, pyracast |err|=26
    # Day 27: 7h, meter=30, buyer |err|=5 (MAE=5/7), pyracast |err|=2 (MAE=2/7)
    # Day 28: 10h, meter=0, buyer |err|=0 (MAE=0), pyracast |err|=10 (MAE=1)
    # Total: 28 scored days, 277h, 1070 MWh, 57 vs 38 MWh |err|.
    assert s_ws["B15"].value == 28
    assert s_ws["C15"].value == 28
    assert s_ws["B16"].value == 277
    assert s_ws["C16"].value == 277
    assert float(cast(Any, s_ws["B17"].value)) == pytest.approx(1070.0, abs=1e-9)
    assert float(cast(Any, s_ws["B18"].value)) == pytest.approx(57.0, abs=1e-9)
    assert float(cast(Any, s_ws["C18"].value)) == pytest.approx(38.0, abs=1e-9)
    assert float(cast(Any, s_ws["B19"].value)) == pytest.approx(57.0 / 277.0, abs=1e-9)
    assert float(cast(Any, s_ws["C19"].value)) == pytest.approx(38.0 / 277.0, abs=1e-9)
    assert float(cast(Any, s_ws["B20"].value)) == pytest.approx(100.0 * 57.0 / 1070.0, abs=1e-6)
    assert float(cast(Any, s_ws["C20"].value)) == pytest.approx(100.0 * 38.0 / 1070.0, abs=1e-6)

    # Delivery counts out of 30 & unusable day breakdown.
    assert s_ws["B23"].value == 29
    assert s_ws["C23"].value == 29
    assert s_ws["B24"].value == 1
    assert s_ws["C24"].value == 0
    assert s_ws["B25"].value == 0
    assert s_ws["C25"].value == 1
    assert s_ws["B28"].value == 1
    assert s_ws["B29"].value == 1
    assert s_ws["B37"].value == 280
    assert s_ws["B38"].value == 277
    assert s_ws["B39"].value == 1
    assert s_ws["B40"].value == 1
    assert s_ws["B41"].value == 0
    assert s_ws["B42"].value == 1

    # Day 28 (zero production): MAE computed, % of production stays "—".
    assert float(cast(Any, d_ws["W29"].value)) == pytest.approx(0.0, abs=1e-9)
    assert float(cast(Any, d_ws["X29"].value)) == pytest.approx(1.0, abs=1e-9)
    assert d_ws["Y29"].value == MISSING_DISPLAY
    assert d_ws["Z29"].value == MISSING_DISPLAY

    # Worst 3 scored days: Buyer 27/1/2 vs Pyracast 28/27/1.
    assert cast(datetime, s_ws["B48"].value).date() == date(2027, 2, 27)
    assert cast(datetime, s_ws["B49"].value).date() == date(2027, 2, 1)
    assert cast(datetime, s_ws["B50"].value).date() == date(2027, 2, 2)
    assert cast(datetime, s_ws["B54"].value).date() == date(2027, 2, 28)
    assert cast(datetime, s_ws["B55"].value).date() == date(2027, 2, 27)
    assert cast(datetime, s_ws["B56"].value).date() == date(2027, 2, 1)

    # Formulas stay intact after LibreOffice save.
    wb_formula = load_workbook(recalced, data_only=False)
    assert str(cast(Worksheet, wb_formula[s_name])["B20"].value).startswith("=IF(")


def test_mutated_input_changes_recalculated_score_proving_no_stale_cache(tmp_path: Path) -> None:
    mutated = tmp_path / "mutated_en.xlsx"
    # Day 1 buyer changes from 4.2 -> 5.2 (+1.0 MWh/h across 10h = +10 MWh total error -> 67 MWh).
    _fill_standard_30_day_fixture("en", mutated, day1_buyer_override=5.2)
    recalced = _recalc_in_libreoffice(mutated, tmp_path)
    s_ws = cast(Worksheet, load_workbook(recalced, data_only=True)["Summary"])
    assert float(cast(Any, s_ws["B18"].value)) == pytest.approx(67.0, abs=1e-9)
    assert float(cast(Any, s_ws["B20"].value)) == pytest.approx(100.0 * 67.0 / 1070.0, abs=1e-6)
    assert cast(datetime, s_ws["B48"].value).date() == date(2027, 2, 1)
    assert cast(datetime, s_ws["B49"].value).date() == date(2027, 2, 27)


def test_edge_cases_and_boundary_guards_in_libreoffice(tmp_path: Path) -> None:
    # 1. Blank workbook recalculates cleanly in LibreOffice with no errors.
    blank_path = tmp_path / "blank_en.xlsx"
    blank_path.write_bytes(blind_trial_workbook("en"))
    blank_out = _recalc_in_libreoffice(blank_path, tmp_path)
    blank_s = cast(Worksheet, load_workbook(blank_out, data_only=True)["Summary"])
    assert blank_s["B15"].value == 0
    assert blank_s["B19"].value == MISSING_DISPLAY
    assert blank_s["B20"].value == MISSING_DISPLAY
    assert blank_s["B33"].value == TRIAL_DAYS

    # 2. Combined edge cases: blinding, timestamps, duplicates, units, boundaries, and gaps.
    wb = load_workbook(_sample_path("en"))
    s_ws = cast(Worksheet, wb["Summary"])
    d_ws = cast(Worksheet, wb["Days"])
    h_ws = cast(Worksheet, wb["Hours"])
    start = date(2027, 3, 1)
    s_ws["B5"] = start
    s_ws["B6"] = time(12, 30)

    h_row = 2

    def add_hour(
        day: date,
        hour: int,
        buyer: float | str | None = None,
        pyracast: float | str | None = None,
        meter: float | str | None = None,
        reason: str | None = None,
    ) -> None:
        nonlocal h_row
        h_ws[f"A{h_row}"] = day
        h_ws[f"B{h_row}"] = time(hour, 0)
        if buyer is not None:
            h_ws[f"C{h_row}"] = buyer
        if pyracast is not None:
            h_ws[f"D{h_row}"] = pyracast
        if meter is not None:
            h_ws[f"E{h_row}"] = meter
        if reason is not None:
            h_ws[f"F{h_row}"] = reason
        h_row += 1

    # Day 1: Early receipt (09:00) with later blind freeze (11:00) and view (11:05) -> SCORED.
    # Daylight 08:00..11:00 (4 expected hours):
    # - 07:00 pasted outside daylight -> Outside daylight, ignored!
    # - 08:00 boundary omitted by Pyracast (blank) -> Missing Pyracast hour, NOT zero!
    # - 09:00 valid pair (4.0, 3.0, 2.0) -> Buyer |err|=2, Pyracast |err|=1, meter=2.
    # - 10:00 duplicate row entered twice -> BOTH flagged Duplicate hour, neither scored!
    # - 11:00 NEVER entered at all -> unentered row reduces paired/expected coverage!
    # - 12:00 pasted outside daylight -> Outside daylight, ignored!
    d1 = start
    d_ws["C2"], d_ws["D2"] = time(8, 0), time(11, 0)
    d_ws["F2"] = datetime.combine(d1 - timedelta(days=1), time(11, 0))
    d_ws["H2"] = datetime.combine(d1 - timedelta(days=1), time(9, 0))
    d_ws["J2"] = datetime.combine(d1 - timedelta(days=1), time(11, 5))
    add_hour(d1, 7, 1.0, 1.0, 1.0)
    add_hour(d1, 8, 0.5, None, 0.4)
    add_hour(d1, 9, 4.0, 3.0, 2.0)
    add_hour(d1, 10, 5.0, 5.0, 5.0)
    add_hour(d1, 10, 5.0, 5.0, 5.0)
    add_hour(d1, 12, 1.0, 1.0, 1.0)

    # Day 2: Early viewing (first_view 10:55 < freeze 11:00) -> Blinding failed.
    d2 = start + timedelta(days=1)
    d_ws["C3"], d_ws["D3"] = time(8, 0), time(9, 0)
    d_ws["F3"] = datetime.combine(d2 - timedelta(days=1), time(11, 0))
    d_ws["H3"] = datetime.combine(d2 - timedelta(days=1), time(9, 0))
    d_ws["J3"] = datetime.combine(d2 - timedelta(days=1), time(10, 55))
    add_hour(d2, 8, 2.0, 2.0, 2.0)
    add_hour(d2, 9, 2.0, 2.0, 2.0)

    # Day 3: Equal freeze/view (11:00 == 11:00) -> Blinding failed.
    d3 = start + timedelta(days=2)
    d_ws["C4"], d_ws["D4"] = time(8, 0), time(9, 0)
    d_ws["F4"] = datetime.combine(d3 - timedelta(days=1), time(11, 0))
    d_ws["H4"] = datetime.combine(d3 - timedelta(days=1), time(9, 0))
    d_ws["J4"] = datetime.combine(d3 - timedelta(days=1), time(11, 0))
    add_hour(d3, 8, 2.0, 2.0, 2.0)
    add_hour(d3, 9, 2.0, 2.0, 2.0)

    # Day 4: Time-only paste in buyer freeze (11:00 without date) -> Invalid record.
    d4 = start + timedelta(days=3)
    d_ws["C5"], d_ws["D5"] = time(8, 0), time(9, 0)
    d_ws["F5"] = time(11, 0)
    d_ws["H5"] = datetime.combine(d4 - timedelta(days=1), time(9, 0))
    d_ws["J5"] = datetime.combine(d4 - timedelta(days=1), time(11, 5))
    add_hour(d4, 8, 2.0, 2.0, 2.0)

    # Day 5: Wrong date in receipt (D-2 instead of D-1) -> Invalid record.
    d5 = start + timedelta(days=4)
    d_ws["C6"], d_ws["D6"] = time(8, 0), time(9, 0)
    d_ws["F6"] = datetime.combine(d5 - timedelta(days=1), time(11, 0))
    d_ws["H6"] = datetime.combine(d5 - timedelta(days=2), time(9, 0))
    d_ws["J6"] = datetime.combine(d5 - timedelta(days=1), time(11, 5))
    add_hour(d5, 8, 2.0, 2.0, 2.0)

    # Day 6: Text/negative/mixed-unit garbage on Hours + valid kWh-converted MWh row -> SCORED (1h).
    d6 = start + timedelta(days=5)
    d_ws["C7"], d_ws["D7"] = time(8, 0), time(10, 0)
    d_ws["F7"] = datetime.combine(d6 - timedelta(days=1), time(11, 0))
    d_ws["H7"] = datetime.combine(d6 - timedelta(days=1), time(9, 0))
    d_ws["J7"] = datetime.combine(d6 - timedelta(days=1), time(11, 5))
    add_hour(d6, 8, "—", 1.5, 1.5)  # text placeholder -> Invalid value
    add_hour(d6, 9, 1.0, 1.0, -0.2)  # negative net export -> Invalid value
    add_hour(
        d6, 10, 1200 / 1000.0, 1000 / 1000.0, 1000 / 1000.0
    )  # converted kWh->MWh: err 0.2 vs 0

    # Day 7: Both on time and blind, all hours excluded -> No scored hours.
    d7 = start + timedelta(days=6)
    d_ws["C8"], d_ws["D8"] = time(8, 0), time(9, 0)
    d_ws["F8"] = datetime.combine(d7 - timedelta(days=1), time(11, 0))
    d_ws["H8"] = datetime.combine(d7 - timedelta(days=1), time(9, 0))
    d_ws["J8"] = datetime.combine(d7 - timedelta(days=1), time(11, 5))
    add_hour(d7, 8, 3.0, 3.0, 0.0, reason="Faulty / invalid meter")
    add_hour(d7, 9, 3.0, 3.0, 0.0, reason="Faulty / invalid meter")

    # Day 8: Receipt time known (09:00) with explicit Missing confirmation -> Missing.
    d8 = start + timedelta(days=7)
    d_ws["C9"], d_ws["D9"] = time(8, 0), time(9, 0)
    d_ws["F9"] = datetime.combine(d8 - timedelta(days=1), time(11, 0))
    d_ws["H9"] = datetime.combine(d8 - timedelta(days=1), time(9, 0))
    d_ws["I9"] = "Yes"
    add_hour(d8, 8, 3.0, None, 3.0)

    edge_path = tmp_path / "edge_cases.xlsx"
    wb.save(edge_path)
    edge_out = _recalc_in_libreoffice(edge_path, tmp_path)
    res_wb = load_workbook(edge_out, data_only=True)
    rs = cast(Worksheet, res_wb["Summary"])
    rd = cast(Worksheet, res_wb["Days"])

    # Only Day 1 (09:00: meter 2, err 2 vs 1) and Day 6 (10:00: meter 1, err 0.2 vs 0) score.
    assert rs["B15"].value == 2
    assert rs["B16"].value == 2
    assert float(cast(Any, rs["B17"].value)) == pytest.approx(3.0, abs=1e-9)
    assert float(cast(Any, rs["B18"].value)) == pytest.approx(2.2, abs=1e-9)
    assert float(cast(Any, rs["C18"].value)) == pytest.approx(1.0, abs=1e-9)
    assert rd["N2"].value == "Scored"
    assert rd["N3"].value == "Blinding failed"
    assert rd["N4"].value == "Blinding failed"
    assert rd["N5"].value == "Invalid record"
    assert rd["N6"].value == "Invalid record"
    assert rd["N7"].value == "Scored"
    assert rd["N8"].value == "No scored hours"
    assert rd["N9"].value == "Missing forecast"
    assert rd["L9"].value == "Missing"
    # Day 1 coverage: 4 expected, 1 paired, 2 missing buyer (dup 10:00 + unentered 11:00),
    # 3 missing Pyracast (08:00 omitted boundary + dup 10:00 + unentered 11:00), 2 missing meter.
    assert rd["E2"].value == 4
    assert rd["O2"].value == 1
    assert rd["Q2"].value == 2
    assert rd["R2"].value == 3
    assert rd["S2"].value == 2
    assert rs["B43"].value == 2  # 2 duplicate rows
    assert rs["B44"].value == 4  # 2 outside daylight + 2 invalid energy values

    # 3. All-zero & no-pair trial cases.
    wb_zero = load_workbook(_sample_path("en"))
    zs, zd, zh = (
        cast(Worksheet, wb_zero["Summary"]),
        cast(Worksheet, wb_zero["Days"]),
        cast(Worksheet, wb_zero["Hours"]),
    )
    zs["B5"] = start
    zs["B6"] = time(12, 30)
    zd["C2"], zd["D2"] = time(8, 0), time(9, 0)
    zd["F2"] = datetime.combine(start - timedelta(days=1), time(11, 0))
    zd["H2"] = datetime.combine(start - timedelta(days=1), time(9, 0))
    zd["J2"] = datetime.combine(start - timedelta(days=1), time(11, 5))
    zh["A2"], zh["B2"], zh["C2"], zh["D2"], zh["E2"] = start, time(8, 0), 0.0, 1.0, 0.0
    zh["A3"], zh["B3"], zh["C3"], zh["D3"], zh["E3"] = start, time(9, 0), 0.0, 1.0, 0.0
    zero_path = tmp_path / "all_zero.xlsx"
    wb_zero.save(zero_path)
    zero_out = _recalc_in_libreoffice(zero_path, tmp_path)
    zrs = cast(Worksheet, load_workbook(zero_out, data_only=True)["Summary"])
    assert zrs["B16"].value == 2
    assert float(cast(Any, zrs["B17"].value)) == pytest.approx(0.0, abs=1e-9)
    assert float(cast(Any, zrs["B19"].value)) == pytest.approx(0.0, abs=1e-9)
    assert float(cast(Any, zrs["C19"].value)) == pytest.approx(1.0, abs=1e-9)
    assert zrs["B20"].value == MISSING_DISPLAY
    assert zrs["C20"].value == MISSING_DISPLAY

    # No-pair trial (all excluded): both MAE and % stay "—".
    zh["F2"] = "Pre-agreed exclusion"
    zh["F3"] = "Pre-agreed exclusion"
    nopair_path = tmp_path / "no_pair.xlsx"
    wb_zero.save(nopair_path)
    nopair_out = _recalc_in_libreoffice(nopair_path, tmp_path)
    nrs = cast(Worksheet, load_workbook(nopair_out, data_only=True)["Summary"])
    assert nrs["B15"].value == 0
    assert nrs["B16"].value == 0
    assert nrs["B19"].value == MISSING_DISPLAY
    assert nrs["C19"].value == MISSING_DISPLAY
    assert nrs["B20"].value == MISSING_DISPLAY
    assert nrs["C20"].value == MISSING_DISPLAY
    assert nrs["B32"].value == 1


@pytest.mark.parametrize("language", ["en", "tr"])
def test_review_regressions_in_libreoffice(language: Language, tmp_path: Path) -> None:
    # Finding 7: No hardcoded market clocks (12:30 / 15:30) anywhere in workbook XML.
    with ZipFile(BytesIO(blind_trial_workbook(language))) as archive:
        combined = "\n".join(
            archive.read(name).decode("utf-8", errors="ignore")
            for name in archive.namelist()
            if name.endswith(".xml")
        )
    assert "12:30" not in combined
    assert "15:30" not in combined

    s_name, d_name, h_name = _SHEET_NAMES[language]
    wb = load_workbook(_sample_path(language))
    s_ws = cast(Worksheet, wb[s_name])
    d_ws = cast(Worksheet, wb[d_name])
    h_ws = cast(Worksheet, wb[h_name])
    start = date(2026, 10, 27)
    s_ws["B5"] = start
    s_ws["B6"] = time(12, 30)

    h_row = 2

    def put_hour(
        day: date,
        hour_val: time | datetime | str,
        buyer: float | str | None = None,
        pyracast: float | str | None = None,
        meter: float | str | None = None,
    ) -> None:
        nonlocal h_row
        h_ws[f"A{h_row}"] = day
        h_ws[f"B{h_row}"] = hour_val
        if buyer is not None:
            h_ws[f"C{h_row}"] = buyer
        if pyracast is not None:
            h_ws[f"D{h_row}"] = pyracast
        if meter is not None:
            h_ws[f"E{h_row}"] = meter
        h_row += 1

    # Day 1 (Finding 1 + Finding 5 + Finding 6): hour pasted from real mail workbook
    # (datetime on delivery date), freeze 12:29:59.700, buyer error 1.001 - 1.0 = 0.001 MWh.
    d1 = start
    d_ws["C2"], d_ws["D2"] = datetime.combine(d1, time(8, 0)), datetime.combine(d1, time(8, 0))
    d_ws["F2"] = datetime.combine(d1 - timedelta(days=1), time(12, 29, 59, 700_000))
    d_ws["H2"] = datetime.combine(d1 - timedelta(days=1), time(9, 0))
    d_ws["J2"] = datetime.combine(d1 - timedelta(days=1), time(12, 30, 0))
    put_hour(d1, datetime.combine(d1, time(8, 0)), 1.001, 1.0, 1.0)

    # Day 2 (Finding 5): mathematically equal 0.001 MWh error (4.001 - 4.0); Day 1 must rank #1!
    d2 = start + timedelta(days=1)
    d_ws["C3"], d_ws["D3"] = time(8, 0), time(8, 0)
    d_ws["F3"] = datetime.combine(d2 - timedelta(days=1), time(11, 0))
    d_ws["H3"] = datetime.combine(d2 - timedelta(days=1), time(9, 0))
    d_ws["J3"] = datetime.combine(d2 - timedelta(days=1), time(11, 1))
    put_hour(d2, time(8, 0), 4.001, 4.0, 4.0)

    # Day 3 (Finding 2): text ISO timestamp in receipt must NOT poison Summary with #VALUE!.
    d3 = start + timedelta(days=2)
    d_ws["C4"], d_ws["D4"] = time(8, 0), time(8, 0)
    d_ws["F4"] = datetime.combine(d3 - timedelta(days=1), time(11, 0))
    d_ws["H4"] = "2026-10-28T09:44:00+03:00"
    d_ws["J4"] = datetime.combine(d3 - timedelta(days=1), time(11, 5))
    put_hour(d3, time(8, 0), 2.0, 2.0, 2.0)

    # Day 4 (Finding 3a): single expected hour pasted twice -> Invalid input, NOT confirmed Missing.
    d4 = start + timedelta(days=3)
    d_ws["C5"], d_ws["D5"] = time(8, 0), time(8, 0)
    d_ws["F5"] = datetime.combine(d4 - timedelta(days=1), time(11, 0))
    d_ws["H5"] = datetime.combine(d4 - timedelta(days=1), time(9, 0))
    d_ws["J5"] = datetime.combine(d4 - timedelta(days=1), time(11, 5))
    put_hour(d4, time(8, 0), 2.0, 2.0, 2.0)
    put_hour(d4, time(8, 0), 2.0, 2.0, 2.0)

    # Day 5 (Finding 3b): only date & hour entered (all 3 energies blank) -> Pending, NOT Missing.
    d5 = start + timedelta(days=4)
    d_ws["C6"], d_ws["D6"] = time(8, 0), time(8, 0)
    d_ws["F6"] = datetime.combine(d5 - timedelta(days=1), time(11, 0))
    d_ws["H6"] = datetime.combine(d5 - timedelta(days=1), time(9, 0))
    d_ws["J6"] = datetime.combine(d5 - timedelta(days=1), time(11, 5))
    put_hour(d5, time(8, 0))

    # Day 6 (Finding 3c): mail at cutoff (12:30) confirmed missing (no usable figures) -> Missing.
    d6 = start + timedelta(days=5)
    d_ws["C7"], d_ws["D7"] = time(8, 0), time(8, 0)
    d_ws["F7"] = datetime.combine(d6 - timedelta(days=1), time(11, 0))
    d_ws["H7"] = datetime.combine(d6 - timedelta(days=1), time(12, 30))
    d_ws["I7"] = _YES[language]
    d_ws["J7"] = datetime.combine(d6 - timedelta(days=1), time(12, 35))
    put_hour(d6, time(8, 0), 2.0, None, 2.0)

    # Day 7 (Finding 4): both forecasts on time & blind, single expected hour missing meter ->
    # No scored hours, yet Days!S8=1 and Summary!B42=1 (missing meter visible in coverage!).
    d7 = start + timedelta(days=6)
    d_ws["C8"], d_ws["D8"] = time(8, 0), time(8, 0)
    d_ws["F8"] = datetime.combine(d7 - timedelta(days=1), time(11, 0))
    d_ws["H8"] = datetime.combine(d7 - timedelta(days=1), time(9, 0))
    d_ws["J8"] = datetime.combine(d7 - timedelta(days=1), time(11, 5))
    put_hour(d7, time(8, 0), 2.0, 2.0, None)

    # Day 8 (Finding 6): freeze 11:00:00 vs view 11:00:59.800 (same minute!) -> Not blind.
    d8 = start + timedelta(days=7)
    d_ws["C9"], d_ws["D9"] = time(8, 0), time(8, 0)
    d_ws["F9"] = datetime.combine(d8 - timedelta(days=1), time(11, 0, 0))
    d_ws["H9"] = datetime.combine(d8 - timedelta(days=1), time(9, 0, 0))
    d_ws["J9"] = datetime.combine(d8 - timedelta(days=1), time(11, 0, 59, 800_000))
    put_hour(d8, time(8, 0), 2.0, 2.0, 2.0)

    # Day 9 (Finding 1 negative): timestamp on WRONG delivery date (D+1 08:00) must be rejected.
    d9 = start + timedelta(days=8)
    d_ws["C10"], d_ws["D10"] = time(8, 0), time(8, 0)
    d_ws["F10"] = datetime.combine(d9 - timedelta(days=1), time(11, 0))
    d_ws["H10"] = datetime.combine(d9 - timedelta(days=1), time(9, 0))
    d_ws["J10"] = datetime.combine(d9 - timedelta(days=1), time(11, 5))
    put_hour(d9, datetime.combine(d9 + timedelta(days=1), time(8, 0)), 2.0, 2.0, 2.0)

    # Day 10 (Finding 2 extra): text in Hours!B and Days!C must NOT produce #VALUE!.
    d10 = start + timedelta(days=9)
    d_ws["C11"], d_ws["D11"] = "08:00", time(8, 0)
    d_ws["F11"] = datetime.combine(d10 - timedelta(days=1), time(11, 0))
    d_ws["H11"] = datetime.combine(d10 - timedelta(days=1), time(9, 0))
    d_ws["J11"] = datetime.combine(d10 - timedelta(days=1), time(11, 5))
    put_hour(d10, "08:00", 2.0, 2.0, 2.0)

    # Day 11 & Day 12 (Finding 5 cross-denominator): 0.3 MWh over 3h vs 0.1 MWh over 1h
    # (both exact 0.1 MWh/h; Day 11 MUST rank #1 ahead of Day 12 #2!).
    d11 = start + timedelta(days=10)
    d_ws["C12"], d_ws["D12"] = time(8, 0), time(10, 0)
    d_ws["F12"] = datetime.combine(d11 - timedelta(days=1), time(11, 0))
    d_ws["H12"] = datetime.combine(d11 - timedelta(days=1), time(9, 0))
    d_ws["J12"] = datetime.combine(d11 - timedelta(days=1), time(11, 5))
    for hh in (8, 9, 10):
        put_hour(d11, time(hh, 0), 2.1, 2.0, 2.0)

    d12 = start + timedelta(days=11)
    d_ws["C13"], d_ws["D13"] = time(8, 0), time(8, 0)
    d_ws["F13"] = datetime.combine(d12 - timedelta(days=1), time(11, 0))
    d_ws["H13"] = datetime.combine(d12 - timedelta(days=1), time(9, 0))
    d_ws["J13"] = datetime.combine(d12 - timedelta(days=1), time(11, 5))
    put_hour(d12, time(8, 0), 2.1, 2.0, 2.0)

    reg_path = tmp_path / f"review_regressions_{language}.xlsx"
    wb.save(reg_path)
    reg_out = _recalc_in_libreoffice(reg_path, tmp_path)
    res_wb = load_workbook(reg_out, data_only=True)
    rs = cast(Worksheet, res_wb[s_name])
    rd = cast(Worksheet, res_wb[d_name])

    # No Excel error tokens anywhere in Summary or Days!
    for sheet in (rs, rd):
        for row in sheet.iter_rows(values_only=True):
            for val in row:
                assert not (isinstance(val, str) and val.startswith("#")), f"Error cell: {val!r}"

    tokens = (
        {
            "on_time": "On time",
            "missing": "Missing",
            "invalid": "Invalid",
            "pending": "Pending",
            "blind": "Blind",
            "not_blind": "Not blind",
            "day_invalid": "Invalid record",
            "day_missing": "Missing forecast",
            "day_blinding": "Blinding failed",
            "day_no_pairs": "No scored hours",
        }
        if language == "en"
        else {
            "on_time": "Zamanında",
            "missing": "Eksik",
            "invalid": "Geçersiz",
            "pending": "Bekliyor",
            "blind": "Kör",
            "not_blind": "Kör değil",
            "day_invalid": "Geçersiz kayıt",
            "day_missing": "Eksik tahmin",
            "day_blinding": "Körlük sağlanmadı",
            "day_no_pairs": "Puanlanan saat yok",
        }
    )

    # Days 1, 2, 11, 12 score cleanly (6 paired hours total, meter = 1+4+6+2 = 13 MWh,
    # Buyer |err| = 0.001 + 0.001 + 0.3 + 0.1 = 0.402 MWh, Pyracast |err| = 0).
    assert rs["B15"].value == 4
    assert rs["B16"].value == 6
    assert float(cast(Any, rs["B17"].value)) == pytest.approx(13.0, abs=1e-9)
    assert float(cast(Any, rs["B18"].value)) == pytest.approx(0.402, abs=1e-9)
    assert float(cast(Any, rs["C18"].value)) == pytest.approx(0.0, abs=1e-9)

    # Finding 5: Day 11 (0.3/3=0.1) #1, Day 12 (0.1/1=0.1) #2, Day 1 (0.001) #3, Day 2 (0.001) #4!
    assert rd["AA12"].value == 1
    assert rd["AA13"].value == 2
    assert rd["AA2"].value == 3
    assert rd["AA3"].value == 4
    assert cast(datetime, rs["B48"].value).date() == d11
    assert cast(datetime, rs["B49"].value).date() == d12
    assert cast(datetime, rs["B50"].value).date() == d1

    # Finding 2: Day 3 text receipt -> Invalid (not #VALUE!), healthy days unaffected.
    assert rd["L4"].value == tokens["invalid"]
    assert rd["N4"].value == tokens["day_invalid"]

    # Finding 3a: Day 4 duplicate single hour -> Invalid on both sides, 0 confirmed missing!
    assert rd["K5"].value == tokens["invalid"]
    assert rd["L5"].value == tokens["invalid"]
    assert rd["N5"].value == tokens["day_invalid"]

    # Finding 3b: Day 5 date+hour skeleton only -> Pending, NOT confirmed missing!
    assert rd["K6"].value == tokens["pending"]
    assert rd["L6"].value == tokens["pending"]
    assert rd["N6"].value == tokens["pending"]

    # Finding 3c: Day 6 cutoff-time mail with no usable Pyracast forecast -> Missing, NOT Late!
    assert rd["K7"].value == tokens["on_time"]
    assert rd["L7"].value == tokens["missing"]
    assert rd["N7"].value == tokens["day_missing"]
    assert rs["C24"].value == 0  # 0 late Pyracast days
    assert rs["C25"].value == 1  # exactly 1 confirmed missing Pyracast day (Day 6 only!)
    assert rs["B25"].value == 0  # 0 confirmed missing Buyer days

    # Finding 4: Day 7 full-day missing meter -> No scored hours, visible in Days!S8 & Summary!B42!
    assert rd["N8"].value == tokens["day_no_pairs"]
    assert rd["O8"].value == 0
    assert rd["S8"].value == 1
    assert rs["B37"].value == 7  # Expected daylight hours on eligible days (Days 1,2,7,11,12)
    assert rs["B42"].value == 1  # Missing meter hours on eligible days

    # Finding 6: Day 1 12:29:59.700 freeze was On time; Day 8 11:00:59.800 view was Not blind!
    assert rd["K2"].value == tokens["on_time"]
    assert rd["M2"].value == tokens["blind"]
    assert rd["M9"].value == tokens["not_blind"]
    assert rd["N9"].value == tokens["day_blinding"]

    # Finding 1 negative & Finding 2 extra: Day 9 wrong-date timestamp & Day 10 text -> Invalid.
    assert rd["N10"].value == tokens["day_invalid"]
    assert rd["N11"].value == tokens["day_invalid"]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_round1_review_regressions_in_libreoffice(language: Language, tmp_path: Path) -> None:
    s_name, d_name, h_name = _SHEET_NAMES[language]
    wb = load_workbook(_sample_path(language))
    s_ws = cast(Worksheet, wb[s_name])
    d_ws = cast(Worksheet, wb[d_name])
    h_ws = cast(Worksheet, wb[h_name])
    start = date(2026, 11, 1)
    s_ws["B5"] = start
    s_ws["B6"] = time(12, 30)

    is_en = language == "en"
    status_outage = "Recorded outage (eligible)" if is_en else "Kayıtlı duruş (puanlanır)"
    status_restricted = (
        "Restricted meter (quarter/hour)" if is_en else "Kısıtlı sayaç (çeyrek/saat)"
    )

    h_row = 2

    def put_row(
        day: date,
        hour: int,
        buyer: float | str | None = None,
        pyracast: float | str | None = None,
        meter: float | str | None = None,
        status: str | None = None,
        note: str | None = None,
    ) -> None:
        nonlocal h_row
        h_ws[f"A{h_row}"] = day
        h_ws[f"B{h_row}"] = time(hour, 0)
        if buyer is not None:
            h_ws[f"C{h_row}"] = buyer
        if pyracast is not None:
            h_ws[f"D{h_row}"] = pyracast
        if meter is not None:
            h_ws[f"E{h_row}"] = meter
        if status is not None:
            h_ws[f"F{h_row}"] = status
        if note is not None:
            h_ws[f"G{h_row}"] = note
        h_row += 1

    # Day 1 (Finding 2): recorded outage with valid readings (5, 2, 4 MWh) + contextual note
    # MUST stay paired & scored; hour 9 with restricted meter MUST be excluded symmetrically;
    # hour 10 with unsupported pasted status ("Fog") MUST be flagged Unsupported status;
    # hour 11 with native spreadsheet error #N/A in meter MUST stay local (Invalid value).
    d1 = start
    d_ws["C2"], d_ws["D2"] = time(8, 0), time(11, 0)
    d_ws["F2"] = datetime.combine(d1 - timedelta(days=1), time(11, 0))
    d_ws["H2"] = datetime.combine(d1 - timedelta(days=1), time(9, 0))
    d_ws["J2"] = datetime.combine(d1 - timedelta(days=1), time(11, 5))
    put_row(d1, 8, 5.0, 2.0, 4.0, status=status_outage, note="Unplanned outage")
    put_row(d1, 9, 5.0, 2.0, 4.0, status=status_restricted, note="Quarter 2 restricted")
    put_row(d1, 10, 5.0, 2.0, 4.0, status="Fog")
    put_row(d1, 11, 5.0, 2.0, "=NA()")

    # Day 2 (Finding 1): native spreadsheet error #N/A in receipt (Days!H3) stays local -> Invalid,
    # while Day 1's delivery, coverage, and scores survive without any #N/A in Summary!
    d2 = start + timedelta(days=1)
    d_ws["C3"], d_ws["D3"] = time(8, 0), time(8, 0)
    d_ws["F3"] = datetime.combine(d2 - timedelta(days=1), time(11, 0))
    d_ws["H3"] = "=NA()"
    d_ws["J3"] = datetime.combine(d2 - timedelta(days=1), time(11, 5))
    put_row(d2, 8, 4.0, 4.0, 4.0)

    # Day 3 (Finding 3a): receipt recorded, buyer & meter entered, Pyracast NOT pasted yet and
    # missing flag blank -> Pyracast stays Pending (NOT confirmed Missing!).
    d3 = start + timedelta(days=2)
    d_ws["C4"], d_ws["D4"] = time(8, 0), time(8, 0)
    d_ws["F4"] = datetime.combine(d3 - timedelta(days=1), time(11, 0))
    d_ws["H4"] = datetime.combine(d3 - timedelta(days=1), time(9, 0))
    d_ws["J4"] = datetime.combine(d3 - timedelta(days=1), time(11, 5))
    put_row(d3, 8, 4.0, None, 4.0)

    # Day 4 (Finding 3b): usable original attachment received across midnight at 00:15 on D -> Late!
    d4 = start + timedelta(days=3)
    d_ws["C5"], d_ws["D5"] = time(8, 0), time(8, 0)
    d_ws["F5"] = datetime.combine(d4 - timedelta(days=1), time(11, 0))
    d_ws["H5"] = datetime.combine(d4, time(0, 15))
    d_ws["J5"] = datetime.combine(d4, time(0, 20))
    put_row(d4, 8, 4.0, 4.0, 4.0)

    # Day 5 (Finding 3b negative): unrelated post-D date (D+1 00:15) -> Invalid, NOT Late!
    d5 = start + timedelta(days=4)
    d_ws["C6"], d_ws["D6"] = time(8, 0), time(8, 0)
    d_ws["F6"] = datetime.combine(d5 - timedelta(days=1), time(11, 0))
    d_ws["H6"] = datetime.combine(d5 + timedelta(days=1), time(0, 15))
    d_ws["J6"] = datetime.combine(d5 + timedelta(days=1), time(0, 20))
    put_row(d5, 8, 4.0, 4.0, 4.0)

    # Day 6 (Finding 1 extra): native #N/A in daylight bound (Days!C7), blinding view (Days!J7),
    # and Hours status (Hours!F) stay local without poisoning Summary!
    d6 = start + timedelta(days=5)
    d_ws["C7"], d_ws["D7"] = "=NA()", time(8, 0)
    d_ws["F7"] = datetime.combine(d6 - timedelta(days=1), time(11, 0))
    d_ws["H7"] = datetime.combine(d6 - timedelta(days=1), time(9, 0))
    d_ws["J7"] = "=NA()"
    put_row(d1, 12, 5.0, 2.0, 4.0, status="=NA()")  # outside daylight on Day 1
    d7 = start + timedelta(days=6)
    d_ws["C8"], d_ws["D8"] = time(8, 0), time(8, 0)
    d_ws["F8"] = datetime.combine(d7 - timedelta(days=1), time(11, 0))
    d_ws["H8"] = datetime.combine(d7 - timedelta(days=1), time(9, 0))
    d_ws["J8"] = datetime.combine(d7 - timedelta(days=1), time(11, 5))
    put_row(d7, 8, 5.0, 2.0, 4.0, status="=NA()")

    # Stage 1: before pasting Day 3 Pyracast hours & before confirming absence.
    stage1_path = tmp_path / f"round1_stage1_{language}.xlsx"
    wb.save(stage1_path)
    out1 = load_workbook(_recalc_in_libreoffice(stage1_path, tmp_path), data_only=True)
    rs1, rd1, rh1 = (
        cast(Worksheet, out1[s_name]),
        cast(Worksheet, out1[d_name]),
        cast(Worksheet, out1[h_name]),
    )
    # Summary must have zero spreadsheet errors anywhere; Days & Hours formula columns must too.
    for row in rs1.iter_rows(values_only=True):
        for val in row:
            assert not (isinstance(val, str) and val.startswith("#")), f"Summary error: {val!r}"
    for r in range(2, 32):
        for col in (
            "A",
            "B",
            "E",
            "K",
            "L",
            "M",
            "N",
            "O",
            "P",
            "Q",
            "R",
            "S",
            "T",
            "U",
            "V",
            "W",
            "X",
            "Y",
            "Z",
            "AA",
            "AB",
        ):
            val = rd1[f"{col}{r}"].value
            assert not (isinstance(val, str) and val.startswith("#")), f"Days!{col}{r}: {val!r}"
    for r in range(2, 15):
        for col in ("H", "I", "J", "K", "L"):
            val = rh1[f"{col}{r}"].value
            assert not (isinstance(val, str) and val.startswith("#")), f"Hours!{col}{r}: {val!r}"

    # Day 1: ONLY hour 8 (recorded outage 5, 2, 4) scores -> meter=4, |err|=1 vs 2.
    assert rs1["B15"].value == 1
    assert rs1["B16"].value == 1
    assert float(cast(Any, rs1["B17"].value)) == pytest.approx(4.0, abs=1e-9)
    assert float(cast(Any, rs1["B18"].value)) == pytest.approx(1.0, abs=1e-9)
    assert float(cast(Any, rs1["C18"].value)) == pytest.approx(2.0, abs=1e-9)
    assert rh1["J2"].value == ("Scored" if is_en else "Puanlandı")
    assert rh1["I3"].value == ("Excluded" if is_en else "Dışlandı")
    assert rh1["I4"].value == ("Unsupported status" if is_en else "Desteklenmeyen durum")
    assert rh1["I5"].value == ("Invalid value" if is_en else "Geçersiz değer")
    assert rh1["I11"].value == ("Unsupported status" if is_en else "Desteklenmeyen durum")

    # Day 2 (#N/A receipt) & Day 6 (#N/A daylight/view): local Invalid/Unverified, Summary clean.
    assert rd1["L3"].value == ("Invalid" if is_en else "Geçersiz")
    assert rd1["N3"].value == ("Invalid record" if is_en else "Geçersiz kayıt")
    assert rd1["E7"].value == ("Invalid" if is_en else "Geçersiz")
    assert rd1["M7"].value == ("Unverified" if is_en else "Doğrulanmadı")
    assert rd1["N7"].value == ("Invalid record" if is_en else "Geçersiz kayıt")

    # Day 3 (before paste): Pyracast stays Pending, 0 confirmed missing!
    assert rd1["L4"].value == ("Pending" if is_en else "Bekliyor")
    assert rd1["N4"].value == ("Pending" if is_en else "Bekliyor")
    assert rs1["C25"].value == 0

    # Day 4 (00:15 on D): Pyracast Late! Day 5 (D+1): Invalid!
    assert rd1["L5"].value == ("Late" if is_en else "Geç")
    assert rd1["N5"].value == ("Late forecast" if is_en else "Geç tahmin")
    assert rs1["C24"].value == 1
    assert rd1["L6"].value == ("Invalid" if is_en else "Geçersiz")

    # Stage 2: paste Day 3 Pyracast forecast (4.5 MWh) -> Day 3 becomes On time & Scored!
    h_ws["D7"] = 4.5
    stage2_path = tmp_path / f"round1_stage2_{language}.xlsx"
    wb.save(stage2_path)
    out2 = load_workbook(_recalc_in_libreoffice(stage2_path, tmp_path), data_only=True)
    rs2, rd2 = cast(Worksheet, out2[s_name]), cast(Worksheet, out2[d_name])
    assert rd2["L4"].value == ("On time" if is_en else "Zamanında")
    assert rd2["N4"].value == ("Scored" if is_en else "Puanlandı")
    assert rs2["B15"].value == 2
    assert rs2["C25"].value == 0

    # Stage 3: confirm Day 3 Pyracast missing explicitly (Yes/Evet, blank hours) -> Missing!
    h_ws["D7"] = None
    d_ws["I4"] = _YES[language]
    stage3_path = tmp_path / f"round1_stage3_{language}.xlsx"
    wb.save(stage3_path)
    out3 = load_workbook(_recalc_in_libreoffice(stage3_path, tmp_path), data_only=True)
    rs3, rd3 = cast(Worksheet, out3[s_name]), cast(Worksheet, out3[d_name])
    assert rd3["L4"].value == ("Missing" if is_en else "Eksik")
    assert rd3["N4"].value == ("Missing forecast" if is_en else "Eksik tahmin")
    assert rs3["C25"].value == 1

    # Stage 4: native #N/A pasted into Summary!B6 (cutoff) stays local -> all Days stay Pending!
    s_ws["B6"] = "=NA()"
    stage4_path = tmp_path / f"round1_stage4_{language}.xlsx"
    wb.save(stage4_path)
    out4 = load_workbook(_recalc_in_libreoffice(stage4_path, tmp_path), data_only=True)
    rs4, rd4 = cast(Worksheet, out4[s_name]), cast(Worksheet, out4[d_name])
    for r in range(1, rs4.max_row + 1):
        for c in range(1, rs4.max_column + 1):
            if (r, c) == (6, 2):
                continue
            val = rs4.cell(r, c).value
            assert not (isinstance(val, str) and val.startswith("#")), f"Summary R{r}C{c}: {val!r}"
    assert rs4["B27"].value == TRIAL_DAYS
    assert rs4["C27"].value == TRIAL_DAYS
    assert rs4["B33"].value == TRIAL_DAYS
    assert rd4["K2"].value == ("Pending" if is_en else "Bekliyor")
