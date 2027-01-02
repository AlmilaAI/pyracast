from collections.abc import Sequence
from io import BytesIO

import xlsxwriter

from pyracast.xlsx.styles import StyleRegistry


def hourly_offer_workbook(levels: Sequence[float], lots: Sequence[Sequence[int]]) -> bytes:
    # These coordinates belong to the EPİAŞ hourly importer, including the blank top rows.
    data = BytesIO()
    with xlsxwriter.Workbook(data) as book:
        styles = StyleRegistry(book)
        sheet = book.add_worksheet("Saatlik")
        sheet.set_paper(9)
        sheet.fit_to_pages(1, 0)
        sheet.set_column("A:A", 11)
        sheet.set_column("B:B", 29)
        sheet.set_column(2, 1 + len(levels), 15)
        sheet.write_string("B9", "SAATLİK TEKLİFLER", styles.header())
        sheet.write_string("B11", "Para Birimi ", styles.text())
        sheet.write_string("C11", "TRY", styles.text())
        sheet.write_string("B12", "Fiyat Kırılımı (TL/MWh)", styles.header())  # noqa: RUF001 -- EPİAŞ label
        sheet.write_row("C12", levels, styles.number(2))
        sheet.merge_range("A13:A36", "Periyod", styles.text())
        for hour, row in enumerate(lots):
            sheet.write_string(
                12 + hour, 1, f"{hour:02}:00 - {hour + 1:02}:00 (Lot)", styles.text()
            )
            sheet.write_row(12 + hour, 2, row, styles.number(0))
    return data.getvalue()
