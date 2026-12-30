# ruff: noqa: RUF001 -- verifies Turkish workbook labels.
from __future__ import annotations

import shutil
import subprocess
import warnings
import xml.etree.ElementTree as ET
from datetime import date, datetime, time
from io import BytesIO
from pathlib import Path
from typing import cast
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.languages import Language
from pyracast.xlsx.blind_trial import (
    FIRST_DAYLIGHT_HOUR,
    HOURS_PER_DAY,
    LAST_DAYLIGHT_HOUR,
    MISSING_DISPLAY,
    TOTAL_HOURS,
    TRIAL_DAYS,
    trial_workbook,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = REPO_ROOT / "web" / "public" / "samples"
SS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
CHART_NS = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"

_SHEETS: dict[Language, tuple[str, str]] = {
    "en": ("Results", "Hours"),
    "tr": ("Sonuç", "Saatler"),
}


def _sample_path(language: Language) -> Path:
    filename = "pyracast-30-day-trial.xlsx" if language == "en" else "pyracast-30-gun-deneme.xlsx"
    return SAMPLES_DIR / filename


def _hour_row(day_index: int, hour: int) -> int:
    assert 0 <= day_index < TRIAL_DAYS
    assert FIRST_DAYLIGHT_HOUR <= hour <= LAST_DAYLIGHT_HOUR
    return 2 + day_index * HOURS_PER_DAY + (hour - FIRST_DAYLIGHT_HOUR)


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


def _fill_hand_check_fixture(
    language: Language,
    target_path: Path,
    *,
    unit: str = "MWh",
    swap_sides: bool = False,
    first_day: date = date(2027, 2, 1),
    day1_hour8_yours_override: float | None = None,
) -> None:
    scale = 1000.0 if unit == "kWh" else 1.0
    wb = load_workbook(_sample_path(language))
    r_name, h_name = _SHEETS[language]
    r_ws = cast(Worksheet, wb[r_name])
    h_ws = cast(Worksheet, wb[h_name])

    r_ws["B3"] = first_day
    r_ws["D3"] = unit

    outputs = (1.0, 2.0, 3.0, 4.0, 5.0, 5.0, 4.0, 3.0, 2.0, 1.0)
    for d_idx in range(TRIAL_DAYS):
        block_pos = d_idx % 5
        err_y, err_p = (0.2, 0.1) if block_pos < 3 else (0.1, 0.2)
        if swap_sides:
            err_y, err_p = err_p, err_y

        # Incomplete triple at 07:00 (missing output).
        inc_row = _hour_row(d_idx, 7)
        h_ws[f"C{inc_row}"] = 1.5 * scale
        h_ws[f"D{inc_row}"] = 1.2 * scale

        # Large x-marked triple at 18:00 (excluded for both sides).
        skip_row = _hour_row(d_idx, 18)
        h_ws[f"C{skip_row}"] = 95.0 * scale
        h_ws[f"D{skip_row}"] = 0.0
        h_ws[f"E{skip_row}"] = 10.0 * scale
        h_ws[f"F{skip_row}"] = " X " if d_idx % 2 else "x"

        for idx, base_out in enumerate(outputs):
            hour = 8 + idx
            row = _hour_row(d_idx, hour)
            sign = 1.0 if (d_idx + idx) % 2 == 0 else -1.0
            yours_val = (
                day1_hour8_yours_override
                if d_idx == 0 and hour == 8 and day1_hour8_yours_override is not None
                else (base_out + sign * err_y) * scale
            )
            pyracast_val = (base_out - sign * err_p) * scale
            h_ws[f"C{row}"] = yours_val
            h_ws[f"D{row}"] = pyracast_val
            h_ws[f"E{row}"] = base_out * scale

    wb.save(target_path)


def test_blank_templates_structure_protection_chart_and_empty_caches(tmp_path: Path) -> None:
    for language in ("en", "tr"):
        raw = trial_workbook(language)
        assert raw == _sample_path(language).read_bytes()

        with ZipFile(BytesIO(raw)) as archive:
            names = set(archive.namelist())
            assert not any("vbaProject" in n for n in names)
            assert not any("externalLinks" in n for n in names)
            charts = [n for n in names if n.startswith("xl/charts/chart") and n.endswith(".xml")]
            assert len(charts) == 1
            chart_root = ET.fromstring(archive.read(charts[0]))  # noqa: S314 -- built locally
            assert chart_root.find(f".//{CHART_NS}barChart") is not None
            assert chart_root.find(f".//{CHART_NS}scatterChart") is None
            # Absent means the hidden source cells are still plotted.
            assert chart_root.find(f".//{CHART_NS}plotVisOnly") is None
            hours_root = ET.fromstring(archive.read("xl/worksheets/sheet2.xml"))  # noqa: S314
            hidden_cols: set[int] = set()
            visible_cols: set[int] = set()
            for col_el in hours_root.findall(f".//{SS}col"):
                col_range = range(int(col_el.attrib["min"]), int(col_el.attrib["max"]) + 1)
                if col_el.attrib.get("hidden") == "1":
                    hidden_cols.update(col_range)
                else:
                    visible_cols.update(col_range)
            assert visible_cols == {1, 2, 3, 4, 5, 6}
            assert hidden_cols == {7, 8, 9, 10, 11}

        wb_val = load_workbook(BytesIO(raw), data_only=True)
        r_name, h_name = _SHEETS[language]
        assert wb_val.sheetnames == [r_name, h_name]
        assert wb_val.active is wb_val[r_name]

        r_ws = cast(Worksheet, wb_val[r_name])
        h_ws = cast(Worksheet, wb_val[h_name])

        assert r_ws["B3"].value is None
        assert r_ws["D3"].value == "MWh"
        assert r_ws["B8"].value == MISSING_DISPLAY
        assert r_ws["C8"].value == MISSING_DISPLAY
        assert r_ws["B9"].value == MISSING_DISPLAY
        assert r_ws["C9"].value == MISSING_DISPLAY
        assert r_ws["B10"].value == MISSING_DISPLAY
        assert r_ws["C10"].value == MISSING_DISPLAY
        assert r_ws["D10"].value == MISSING_DISPLAY
        assert r_ws["B13"].value == 0
        assert r_ws["B14"].value == f"0 / {TRIAL_DAYS}"
        assert r_ws["B15"].value == MISSING_DISPLAY
        assert r_ws["B16"].value == 0
        assert r_ws["A4"].value is not None
        assert "04:00–20:00 UTC+3" in str(r_ws["A4"].value)
        assert r_ws["C13"].value is not None
        assert r_ws["C14"].value in (None, "")
        assert r_ws["C15"].value in (None, "")
        assert r_ws["L2"].value == MISSING_DISPLAY
        assert r_ws["Q2"].value == "#N/A"
        assert r_ws["R31"].value == "#N/A"
        assert r_ws.protection.sheet is True
        assert r_ws["B3"].protection.locked is False
        assert r_ws["D3"].protection.locked is False
        assert r_ws["A5"].protection.locked is True

        # 510 rows = 30 days x 17 hours (04:00 through 20:00 inclusive), 6 visible columns A:F.
        assert h_ws["B1"].value == (
            "Hour start (UTC+3)" if language == "en" else "Saat başlangıcı (UTC+3)"
        )
        assert h_ws["F1"].value == ("Skip (x)" if language == "en" else "Sayma (x)")
        assert h_ws["G1"].value == "S"
        assert h_ws["L1"].value is None
        assert h_ws.auto_filter.ref is None
        assert [str(cf.sqref) for cf in r_ws.conditional_formatting] == ["B16:D16"]
        cf_sqrefs = {str(cf.sqref) for cf in h_ws.conditional_formatting}
        assert cf_sqrefs == {f"C2:E{1 + TOTAL_HOURS}", f"F2:F{1 + TOTAL_HOURS}"}
        assert h_ws["B2"].value == time(FIRST_DAYLIGHT_HOUR, 0)
        assert h_ws[f"B{1 + HOURS_PER_DAY}"].value == time(LAST_DAYLIGHT_HOUR, 0)
        assert h_ws[f"B{1 + TOTAL_HOURS}"].value == time(LAST_DAYLIGHT_HOUR, 0)
        assert h_ws[f"B{2 + TOTAL_HOURS}"].value is None
        assert h_ws["A2"].value == MISSING_DISPLAY
        assert h_ws["G2"].value == 0
        assert h_ws["K2"].value == 0
        assert h_ws.protection.sheet is True
        assert h_ws.protection.sort is True  # OOXML sort=True means sorting is blocked.
        assert h_ws["A2"].protection.locked is True
        assert h_ws["B2"].protection.locked is True
        assert h_ws["C2"].protection.locked is False
        assert h_ws["F2"].protection.locked is False
        assert h_ws["G2"].protection.locked is True

    # Recalculating a blank workbook in LibreOffice preserves every empty-state cache.
    blank_path = tmp_path / "blank_tr.xlsx"
    blank_path.write_bytes(_sample_path("tr").read_bytes())
    recalced = _recalc_in_libreoffice(blank_path, tmp_path)
    wb_re = load_workbook(recalced, data_only=True)
    r_re = cast(Worksheet, wb_re["Sonuç"])
    assert r_re["B13"].value == 0
    assert r_re["L2"].value == MISSING_DISPLAY
    assert r_re["L31"].value == MISSING_DISPLAY
    assert r_re["B14"].value == "0 / 30"
    assert r_re["B8"].value == MISSING_DISPLAY
    assert r_re["B15"].value == MISSING_DISPLAY
    assert r_re["A5"].value == "İlk günü girin, gündüz verilerini Saatler sayfasına yapıştırın."


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("unit", ["MWh", "kWh"])
def test_hand_check_30_day_fixture_in_mwh_and_kwh(
    tmp_path: Path, language: Language, unit: str
) -> None:
    src = tmp_path / f"hand_{language}_{unit}.xlsx"
    _fill_hand_check_fixture(language, src, unit=unit)
    out = _recalc_in_libreoffice(src, tmp_path)
    wb = load_workbook(out, data_only=True)
    r_name, h_name = _SHEETS[language]
    r_ws = cast(Worksheet, wb[r_name])
    h_ws = cast(Worksheet, wb[h_name])

    scale = 1000.0 if unit == "kWh" else 1.0
    assert r_ws["B13"].value == 300
    assert r_ws["B14"].value == "30 / 30"
    assert r_ws["B15"].value == pytest.approx(900.0 * scale)
    assert r_ws["B16"].value == 0
    assert r_ws["B8"].value == pytest.approx(48.0 * scale)
    assert r_ws["C8"].value == pytest.approx(42.0 * scale)
    assert f"({unit})" in str(r_ws["A8"].value)
    assert f"({unit})" in str(r_ws["A15"].value)
    assert r_ws["B9"].value == pytest.approx(48.0 / 900.0 * 100.0)
    assert r_ws["C9"].value == pytest.approx(42.0 / 900.0 * 100.0)
    assert r_ws["B10"].value == 12
    assert r_ws["C10"].value == 18
    assert r_ws["D10"].value == 0

    expected_verdict = (
        "Pyracast had 12.5% less error" if language == "en" else "Pyracast %12,5 daha az hata yaptı"
    )
    assert r_ws["A5"].value == expected_verdict
    assert f"({unit})" in str(h_ws["C1"].value)
    assert f"({unit})" in str(h_ws["D1"].value)
    assert f"({unit})" in str(h_ws["E1"].value)
    assert h_ws[f"G{_hour_row(0, 8)}"].value == 1
    assert h_ws[f"G{_hour_row(0, 18)}"].value == 0
    assert h_ws[f"K{_hour_row(0, 18)}"].value == 0

    # Mutating one forecast cell changes totals and verdict live upon recalculation.
    if language == "en" and unit == "MWh":
        mutated = tmp_path / "hand_mutated.xlsx"
        _fill_hand_check_fixture(language, mutated, unit="MWh", day1_hour8_yours_override=11.2)
        out_mut = _recalc_in_libreoffice(mutated, tmp_path)
        wb_mut = load_workbook(out_mut, data_only=True)
        r_mut = cast(Worksheet, wb_mut[r_name])
        # Day 1 hour 8 output=1.0: error jumps from 0.2 to 10.2 (+10.0 MWh -> 58.0 MWh total).
        assert r_mut["B8"].value == pytest.approx(58.0)
        assert r_mut["C8"].value == pytest.approx(42.0)
        assert r_mut["A5"].value == "Pyracast had 27.6% less error"


@pytest.mark.parametrize("language", ["en", "tr"])
def test_swapped_sides_winner_verdict(tmp_path: Path, language: Language) -> None:
    src = tmp_path / f"swap_{language}.xlsx"
    _fill_hand_check_fixture(language, src, swap_sides=True)
    out = _recalc_in_libreoffice(src, tmp_path)
    wb = load_workbook(out, data_only=True)
    r_ws = cast(Worksheet, wb[_SHEETS[language][0]])

    assert r_ws["B8"].value == pytest.approx(42.0)
    assert r_ws["C8"].value == pytest.approx(48.0)
    assert r_ws["B10"].value == 18
    assert r_ws["C10"].value == 12
    assert r_ws["D10"].value == 0
    expected = (
        "Your forecast had 12.5% less error"
        if language == "en"
        else "Sizin tahmininiz %12,5 daha az hata yaptı"
    )
    assert r_ws["A5"].value == expected


def test_ties_tiny_lead_zeros_zero_output_gaps_and_edge_hours(tmp_path: Path) -> None:
    # 1. Decimal tie (1.001 - 1 vs 4.001 - 4), edge hours 04:00 & 20:00, missing/partial days.
    wb = load_workbook(_sample_path("tr"))
    r_ws = cast(Worksheet, wb["Sonuç"])
    h_ws = cast(Worksheet, wb["Saatler"])
    r_ws["B3"] = date(2028, 2, 28)  # Leap year rollover!

    # Day 0 (2028-02-28) at 04:00 and 20:00: floating-point decimal tie in MWh (1000 Wh each).
    r0 = _hour_row(0, FIRST_DAYLIGHT_HOUR)
    h_ws[f"C{r0}"], h_ws[f"D{r0}"], h_ws[f"E{r0}"] = 1.001, 1.000, 1.000
    r1 = _hour_row(0, LAST_DAYLIGHT_HOUR)
    h_ws[f"C{r1}"], h_ws[f"D{r1}"], h_ws[f"E{r1}"] = 4.000, 4.001, 4.000
    # Day 1 (2028-02-29 leap day): all zeros 0/0/0 (counts as paired tie, chart = 0.0).
    r_leap = _hour_row(1, 12)
    h_ws[f"C{r_leap}"], h_ws[f"D{r_leap}"], h_ws[f"E{r_leap}"] = 0.0, 0.0, 0.0
    # Day 2 (2028-03-01): completely missing (gap -> chart #N/A).
    # Day 3: each single blank (C blank, D blank, E blank) -> not scored, not flagged invalid.
    for offset, blank_col in enumerate(("C", "D", "E")):
        row = _hour_row(3, 9 + offset)
        for col in ("C", "D", "E"):
            if col != blank_col:
                h_ws[f"{col}{row}"] = 2.0

    p_tie = tmp_path / "ties_leap.xlsx"
    wb.save(p_tie)
    out_tie = _recalc_in_libreoffice(p_tie, tmp_path)
    wb_re = load_workbook(out_tie, data_only=True)
    r_re = cast(Worksheet, wb_re["Sonuç"])
    h_re = cast(Worksheet, wb_re["Saatler"])

    assert h_re[f"A{_hour_row(1, 4)}"].value.date() == date(2028, 2, 29)
    assert h_re[f"A{_hour_row(2, 4)}"].value.date() == date(2028, 3, 1)
    assert r_re["B13"].value == 3  # 2 edge hours + 1 all-zero hour.
    assert r_re["B14"].value == "2 / 30"
    assert r_re["B16"].value == 0  # Single blanks are gaps, not invalid entries.
    assert r_re["B8"].value == pytest.approx(0.001)
    assert r_re["C8"].value == pytest.approx(0.001)
    assert r_re["B10"].value == 0
    assert r_re["C10"].value == 0
    assert r_re["D10"].value == 2
    assert r_re["A5"].value == "İki tahminin toplam hatası eşit"
    assert r_re["Q3"].value == pytest.approx(0.0)  # Day 1 scored zero plots at 0.
    assert r_re["R3"].value == pytest.approx(0.0)
    assert r_re["Q4"].value == "#N/A"  # Day 2 missing day plots as gap (#N/A).
    assert r_re["R4"].value == "#N/A"

    # 2. All-zeros only (0/0/0) -> paired, 0 MWh error, dashes on % of output, tie verdict.
    wb0 = load_workbook(_sample_path("en"))
    r0_ws = cast(Worksheet, wb0["Results"])
    h0_ws = cast(Worksheet, wb0["Hours"])
    r0_ws["B3"] = date(2026, 12, 20)  # Year rollover!
    row0 = _hour_row(12, 10)  # 2027-01-01
    h0_ws[f"C{row0}"], h0_ws[f"D{row0}"], h0_ws[f"E{row0}"] = 0.0, 0.0, 0.0
    p_zero = tmp_path / "all_zeros.xlsx"
    wb0.save(p_zero)
    out_zero = _recalc_in_libreoffice(p_zero, tmp_path)
    wb0_re = load_workbook(out_zero, data_only=True)
    r0_re = cast(Worksheet, wb0_re["Results"])
    h0_re = cast(Worksheet, wb0_re["Hours"])
    assert h0_re[f"A{_hour_row(11, 4)}"].value.date() == date(2026, 12, 31)
    assert h0_re[f"A{_hour_row(12, 4)}"].value.date() == date(2027, 1, 1)
    assert r0_re["B13"].value == 1
    assert r0_re["B14"].value == "1 / 30"
    assert r0_re["B8"].value == pytest.approx(0.0)
    assert r0_re["C8"].value == pytest.approx(0.0)
    assert r0_re["B9"].value == MISSING_DISPLAY
    assert r0_re["C9"].value == MISSING_DISPLAY
    assert r0_re["A5"].value == "Both forecasts had the same total error"

    # 3. Zero paired output with nonzero errors -> only % of output unavailable.
    wb_zo = load_workbook(_sample_path("en"))
    cast(Worksheet, wb_zo["Results"])["B3"] = date(2027, 3, 1)
    hzo = cast(Worksheet, wb_zo["Hours"])
    rz = _hour_row(0, 12)
    hzo[f"C{rz}"], hzo[f"D{rz}"], hzo[f"E{rz}"] = 2.0, 1.0, 0.0
    p_zo = tmp_path / "zero_output.xlsx"
    wb_zo.save(p_zo)
    rzo_re = cast(
        Worksheet, load_workbook(_recalc_in_libreoffice(p_zo, tmp_path), data_only=True)["Results"]
    )
    assert rzo_re["B8"].value == pytest.approx(2.0)
    assert rzo_re["C8"].value == pytest.approx(1.0)
    assert rzo_re["B9"].value == MISSING_DISPLAY
    assert rzo_re["C9"].value == MISSING_DISPLAY
    assert rzo_re["A5"].value == "Pyracast had 50% less error"

    # 4. Tiny lead (<0.05%) never says "0% less"; near-100% nonzero error never says "100%".
    wb_tiny = load_workbook(_sample_path("tr"))
    cast(Worksheet, wb_tiny["Sonuç"])["B3"] = date(2027, 3, 1)
    ht = cast(Worksheet, wb_tiny["Saatler"])
    rt = _hour_row(0, 12)
    ht[f"C{rt}"], ht[f"D{rt}"], ht[f"E{rt}"] = 100.0, 99.98, 0.0
    p_tiny = tmp_path / "tiny_lead.xlsx"
    wb_tiny.save(p_tiny)
    rt_re = cast(
        Worksheet, load_workbook(_recalc_in_libreoffice(p_tiny, tmp_path), data_only=True)["Sonuç"]
    )
    assert rt_re["A5"].value == "Pyracast %0,1'den az farkla daha az hata yaptı"
    assert "%0 " not in str(rt_re["A5"].value)

    near_100_cases: tuple[tuple[Language, float, float, str], ...] = (
        ("tr", 30.0, 0.01, "Pyracast >%99,9 daha az hata yaptı"),
        ("en", 30.0, 0.01, "Pyracast had >99.9% less error"),
        ("tr", 0.01, 30.0, "Sizin tahmininiz >%99,9 daha az hata yaptı"),
        ("en", 30.0, 0.0, "Pyracast had 100% less error"),
        ("tr", 30.0, 0.0, "Pyracast %100 daha az hata yaptı"),
    )
    for lang, y_err, p_err, expected in near_100_cases:
        wb_hi = load_workbook(_sample_path(lang))
        r_name, h_name = _SHEETS[lang]
        cast(Worksheet, wb_hi[r_name])["B3"] = date(2027, 3, 1)
        hh = cast(Worksheet, wb_hi[h_name])
        hh[f"C{rt}"], hh[f"D{rt}"], hh[f"E{rt}"] = y_err, p_err, 0.0
        p_hi = tmp_path / f"near100_{lang}_{y_err}_{p_err}.xlsx"
        wb_hi.save(p_hi)
        r_hi = cast(
            Worksheet,
            load_workbook(_recalc_in_libreoffice(p_hi, tmp_path), data_only=True)[r_name],
        )
        assert r_hi["A5"].value == expected


def test_invalid_pastes_and_invalid_setup_are_flagged_without_corrupting_scores(
    tmp_path: Path,
) -> None:
    wb = load_workbook(_sample_path("en"))
    r_ws = cast(Worksheet, wb["Results"])
    h_ws = cast(Worksheet, wb["Hours"])
    r_ws["B3"] = date(2027, 4, 1)

    # One clean scored row (Yours err=1.0, Pyracast err=0.5, Output=5.0).
    ok_r = _hour_row(0, 10)
    h_ws[f"C{ok_r}"], h_ws[f"D{ok_r}"], h_ws[f"E{ok_r}"] = 6.0, 5.5, 5.0

    # Four distinct invalid rows: negative, text, formula error, invalid Skip mark.
    neg_r = _hour_row(0, 11)
    h_ws[f"C{neg_r}"], h_ws[f"D{neg_r}"], h_ws[f"E{neg_r}"] = -0.5, 4.0, 4.0
    txt_r = _hour_row(0, 12)
    h_ws[f"C{txt_r}"], h_ws[f"D{txt_r}"], h_ws[f"E{txt_r}"] = 4.0, "abc", 4.0
    err_r = _hour_row(0, 13)
    h_ws[f"C{err_r}"], h_ws[f"D{err_r}"], h_ws[f"E{err_r}"] = 4.0, 4.0, "=1/0"
    mark_r = _hour_row(0, 14)
    h_ws[f"C{mark_r}"], h_ws[f"D{mark_r}"], h_ws[f"E{mark_r}"], h_ws[f"F{mark_r}"] = (
        4.0,
        4.0,
        4.0,
        "y",
    )
    true_r = _hour_row(0, 15)
    h_ws[f"C{true_r}"], h_ws[f"D{true_r}"], h_ws[f"E{true_r}"] = True, 1.0, 1.0
    false_r = _hour_row(0, 16)
    h_ws[f"C{false_r}"], h_ws[f"D{false_r}"], h_ws[f"E{false_r}"] = 1.0, 1.0, False

    p_inv = tmp_path / "invalid_pastes.xlsx"
    wb.save(p_inv)
    wb_re = load_workbook(_recalc_in_libreoffice(p_inv, tmp_path), data_only=True)
    r_re = cast(Worksheet, wb_re["Results"])
    h_re = cast(Worksheet, wb_re["Hours"])

    assert r_re["B13"].value == 1
    assert r_re["B8"].value == pytest.approx(1.0)
    assert r_re["C8"].value == pytest.approx(0.5)
    assert r_re["B16"].value == 6
    assert r_re["C16"].value == "Fix red cells on the Hours sheet"
    assert r_re["A5"].value == "Pyracast had 50% less error"
    assert h_re[f"K{ok_r}"].value == 0
    assert h_re[f"K{neg_r}"].value == 1
    assert h_re[f"K{txt_r}"].value == 1
    assert h_re[f"K{err_r}"].value == 1
    assert h_re[f"K{mark_r}"].value == 1
    for logical_row in (true_r, false_r):
        assert h_re[f"K{logical_row}"].value == 1
        assert h_re[f"G{logical_row}"].value == 0

    # Turkish alert copy directs the user to fix red-highlighted cells on the Hours sheet.
    wb_tr_inv = load_workbook(_sample_path("tr"))
    cast(Worksheet, wb_tr_inv["Sonuç"])["B3"] = date(2027, 4, 1)
    ht_inv = cast(Worksheet, wb_tr_inv["Saatler"])
    ht_inv[f"C{neg_r}"], ht_inv[f"D{neg_r}"], ht_inv[f"E{neg_r}"] = -1.0, 2.0, 2.0
    p_tr_inv = tmp_path / "invalid_tr_alert.xlsx"
    wb_tr_inv.save(p_tr_inv)
    r_tr_inv = cast(
        Worksheet,
        load_workbook(_recalc_in_libreoffice(p_tr_inv, tmp_path), data_only=True)["Sonuç"],
    )
    assert r_tr_inv["B16"].value == 1
    assert r_tr_inv["C16"].value == "Saatler'deki kırmızı hücreleri düzeltin"

    # Invalid first day (text, fractional/23:59:59 timestamp, YYYYMMDD, overflow) and invalid unit.
    for label, first_day_val, unit_val in (
        ("bad_date", "not-a-date", "MWh"),
        ("frac_date", 46419.5, "MWh"),
        ("late_sec_ts", datetime(2027, 2, 1, 23, 59, 59), "MWh"),
        ("yyyymmdd_int", 20270101, "MWh"),
        ("overflow_30d", date(9999, 12, 3), "MWh"),
        ("bad_unit", date(2027, 4, 1), "GW"),
        ("err_date", "=1/0", "MWh"),
        ("logical_date", True, "MWh"),
    ):
        wb_bad = load_workbook(_sample_path("en"))
        rb = cast(Worksheet, wb_bad["Results"])
        hb = cast(Worksheet, wb_bad["Hours"])
        rb["B3"] = first_day_val
        rb["D3"] = unit_val
        hb[f"C{ok_r}"], hb[f"D{ok_r}"], hb[f"E{ok_r}"] = 6.0, 5.5, 5.0
        p_bad = tmp_path / f"setup_{label}.xlsx"
        wb_bad.save(p_bad)
        recalced_bad = _recalc_in_libreoffice(p_bad, tmp_path)
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=r"Cell B3 is marked as a date.*outside the limits for dates",
                category=UserWarning,
            )
            rb_re = cast(Worksheet, load_workbook(recalced_bad, data_only=True)["Results"])
        assert rb_re["B13"].value == 0, label
        assert rb_re["B8"].value == MISSING_DISPLAY, label
        assert rb_re["A5"].value == "Enter a valid first day (date) and unit (MWh or kWh).", label

    # Latest valid start date (9999-12-02) keeps all 30 dates within Excel's 9999-12-31 ceiling.
    wb_max = load_workbook(_sample_path("en"))
    cast(Worksheet, wb_max["Results"])["B3"] = date(9999, 12, 2)
    hm = cast(Worksheet, wb_max["Hours"])
    hm[f"C{ok_r}"], hm[f"D{ok_r}"], hm[f"E{ok_r}"] = 6.0, 5.5, 5.0
    p_max = tmp_path / "max_valid_date.xlsx"
    wb_max.save(p_max)
    rm_re = cast(
        Worksheet,
        load_workbook(_recalc_in_libreoffice(p_max, tmp_path), data_only=True)["Results"],
    )
    assert rm_re["B13"].value == 1


