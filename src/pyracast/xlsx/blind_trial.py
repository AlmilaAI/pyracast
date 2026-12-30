# ruff: noqa: RUF001 -- workbook carries intentional Turkish labels and en-dashes.
"""Standalone 30-day side-by-side solar forecast comparison workbook."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, time
from io import BytesIO
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

import xlsxwriter

from pyracast.languages import Language
from pyracast.xlsx.styles import (
    DATE_FORMAT,
    DOC_BODY_FONT_SIZE,
    DOC_NOTE_BG,
    DOC_TINT_BG,
    DOC_TITLE_FONT_SIZE,
    DOC_WHITE_BG,
    FONT_NAME,
    FONT_SIZE,
    HEADER_BG,
    SECTION_FG,
    TEXT_COLOR,
    TEXT_FORMAT,
    TIME_FORMAT,
    StyleRegistry,
    number_format,
)
from pyracast.xlsx.widths import LANDSCAPE_WIDTH

TRIAL_DAYS = 30
FIRST_DAYLIGHT_HOUR = 4
LAST_DAYLIGHT_HOUR = 20
HOURS_PER_DAY = LAST_DAYLIGHT_HOUR - FIRST_DAYLIGHT_HOUR + 1
TOTAL_HOURS = TRIAL_DAYS * HOURS_PER_DAY
HOURS_FIRST_ROW = 2
HOURS_LAST_ROW = HOURS_FIRST_ROW + TOTAL_HOURS - 1
_INDEX_LAST_ROW = HOURS_LAST_ROW + 1  # Locked row below table keeps INDEX endpoints fixed on cut.
_MAX_START_SERIAL = 2_958_436  # 9999-12-02 so all 30 dates stay within Excel's 9999-12-31 limit.
MISSING_DISPLAY = "—"
UNIT_CHOICES: tuple[str, str] = ("MWh", "kWh")

_FIXED_CREATED = datetime(2026, 12, 30, 0, 0, 0)
_PAPER_A4 = 9
_DAY_EVEN_BG = "#F8FAFC"
_DAY_ODD_BG = "#EDF2F4"
_INPUT_BG = "#FFFDF5"
_BORDER_LIGHT = "#CBD5E1"
_MUTED_FG = "#64748B"
_ALERT_FG = "#991B1B"
_ALERT_BG = "#FEE2E2"
_YOUR_SERIES_COLOR = "#C27803"
_PYRACAST_SERIES_COLOR = HEADER_BG


@dataclass(frozen=True, slots=True)
class _Copy:
    doc_title: str
    results_sheet: str
    hours_sheet: str
    first_day_label: str
    unit_label: str
    prompt_blank: str
    prompt_no_pairs: str
    prompt_invalid_setup: str
    verdict_tie: str
    verdict_pyracast_tiny: str
    verdict_yours_tiny: str
    verdict_pyracast_near_all: str
    verdict_yours_near_all: str
    verdict_pyracast_prefix: str
    verdict_pyracast_suffix: str
    verdict_yours_prefix: str
    verdict_yours_suffix: str
    decimal_sep: str
    metric_header: str
    yours_header: str
    pyracast_header: str
    ties_header: str
    total_error_label: str
    share_output_label: str
    days_closer_label: str
    coverage_header: str
    value_header: str
    note_header: str
    paired_hours_label: str
    paired_hours_note: str
    paired_days_label: str
    paired_days_note: str
    paired_output_label: str
    paired_output_note: str
    invalid_rows_label: str
    invalid_rows_alert: str
    chart_title: str
    day_header: str
    hour_header: str
    yours_col_base: str
    pyracast_col_base: str
    output_col_base: str
    skip_header: str
    check_header: str
    guide_header: str
    guide_lines: tuple[str, str, str]
    invalid_skip_flag: str
    invalid_number_flag: str
    skipped_label: str


_COPY: dict[Language, _Copy] = {
    "tr": _Copy(
        doc_title="30 günlük tahmin karşılaştırması",
        results_sheet="Sonuç",
        hours_sheet="Saatler",
        first_day_label="İlk gün",
        unit_label="Birim (tüm sütunlar)",
        prompt_blank="İlk günü girin, gündüz verilerini Saatler sayfasına yapıştırın.",
        prompt_no_pairs="Saatler sayfasına iki tahmini ve üretimi yapıştırın.",
        prompt_invalid_setup="Geçerli bir ilk gün (tarih) ve birim (MWh veya kWh) girin.",
        verdict_tie="İki tahminin toplam hatası eşit",
        verdict_pyracast_tiny="Pyracast %0,1'den az farkla daha az hata yaptı",
        verdict_yours_tiny="Sizin tahmininiz %0,1'den az farkla daha az hata yaptı",
        verdict_pyracast_near_all="Pyracast >%99,9 daha az hata yaptı",
        verdict_yours_near_all="Sizin tahmininiz >%99,9 daha az hata yaptı",
        verdict_pyracast_prefix="Pyracast %",
        verdict_pyracast_suffix=" daha az hata yaptı",
        verdict_yours_prefix="Sizin tahmininiz %",
        verdict_yours_suffix=" daha az hata yaptı",
        decimal_sep=",",
        metric_header="Ölçüt",
        yours_header="Sizin tahmininiz",
        pyracast_header="Pyracast tahmini",
        ties_header="Eşit",
        total_error_label="Toplam mutlak hata (MWh)",
        share_output_label="Hatanın üretime oranı (%)",
        days_closer_label="Daha yakın olunan gün",
        coverage_header="Kapsam",
        value_header="Değer",
        note_header="Not",
        paired_hours_label="Karşılaştırılan saat",
        paired_hours_note="Üç değerin de dolu olduğu, x dışındaki saatler",
        paired_days_label="Karşılaştırılan gün",
        paired_days_note="En az bir karşılaştırılan saati olan günler",
        paired_output_label="Karşılaştırılan üretim (MWh)",
        paired_output_note="Yalnızca karşılaştırılan saatlerin üretimi",
        invalid_rows_label="Hatalı satır (Saatler)",
        invalid_rows_alert="Saatler sayfasında işaretlenen girişleri düzeltin",
        chart_title="Günlük toplam mutlak hata (MWh)",
        day_header="Gün",
        hour_header="Saat (UTC+3)",
        yours_col_base="Sizin tahmininiz",
        pyracast_col_base="Pyracast tahmini",
        output_col_base="Üretim",
        skip_header="Sayma (x)",
        check_header="Kontrol",
        guide_header="Nasıl yapıştırılır?",
        guide_lines=(
            "Gündüz değerlerini saatine göre yapıştırın. Eksik saatleri boş bırakın.",
            "04:00–20:00: Türkiye gün ışığı saat başlangıçları (UTC+3; 08:00 = 08:00–09:00).",
            "Bir saati iki taraftan da dışlamak için Sayma sütununa x yazın.",
        ),
        invalid_skip_flag="Geçersiz Sayma işareti",
        invalid_number_flag="Geçersiz sayı",
        skipped_label="Dışlandı",
    ),
    "en": _Copy(
        doc_title="30-day forecast comparison",
        results_sheet="Results",
        hours_sheet="Hours",
        first_day_label="First day",
        unit_label="Unit (all columns)",
        prompt_blank="Enter the first day, then paste daylight values on the Hours sheet.",
        prompt_no_pairs="Paste both forecasts and output on the Hours sheet.",
        prompt_invalid_setup="Enter a valid first day (date) and unit (MWh or kWh).",
        verdict_tie="Both forecasts had the same total error",
        verdict_pyracast_tiny="Pyracast had <0.1% less error",
        verdict_yours_tiny="Your forecast had <0.1% less error",
        verdict_pyracast_near_all="Pyracast had >99.9% less error",
        verdict_yours_near_all="Your forecast had >99.9% less error",
        verdict_pyracast_prefix="Pyracast had ",
        verdict_pyracast_suffix="% less error",
        verdict_yours_prefix="Your forecast had ",
        verdict_yours_suffix="% less error",
        decimal_sep=".",
        metric_header="Metric",
        yours_header="Your forecast",
        pyracast_header="Pyracast forecast",
        ties_header="Ties",
        total_error_label="Total absolute error (MWh)",
        share_output_label="Share of output (%)",
        days_closer_label="Days closer",
        coverage_header="Coverage",
        value_header="Value",
        note_header="Note",
        paired_hours_label="Paired hours",
        paired_hours_note="Hours with all three numbers and no x",
        paired_days_label="Paired days",
        paired_days_note="Days with at least one paired hour",
        paired_output_label="Paired output (MWh)",
        paired_output_note="Output summed over paired hours only",
        invalid_rows_label="Invalid rows (Hours)",
        invalid_rows_alert="Fix flagged entries on the Hours sheet",
        chart_title="Daily total absolute error (MWh)",
        day_header="Day",
        hour_header="Hour (UTC+3)",
        yours_col_base="Your forecast",
        pyracast_col_base="Pyracast forecast",
        output_col_base="Output",
        skip_header="Skip (x)",
        check_header="Check",
        guide_header="How to paste",
        guide_lines=(
            "Paste daylight values next to their hour. Leave missing hours blank.",
            "04:00–20:00: Türkiye daylight hour starts (UTC+3; 08:00 = 08:00–09:00).",
            "Type x in Skip to leave an hour out for both sides.",
        ),
        invalid_skip_flag="Invalid Skip mark",
        invalid_number_flag="Invalid number",
        skipped_label="Skipped",
    ),
}


def _sheet_ref(name: str) -> str:
    return f"'{name}'"


def _fmt(wb: Any, props: dict[str, Any]) -> Any:
    return wb.add_format(
        {"font_name": FONT_NAME, "font_size": FONT_SIZE, "font_color": TEXT_COLOR, **props}
    )


class _Formats:
    def __init__(self, wb: Any, styles: StyleRegistry) -> None:
        self.styles = styles
        self.title = _fmt(
            wb,
            {
                "font_size": DOC_TITLE_FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_WHITE_BG,
                "align": "left",
                "valign": "vcenter",
                "num_format": TEXT_FORMAT,
            },
        )
        self.setup_label = _fmt(
            wb,
            {
                "font_size": DOC_BODY_FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "align": "right",
                "valign": "vcenter",
                "indent": 1,
                "num_format": TEXT_FORMAT,
            },
        )
        self.setup_label_right = _fmt(
            wb,
            {
                "font_size": FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "align": "right",
                "valign": "vcenter",
                "indent": 1,
                "num_format": TEXT_FORMAT,
            },
        )
        self.setup_date = _fmt(
            wb,
            {
                "font_size": DOC_BODY_FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_TINT_BG,
                "border": 2,
                "border_color": SECTION_FG,
                "align": "center",
                "valign": "vcenter",
                "num_format": DATE_FORMAT,
                "locked": False,
            },
        )
        self.setup_unit = _fmt(
            wb,
            {
                "font_size": DOC_BODY_FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_TINT_BG,
                "border": 2,
                "border_color": SECTION_FG,
                "align": "center",
                "valign": "vcenter",
                "num_format": TEXT_FORMAT,
                "locked": False,
            },
        )
        self.verdict = _fmt(
            wb,
            {
                "font_size": DOC_TITLE_FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_TINT_BG,
                "border": 1,
                "border_color": SECTION_FG,
                "align": "left",
                "valign": "vcenter",
                "indent": 1,
                "text_wrap": True,
                "num_format": TEXT_FORMAT,
            },
        )
        self.table_label = _fmt(
            wb,
            {
                "align": "left",
                "valign": "vcenter",
                "indent": 1,
                "border": 1,
                "border_color": _BORDER_LIGHT,
                "num_format": TEXT_FORMAT,
            },
        )
        self.table_note = _fmt(
            wb,
            {
                "font_color": _MUTED_FG,
                "align": "left",
                "valign": "vcenter",
                "indent": 1,
                "border": 1,
                "border_color": _BORDER_LIGHT,
                "text_wrap": True,
                "num_format": TEXT_FORMAT,
            },
        )
        self.table_mwh = _fmt(
            wb,
            {
                "bold": True,
                "align": "right",
                "valign": "vcenter",
                "border": 1,
                "border_color": _BORDER_LIGHT,
                "num_format": number_format(2),
            },
        )
        self.table_pct = _fmt(
            wb,
            {
                "align": "right",
                "valign": "vcenter",
                "border": 1,
                "border_color": _BORDER_LIGHT,
                "num_format": number_format(1),
            },
        )
        self.table_int = _fmt(
            wb,
            {
                "align": "right",
                "valign": "vcenter",
                "border": 1,
                "border_color": _BORDER_LIGHT,
                "num_format": number_format(0),
            },
        )
        self.table_text_right = _fmt(
            wb,
            {
                "align": "right",
                "valign": "vcenter",
                "border": 1,
                "border_color": _BORDER_LIGHT,
                "num_format": TEXT_FORMAT,
            },
        )
        self.alert = _fmt(
            wb,
            {
                "bold": True,
                "font_color": _ALERT_FG,
                "bg_color": _ALERT_BG,
            },
        )
        self.guide_note = _fmt(
            wb,
            {
                "bg_color": DOC_NOTE_BG,
                "border": 1,
                "border_color": _BORDER_LIGHT,
                "align": "left",
                "valign": "vcenter",
                "text_wrap": True,
                "num_format": TEXT_FORMAT,
            },
        )
        self.helper_date = _fmt(wb, {"num_format": DATE_FORMAT})
        self.helper_int = _fmt(wb, {"num_format": number_format(0)})
        self.helper_mwh = _fmt(wb, {"num_format": number_format(3)})
        self.helper_text = _fmt(wb, {"num_format": TEXT_FORMAT})

        self.hour_day: dict[tuple[bool, bool], Any] = {}
        self.hour_time: dict[tuple[bool, bool], Any] = {}
        self.hour_input_num: dict[bool, Any] = {}
        self.hour_input_skip: dict[bool, Any] = {}
        self.hour_check: dict[bool, Any] = {}
        for day_start in (False, True):
            top = 2 if day_start else 1
            top_color = HEADER_BG if day_start else _BORDER_LIGHT
            base_border = {
                "top": top,
                "top_color": top_color,
                "bottom": 1,
                "bottom_color": _BORDER_LIGHT,
                "left": 1,
                "left_color": _BORDER_LIGHT,
                "right": 1,
                "right_color": _BORDER_LIGHT,
            }
            for odd_day in (False, True):
                bg = _DAY_ODD_BG if odd_day else _DAY_EVEN_BG
                self.hour_day[(odd_day, day_start)] = _fmt(
                    wb,
                    {
                        "bg_color": bg,
                        "align": "left",
                        "valign": "vcenter",
                        "num_format": DATE_FORMAT,
                        **base_border,
                    },
                )
                self.hour_time[(odd_day, day_start)] = _fmt(
                    wb,
                    {
                        "bg_color": bg,
                        "align": "center",
                        "valign": "vcenter",
                        "num_format": TIME_FORMAT,
                        **base_border,
                    },
                )
            self.hour_input_num[day_start] = _fmt(
                wb,
                {
                    "bg_color": _INPUT_BG,
                    "align": "right",
                    "valign": "vcenter",
                    "locked": False,
                    **base_border,
                },
            )
            self.hour_input_skip[day_start] = _fmt(
                wb,
                {
                    "bg_color": _INPUT_BG,
                    "align": "center",
                    "valign": "vcenter",
                    "num_format": TEXT_FORMAT,
                    "locked": False,
                    **base_border,
                },
            )
            self.hour_check[day_start] = _fmt(
                wb,
                {
                    "font_color": _MUTED_FG,
                    "align": "center",
                    "valign": "vcenter",
                    "num_format": TEXT_FORMAT,
                    **base_border,
                },
            )


def _configure_print(sheet: Any, *, total_width: float, repeat_row_1: bool) -> None:
    sheet.set_paper(_PAPER_A4)
    sheet.set_margins(left=0.5, right=0.5, top=0.6, bottom=0.6)
    if total_width > LANDSCAPE_WIDTH:
        sheet.set_landscape()
    sheet.fit_to_pages(1, 0)
    if repeat_row_1:
        sheet.repeat_rows(0, 0)


def _verdict_formula(copy: _Copy) -> str:
    b3 = "INDEX($B$2:$B$4,2)"
    pct_expr = f'IF(MOD($K$8,10)=0,INT($K$8/10),INT($K$8/10)&"{copy.decimal_sep}"&MOD($K$8,10))'
    pyracast_win = (
        f'IF($K$8=0,"{copy.verdict_pyracast_tiny}",'
        f'IF($K$8=1001,"{copy.verdict_pyracast_near_all}",'
        f'"{copy.verdict_pyracast_prefix}"&{pct_expr}&"{copy.verdict_pyracast_suffix}"))'
    )
    yours_win = (
        f'IF($K$8=0,"{copy.verdict_yours_tiny}",'
        f'IF($K$8=1001,"{copy.verdict_yours_near_all}",'
        f'"{copy.verdict_yours_prefix}"&{pct_expr}&"{copy.verdict_yours_suffix}"))'
    )
    return (
        f'=IF(ISERROR({b3}),"{copy.prompt_invalid_setup}",'
        f'IF(AND({b3}="",$K$2>0),"{copy.prompt_blank}",'
        f'IF($K$3=0,"{copy.prompt_invalid_setup}",'
        f'IF($K$4=0,"{copy.prompt_no_pairs}",'
        f'IF($K$5=$K$6,"{copy.verdict_tie}",'
        f"IF($K$6<$K$5,{pyracast_win},{yours_win}))))))"
    )


def _write_results_sheet(wb: Any, copy: _Copy, fmts: _Formats) -> None:
    ws = wb.add_worksheet(copy.results_sheet)
    h_ref = _sheet_ref(copy.hours_sheet)
    r_ref = _sheet_ref(copy.results_sheet)

    ws.set_row(0, 28)
    ws.merge_range(0, 0, 0, 3, copy.doc_title, fmts.title)
    ws.set_row(1, 8)

    ws.set_row(2, 26)
    ws.write_string(2, 0, copy.first_day_label, fmts.setup_label)
    ws.write_blank(2, 1, None, fmts.setup_date)
    ws.write_string(2, 2, copy.unit_label, fmts.setup_label_right)
    ws.write_string(2, 3, UNIT_CHOICES[0], fmts.setup_unit)
    ws.data_validation(
        2,
        3,
        2,
        3,
        {"validate": "list", "source": list(UNIT_CHOICES), "error_type": "stop"},
    )
    ws.set_row(3, 10)

    ws.set_row(4, 38)
    ws.merge_range(4, 0, 4, 3, "", fmts.verdict)
    ws.write_formula(4, 0, _verdict_formula(copy), fmts.verdict, copy.prompt_blank)
    ws.set_row(5, 10)

    ws.set_row(6, 26)
    ws.write_string(6, 0, copy.metric_header, fmts.styles.header(align="left"))
    ws.write_string(6, 1, copy.yours_header, fmts.styles.header(align="right"))
    ws.write_string(6, 2, copy.pyracast_header, fmts.styles.header(align="right"))
    ws.write_string(6, 3, copy.ties_header, fmts.styles.header(align="right"))

    ws.set_row(7, 22)
    ws.write_string(7, 0, copy.total_error_label, fmts.table_label)
    ws.write_formula(
        7, 1, f'=IF($K$4>0,$K$5/1000000,"{MISSING_DISPLAY}")', fmts.table_mwh, MISSING_DISPLAY
    )
    ws.write_formula(
        7, 2, f'=IF($K$4>0,$K$6/1000000,"{MISSING_DISPLAY}")', fmts.table_mwh, MISSING_DISPLAY
    )
    ws.write_blank(7, 3, None, fmts.table_text_right)

    ws.set_row(8, 22)
    ws.write_string(8, 0, copy.share_output_label, fmts.table_label)
    ws.write_formula(
        8,
        1,
        f'=IF(AND($K$4>0,$K$7>0),100*$K$5/$K$7,"{MISSING_DISPLAY}")',
        fmts.table_pct,
        MISSING_DISPLAY,
    )
    ws.write_formula(
        8,
        2,
        f'=IF(AND($K$4>0,$K$7>0),100*$K$6/$K$7,"{MISSING_DISPLAY}")',
        fmts.table_pct,
        MISSING_DISPLAY,
    )
    ws.write_blank(8, 3, None, fmts.table_text_right)

    ws.set_row(9, 22)
    ws.write_string(9, 0, copy.days_closer_label, fmts.table_label)
    ws.write_formula(
        9,
        1,
        f'=IF($K$4>0,COUNTIF($S$2:$S$31,"Y"),"{MISSING_DISPLAY}")',
        fmts.table_int,
        MISSING_DISPLAY,
    )
    ws.write_formula(
        9,
        2,
        f'=IF($K$4>0,COUNTIF($S$2:$S$31,"P"),"{MISSING_DISPLAY}")',
        fmts.table_int,
        MISSING_DISPLAY,
    )
    ws.write_formula(
        9,
        3,
        f'=IF($K$4>0,COUNTIF($S$2:$S$31,"T"),"{MISSING_DISPLAY}")',
        fmts.table_int,
        MISSING_DISPLAY,
    )
    ws.set_row(10, 10)

    ws.set_row(11, 24)
    ws.write_string(11, 0, copy.coverage_header, fmts.styles.header(align="left"))
    ws.write_string(11, 1, copy.value_header, fmts.styles.header(align="right"))
    ws.merge_range(11, 2, 11, 3, copy.note_header, fmts.styles.header(align="left", indent=1))

    ws.set_row(12, 22)
    ws.write_string(12, 0, copy.paired_hours_label, fmts.table_label)
    ws.write_formula(12, 1, "=$K$4", fmts.table_int, 0)
    ws.merge_range(12, 2, 12, 3, copy.paired_hours_note, fmts.table_note)

    ws.set_row(13, 22)
    ws.write_string(13, 0, copy.paired_days_label, fmts.table_label)
    ws.write_formula(13, 1, f'=$K$10&" / {TRIAL_DAYS}"', fmts.table_text_right, f"0 / {TRIAL_DAYS}")
    ws.merge_range(13, 2, 13, 3, copy.paired_days_note, fmts.table_note)

    ws.set_row(14, 22)
    ws.write_string(14, 0, copy.paired_output_label, fmts.table_label)
    ws.write_formula(
        14, 1, f'=IF($K$4>0,$K$7/1000000,"{MISSING_DISPLAY}")', fmts.table_mwh, MISSING_DISPLAY
    )
    ws.merge_range(14, 2, 14, 3, copy.paired_output_note, fmts.table_note)

    ws.set_row(15, 22)
    ws.write_string(15, 0, copy.invalid_rows_label, fmts.table_label)
    ws.write_formula(15, 1, "=$K$9", fmts.table_int, 0)
    ws.merge_range(15, 2, 15, 3, "", fmts.table_note)
    ws.write_formula(
        15,
        2,
        f'=IF($K$9>0,"{copy.invalid_rows_alert}","{MISSING_DISPLAY}")',
        fmts.table_note,
        MISSING_DISPLAY,
    )
    ws.conditional_format(
        15, 1, 15, 1, {"type": "cell", "criteria": ">", "value": 0, "format": fmts.alert}
    )
    ws.conditional_format(
        15,
        2,
        15,
        3,
        {"type": "cell", "criteria": "!=", "value": f'"{MISSING_DISPLAY}"', "format": fmts.alert},
    )
    ws.set_row(16, 10)

    # Hidden scalar helpers in K1:K10 (INDEX anchored on locked rows 2 and 4 resists cut-paste).
    b3 = "INDEX($B$2:$B$4,2)"
    d3 = "INDEX($D$2:$D$4,2)"
    ws.write_formula(
        0,
        10,
        f"=IF(ISERROR({b3}),0,IF(ISNUMBER({b3}),"
        f"IF(AND({b3}>=1,{b3}<={_MAX_START_SERIAL},INT({b3})={b3}),{b3},0),0))",
        fmts.helper_int,
        0,
    )
    ws.write_formula(
        1,
        10,
        f'=IF(ISERROR({d3}),0,IF(TRIM({d3})="MWh",1000000,IF(TRIM({d3})="kWh",1000,0)))',
        fmts.helper_int,
        1_000_000,
    )
    ws.write_formula(2, 10, "=IF(AND($K$1>0,$K$2>0),1,0)", fmts.helper_int, 0)
    ws.write_formula(3, 10, "=SUM($M$2:$M$31)", fmts.helper_int, 0)
    ws.write_formula(4, 10, "=SUM($N$2:$N$31)", fmts.helper_int, 0)
    ws.write_formula(5, 10, "=SUM($O$2:$O$31)", fmts.helper_int, 0)
    ws.write_formula(6, 10, "=SUM($P$2:$P$31)", fmts.helper_int, 0)
    ws.write_formula(
        7,
        10,
        "=IF(OR($K$4=0,$K$5=$K$6),0,"
        "IF($K$6<$K$5,"
        "IF($K$6=0,1000,IF(ROUND(1000*($K$5-$K$6)/$K$5,0)>=1000,1001,"
        "ROUND(1000*($K$5-$K$6)/$K$5,0))),"
        "IF($K$5=0,1000,IF(ROUND(1000*($K$6-$K$5)/$K$6,0)>=1000,1001,"
        "ROUND(1000*($K$6-$K$5)/$K$6,0)))))",
        fmts.helper_int,
        0,
    )
    ws.write_formula(
        8, 10, f"=SUM({h_ref}!$M${HOURS_FIRST_ROW}:$M${HOURS_LAST_ROW})", fmts.helper_int, 0
    )
    ws.write_formula(9, 10, "=SUM($T$2:$T$31)", fmts.helper_int, 0)

    # Hidden 30-day table in L1:T31 (direct 17-row slices over Hours!2:511).
    for offset, heading in enumerate(
        ("Day", "Pairs", "Y_Wh", "P_Wh", "O_Wh", "Y_MWh", "P_MWh", "Win", "Paired")
    ):
        ws.write_string(0, 11 + offset, heading, fmts.helper_text)
    for d_idx in range(TRIAL_DAYS):
        row = d_idx + 1
        n = row + 1
        start_r = HOURS_FIRST_ROW + d_idx * HOURS_PER_DAY
        end_r = start_r + HOURS_PER_DAY - 1
        ws.write_formula(row, 11, f"=IF($K$1>0,$K$1+{d_idx},NA())", fmts.helper_date, "#N/A")
        ws.write_formula(row, 12, f"=SUM({h_ref}!$I${start_r}:$I${end_r})", fmts.helper_int, 0)
        ws.write_formula(row, 13, f"=SUM({h_ref}!$J${start_r}:$J${end_r})", fmts.helper_int, 0)
        ws.write_formula(row, 14, f"=SUM({h_ref}!$K${start_r}:$K${end_r})", fmts.helper_int, 0)
        ws.write_formula(row, 15, f"=SUM({h_ref}!$L${start_r}:$L${end_r})", fmts.helper_int, 0)
        ws.write_formula(row, 16, f"=IF(M{n}>0,N{n}/1000000,NA())", fmts.helper_mwh, "#N/A")
        ws.write_formula(row, 17, f"=IF(M{n}>0,O{n}/1000000,NA())", fmts.helper_mwh, "#N/A")
        ws.write_formula(
            row,
            18,
            f'=IF(M{n}=0,"{MISSING_DISPLAY}",IF(O{n}<N{n},"P",IF(N{n}<O{n},"Y","T")))',
            fmts.helper_text,
            MISSING_DISPLAY,
        )
        ws.write_formula(row, 19, f"=IF(M{n}>0,1,0)", fmts.helper_int, 0)

    chart = wb.add_chart({"type": "scatter", "subtype": "straight_with_markers"})
    chart.set_title(
        {
            "name": copy.chart_title,
            "name_font": {"name": FONT_NAME, "size": 11, "bold": True, "color": SECTION_FG},
        }
    )
    chart.set_legend({"position": "top", "font": {"name": FONT_NAME, "size": 10}})
    chart.set_x_axis(
        {
            "num_format": "dd mmm",
            "num_format_linked": False,
            "major_unit": 5,
            "num_font": {"name": FONT_NAME, "size": 9},
            "line": {"color": _BORDER_LIGHT},
        }
    )
    chart.set_y_axis(
        {
            "name": "MWh",
            "min": 0,
            "name_font": {"name": FONT_NAME, "size": 10, "color": _MUTED_FG},
            "num_font": {"name": FONT_NAME, "size": 9},
            "major_gridlines": {"visible": True, "line": {"color": "#E2E8F0"}},
        }
    )
    chart.add_series(
        {
            "name": f"={r_ref}!$B$7",
            "categories": f"={r_ref}!$L$2:$L$31",
            "values": f"={r_ref}!$Q$2:$Q$31",
            "line": {"color": _YOUR_SERIES_COLOR, "width": 2.0},
            "marker": {
                "type": "square",
                "size": 6,
                "border": {"color": _YOUR_SERIES_COLOR, "width": 1.75},
                "fill": {"color": DOC_WHITE_BG},
            },
        }
    )
    chart.add_series(
        {
            "name": f"={r_ref}!$C$7",
            "categories": f"={r_ref}!$L$2:$L$31",
            "values": f"={r_ref}!$R$2:$R$31",
            "line": {"color": _PYRACAST_SERIES_COLOR, "width": 2.25},
            "marker": {
                "type": "circle",
                "size": 4,
                "border": {"color": _PYRACAST_SERIES_COLOR},
                "fill": {"color": _PYRACAST_SERIES_COLOR},
            },
        }
    )
    chart.show_blanks_as("gap")
    chart.show_hidden_data()
    chart.set_size({"width": 690, "height": 300})
    chart.set_chartarea({"border": {"color": _BORDER_LIGHT}})
    ws.insert_chart(17, 0, chart)

    visible_widths = (32.0, 20.0, 23.0, 18.0)
    for col, width in enumerate(visible_widths):
        ws.set_column(col, col, width)
    for col in range(10, 20):
        ws.set_column(col, col, 14.0, None, {"hidden": True})

    ws.protect(
        "",
        {
            "select_locked_cells": True,
            "select_unlocked_cells": True,
            "format_columns": True,
        },
    )
    _configure_print(ws, total_width=0.0, repeat_row_1=False)
    ws.activate()


def _unit_header_formula(r_ref: str, base: str) -> str:
    return (
        f'=IF({r_ref}!$K$2=1000,"{base} (kWh)",'
        f'IF({r_ref}!$K$2=1000000,"{base} (MWh)","{base} (?)"))'
    )


def _invalid_num_expr(cell: str) -> str:
    return f'IF(ISERROR({cell}),1,IF({cell}="",0,IF(ISNUMBER({cell}),IF({cell}<0,1,0),1)))'


def _write_hours_sheet(wb: Any, copy: _Copy, fmts: _Formats) -> None:
    ws = wb.add_worksheet(copy.hours_sheet)
    r_ref = _sheet_ref(copy.results_sheet)

    ws.set_row(0, 30)
    ws.write_string(0, 0, copy.day_header, fmts.styles.header(align="left"))
    ws.write_string(0, 1, copy.hour_header, fmts.styles.header(align="center"))
    ws.write_formula(
        0,
        2,
        _unit_header_formula(r_ref, copy.yours_col_base),
        fmts.styles.header(align="right"),
        f"{copy.yours_col_base} (MWh)",
    )
    ws.write_formula(
        0,
        3,
        _unit_header_formula(r_ref, copy.pyracast_col_base),
        fmts.styles.header(align="right"),
        f"{copy.pyracast_col_base} (MWh)",
    )
    ws.write_formula(
        0,
        4,
        _unit_header_formula(r_ref, copy.output_col_base),
        fmts.styles.header(align="right"),
        f"{copy.output_col_base} (MWh)",
    )
    ws.write_string(0, 5, copy.skip_header, fmts.styles.header(align="center"))
    ws.write_string(0, 6, copy.check_header, fmts.styles.header(align="center"))
    ws.write_string(0, 7, copy.guide_header, fmts.styles.header(align="left"))
    for idx, heading in enumerate(("S", "Y_Wh", "P_Wh", "O_Wh", "Inv")):
        ws.write_string(0, 8 + idx, heading, fmts.styles.header(align="right"))

    for idx, line in enumerate(copy.guide_lines):
        top_r = 1 + idx * 2
        ws.merge_range(top_r, 7, top_r + 1, 7, line, fmts.guide_note)

    for d_idx in range(TRIAL_DAYS):
        odd_day = bool(d_idx % 2)
        for h_offset in range(HOURS_PER_DAY):
            hour = FIRST_DAYLIGHT_HOUR + h_offset
            day_start = h_offset == 0
            row = 1 + d_idx * HOURS_PER_DAY + h_offset
            n = row + 1
            ws.set_row(row, 20)
            ws.write_formula(
                row,
                0,
                f'=IF({r_ref}!$K$1>0,{r_ref}!$K$1+{d_idx},"{MISSING_DISPLAY}")',
                fmts.hour_day[(odd_day, day_start)],
                MISSING_DISPLAY,
            )
            ws.write_datetime(row, 1, time(hour, 0), fmts.hour_time[(odd_day, day_start)])
            ws.write_blank(row, 2, None, fmts.hour_input_num[day_start])
            ws.write_blank(row, 3, None, fmts.hour_input_num[day_start])
            ws.write_blank(row, 4, None, fmts.hour_input_num[day_start])
            ws.write_blank(row, 5, None, fmts.hour_input_skip[day_start])
            c_ref = f"INDEX($C$1:$C${_INDEX_LAST_ROW},{n})"
            d_ref = f"INDEX($D$1:$D${_INDEX_LAST_ROW},{n})"
            e_ref = f"INDEX($E$1:$E${_INDEX_LAST_ROW},{n})"
            f_ref = f"INDEX($F$1:$F${_INDEX_LAST_ROW},{n})"
            ws.write_formula(
                row,
                6,
                f'=IF(IF(ISERROR({f_ref}),1,IF(OR(TRIM({f_ref})="",TRIM({f_ref})="x"),0,1))=1,'
                f'"{copy.invalid_skip_flag}",'
                f"IF({_invalid_num_expr(c_ref)}+{_invalid_num_expr(d_ref)}+"
                f'{_invalid_num_expr(e_ref)}>0,"{copy.invalid_number_flag}",'
                f'IF(TRIM({f_ref})="x","{copy.skipped_label}","{MISSING_DISPLAY}")))',
                fmts.hour_check[day_start],
                MISSING_DISPLAY,
            )
            ws.write_formula(
                row,
                8,
                f"=IF({r_ref}!$K$3=0,0,"
                f"IF(ISERROR({f_ref}),0,"
                f'IF(TRIM({f_ref})<>"",0,'
                f"IF(ISERROR({c_ref}),0,"
                f"IF(ISERROR({d_ref}),0,"
                f"IF(ISERROR({e_ref}),0,"
                f"IF(AND(ISNUMBER({c_ref}),ISNUMBER({d_ref}),ISNUMBER({e_ref})),"
                f"IF(AND({c_ref}>=0,{d_ref}>=0,{e_ref}>=0),1,0),0)))))))",
                fmts.helper_int,
                0,
            )
            ws.write_formula(
                row,
                9,
                f"=IF(I{n}=1,ABS(ROUND({c_ref}*{r_ref}!$K$2,0)-ROUND({e_ref}*{r_ref}!$K$2,0)),0)",
                fmts.helper_int,
                0,
            )
            ws.write_formula(
                row,
                10,
                f"=IF(I{n}=1,ABS(ROUND({d_ref}*{r_ref}!$K$2,0)-ROUND({e_ref}*{r_ref}!$K$2,0)),0)",
                fmts.helper_int,
                0,
            )
            ws.write_formula(
                row,
                11,
                f"=IF(I{n}=1,ROUND({e_ref}*{r_ref}!$K$2,0),0)",
                fmts.helper_int,
                0,
            )
            ws.write_formula(
                row,
                12,
                f'=IF(OR(G{n}="{MISSING_DISPLAY}",G{n}="{copy.skipped_label}"),0,1)',
                fmts.helper_int,
                0,
            )

    ws.conditional_format(
        1,
        6,
        HOURS_LAST_ROW - 1,
        6,
        {
            "type": "formula",
            "criteria": f'=AND(G2<>"{MISSING_DISPLAY}",G2<>"{copy.skipped_label}")',
            "format": fmts.alert,
        },
    )

    visible_widths = (14.0, 14.0, 22.0, 22.0, 16.0, 12.0, 22.0, 38.0)
    for col, width in enumerate(visible_widths):
        ws.set_column(col, col, width)
    for col in range(8, 13):
        ws.set_column(col, col, 12.0, None, {"hidden": True})

    ws.freeze_panes(1, 0)
    ws.autofilter(0, 0, HOURS_LAST_ROW - 1, 6)
    ws.protect(
        "",
        {
            "select_locked_cells": True,
            "select_unlocked_cells": True,
            "autofilter": True,
            "format_columns": True,
        },
    )
    _configure_print(ws, total_width=sum(visible_widths), repeat_row_1=True)


def _finalize_chart_xml(data: bytes) -> bytes:
    """Emit explicit plotVisOnly=0, dispBlanksAs=gap, smooth=0, and empty blank caches."""
    chart_ns = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
    ET.register_namespace("c", "http://schemas.openxmlformats.org/drawingml/2006/chart")
    ET.register_namespace("a", "http://schemas.openxmlformats.org/drawingml/2006/main")
    ET.register_namespace(
        "r", "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    )
    out = BytesIO()
    with ZipFile(BytesIO(data), "r") as src, ZipFile(out, "w", ZIP_DEFLATED) as dst:
        for item in src.infolist():
            raw = src.read(item.filename)
            if item.filename == "xl/charts/chart1.xml":
                root = ET.fromstring(raw)  # noqa: S314 -- built locally by XlsxWriter
                chart_el = root.find(f"{chart_ns}chart")
                if chart_el is not None:
                    for tag in (f"{chart_ns}plotVisOnly", f"{chart_ns}dispBlanksAs"):
                        for existing in chart_el.findall(tag):
                            chart_el.remove(existing)
                    ET.SubElement(chart_el, f"{chart_ns}plotVisOnly", {"val": "0"})
                    ET.SubElement(chart_el, f"{chart_ns}dispBlanksAs", {"val": "gap"})
                for ser in root.findall(f".//{chart_ns}ser"):
                    if ser.find(f"{chart_ns}smooth") is None:
                        ET.SubElement(ser, f"{chart_ns}smooth", {"val": "0"})
                for cache in root.findall(f".//{chart_ns}numCache"):
                    for pt in list(cache.findall(f"{chart_ns}pt")):
                        cache.remove(pt)
                    pt_count = cache.find(f"{chart_ns}ptCount")
                    if pt_count is not None:
                        pt_count.set("val", "0")
                raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            dst.writestr(item, raw)
    return out.getvalue()


def trial_workbook(language: Language) -> bytes:
    """Build the standalone local 30-day forecast comparison workbook for one language."""
    copy = _COPY[language]
    output = BytesIO()
    wb = xlsxwriter.Workbook(
        output,
        {
            "in_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "strings_to_numbers": False,
        },
    )
    wb.set_properties({"author": "Pyracast", "title": copy.doc_title, "created": _FIXED_CREATED})
    try:
        styles = StyleRegistry(wb)
        fmts = _Formats(wb, styles)
        _write_results_sheet(wb, copy, fmts)
        _write_hours_sheet(wb, copy, fmts)
    finally:
        wb.close()
    return _finalize_chart_xml(output.getvalue())
