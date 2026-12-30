from typing import Any

FONT_NAME = "Arial"
FONT_SIZE = 11
DOC_BODY_FONT_SIZE = 12
DOC_TITLE_FONT_SIZE = 14
TEXT_COLOR = "#000000"
HEADER_BG = "#09383A"
HEADER_FG = "#FFFFFF"
SECTION_FG = "#09383A"
DOC_WHITE_BG = "#FFFFFF"
DOC_TINT_BG = "#DDEBEA"
DOC_NOTE_BG = "#F1F5F9"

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

    def link(self, *, align: str, indent: int) -> Any:
        return self._get(
            ("link", align, indent),
            {
                "num_format": TEXT_FORMAT,
                "underline": 1,
                "font_color": HEADER_BG,
                **_layout(align, indent, wrap=True),
            },
        )

    def number(
        self, decimals: int, *, align: str = "right", indent: int = 0, signed: bool = False
    ) -> Any:
        pattern = number_format(decimals)
        if signed:
            pattern = f"+{pattern};-{pattern};{pattern}"
        return self._get(
            ("number", pattern, align, indent),
            {"num_format": pattern, **_layout(align, indent)},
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

    def doc_title(self) -> Any:
        return self._get(
            ("doc_title",),
            {
                "font_size": DOC_TITLE_FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_WHITE_BG,
                "num_format": TEXT_FORMAT,
                **_layout("center", 0, valign="vcenter", wrap=True),
            },
        )

    def doc_heading(self) -> Any:
        return self._get(
            ("doc_heading",),
            {
                "font_size": DOC_BODY_FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_WHITE_BG,
                "num_format": TEXT_FORMAT,
                **_layout("center", 0, valign="vcenter", wrap=True),
            },
        )

    def doc_header(self, num_format: str = TEXT_FORMAT) -> Any:
        return self._get(
            ("doc_header", num_format),
            {
                "font_size": FONT_SIZE,
                "bold": True,
                "font_color": HEADER_FG,
                "bg_color": HEADER_BG,
                "num_format": num_format,
                **_layout("center", 0, valign="vcenter", wrap=True),
            },
        )

    def doc_cell(self, num_format: str = TEXT_FORMAT, *, bg: str = DOC_WHITE_BG) -> Any:
        return self._get(
            ("doc_cell", num_format, bg),
            {
                "font_size": DOC_BODY_FONT_SIZE,
                "font_color": TEXT_COLOR,
                "bg_color": bg,
                "num_format": num_format,
                **_layout("center", 0, valign="vcenter", wrap=True),
            },
        )

    def doc_choice(self) -> Any:
        return self._get(
            ("doc_choice",),
            {
                "font_size": DOC_BODY_FONT_SIZE,
                "bold": True,
                "font_color": SECTION_FG,
                "bg_color": DOC_TINT_BG,
                "border": 2,
                "border_color": SECTION_FG,
                "num_format": TEXT_FORMAT,
                **_layout("center", 0, valign="vcenter", wrap=True),
            },
        )
