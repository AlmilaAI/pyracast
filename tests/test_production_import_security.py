import tomllib
from collections.abc import Callable
from datetime import datetime
from io import BytesIO
from pathlib import Path
from struct import unpack_from
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from pyracast.plants.production_import_reader import (
    MAX_XLSX_CELL_STYLES,
    FileRefused,
    read_file,
)
from tests.support.gateway_routes import middleware, routed_router


def test_only_upload_has_extra_headroom() -> None:
    route = "/api/tenants/1/regions/1/plants/1/production/imports/"
    assert routed_router(route) == "api_production_import"
    assert routed_router(route + "2/confirm/") == "api"
    assert middleware("production-import-body-limit")["buffering"]["maxRequestBodyBytes"] == 8388608


def test_workbook_parser_has_xml_protection_at_runtime() -> None:
    dependencies = tomllib.loads(Path("pyproject.toml").read_text())["project"]["dependencies"]
    assert "defusedxml==0.7.1" in dependencies
    from openpyxl.xml import defusedxml_available

    assert defusedxml_available()


def test_unsafe_or_oversize_files_are_refused() -> None:
    for payload in (b"time,kW\n" + b"2026-11-01 12:00,4000\n" * 100001, b"\xff", b"time,kW\n\0"):
        with pytest.raises(FileRefused):
            read_file(payload, "csv")
    for count, member in (
        (101, b"abc"),
        (1, b"x" * 1000000),
        (1, b'<!DOCTYPE x [<!ENTITY y "unsafe">]><x>&y;</x>'),
    ):
        data = BytesIO()
        with ZipFile(data, "w", compression=ZIP_DEFLATED) as book:
            for i in range(count):
                book.writestr(f"sheet{i}.xml", member)
        with pytest.raises(FileRefused):
            read_file(data.getvalue(), "xlsx")


def _rewritten(member: str, change: Callable[[bytes], bytes]) -> bytes:
    book = Workbook()
    book.worksheets[0].append(("time", "kW"))
    for hour in range(24):
        book.worksheets[0].append((datetime(2026, 9, 1, hour), hour * 37))
    plain, crafted = BytesIO(), BytesIO()
    book.save(plain)
    with ZipFile(plain) as source, ZipFile(crafted, "w", ZIP_DEFLATED) as target:
        for name in source.namelist():
            body = source.read(name)
            target.writestr(name, change(body) if name == member else body)
    return crafted.getvalue()


@pytest.mark.parametrize("prefix", ["", "x:"])
def test_a_small_workbook_of_countless_cell_styles_is_refused_unread(prefix: str) -> None:
    def styled(count: int) -> bytes:
        styles = b"".join(b'<%sxf numFmtId="%d"/>' % (prefix.encode(), i) for i in range(count))
        return _rewritten(
            "xl/styles.xml", lambda body: body.replace(b"</cellXfs>", styles + b"</cellXfs>")
        )

    with pytest.raises(FileRefused, match="file_limits"):
        read_file(styled(MAX_XLSX_CELL_STYLES), "xlsx")
    if not prefix:
        assert len(read_file(styled(1000), "xlsx").rows) == 24


def test_a_damaged_workbook_is_refused_at_once() -> None:
    data = bytearray(_rewritten("", bytes))
    with ZipFile(BytesIO(data)) as archive:
        entry = archive.getinfo("xl/worksheets/sheet1.xml")
    name, extra = unpack_from("<HH", data, entry.header_offset + 26)
    middle = entry.header_offset + 30 + name + extra + entry.compress_size // 2
    data[middle : middle + 64] = b"\xff" * 64
    with pytest.raises(FileRefused, match="unreadable_file"):
        read_file(bytes(data), "xlsx")
