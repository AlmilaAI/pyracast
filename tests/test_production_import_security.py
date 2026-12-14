import tomllib
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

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
    from pyracast.plants.production_import_reader import FileRefused, read_file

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
