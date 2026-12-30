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
_EXCLUSION: dict[Language, str] = {"en": "Grid curtailment", "tr": "Şebeke kısıtı"}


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
            for col in ("A", "B", "C", "D", "E", "F"):
                assert h_val[f"{col}{r}"].value is None
            assert h_val[f"G{r}"].value == MISSING_DISPLAY
            assert str(h_frm[f"J{r}"].value).startswith("=IF(")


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
    add_hour(d7, 8, 3.0, 3.0, 0.0, reason="Meter fault")
    add_hour(d7, 9, 3.0, 3.0, 0.0, reason="Meter fault")

    # Day 8: Receipt time known (09:00) without missing flag and 0 Pyracast hours -> Missing.
    d8 = start + timedelta(days=7)
    d_ws["C9"], d_ws["D9"] = time(8, 0), time(9, 0)
    d_ws["F9"] = datetime.combine(d8 - timedelta(days=1), time(11, 0))
    d_ws["H9"] = datetime.combine(d8 - timedelta(days=1), time(9, 0))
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
    zh["F2"] = "Unplanned outage"
    zh["F3"] = "Unplanned outage"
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
