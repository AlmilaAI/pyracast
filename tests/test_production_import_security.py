import hashlib
import io
import json
import os
import resource
import runpy
import signal
import subprocess
import sys
import tomllib
from collections.abc import Callable
from datetime import datetime
from io import BytesIO
from pathlib import Path
from struct import unpack_from
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook

from pyracast.background import child as child_process
from pyracast.plants import production_import_reader as reader
from pyracast.plants import production_import_workbook as workbook_child
from pyracast.plants.models import ProductionImportJob
from pyracast.plants.production_import_reader import (
    MAX_XLSX_CELL_STYLES,
    FileRefused,
    WorkbookReaderLostError,
    read_file,
)
from pyracast.plants.production_import_runtime import deliver_production_import
from tests.support.gateway_routes import middleware, routed_router
from tests.support.production_files import Screen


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


def _padded_workbook(
    member: str,
    change: Callable[[bytes], bytes],
    *,
    extra_member: tuple[str, bytes] | None = None,
) -> bytes:
    book = Workbook()
    book.worksheets[0].append(("time", "kW"))
    for hour in range(24):
        book.worksheets[0].append((datetime(2026, 9, 1, hour), hour * 37))
    plain, built = BytesIO(), BytesIO()
    book.save(plain)
    with ZipFile(plain) as source, ZipFile(built, "w", ZIP_DEFLATED) as target:
        for name in source.namelist():
            body = source.read(name)
            target.writestr(name, change(body) if name == member else body)
        if extra_member is not None:
            target.writestr(*extra_member)
    return built.getvalue()


def _noise(seed: int) -> bytes:
    return hashlib.shake_256(str(seed).encode()).hexdigest(400_000).encode()


def _large_font_table_workbook() -> bytes:
    return _padded_workbook(
        "xl/styles.xml",
        lambda body: (
            body.replace(b"</fonts>", b"<font/>" * 3_000_000 + b"</fonts>")
            + b"<!--"
            + _noise(1)
            + b"-->"
        ),
    )


def _large_defined_names_workbook() -> bytes:
    names = b"".join(
        f'<definedName name="n{i}">Sheet!$A$1</definedName>'.encode() for i in range(700_000)
    )
    return _padded_workbook(
        "xl/workbook.xml",
        lambda body: body.replace(
            b"</sheets>",
            b"</sheets><definedNames>" + names + b"</definedNames><!--" + _noise(2) + b"-->",
        ),
    )


def _large_shared_strings_workbook() -> bytes:
    sst = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + b"<si><t>a</t></si>" * 3_500_000
        + b"</sst><!--"
        + _noise(3)
        + b"-->"
    )
    book = Workbook()
    book.worksheets[0].append(("time", "kW"))
    for hour in range(24):
        book.worksheets[0].append((datetime(2026, 9, 1, hour), hour * 37))
    plain, built = BytesIO(), BytesIO()
    book.save(plain)
    with ZipFile(plain) as source, ZipFile(built, "w", ZIP_DEFLATED) as target:
        for name in source.namelist():
            body = source.read(name)
            if name == "[Content_Types].xml":
                body = body.replace(
                    b"</Types>",
                    b'<Override PartName="/xl/sharedStrings.xml" '
                    b'ContentType="application/vnd.openxmlformats-officedocument.'
                    b'spreadsheetml.sharedStrings+xml"/></Types>',
                )
            elif name == "xl/_rels/workbook.xml.rels":
                body = body.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rId99" '
                    b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
                    b'sharedStrings" Target="sharedStrings.xml"/></Relationships>',
                )
            target.writestr(name, body)
        target.writestr("xl/sharedStrings.xml", sst)
    return built.getvalue()


@pytest.mark.parametrize(
    "builder",
    [
        _large_font_table_workbook,
        _large_defined_names_workbook,
        _large_shared_strings_workbook,
    ],
    ids=["fonts", "defined-names", "shared-strings"],
)
def test_a_workbook_exceeding_memory_limits_is_refused(builder: Callable[[], bytes]) -> None:
    data = builder()
    assert len(data) < 7 * 1024 * 1024
    with pytest.raises(FileRefused, match="file_limits"):
        read_file(data, "xlsx")


