from typing import Any

FONT_NAME = "Arial"
FONT_SIZE = 11
TEXT_COLOR = "#000000"
HEADER_BG = "#09383A"
HEADER_FG = "#FFFFFF"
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


def _layout(align: str, indent: int, *, valign: str = "top", wrap: bool = False) -> dict[str, Any]:
    props: dict[str, Any] = {"align": align, "valign": valign}
    if wrap:
        props["text_wrap"] = True
    if indent:
        props["indent"] = indent
    return props


class StyleRegistry:
    def __init__(self, workbook: Any) -> None:
        self._workbook = workbook
        self._cache: dict[tuple[object, ...], Any] = {}
        # XlsxWriter keeps theme <scheme="minor"> unless font_name is set explicitly on format 0.
        default = workbook.formats[0]
        default.set_font_name(FONT_NAME)
        default.set_font_size(FONT_SIZE)
        default.set_font_color(TEXT_COLOR)

    def _get(self, key: tuple[object, ...], props: dict[str, Any]) -> Any:
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        fmt = self._workbook.add_format(
            {"font_name": FONT_NAME, "font_size": FONT_SIZE, "font_color": TEXT_COLOR, **props}
        )
        self._cache[key] = fmt
        return fmt

    def header(self, *, align: str = "left", indent: int = 0) -> Any:
        return self._get(
            ("header", align, indent),
            {
                "bold": True,
                "font_color": HEADER_FG,
                "bg_color": HEADER_BG,
                "num_format": TEXT_FORMAT,
                **_layout(align, indent, valign="vcenter", wrap=True),
            },
        )

    def section(self) -> Any:
        return self._get(
            ("section",),
            {
                "bold": True,
                "font_color": SECTION_FG,
                "align": "left",
                "valign": "top",
                "num_format": TEXT_FORMAT,
            },
        )

    def text(self, *, align: str = "left", indent: int = 0) -> Any:
        return self._get(
            ("text", align, indent),
            {"num_format": TEXT_FORMAT, **_layout(align, indent, wrap=True)},
        )

    def number(self, decimals: int, *, align: str = "right", indent: int = 0) -> Any:
        return self._get(
            ("number", decimals, align, indent),
            {"num_format": number_format(decimals), **_layout(align, indent)},
        )

    def day(self, *, align: str = "left", indent: int = 0) -> Any:
        return self._get(
            ("day", align, indent),
            {"num_format": DATE_FORMAT, **_layout(align, indent)},
        )

    def time(self, utc_offset: str | None = None, *, align: str = "left", indent: int = 0) -> Any:
        return self._get(
            ("time", utc_offset, align, indent),
            {"num_format": time_format(utc_offset), **_layout(align, indent)},
        )

    def moment(self, utc_offset: str | None = None, *, align: str = "left", indent: int = 0) -> Any:
        return self._get(
            ("moment", utc_offset, align, indent),
            {"num_format": moment_format(utc_offset), **_layout(align, indent)},
        )
