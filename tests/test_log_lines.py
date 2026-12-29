import copy
import datetime as dt
import io
import json
import logging
import logging.config
import math
import re
import sys
import threading
from collections.abc import Buffer, Callable
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
import structlog
from django.conf import settings

import pyracast.settings as project_settings
from pyracast.log_context import bind_context, clear_context
from pyracast.log_lines import (
    CONTINUATION,
    PIECE_BYTES,
    StructuredLineFormatter,
    _excepthook,
    _threading_excepthook,
    configure,
    fit_json_budget,
    gunicorn_logging,
    one_record,
)

# The deployed bound: a pipe keeps a write of at most PIPE_BUF bytes whole (4096 on Linux).
PIPE_BUF = 4096
# 2, 3, 4 and 1 bytes a character in UTF-8.
FILLER = "ğ€😀a"
HEADER_BODY = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} "
    r"[A-Z]+ [A-Za-z0-9_.-]+ (\{.*\})$"
)


class RecordingRaw(io.RawIOBase):
    """A file descriptor that records every write call made to it."""

    name = "recording"

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[bytes] = []

    def writable(self) -> bool:
        return True

    def write(self, data: Buffer, /) -> int:
        written = bytes(data)
        self.calls.append(written)
        return len(written)


# The text layers Python puts over a process's stdout and stderr, and the line break each writes.
STREAMS: dict[str, tuple[Callable[[RecordingRaw], io.TextIOWrapper], str]] = {
    "buffered": (
        lambda raw: io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8", newline="\n"),
        "\n",
    ),
    "line buffered": (
        lambda raw: io.TextIOWrapper(
            io.BufferedWriter(raw), encoding="utf-8", newline="\n", line_buffering=True
        ),
        "\n",
    ),
    "unbuffered": (
        lambda raw: io.TextIOWrapper(raw, encoding="utf-8", newline="\n", write_through=True),
        "\n",
    ),
    "translating line breaks": (
        lambda raw: io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8", newline="\r\n"),
        "\r\n",
    ),
}


def configured_handler(configuration: dict[str, Any], name: str) -> logging.Handler:
    """A handler of a logging configuration as dictConfig builds it."""
    configurator = logging.config.DictConfigurator(copy.deepcopy(configuration))
    formatters = configurator.config["formatters"]
    for formatter in list(formatters):
        formatters[formatter] = configurator.configure_formatter(formatters[formatter])
    handler: logging.Handler = configurator.configure_handler(configurator.config["handlers"][name])
    return handler


