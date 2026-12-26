from typing import Any

FONT_NAME = "Arial"
FONT_SIZE = 11
TEXT_COLOR = "#000000"
HEADER_BG = "#09383A"
HEADER_FG = "#FFFFFF"
NOTE_FG = "#4B5563"
SECTION_FG = "#09383A"

DATE_FORMAT = "dd mmm yyyy"
TIME_FORMAT = "hh:mm"
MOMENT_FORMAT = "dd mmm yyyy hh:mm"
TEXT_FORMAT = "@"


def number_format(decimals: int) -> str:
    return "#,##0" if decimals == 0 else f"#,##0.{'0' * decimals}"


def time_format(utc_offset: str | None) -> str:
    return f'{TIME_FORMAT}" ({utc_offset})"' if utc_offset else TIME_FORMAT


def moment_format(utc_offset: str | None) -> str:
    return f'{MOMENT_FORMAT}" ({utc_offset})"' if utc_offset else MOMENT_FORMAT


class StyleRegistry:
    """Single style registry for one XlsxWriter workbook: Arial 11 everywhere, no theme refs."""

    def __init__(self, workbook: Any) -> None:
        self._workbook = workbook
        self._cache: dict[tuple[str, object], Any] = {}
        default = workbook.formats[0]
        default.set_font_name(FONT_NAME)
        default.set_font_size(FONT_SIZE)
        default.set_font_color(TEXT_COLOR)

    def _get(self, key: tuple[str, object], props: dict[str, Any]) -> Any:
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        fmt = self._workbook.add_format(
            {"font_name": FONT_NAME, "font_size": FONT_SIZE, "font_color": TEXT_COLOR, **props}
        )
        self._cache[key] = fmt
        return fmt

    def header(self) -> Any:
        return self._get(
            ("header", None),
            {
                "bold": True,
                "font_color": HEADER_FG,
                "bg_color": HEADER_BG,
                "text_wrap": True,
                "valign": "vcenter",
                "num_format": TEXT_FORMAT,
            },
        )

    def note(self) -> Any:
        return self._get(
            ("note", None),
            {
                "italic": True,
                "font_color": NOTE_FG,
                "num_format": TEXT_FORMAT,
            },
        )

    def label(self) -> Any:
        return self._get(
            ("label", None),
            {
                "bold": True,
                "text_wrap": True,
                "valign": "vcenter",
                "num_format": TEXT_FORMAT,
            },
        )

    def section(self) -> Any:
        return self._get(
            ("section", None),
            {
                "bold": True,
                "font_color": SECTION_FG,
                "num_format": TEXT_FORMAT,
            },
        )

    def text(self) -> Any:
        return self._get(
            ("text", None),
            {
                "align": "left",
                "valign": "vcenter",
                "text_wrap": True,
                "indent": 1,
                "num_format": TEXT_FORMAT,
            },
        )

    def number(self, decimals: int) -> Any:
        return self._get(("number", decimals), {"num_format": number_format(decimals)})

    def day(self) -> Any:
        return self._get(("day", None), {"num_format": DATE_FORMAT})

    def time(self, utc_offset: str | None = None) -> Any:
        return self._get(("time", utc_offset), {"num_format": time_format(utc_offset)})

    def moment(self, utc_offset: str | None = None) -> Any:
        return self._get(("moment", utc_offset), {"num_format": moment_format(utc_offset)})