@pytest.mark.django_db(transaction=True)
def test_a_workbook_over_memory_limits_is_refused_on_first_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    data = _large_font_table_workbook()
    answer = screen.client.post(screen.root, {"file": SimpleUploadedFile("meter.xlsx", data)})
    assert answer.status_code == 201
    job_id = answer.json()["id"]
    deliver_production_import(job_id, admit_background=lambda *_: True, mark_served=lambda *_: None)
    job = ProductionImportJob.objects.get(pk=job_id)
    assert (job.status, job.failures, job.review) == (
        "refused",
        0,
        {"refusal_code": "file_limits"},
    )


def test_workbook_reader_process_handles_limits_and_unexpected_exits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def run_timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd="reader", timeout=1.0)

    monkeypatch.setattr(reader, "run_child", run_timeout)
    with pytest.raises(FileRefused, match="file_limits"):
        read_file(b"PK", "xlsx")

    def run_os_error(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise OSError("spawn failed")

    monkeypatch.setattr(reader, "run_child", run_os_error)
    with pytest.raises(WorkbookReaderLostError):
        read_file(b"PK", "xlsx")

    for status in (child_process.LIMIT_EXIT, -signal.SIGXCPU):
        monkeypatch.setattr(
            reader,
            "run_child",
            lambda *_a, _s=status, **_k: subprocess.CompletedProcess(
                args=(), returncode=_s, stdout=b""
            ),
        )
        with pytest.raises(FileRefused, match="file_limits"):
            read_file(b"PK", "xlsx")

    monkeypatch.setattr(
        reader,
        "run_child",
        lambda *_a, **_k: subprocess.CompletedProcess(
            args=(), returncode=-signal.SIGKILL, stdout=b""
        ),
    )
    with pytest.raises(WorkbookReaderLostError):
        read_file(b"PK", "xlsx")

    score_file = tmp_path / "oom_score_adj"
    score_file.write_text("0\n")
    child_process._raise_oom_score(500, score_file)
    assert score_file.read_text().strip() == "500"
    child_process._raise_oom_score(200, score_file)
    assert score_file.read_text().strip() == "500"
    child_process._raise_oom_score(500, tmp_path / "missing")


def test_workbook_child_module_applies_limits_and_streams_rows(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    book = Workbook()
    visible = book.worksheets[0]
    visible.title = "Meter"
    visible.append(["Time", "kW", "Note"])
    visible.append([datetime(2026, 10, 25, 2, 0, 0, 500_000), 10.5, " "])
    visible["A2"].number_format = 'yyyy-mm-dd hh:mm" (UTC+02:00)"'
    visible.append([datetime(2026, 10, 25, 3, 0, 3), 12, None])
    visible.append([None, None, None])
    visible.append([datetime(2026, 10, 25, 4, 0), 20, "ok"])
    hidden = book.create_sheet("Hidden")
    hidden.sheet_state = "hidden"
    hidden.append(["Time", "kW"])
    blank = book.create_sheet("Blank")
    blank.append([None])
    payload = BytesIO()
    book.save(payload)
    workbook_bytes = payload.getvalue()

    limits: dict[int, tuple[int, int]] = {}
    niceness: list[int] = []
    oom_scores: list[int] = []
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limit: limits.update({kind: limit}))
    monkeypatch.setattr(os, "nice", niceness.append)
    monkeypatch.setattr(child_process, "_raise_oom_score", oom_scores.append)
    monkeypatch.setattr(workbook_child, "_FLUSH_ROWS", 2)
    monkeypatch.setattr(sys, "argv", ["workbook", "10", "10", "512"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(BytesIO(workbook_bytes)))

    workbook_child.main()

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert set(limits) == {resource.RLIMIT_AS, resource.RLIMIT_CPU, resource.RLIMIT_CORE}
    assert niceness == [19]
    assert oom_scores == [workbook_child.WORKBOOK_OOM_SCORE_ADJ]
    assert lines[0] == ["s", "Meter"]
    rows = [row for tag, chunk in lines if tag == "r" for row in chunk]
    assert rows[1] == [2, ["2026-10-25 02:00:00+02:00", 10.5]]
    assert rows[2] == [3, ["2026-10-25 03:00:03", 12]]
    assert rows[3] == [5, ["2026-10-25 04:00:00", 20, "ok"]]
    assert ["s", "Hidden"] not in lines
    assert ["s", "Blank"] in lines

    from types import SimpleNamespace

    assert workbook_child._row_cells(
        [SimpleNamespace(value=float("nan"), number_format="General")], 10, 512
    ) == ["nan"]

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(BytesIO(workbook_bytes)))
    assert workbook_child.__file__ is not None
    runpy.run_path(workbook_child.__file__, run_name="__main__")
    assert json.loads(capsys.readouterr().out.splitlines()[0]) == ["s", "Meter"]

    # Refused archive paths and error branches in main().
    out = io.StringIO()
    with pytest.raises(workbook_child._RefusedError, match="file_limits"):
        workbook_child.stream_workbook(
            workbook_bytes, max_rows=2, max_columns=10, max_cell_chars=512, out=out
        )
    with pytest.raises(workbook_child._RefusedError, match="file_limits"):
        workbook_child.stream_workbook(
            workbook_bytes, max_rows=10, max_columns=2, max_cell_chars=512, out=out
        )
    with pytest.raises(workbook_child._RefusedError, match="file_limits"):
        workbook_child.stream_workbook(
            workbook_bytes, max_rows=10, max_columns=10, max_cell_chars=3, out=out
        )
    with monkeypatch.context() as narrow:
        narrow.setattr(workbook_child, "MAX_XLSX_UNCOMPRESSED_BYTES", 10)
        with pytest.raises(workbook_child._RefusedError, match="file_limits"):
            workbook_child._check_archive(workbook_bytes)
    duplicate = BytesIO()
    with ZipFile(duplicate, "w", ZIP_DEFLATED) as archive:
        archive.writestr("a.xml", b"<a/>")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("a.xml", b"<b/>")
    with pytest.raises(workbook_child._RefusedError, match="file_limits"):
        workbook_child._check_archive(duplicate.getvalue())

    doctype = BytesIO()
    with ZipFile(doctype, "w", ZIP_DEFLATED) as archive:
        archive.writestr("a.xml", b'<!DOCTYPE x [<!ENTITY y "z">]><x/>')
    with pytest.raises(workbook_child._RefusedError, match="file_limits"):
        workbook_child._check_archive(doctype.getvalue())

    styled_too_many = _rewritten(
        "xl/styles.xml",
        lambda body: (
            body.replace(
                b"</cellXfs>", b'<xf numFmtId="0"/>' * (MAX_XLSX_CELL_STYLES + 1) + b"</cellXfs>"
            )
            + b"<!--"
            + _noise(4)[:40_000]
            + b"-->"
        ),
    )
    with pytest.raises(workbook_child._RefusedError, match="file_limits"):
        workbook_child._check_archive(styled_too_many)

    assert read_file(b"Time,,kW\n2026-05-01 11:00,,10\n", "csv").columns == ("Time", "kW")

    # Unreadable input, refused archive, and MemoryError map to their own exit signals.
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(BytesIO(b"not a zip")))
    workbook_child.main(["10", "10", "512"])
    assert json.loads(capsys.readouterr().out) == ["e", "unreadable_file"]

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(BytesIO(duplicate.getvalue())))
    workbook_child.main(["10", "10", "512"])
    assert json.loads(capsys.readouterr().out) == ["e", "file_limits"]

    exits: list[int] = []

    def fail_memory(*_args: object, **_kwargs: object) -> None:
        raise MemoryError

    monkeypatch.setattr(workbook_child, "stream_workbook", fail_memory)
    monkeypatch.setattr(os, "_exit", exits.append)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(BytesIO(b"")))
    workbook_child.main(["10", "10", "512"])
    assert exits == [child_process.LIMIT_EXIT]


def test_energy_unit_header_matching_is_linear_on_long_whitespace() -> None:
    import time

    from pyracast.plants.production_import_analysis import _ENERGY_UNIT, _unit

    for header, expected in (
        ("Production (kWh)", "kWh"),
        ("Üretim (MWh)", "MWh"),
        ("kW/h", "kWh"),
        ("kW\u00b7h", "kWh"),
        ("kW-h", "kWh"),
        ("kW.h", "kWh"),
        ("kW*h", "kWh"),
        ("kW h", "kWh"),
        ("MW / h", "MWh"),
        ("kW saat", "kWh"),
        ("MW   saat", "MWh"),
        ("Power (kW)", "kW"),
        ("Power (MW)", "MW"),
        ("kW//h", "kW"),
        ("akWh", ""),
        ("kWha", ""),
        ("", ""),
    ):
        assert _unit(header) == expected, header

    for rejected in ("kW", "MW", "akWh", "kWha", "kW//h", ""):
        assert _ENERGY_UNIT.search(rejected) is None, rejected

    adversarial = "kW" + (" " * 50_000) + "x"
    started = time.perf_counter()
    assert _unit(adversarial) == "kW"
    assert time.perf_counter() - started < 2.0