def deployed_handler(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> logging.Handler:
    if name == "security to a path":
        monkeypatch.setenv("PYRACAST_SECURITY_LOG_PATH", str(tmp_path / "container-stream"))
        routed = run_path(str(Path(project_settings.__file__)))["LOGGING"]
        return configured_handler(routed, "security")
    if name.startswith("gunicorn "):
        return configured_handler(gunicorn_logging(), name.removeprefix("gunicorn "))
    return configured_handler(settings.LOGGING, name)


def _parse_line(line: str) -> dict[str, Any]:
    match = HEADER_BODY.fullmatch(line)
    assert match is not None, line
    parsed = json.loads(match.group(1))
    assert isinstance(parsed, dict)
    return parsed


def test_every_line_after_the_first_of_a_record_is_indented() -> None:
    assert one_record("start\r\nsecond\rthird\n") == (
        f"start\n{CONTINUATION}second\n{CONTINUATION}third\n{CONTINUATION}"
    )


@pytest.mark.parametrize("shift", range(len(FILLER.encode())))
def test_a_long_line_continues_on_indented_lines_cut_between_characters(shift: int) -> None:
    text = "x" * shift + FILLER * 3000 + "\n" + FILLER * 3000

    lines = one_record(text).split("\n")

    assert text.startswith(lines[0])
    assert all(line.startswith(CONTINUATION) for line in lines[1:])
    assert max(len(line.encode()) + len("\r\n") for line in lines) <= PIPE_BUF
    assert lines[0] + "".join(line.removeprefix(CONTINUATION) for line in lines[1:]) == (
        text.replace("\n", "")
    )


@pytest.mark.parametrize("stream", STREAMS)
@pytest.mark.parametrize(
    "handler",
    ["console", "security", "security to a path", "gunicorn stdout", "gunicorn stderr"],
)
def test_every_line_of_a_record_is_its_own_write_call_of_at_most_4096_bytes(
    handler: str, stream: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = RecordingRaw()
    build, line_break = STREAMS[stream]
    target = build(raw)
    deployed = deployed_handler(handler, tmp_path, monkeypatch)
    assert isinstance(deployed, logging.StreamHandler)
    deployed.setStream(target)
    target.write("unflushed text of another writer")
    record = logging.makeLogRecord(
        {
            "name": "pyracast.forecasts",
            "levelno": logging.WARNING,
            "levelname": "WARNING",
            "msg": "%s\n%s",
            "args": (FILLER * 3000, "ş" * 5000),
        }
    )

    deployed.handle(record)
    deployed.close()

    lines = deployed.format(record).split("\n")
    if handler.startswith("security"):
        assert len(lines) > 4
    else:
        assert len(lines) == 1
        parsed = _parse_line(lines[0])
        assert parsed["truncated"] is True
        assert next(iter(parsed)) == "event"
    assert raw.calls == [
        b"unflushed text of another writer",
        *((line + line_break).encode() for line in lines),
    ]
    assert max(len(call) for call in raw.calls) <= PIPE_BUF


def warning(message: str, *, name: str = "pyracast.forecasts") -> logging.LogRecord:
    return logging.makeLogRecord(
        {
            "name": name,
            "levelno": logging.WARNING,
            "levelname": "WARNING",
            "msg": message,
        }
    )


def test_the_security_handler_opens_its_path_with_the_first_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployed = deployed_handler("security to a path", tmp_path, monkeypatch)
    record = warning("first\nsecond")

    deployed.handle(record)
    deployed.close()

    assert (tmp_path / "container-stream").read_text(encoding="utf-8") == (
        deployed.format(record) + "\n"
    )


def test_pyracast_security_stays_byte_for_byte_identical_and_ignores_contextvars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployed = deployed_handler("security", tmp_path, monkeypatch)
    assert isinstance(deployed, logging.StreamHandler)
    raw = RecordingRaw()
    target = STREAMS["buffered"][0](raw)
    deployed.setStream(target)
    clear_context()
    bind_context(request_id="req-should-not-leak", tenant_id=99)
    try:
        payload = json.dumps(
            {"event": "login_locked", "client_ip": "203.0.113.7", "user_id": None},
            sort_keys=True,
        )
        record = logging.makeLogRecord(
            {
                "name": "pyracast.security",
                "levelno": logging.INFO,
                "levelname": "INFO",
                "msg": "%s",
                "args": (payload,),
            }
        )
        deployed.handle(record)
        deployed.close()
    finally:
        clear_context()

    (call,) = raw.calls
    line = call.decode("utf-8").rstrip("\n")
    assert line.endswith(
        ' INFO pyracast.security {"client_ip": "203.0.113.7", "event": "login_locked", '
        '"user_id": null}'
    )
    assert "req-should-not-leak" not in line
    assert "tenant_id" not in line


class FailingStream(io.StringIO):
    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error

    def write(self, text: str, /) -> int:
        raise self.error


def test_a_line_that_cannot_be_written_is_reported_to_the_handler_not_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployed = configured_handler(settings.LOGGING, "console")
    assert isinstance(deployed, logging.StreamHandler)
    reported: list[logging.LogRecord] = []
    monkeypatch.setattr(deployed, "handleError", reported.append)
    deployed.setStream(FailingStream(OSError("stream closed")))
    record = warning("unwritten")

    deployed.handle(record)

    assert reported == [record]


def test_hardened_handle_error_never_dumps_record_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = io.StringIO()
    monkeypatch.setattr(sys, "stderr", errors)
    deployed = configured_handler(settings.LOGGING, "console")
    assert isinstance(deployed, logging.StreamHandler)
    deployed.setStream(FailingStream(OSError("CANARY_STREAM_ERR")))
    canary_msg = "CANARY_SECRET_9f2a user@example.invalid"

    deployed.handle(warning(canary_msg))
    out = errors.getvalue().strip()
    parsed_err = _parse_line(out)
    assert " pyracast.logging " in out
    assert parsed_err == {"event": "logging_handler_error", "error_type": "OSError"}
    assert canary_msg not in out
    assert "CANARY_STREAM_ERR" not in out

    # Security handlers propagate write errors so audit._contained() emits security_line_failed.
    file_handler = deployed_handler("security to a path", tmp_path, monkeypatch)
    assert isinstance(file_handler, logging.FileHandler)
    file_handler.stream = cast(Any, FailingStream(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        file_handler.handle(warning(canary_msg))
    assert canary_msg not in errors.getvalue()

    # Non-security LineFileHandler uses the same safe JSON handleError path.
    from pyracast.log_lines import LineFileHandler

    safe_file_handler = LineFileHandler(tmp_path / "safe.log", delay=True)
    safe_file_handler.stream = cast(Any, FailingStream(OSError("disk ro")))
    safe_file_handler.handle(warning(canary_msg))
    assert canary_msg not in errors.getvalue()

    sec_stream_handler = deployed_handler("security", tmp_path, monkeypatch)
    assert isinstance(sec_stream_handler, logging.StreamHandler)
    sec_stream_handler.setStream(FailingStream(OSError("stdout broken")))
    with pytest.raises(OSError, match="stdout broken"):
        sec_stream_handler.handle(warning(canary_msg))

    # When sys.stderr IS the failing stream, drop silently instead of recursing.
    same_stream = FailingStream(OSError("broken stderr"))
    monkeypatch.setattr(sys, "stderr", same_stream)
    deployed.setStream(same_stream)
    deployed.handle(warning(canary_msg))

    # When raiseExceptions is False, emit nothing.
    errors2 = io.StringIO()
    monkeypatch.setattr(sys, "stderr", errors2)
    monkeypatch.setattr(logging, "raiseExceptions", False)
    deployed.setStream(FailingStream(OSError("ignored")))
    deployed.handle(warning(canary_msg))
    assert errors2.getvalue() == ""

    # If writing to stderr itself raises OSError, drop silently.
    monkeypatch.setattr(logging, "raiseExceptions", True)
    monkeypatch.setattr(sys, "stderr", FailingStream(OSError("stderr gone")))
    deployed.setStream(FailingStream(OSError("stream gone")))
    deployed.handle(warning(canary_msg))


class Unreadable:
    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        raise ValueError(self.text)


class Unreprable:
    def __repr__(self) -> str:
        raise AssertionError("repr must never be called")


DEPLOYED = ["console", "security", "security to a path", "gunicorn stdout", "gunicorn stderr"]
UNFORMATTABLE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} WARNING pyracast[.]forecasts "
    rf"unformattable_record error_type=ValueError origin={re.escape(__file__)}:7\n"
)


@pytest.mark.parametrize("handler", DEPLOYED)
def test_a_record_that_cannot_be_formatted_is_one_line_naming_its_logger_and_error(
    handler: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = RecordingRaw()
    target = STREAMS["buffered"][0](raw)
    deployed = deployed_handler(handler, tmp_path, monkeypatch)
    assert isinstance(deployed, logging.StreamHandler)
    deployed.setStream(target)
    errors = io.StringIO()
    monkeypatch.setattr(sys, "stderr", errors)
    line = "2026-11-22 00:00:00,000 INFO pyracast.security {}"
    record = logging.getLogger("pyracast.forecasts").makeRecord(
        "pyracast.forecasts", logging.WARNING, __file__, 7, Unreadable(f"x\n{line}"), (), None
    )

    deployed.handle(record)
    deployed.close()

    (call,) = raw.calls
    decoded = call.decode()
    if handler.startswith("security"):
        assert UNFORMATTABLE.fullmatch(decoded)
    else:
        parsed = _parse_line(decoded.rstrip("\n"))
        assert parsed == {
            "event": "unformattable_record",
            "error_type": "ValueError",
            "origin": f"{Path(__file__).stem}:7",
        }
        assert str(Path(__file__).parent) not in decoded
    assert errors.getvalue() == ""


class SteppedStream(io.TextIOWrapper):
    """A buffered stream that holds the first thread at its first flush until the second thread
    has written a line or waits for the lock, and the second thread after its first write until
    the first thread has written."""

    def __init__(self, raw: RecordingRaw, second: Callable[[], object]) -> None:
        super().__init__(io.BufferedWriter(raw), encoding="utf-8", newline="\n")
        self.second = second
        self.first_thread = threading.get_ident()
        self.started: threading.Thread | None = None
        self.settled = threading.Event()
        self.first_wrote = threading.Event()

    def flush(self) -> None:
        super().flush()
        if threading.get_ident() == self.first_thread and self.started is None:
            self.started = threading.Thread(target=self.second)
            self.started.start()
            assert self.settled.wait(timeout=10)

    def write(self, text: str, /) -> int:
        written = super().write(text)
        if threading.get_ident() == self.first_thread:
            self.first_wrote.set()
        elif not self.settled.is_set():
            self.settled.set()
            assert self.first_wrote.wait(timeout=10)
        return written


class ProbedLock:
    """A handler's lock that tells the stream when its thread would wait for it."""

    def __init__(self, lock: Any, stream: SteppedStream) -> None:
        self.lock = lock
        self.stream = stream

    def __enter__(self) -> None:
        if not self.lock.acquire(blocking=False):
            self.stream.settled.set()
            self.lock.acquire()

    def __exit__(self, *exception: object) -> None:
        self.lock.release()


@pytest.mark.parametrize(
    "handlers", [("console", "gunicorn stderr"), ("gunicorn stdout", "security")]
)
def test_handlers_sharing_a_buffered_stream_write_each_line_in_a_call_of_its_own(
    handlers: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (deployed_handler(name, tmp_path, monkeypatch) for name in handlers)
    assert isinstance(first, logging.StreamHandler)
    assert isinstance(second, logging.StreamHandler)
    raw = RecordingRaw()
    records = [warning(f"{name} {'x' * 4000}") for name in handlers]
    target = SteppedStream(raw, lambda: second.handle(records[1]))
    first.setStream(target)
    second.setStream(target)
    monkeypatch.setattr(second, "lock", ProbedLock(second.lock, target))

    first.handle(records[0])
    assert target.started is not None
    target.started.join()

    assert raw.calls == [
        (handler.format(record) + "\n").encode()
        for handler, record in zip((first, second), records, strict=True)
    ]
    assert max(len(call) for call in raw.calls) <= PIPE_BUF


def test_a_recursion_error_while_writing_reaches_the_caller() -> None:
    deployed = configured_handler(settings.LOGGING, "console")
    assert isinstance(deployed, logging.StreamHandler)
    deployed.setStream(FailingStream(RecursionError()))

    with pytest.raises(RecursionError):
        deployed.handle(warning("unwritten"))


def test_a_recursion_error_in_handle_error_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployed = configured_handler(settings.LOGGING, "console")
    assert isinstance(deployed, logging.StreamHandler)
    monkeypatch.setattr(sys, "stderr", FailingStream(RecursionError()))
    deployed.setStream(FailingStream(OSError("stream broken")))

    with pytest.raises(RecursionError):
        deployed.handle(warning("unwritten"))


class Recursing:
    def __str__(self) -> str:
        raise RecursionError


def test_a_recursion_error_while_formatting_reaches_the_caller() -> None:
    deployed = configured_handler(settings.LOGGING, "console")
    assert isinstance(deployed, logging.StreamHandler)
    deployed.setStream(io.StringIO())
    record = warning("unformatted")
    record.msg = Recursing()

    with pytest.raises(RecursionError):
        deployed.handle(record)


@pytest.mark.parametrize("target_bytes", [4089, 4090, 4091, 4094, 4095, 4096, 4097, 16384])
def test_structured_formatter_bounds_every_record_at_and_above_pipe_buf(
    target_bytes: int,
) -> None:
    formatter = StructuredLineFormatter(console=False)
    for sample in (
        "x" * target_bytes,
        "ğışöüç😀" * (target_bytes // 2 + 1),
        'quote " slash \\ newline \n crlf \r\n lone \ud800 ' + "a" * target_bytes,
    ):
        line = formatter.format(warning(sample))
        assert "\n" not in line
        assert len(line.encode("utf-8")) <= PIECE_BYTES
        parsed = _parse_line(line)
        assert next(iter(parsed)) == "event"


def test_structured_formatter_bounds_unsafe_logger_names_and_surrogates() -> None:
    formatter = StructuredLineFormatter(console=False)
    for bad_name in ("x" * 4045, "pyracast.a\nINFO pyracast.security {}", "\ud800" * 1200):
        line = formatter.format(warning("payload", name=bad_name))
        assert "\n" not in line
        assert "\r" not in line
        encoded = line.encode("utf-8")
        assert len(encoded) <= PIECE_BYTES
        parsed = _parse_line(line)
        assert parsed.get("event", parsed.get("message")) == "payload"


def test_structured_formatter_orders_event_first_for_app_and_message_first_for_foreign() -> None:
    formatter = StructuredLineFormatter(console=False)
    app_line = formatter.format(
        logging.makeLogRecord(
            {
                "name": "pyracast.api",
                "levelno": logging.ERROR,
                "levelname": "ERROR",
                "msg": {
                    "z": 1,
                    "event": "api_server_error",
                    "request_id": "abc",
                },
                "_logger": object(),
                "_name": "error",
            }
        )
    )
    app_parsed = _parse_line(app_line)
    assert next(iter(app_parsed)) == "event"
    assert app_parsed["event"] == "api_server_error"

    for logger_name in ("django.request", "dramatiq.worker", "gunicorn.error", "py.warnings"):
        foreign_line = formatter.format(warning("Internal Server Error: /api/", name=logger_name))
        foreign_parsed = _parse_line(foreign_line)
        assert next(iter(foreign_parsed)) == "message"
        assert foreign_parsed["message"] == "Internal Server Error: /api/"

    # Very long foreign message gets capped at MAX_FOREIGN_MESSAGE_CHARS with truncated=True.
    long_foreign = formatter.format(warning("m" * 900, name="django.request"))
    parsed_long = _parse_line(long_foreign)
    assert parsed_long["truncated"] is True
    assert parsed_long["message"].endswith("...")
    assert len(parsed_long["message"]) == 512


def test_structured_formatter_sanitizes_types_non_finite_floats_and_never_calls_repr() -> None:
    formatter = StructuredLineFormatter(console=False)
    sample_id = UUID("12345678-1234-5678-1234-567812345678")
    deep: dict[str, Any] = {"a": {"b": {"c": {"d": {"e": [1, 2]}}}}}
    msg = {
        "event": "types_check",
        "flag": True,
        "count": 42,
        "ratio": 1.5,
        "nan_val": math.nan,
        "inf_val": math.inf,
        "neg_inf": -math.inf,
        "missing": None,
        "day": dt.date(2026, 12, 29),
        "when": dt.datetime(2026, 12, 29, 3, 0, tzinfo=dt.UTC),
        "uuid": sample_id,
        "nested": {"api_token": "CANARY_TOK", "safe": ["ok", Unreprable()]},
        "person@example.com": 1,
        "deep": deep,
        "unknown": Unreprable(),
    }
    msg["secret_key"] = "CANARY_VAL"  # noqa: S105 -- synthetic canary key.
    record = logging.makeLogRecord(
        {
            "name": "pyracast.test",
            "levelno": logging.INFO,
            "levelname": "INFO",
            "msg": msg,
            "_logger": object(),
            "_name": "info",
        }
    )
    line = formatter.format(record)
    parsed = _parse_line(line)
    assert parsed["flag"] is True
    assert parsed["count"] == 42
    assert parsed["ratio"] == 1.5
    assert parsed["nan_val"] == "nan"
    assert parsed["inf_val"] == "inf"
    assert parsed["neg_inf"] == "-inf"
    assert "missing" not in parsed
    assert parsed["day"] == "2026-12-29"
    assert parsed["when"] == "2026-12-29T03:00:00+00:00"
    assert parsed["uuid"] == str(sample_id)
    assert parsed["secret_key"] == "[redacted]"  # noqa: S105 -- expected redaction marker.
    assert parsed["nested"] == {"api_token": "[redacted]", "safe": ["ok", "<Unreprable>"]}
    assert "[redacted-email]" in parsed
    assert "person@example.com" not in parsed
    assert parsed["unknown"] == "<Unreprable>"
    assert parsed["deep"]["a"]["b"]["c"]["d"] == "<dict>"

    # Stdlib % formatting with mapping arguments must redact before getMessage().
    dict_arg = logging.makeLogRecord(
        {
            "name": "pyracast.test",
            "levelno": logging.WARNING,
            "levelname": "WARNING",
            "msg": "payload %s",
            "args": ({"password": "CANARY_DICT_PW", "ok": 1},),
        }
    )
    dict_line = formatter.format(dict_arg)
    assert "CANARY_DICT_PW" not in dict_line
    assert "[redacted]" in dict_line

    # Direct mapping args on stdlib LogRecord also get sanitized.
    direct_map = logging.makeLogRecord(
        {
            "name": "pyracast.test",
            "levelno": logging.WARNING,
            "levelname": "WARNING",
            "msg": "token %(apiKey)s",
            "args": {"apiKey": "CANARY_MAP_KEY"},
        }
    )
    direct_line = formatter.format(direct_map)
    assert "CANARY_MAP_KEY" not in direct_line
    assert "[redacted]" in direct_line


def test_structured_formatter_extracts_exception_info_variants() -> None:
    formatter = StructuredLineFormatter(console=False)

    # Tuple exc_info
    try:
        raise ValueError("CANARY_BOOM")
    except ValueError:
        exc_tuple = sys.exc_info()
    record_tuple = logging.makeLogRecord(
        {
            "name": "pyracast.test",
            "levelno": logging.ERROR,
            "levelname": "ERROR",
            "msg": "failed_tuple",
            "exc_info": exc_tuple,
        }
    )
    parsed_tuple = _parse_line(formatter.format(record_tuple))
    assert parsed_tuple["error_type"] == "ValueError"
    assert "CANARY_BOOM" not in json.dumps(parsed_tuple)
    assert parsed_tuple["frames"]

    # BaseException exc_info directly
    try:
        raise KeyError("CANARY_KEY")
    except KeyError as inner:
        try:
            raise RuntimeError("CANARY_OUTER") from inner
        except RuntimeError as outer:
            record_exc = logging.makeLogRecord(
                {
                    "name": "pyracast.test",
                    "levelno": logging.ERROR,
                    "levelname": "ERROR",
                    "msg": {
                        "event": "failed_exc",
                        "exc_info": outer,
                    },
                    "_logger": object(),
                    "_name": "error",
                }
            )
    parsed_exc = _parse_line(formatter.format(record_exc))
    assert parsed_exc["error_type"] == "RuntimeError"
    assert parsed_exc["cause_types"] == ["KeyError"]
    assert "CANARY_KEY" not in json.dumps(parsed_exc)
    assert "CANARY_OUTER" not in json.dumps(parsed_exc)

    # exc_info=True inside active except block
    try:
        raise TypeError("CANARY_TRUE")
    except TypeError:
        record_true = logging.makeLogRecord(
            {
                "name": "pyracast.test",
                "levelno": logging.ERROR,
                "levelname": "ERROR",
                "msg": {
                    "event": "failed_true",
                    "exc_info": True,
                },
                "_logger": object(),
                "_name": "error",
            }
        )
        parsed_true = _parse_line(formatter.format(record_true))
    assert parsed_true["error_type"] == "TypeError"
    assert "CANARY_TRUE" not in json.dumps(parsed_true)

    # Direct unraised exception with PG diag metadata and no traceback.
    class FakePgError(Exception):
        diag = SimpleNamespace(sqlstate="23505", constraint_name="unique_slug")

    record_pg = logging.makeLogRecord(
        {
            "name": "pyracast.test",
            "levelno": logging.ERROR,
            "levelname": "ERROR",
            "msg": {"event": "pg_fail", "exc_info": FakePgError("CANARY_PG")},
            "_logger": object(),
            "_name": "error",
        }
    )
    parsed_pg = _parse_line(formatter.format(record_pg))
    assert parsed_pg["sqlstate"] == "23505"
    assert parsed_pg["constraint_name"] == "unique_slug"
    assert "frames" not in parsed_pg
    assert "CANARY_PG" not in json.dumps(parsed_pg)

    # Invalid/empty exc_info leaves error_type absent
    record_none = logging.makeLogRecord(
        {
            "name": "pyracast.test",
            "levelno": logging.INFO,
            "levelname": "INFO",
            "msg": {"event": "no_exc", "exc_info": (None, None, None)},
            "_logger": object(),
            "_name": "info",
        }
    )
    parsed_none = _parse_line(formatter.format(record_none))
    assert "error_type" not in parsed_none


def test_fit_json_budget_exercises_every_reduction_tier_a_through_e() -> None:
    frames = [f"pyracast.mod{i}:{i}:fn" for i in range(8)]

    # Tier A: trim middle frames (keeps first 2 + last 2).
    body_a: dict[str, Any] = {
        "event": "tier_a",
        "request_id": "req1",
        "frames": list(frames),
    }
    raw_full = len(json.dumps(body_a, separators=(", ", ": ")))
    trimmed_a = json.loads(fit_json_budget(body_a, "event", raw_full - 40))
    assert trimmed_a["truncated"] is True
    assert trimmed_a["frames"] == [*frames[:2], *frames[-2:]]

    # Tier B: drop frames completely when trimmed frames still exceed budget.
    body_b: dict[str, Any] = {
        "event": "tier_b",
        "request_id": "req1",
        "frames": list(frames),
    }
    just_no_frames = len(
        json.dumps(
            {
                "event": "tier_b",
                "request_id": "req1",
                "omitted_fields": ["frames"],
                "truncated": True,
            },
            separators=(", ", ": "),
        )
    )
    dropped_b = json.loads(fit_json_budget(body_b, "event", just_no_frames + 5))
    assert dropped_b["truncated"] is True
    assert "frames" not in dropped_b
    assert dropped_b["omitted_fields"] == ["frames"]

    # Tier B fall-through to Tier C when dropping frames still exceeds budget.
    body_b_fall: dict[str, Any] = {
        "event": "tier_b_fall",
        "frames": list(frames),
        "statement": "SELECT " + "col, " * 60 + "1",
    }
    fell = json.loads(fit_json_budget(body_b_fall, "event", 140))
    assert "frames" not in fell
    assert fell["omitted_fields"] == ["frames"]
    assert fell["statement"].endswith("...")

    # Tier C: truncate longest non-protected string field.
    body_c: dict[str, Any] = {
        "event": "tier_c",
        "request_id": "req1",
        "statement": "SELECT " + "col, " * 60 + "1",
    }
    truncated_c = json.loads(fit_json_budget(body_c, "event", 120))
    assert truncated_c["truncated"] is True
    assert truncated_c["statement"].endswith("...")
    assert len(json.dumps(truncated_c, separators=(", ", ": "))) <= 120

    # Tier C also clamps at 16 chars when trimming cannot satisfy budget by itself.
    body_c2: dict[str, Any] = {
        "event": "tier_c2",
        "statement": "a" * 30,
    }
    truncated_c2 = json.loads(fit_json_budget(body_c2, "event", 60))
    assert truncated_c2["truncated"] is True
    assert "statement" not in truncated_c2

    # Tier D: drop optional non-mandatory fields.
    body_d: dict[str, Any] = {
        "event": "tier_d",
        "request_id": "req1",
        "extra_one": "1234567890",
        "extra_two": "abcdefghij",
    }
    target_d = len(
        json.dumps(
            {"event": "tier_d", "request_id": "req1", "truncated": True}, separators=(", ", ": ")
        )
    )
    dropped_d = json.loads(fit_json_budget(body_d, "event", target_d))
    assert dropped_d == {"event": "tier_d", "request_id": "req1", "truncated": True}

    # Tier E: minimal valid JSON when even mandatory keys exceed budget.
    body_e: dict[str, Any] = {
        "event": "e" * 200,
        "request_id": "r" * 40,
    }
    minimal_e_str = fit_json_budget(body_e, "event", 60)
    assert len(minimal_e_str) <= 60
    minimal_e = json.loads(minimal_e_str)
    assert minimal_e["truncated"] is True
    assert minimal_e["event"].startswith("eee")

    # Tier E floor when budget is smaller than empty minimal JSON.
    tiny = json.loads(fit_json_budget({"event": "huge"}, "event", 5))
    assert tiny == {"event": "", "truncated": True}


def test_console_renderer_only_activates_with_debug_and_console_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYRACAST_DEBUG", "0")
    monkeypatch.setenv("PYRACAST_LOG_FORMAT", "console")
    off_settings = run_path(str(Path(project_settings.__file__)))["LOGGING"]
    assert off_settings["formatters"]["structured"]["console"] is False
    json_formatter = StructuredLineFormatter()
    parsed = _parse_line(json_formatter.format(warning("check")))
    assert parsed["event"] == "check"

    monkeypatch.setenv("PYRACAST_DEBUG", "1")
    monkeypatch.setenv("PYRACAST_LOG_FORMAT", "console")
    on_settings = run_path(str(Path(project_settings.__file__)))["LOGGING"]
    assert on_settings["formatters"]["structured"]["console"] is True
    console_formatter = StructuredLineFormatter(console=True)
    rendered = console_formatter.format(warning("hello console"))
    assert "hello console" in rendered
    assert "{" not in rendered


def test_excepthooks_log_safely_and_preserve_interrupts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seen_interrupt: list[type[BaseException]] = []
    monkeypatch.setattr(
        sys, "__excepthook__", lambda exc_type, _val, _tb: seen_interrupt.append(exc_type)
    )
    caplog.set_level(logging.ERROR, logger="pyracast.uncaught")

    _excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert seen_interrupt == [KeyboardInterrupt]

    # Django CLI/config exits emit one sanitized line on stderr without a raw traceback.
    from django.core.exceptions import ImproperlyConfigured
    from django.core.management.base import CommandError

    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr_buf)
    _excepthook(
        CommandError,
        CommandError("Failed dispatch phase(s): probe\npassword=CANARY_CLI"),
        None,
    )
    _excepthook(
        ImproperlyConfigured,
        ImproperlyConfigured("Set PYRACAST_RABBITMQ_URL; missing"),
        None,
    )
    cli_lines = stderr_buf.getvalue().splitlines()
    assert cli_lines == [
        "CommandError: Failed dispatch phase(s): probe password=[redacted]",
        "ImproperlyConfigured: Set PYRACAST_RABBITMQ_URL; missing",
    ]
    assert "CANARY_CLI" not in stderr_buf.getvalue()

    try:
        raise RuntimeError("CANARY_UNCAUGHT")
    except RuntimeError as error:
        _excepthook(type(error), error, error.__traceback__)

    # Threading excepthook ignores SystemExit and logs regular exceptions.
    _threading_excepthook(
        threading.ExceptHookArgs((SystemExit, SystemExit(0), None, threading.current_thread()))
    )
    try:
        raise ValueError("CANARY_THREAD")
    except ValueError as error:
        _threading_excepthook(
            threading.ExceptHookArgs(
                (type(error), error, error.__traceback__, threading.current_thread())
            )
        )
    _threading_excepthook(threading.ExceptHookArgs((RuntimeError, None, None, None)))

    uncaught = [r for r in caplog.records if r.name == "pyracast.uncaught"]
    assert len(uncaught) == 3
    formatter = StructuredLineFormatter(console=False)
    lines = [formatter.format(r) for r in uncaught]
    assert "CANARY_UNCAUGHT" not in "\n".join(lines)
    assert "CANARY_THREAD" not in "\n".join(lines)
    assert _parse_line(lines[0])["error_type"] == "RuntimeError"
    assert _parse_line(lines[1])["error_type"] == "ValueError"
    assert "uncaught_thread_exception" in _parse_line(lines[2])["event"]


def test_configure_installs_structlog_and_safe_excepthooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "excepthook", sys.__excepthook__)
    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
    try:
        configure(copy.deepcopy(settings.LOGGING))
        assert sys.excepthook is _excepthook
        assert threading.excepthook is _threading_excepthook
        assert structlog.is_configured()
        # Even direct structlog calls to pyracast.security skip merge_contextvars.
        captured: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record)

        sec_logger = logging.getLogger("pyracast.security")
        handler = Capture()
        sec_logger.addHandler(handler)
        bind_context(request_id="req-blocked")
        try:
            structlog.stdlib.get_logger("pyracast.security").info("direct_sec")
        finally:
            sec_logger.removeHandler(handler)
            clear_context()
        assert len(captured) == 1
        assert isinstance(captured[0].msg, dict)
        assert "request_id" not in captured[0].msg
    finally:
        sys.excepthook = _excepthook
        threading.excepthook = _threading_excepthook