def _require_uno() -> tuple[Path, str]:
    sys_python = Path("/usr/bin/python3")
    soffice = shutil.which("soffice")
    if soffice is None or not sys_python.is_file():
        pytest.skip("soffice or /usr/bin/python3 with UNO is not installed")
    probe = subprocess.run(  # noqa: S603 -- probes local python3-uno availability
        [str(sys_python), "-c", "import uno"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if probe.returncode != 0:
        pytest.skip("python3-uno is not installed in /usr/bin/python3")
    return sys_python, soffice


def test_cut_and_paste_inside_protected_hours_sheet_never_shifts_formulas(tmp_path: Path) -> None:
    """Real LibreOffice UNO moveRange across interior and boundary rows preserves scoring."""
    sys_python, soffice = _require_uno()

    target = tmp_path / "cut_paste_tr.xlsx"
    target.write_bytes(_sample_path("tr").read_bytes())
    script = f"""
import socket, subprocess, time
from pathlib import Path
import uno

src = Path({str(target)!r})
prof = Path({str(tmp_path / "uno_prof")!r})
s = socket.socket()
s.bind(("127.0.0.1", 0))
port = s.getsockname()[1]
s.close()
proc = subprocess.Popen(
    [
        {soffice!r}, "--headless", "--norestore", "--nolockcheck",
        f"-env:UserInstallation=file://{{prof}}",
        f"--accept=socket,host=127.0.0.1,port={{port}};urp;StarOffice.ComponentContext",
    ],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
try:
    local_ctx = uno.getComponentContext()
    resolver = local_ctx.ServiceManager.createInstanceWithContext(
        "com.sun.star.bridge.UnoUrlResolver", local_ctx
    )
    ctx = None
    for _ in range(50):
        try:
            ctx = resolver.resolve(
                f"uno:socket,host=127.0.0.1,port={{port}};urp;StarOffice.ComponentContext"
            )
            break
        except Exception:
            time.sleep(0.2)
    assert ctx is not None, "could not connect to LibreOffice UNO"
    desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    doc = desktop.loadComponentFromURL(src.as_uri(), "_blank", 0, ())
    r_ws = doc.Sheets.getByName("Sonuç")
    h_ws = doc.Sheets.getByName("Saatler")
    r_ws.getCellRangeByName("B3").setValue(46419)
    for row, vals in (
        (2, (4.5, 3.5, 4.0)),
        (6, (5.0, 4.2, 4.0)),
        (7, (4.0, 5.2, 4.0)),
        (511, (4.5, 3.5, 4.0)),
    ):
        for col, val in zip(("C", "D", "E"), vals):
            h_ws.getCellRangeByName(f"{{col}}{{row}}").setValue(val)
    doc.calculateAll()
    before = (
        r_ws.getCellRangeByName("B13").getValue(),
        round(r_ws.getCellRangeByName("B8").getValue(), 6),
        round(r_ws.getCellRangeByName("C8").getValue(), 6),
        r_ws.getCellRangeByName("A5").getString(),
    )
    h_ws.moveRange(
        h_ws.getCellRangeByName("C23").getCellAddress(),
        h_ws.getCellRangeByName("C6:E6").getRangeAddress(),
    )
    h_ws.moveRange(
        h_ws.getCellRangeByName("C3").getCellAddress(),
        h_ws.getCellRangeByName("C2:E2").getRangeAddress(),
    )
    h_ws.moveRange(
        h_ws.getCellRangeByName("C510").getCellAddress(),
        h_ws.getCellRangeByName("C511:E511").getRangeAddress(),
    )
    doc.calculateAll()
    after = (
        r_ws.getCellRangeByName("B13").getValue(),
        round(r_ws.getCellRangeByName("B8").getValue(), 6),
        round(r_ws.getCellRangeByName("C8").getValue(), 6),
        r_ws.getCellRangeByName("A5").getString(),
    )
    assert after == before, (before, after)
    doc.store()
    doc.close(True)
    doc2 = desktop.loadComponentFromURL(src.as_uri(), "_blank", 0, ())
    doc2.calculateAll()
    r2 = doc2.Sheets.getByName("Sonuç")
    reopened = (
        r2.getCellRangeByName("B13").getValue(),
        round(r2.getCellRangeByName("B8").getValue(), 6),
        round(r2.getCellRangeByName("C8").getValue(), 6),
        r2.getCellRangeByName("A5").getString(),
    )
    assert reopened == before, (before, reopened)
    doc2.close(True)
finally:
    proc.terminate()
    proc.wait(timeout=10)
"""
    subprocess.run(  # noqa: S603 -- runs local LibreOffice UNO moveRange regression check
        [str(sys_python), "-c", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )


def test_kwh_totals_are_displayed_in_kwh_and_tell_the_sides_apart_via_uno(tmp_path: Path) -> None:
    """Displayed strings of a small kWh trial differ wherever the verdict names a winner."""
    sys_python, soffice = _require_uno()
    samples = {
        "en": str(tmp_path / "disp_en.xlsx"),
        "tr": str(tmp_path / "disp_tr.xlsx"),
    }
    for lang, dst in samples.items():
        Path(dst).write_bytes(_sample_path(cast(Language, lang)).read_bytes())

    script = f"""
import socket, subprocess, time
from pathlib import Path
import uno

samples = {samples!r}
sheets = {{"en": ("Results", "Hours"), "tr": ("Sonuç", "Saatler")}}
prof = Path({str(tmp_path / "uno_disp_prof")!r})
s = socket.socket()
s.bind(("127.0.0.1", 0))
port = s.getsockname()[1]
s.close()
proc = subprocess.Popen(
    [
        {soffice!r}, "--headless", "--norestore", "--nolockcheck",
        f"-env:UserInstallation=file://{{prof}}",
        f"--accept=socket,host=127.0.0.1,port={{port}};urp;StarOffice.ComponentContext",
    ],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
def norm(text: str) -> str:
    return text.replace("\\u00a0", "").replace(",", "")

try:
    local_ctx = uno.getComponentContext()
    resolver = local_ctx.ServiceManager.createInstanceWithContext(
        "com.sun.star.bridge.UnoUrlResolver", local_ctx
    )
    ctx = None
    for _ in range(50):
        try:
            ctx = resolver.resolve(
                f"uno:socket,host=127.0.0.1,port={{port}};urp;StarOffice.ComponentContext"
            )
            break
        except Exception:
            time.sleep(0.2)
    assert ctx is not None, "could not connect to LibreOffice UNO"
    desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)

    for lang, path_str in samples.items():
        r_name, h_name = sheets[lang]
        doc = desktop.loadComponentFromURL(Path(path_str).as_uri(), "_blank", 0, ())
        try:
            r_ws = doc.Sheets.getByName(r_name)
            h_ws = doc.Sheets.getByName(h_name)
            r_ws.getCellRangeByName("B3").setValue(46419)
            r_ws.getCellRangeByName("D3").setString("kWh")

            # Single-hour kWh cases including smallest 0.01 kWh increment from display_units.
            single_cases = (
                ((12.0, 11.0, 10.0), ("2.00", "1.00", "10.00", "20.00", "10.00")),
                ((3.0, 2.0, 1.0), ("2.00", "1.00", "1.00", "200.00", "100.00")),
                ((0.03, 0.02, 0.01), ("0.02", "0.01", "0.01", "200.00", "100.00")),
            )
            verdict_50 = (
                "Pyracast had 50% less error" if lang == "en" else "Pyracast %50 daha az hata yaptı"
            )
            for (y_val, p_val, o_val), exp in single_cases:
                h_ws.getCellRangeByName("C10").setValue(y_val)
                h_ws.getCellRangeByName("D10").setValue(p_val)
                h_ws.getCellRangeByName("E10").setValue(o_val)
                doc.calculateAll()
                got = tuple(
                    norm(r_ws.getCellRangeByName(addr).getString())
                    for addr in ("B8", "C8", "B15", "B9", "C9")
                )
                assert got == exp, (lang, (y_val, p_val, o_val), got, exp)
                assert r_ws.getCellRangeByName("A5").getString() == verdict_50

            # Clear C10:E10 and run full 30-day kWh trial (600 vs 599 kWh, 6.67% vs 6.66%).
            h_ws.getCellRangeByName("C10:E10").clearContents(1 + 2 + 4)
            doc.enableAutomaticCalculation(False)  # 900 writes, then one recalculation.
            outputs = (10.0, 20.0, 30.0, 40.0, 50.0, 50.0, 40.0, 30.0, 20.0, 10.0)
            for d_idx in range(30):
                for h_off, out_kwh in enumerate(outputs):
                    row = 2 + d_idx * 17 + (8 + h_off - 4)
                    y_kwh = out_kwh + 2.0
                    p_kwh = out_kwh + (1.0 if d_idx == 0 and h_off == 0 else 2.0)
                    h_ws.getCellRangeByName(f"C{{row}}").setValue(y_kwh)
                    h_ws.getCellRangeByName(f"D{{row}}").setValue(p_kwh)
                    h_ws.getCellRangeByName(f"E{{row}}").setValue(out_kwh)
            doc.calculateAll()
            got_full = tuple(
                norm(r_ws.getCellRangeByName(addr).getString())
                for addr in ("B8", "C8", "B15", "B9", "C9")
            )
            exp_full = ("600.00", "599.00", "9000.00", "6.67", "6.66")
            assert got_full == exp_full, (lang, got_full, exp_full)
            verdict_02 = (
                "Pyracast had 0.2% less error"
                if lang == "en"
                else "Pyracast %0,2 daha az hata yaptı"
            )
            assert r_ws.getCellRangeByName("A5").getString() == verdict_02
        finally:
            doc.close(True)
finally:
    proc.terminate()
    proc.wait(timeout=10)
"""
    subprocess.run(  # noqa: S603 -- verifies LibreOffice UNO displayed strings for kWh totals
        [str(sys_python), "-c", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
